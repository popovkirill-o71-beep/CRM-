import re


CHECKS = (
    ("Цель", r"цел[ьи]|зачем встретились|повестка",
     "Какого результата мы хотели от встречи?"),
    ("Запрос", r"запрос(?: партнёра| команды)?|потребност[ьи]|интерес партнёра|что важно",
     "Какой результат нужен другой стороне и какие у неё ограничения?"),
    ("Договорённости", r"договорённости|договорились|решения?|итоги",
     "Что стороны подтвердили и какие вопросы остались открытыми?"),
    ("Ответственный", r"ответственн(?:ый|ая|ые)|кто делает|владелец задачи",
     "Кто возьмёт на себя следующий шаг?"),
)
EMPTY_VALUES = {"нет", "не выяснили", "не назначен", "не назначили", "не указан", "уточнить", "—", "-"}


def review_draft(text, *, next_step, due_on, internal=False):
    text = text.strip()
    lines = text[:12_000].splitlines()
    found = []
    questions = []
    for title, heading, question in CHECKS:
        if internal and title == "Запрос":
            question = "Какие задачи или ограничения обозначила команда?"
        for line in lines:
            entry = re.match(rf"^\s*(?:[#>*\-]+\s*)?(?:{heading})\s*[:—–-]\s*(.+)$", line, re.I)
            if entry:
                value = entry[1].strip()
                if value.casefold().rstrip(".") not in EMPTY_VALUES and re.search(r"\w", value):
                    found.append(title)
                    break
        else:
            questions.append(question)

    filled = []
    if next_step:
        filled.append("следующий шаг")
    else:
        questions.append("Какое конкретное действие будет следующим?")
    if due_on:
        filled.append(f"срок {due_on}")
    else:
        questions.append("К какой дате нужно выполнить следующий шаг?")

    result = ["📝 Проверка конспекта"]
    if filled:
        result.append("В карточке указаны " + ", ".join(filled) + ".")
    if found:
        result.append("В конспекте найдены разделы «" + "», «".join(found) + "». Проверьте их содержание.")
    if not text:
        result.append("Из файла не удалось извлечь текст. Сверьте пункты по оригиналу.")
    elif len(text) > 12_000:
        result.append("Проверены поля карточки и первые 12 000 символов конспекта.")
    if questions:
        result.append("Что стоит сверить перед сохранением\n" + "\n".join(f"• {question}" for question in questions))
    return "\n\n".join(result)
