import json
import os
import re
from urllib.request import Request, urlopen


TOPIC_MARKER = "[ТЕМА]"
MODEL = "google/gemma-4-26b-a4b-it:free"
SAMPLES = {
    "intro": ("предложить познакомиться и обсудить сотрудничество",
              "Здравствуйте! Хотелось бы обсудить возможное сотрудничество. Удобно созвониться на этой неделе?"),
    "followup": ("вернуться к разговору после встречи",
                 "Здравствуйте! Спасибо за встречу. Удобно продолжить обсуждение на этой неделе?"),
    "next_step": ("уточнить следующий шаг и сроки",
                  "Здравствуйте! Спасибо за встречу. Удобно уточнить следующий шаг и сроки?"),
}


def configuration():
    if os.getenv("CRM_PARTNER_AI_ENABLED") != "true":
        return None
    return os.getenv("OPENROUTER_API_KEY") or None


def rewrite_partner_message(kind, with_topic):
    token = configuration()
    if token is None:
        return None
    goal, sample = SAMPLES[kind]
    system = (
        "Перефразируй шаблон рабочего сообщения по-русски, естественно и вежливо, до 170 символов. "
        "Сохрани цель. Не добавляй имена, факты, обещания, даты, условия и ссылки. "
        "Верни только текст сообщения."
    )
    if with_topic:
        system += f" Сохрани метку {TOPIC_MARKER} один раз, в кавычках. Не заменяй её."
        sample += f" Хотелось бы вернуться к теме «{TOPIC_MARKER}»."
    payload = {
        "model": MODEL, "max_tokens": 220, "temperature": 0.3,
        "reasoning": {"effort": "none"},
        "provider": {"only": ["google-ai-studio"], "allow_fallbacks": False},
        "messages": [{"role": "system", "content": system},
                     {"role": "user", "content": f"Цель — {goal}. Шаблон — {sample}"}],
    }
    request = Request("https://openrouter.ai/api/v1/chat/completions",
                      data=json.dumps(payload).encode(),
                      headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    try:
        with urlopen(request, timeout=10) as response:
            choice = json.load(response)["choices"][0]
        if choice.get("finish_reason") != "stop":
            return None
        result = " ".join(choice["message"]["content"].split())
    except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError):
        return None
    if not 0 < len(result) <= 170 or result.count(TOPIC_MARKER) != int(with_topic):
        return None
    if re.search(r"https?://|www\.|[@\d]", result, re.I):
        return None
    return result
