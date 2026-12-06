function doPost(e) {
  const config = PropertiesService.getScriptProperties();
  let data;
  try { data = JSON.parse(e.postData.contents); }
  catch (_) { return reply({status: 'invalid'}); }
  const token = config.getProperty('CRM_STUDY_TOKEN');
  if (!token || !data || data.token !== token) return reply({status: 'denied'});

  const mode = data.mode || 'export';
  if (typeof data.id !== 'string' || !/^\d{1,18}$/.test(data.id) ||
      !['export', 'sync', 'withdraw'].includes(mode)) return reply({status: 'invalid'});
  let values = [data.id, '', '', '', 'Снято с выгрузки'];
  if (mode !== 'withdraw') {
    const state = data.task_status || 'Открыт';
    if (typeof data.partner !== 'string' || data.partner.length > 300 ||
        typeof data.step !== 'string' || data.step.length > 400 ||
        typeof data.due !== 'string' || (data.due && !/^\d{4}-\d{2}-\d{2}$/.test(data.due)) ||
        !['Открыт', 'Ждём ответа', 'Выполнен', 'Без следующего шага'].includes(state)) {
      return reply({status: 'invalid'});
    }
    if (mode === 'export' && (!data.partner.trim() || !data.step.trim() || !data.due)) {
      return reply({status: 'invalid'});
    }
    values = [data.id, data.partner, data.step, data.due, state];
  }

  const lock = LockService.getScriptLock();
  if (!lock.tryLock(5000)) return reply({status: 'busy'});
  try {
    const book = SpreadsheetApp.openById(config.getProperty('CRM_STUDY_SHEET_ID'));
    const sheet = book.getSheetByName('Учебный реестр');
    if (!sheet || sheet.getRange('A1').getDisplayValue() !== 'ID встречи') {
      return reply({status: 'missing_sheet'});
    }
    const last = sheet.getLastRow();
    const ids = last > 1 ? sheet.getRange(2, 1, last - 1, 1).getDisplayValues() : [];
    const index = ids.findIndex(([id]) => id === data.id);
    const url = book.getUrl();
    if (index < 0 && mode !== 'export') return reply({status: 'missing', url});
    const range = sheet.getRange(index < 0 ? last + 1 : index + 2, 1, 1, values.length);
    if (index >= 0 && range.getDisplayValues()[0].every((value, i) => value === values[i])) {
      return reply({status: 'exists', url});
    }
    range.setValues([values.map(value => value ? "'" + value : '')]);
    SpreadsheetApp.flush();
    const status = index < 0 ? 'created' : mode === 'withdraw' ? 'withdrawn' : 'updated';
    console.info('Study export ' + data.id + ' ' + status);
    return reply({status, url});
  } catch (_) {
    console.warn('Study export ' + data.id + ' failed');
    return reply({status: 'failed'});
  } finally {
    lock.releaseLock();
  }
}

function reply(payload) {
  return ContentService.createTextOutput(JSON.stringify(payload)).setMimeType(ContentService.MimeType.JSON);
}
