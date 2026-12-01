import io
from zipfile import ZipFile

from bot.partner_import import prepare_import, table_rows


namespace = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
fixtures = [
    ("Название", "Направление", "Статус"),
    ("Тестовый фонд", "Маркетинг", "Лид"),
    ("Тестовый фонд", "Маркетинг", "Лид"),
    ("Пример организации", "", ""),
    ("Недопустимая строка", "Неизвестно", "Лид"),
]
rows = "".join("<w:tr>" + "".join(f"<w:tc><w:p><w:r><w:t>{value}</w:t></w:r></w:p></w:tc>"
                                   for value in row) + "</w:tr>" for row in fixtures)
data = io.BytesIO()
with ZipFile(data, "w") as archive:
    archive.writestr("word/document.xml", f'<w:document xmlns:w="{namespace}"><w:body><w:tbl>{rows}</w:tbl></w:body></w:document>')
parsed = table_rows("Справочник.docx", data.getvalue())
ready, skipped = prepare_import(parsed, (), ("Маркетинг", "Другое"), ("Лид",))
assert len(ready) == 2 and len(skipped) == 2
assert ready[1][2:] == ("Другое", "Лид")
print("PASS: Word table preview, duplicates, default fields and invalid rows")
