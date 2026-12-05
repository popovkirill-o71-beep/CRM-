function doPost(e) {
  const config = PropertiesService.getScriptProperties();
  let data;
  try {
    data = JSON.parse(e.postData.contents);
  } catch (error) {
    return reply({status: 'invalid'});
  }
  const token = config.getProperty('CRM_STUDY_TOKEN');
  if (!token || !data || data.token !== token) return reply({status: 'denied'});
  if (typeof data.id !== 'string' || !/^\d{1,18}$/.test(data.id) ||
      typeof data.partner !== 'string' || !data.partner.trim() ||
      typeof data.step !== 'string' || !data.step.trim() ||
      typeof data.due !== 'string' || !/^\d{4}-\d{2}-\d{2}$/.test(data.due)) {
    return reply({status: 'invalid'});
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
    if (ids.some(([id]) => id === data.id)) {
      console.info('Study export ' + data.id + ' exists');
      return reply({status: 'exists', url: book.getUrl()});
    }
    // Store fields as text, including data beginning with a formula marker.
    const values = [data.id, data.partner, data.step, data.due, 'Открыт'].map(value => "'" + value);
    sheet.getRange(last + 1, 1, 1, values.length).setValues([values]);
    SpreadsheetApp.flush();
    console.info('Study export ' + data.id + ' created');
    return reply({status: 'created', url: book.getUrl()});
  } catch (error) {
    console.warn('Study export ' + data.id + ' failed');
    return reply({status: 'failed'});
  } finally {
    lock.releaseLock();
  }
}

function reply(payload) {
  return ContentService.createTextOutput(JSON.stringify(payload)).setMimeType(ContentService.MimeType.JSON);
}
