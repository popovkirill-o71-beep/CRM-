import re


EMAIL = re.compile(r"(?i)\b[a-z0-9.!#$%&'*+/=?^_`{|}~-]+@[a-z0-9.-]+\.[a-z]{2,}\b")
PHONE = re.compile(r"(?<!\w)\+?\d[\d ()\u00a0.\-]{5,}\d(?!\w)")
DATE = re.compile(r"(?:\d{1,2}[./-]\d{1,2}[./-]\d{2,4}|\d{4}-\d{2}-\d{2})")


def hide_contacts(text):
    text = EMAIL.sub("[email скрыт]", text)
    return PHONE.sub(
        lambda match: "[телефон скрыт]"
        if sum(c.isdigit() for c in match[0]) >= 7 and not DATE.fullmatch(match[0]) else match[0],
        text,
    )


def format_export(rows):
    lines = ["# Конспекты встреч"]
    current = object()
    for row in rows:
        group = row["partner_id"]
        if group != current:
            lines.extend(("", f"## {row['partner_name'] or 'Встречи без партнёра'}"))
            current = group
        lines.extend(("", f"### {row['day']:%d.%m.%Y} — {row['title']}",
                      f"Направление: {row['stream']}", "", row["summary"] or "Текст недоступен."))
        if row["next_step"]:
            lines.extend(("", f"Следующий шаг: {row['next_step']}"))
        if row["due_on"]:
            lines.append(f"Срок: {row['due_on']:%d.%m.%Y}")
    return hide_contacts("\n".join(lines)).encode("utf-8")
