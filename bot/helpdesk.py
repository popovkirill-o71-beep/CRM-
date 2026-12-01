import json
import os
import re
from pathlib import Path
from urllib.request import Request, urlopen


TOPICS = tuple(json.loads(Path(__file__).with_name("help_knowledge.json").read_text(encoding="utf-8")))
BY_ID = {topic["id"]: topic for topic in TOPICS}
MAX_QUESTION = 400


def words(text):
    return re.findall(r"[a-zа-я0-9]+", text.casefold().replace("ё", "е"))


def find_topics(question):
    tokens = words(question)
    if not tokens:
        return []
    normalized = " " + " ".join(tokens) + " "
    scored = []
    for topic in TOPICS:
        score = 0
        for keyword in topic["keywords"]:
            parts = words(keyword)
            phrase = " " + " ".join(parts) + " "
            if phrase in normalized:
                score += 3 * len(parts) if len(parts) > 1 else 2
            elif len(parts) == 1 and len(parts[0]) >= 4:
                root = parts[0][:-1] if len(parts[0]) >= 5 else parts[0]
                if any(token.startswith(root) for token in tokens):
                    score += 1
        if score:
            scored.append((score, topic))
    scored.sort(key=lambda row: -row[0])
    if not scored:
        return []
    cutoff = (scored[0][0] + 1) // 2
    return [topic for score, topic in scored[:3] if score >= cutoff]


def qwen_answer(question, topics):
    if os.getenv("CRM_QWEN_HELP") != "true" or len(topics) < 2:
        return None
    source = "\n".join(f"{index}. {topic['title']}"
                       for index, topic in enumerate(topics, start=1))
    indices = list(range(len(topics) + 1))
    payload = {
        "model": "qwen3:0.6b",
        "stream": False,
        "think": False,
        "format": {
            "type": "object",
            "properties": {"article": {"type": "integer", "enum": indices}},
            "required": ["article"],
            "additionalProperties": False,
        },
        "keep_alive": "30s",
        "options": {"num_ctx": 1024, "num_batch": 64, "num_predict": 24, "num_thread": 1,
                    "temperature": 0.1},
        "messages": [
            {"role": "system", "content": "Выбери одну статью справки, которая отвечает на вопрос. "
             "Верни её номер в поле article. Если подходящего ответа нет, верни 0.\n\n" + source},
            {"role": "user", "content": question},
        ],
    }
    request = Request("http://ollama:11434/api/chat", data=json.dumps(payload).encode(),
                      headers={"Content-Type": "application/json"})
    try:
        with urlopen(request, timeout=18) as response:
            result = json.load(response)
        answer = json.loads(result["message"]["content"])["article"]
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None
    if type(answer) is not int or answer not in indices[1:]:
        return None
    return topics[answer - 1]
