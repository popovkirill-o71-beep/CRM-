import datetime as dt
import json
import os
import re
import sqlite3
import time
from uuid import uuid4
from pathlib import Path
from urllib.error import URLError
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


CATEGORIES = ("Инфопартнёры", "Венчурные партнёры", "Бизнес-клубы", "Внутренние обсуждения")
HOME = ("Добавить встречу", "Встречи", "Партнёры")
WITHOUT_PARTNER = "Без привязки"
NEW_PARTNER = "Создать партнёра"
ALL = "Все"
LIMIT = 10 * 1024 * 1024


class Telegram:
    def __init__(self, token):
        self.token = token

    def call(self, method, **params):
        request = Request(
            f"https://api.telegram.org/bot{self.token}/{method}",
            data=json.dumps(params).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urlopen(request, timeout=40) as response:
            return json.load(response)["result"]

    def send_saved_document(self, chat, filename, caption, data, meeting_id):
        boundary = uuid4().hex
        keyboard = {"inline_keyboard": [[{
            "text": "✏️ Переименовать встречу", "callback_data": f"rename:{meeting_id}",
        }]]}
        fields = {"chat_id": chat, "caption": caption, "reply_markup": json.dumps(keyboard)}
        safe_name = re.sub(r'["\\\r\n]', "_", filename)
        parts = [
            f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'.encode()
            for key, value in fields.items()
        ]
        parts.extend([
            (f'--{boundary}\r\nContent-Disposition: form-data; name="document"; filename="{safe_name}"\r\n'
             "Content-Type: application/vnd.openxmlformats-officedocument.wordprocessingml.document\r\n\r\n").encode(),
            data, f"\r\n--{boundary}--\r\n".encode(),
        ])
        request = Request(
            f"https://api.telegram.org/bot{self.token}/sendDocument", data=b"".join(parts),
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        )
        with urlopen(request, timeout=40) as response:
            json.load(response)

    def download(self, file_id):
        info = self.call("getFile", file_id=file_id)
        with urlopen(f"https://api.telegram.org/file/bot{self.token}/{info['file_path']}", timeout=40) as response:
            data = response.read(LIMIT + 1)
        if len(data) > LIMIT:
            raise ValueError("Файл превышает 10 МБ.")
        return data


class CRM:
    def __init__(self, api, database, allowed, timezone):
        self.api = api
        self.db = database
        self.allowed = allowed
        self.timezone = timezone
        self.drafts = {}
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA foreign_keys = ON;
            CREATE TABLE IF NOT EXISTS partners (
                id INTEGER PRIMARY KEY, name TEXT NOT NULL,
                name_key TEXT NOT NULL UNIQUE, category TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS meetings (
                id INTEGER PRIMARY KEY, title TEXT NOT NULL, day TEXT NOT NULL,
                category TEXT NOT NULL, partner_id INTEGER REFERENCES partners(id),
                employee_id INTEGER NOT NULL, upload_id INTEGER NOT NULL,
                filename TEXT NOT NULL, file_id TEXT NOT NULL, document BLOB NOT NULL,
                UNIQUE(employee_id, upload_id)
            );
        """)

    def say(self, chat, text, options=None):
        params = {"chat_id": chat, "text": text}
        if options:
            params["reply_markup"] = {
                "keyboard": [[{"text": option}] for option in options],
                "resize_keyboard": True,
            }
        self.api.call("sendMessage", **params)

    def list_meetings(self, chat, *, category=None, partner=None, month=None, before=None):
        rows = self.db.execute("""
            SELECT id, title, day FROM meetings
            WHERE (? IS NULL OR category = ?) AND (? IS NULL OR partner_id = ?)
              AND (? IS NULL OR substr(day, 1, 7) = ?)
              AND (? IS NULL OR day < ? OR (day = ? AND id < ?))
            ORDER BY day DESC, id DESC LIMIT 11
        """, (category, category, partner, partner, month, month,
              *( (before[0], before[0], before[0], before[1]) if before else (None,) * 4 ))).fetchall()
        if not rows:
            self.say(chat, "Встречи не найдены.", HOME)
            return None
        lines = [f"/m{row['id']} · {row['day']} · {row['title']}" for row in rows[:10]]
        self.say(chat, "\n".join(lines), (*HOME, "Ещё") if len(rows) > 10 else HOME)
        return (rows[9]["day"], rows[9]["id"]) if len(rows) > 10 else None

    def handle_callback(self, callback):
        message = callback.get("message", {})
        chat = message.get("chat", {})
        user = callback["from"]["id"]
        match = re.fullmatch(r"rename:([0-9]{1,18})", callback.get("data", ""))
        if chat.get("type") != "private" or user not in self.allowed or not match:
            self.api.call("answerCallbackQuery", callback_query_id=callback["id"])
            return
        meeting_id = int(match[1])
        row = self.db.execute("SELECT title FROM meetings WHERE id = ?", (meeting_id,)).fetchone()
        if row is None:
            self.api.call("answerCallbackQuery", callback_query_id=callback["id"], text="Встреча не найдена.")
            return
        self.api.call("answerCallbackQuery", callback_query_id=callback["id"])
        self.say(chat["id"], f"Текущая тема: {row['title']}\nВведите новую тему или нажмите «Отмена».", ("Отмена",))
        self.drafts[user] = {"step": "rename", "meeting_id": meeting_id}

    def handle(self, message):
        chat = message["chat"]["id"]
        user = message.get("from", {}).get("id")
        if message["chat"]["type"] != "private":
            return
        text = message.get("text", "").strip()
        if user not in self.allowed:
            if text == "/start":
                self.say(chat, f"Доступ выдаёт администратор. Ваш Telegram ID: {user}")
            return

        if match := re.fullmatch(r"/m([0-9]{1,18})", text):
            row = self.db.execute("""
                SELECT meetings.*, partners.name AS partner FROM meetings
                LEFT JOIN partners ON partners.id = meetings.partner_id WHERE meetings.id = ?
            """, (int(match[1]),)).fetchone()
            if row:
                caption = f"{row['title']}\n{row['day']} · {row['category']}\n{row['partner'] or WITHOUT_PARTNER}"
                self.api.send_saved_document(chat, row["filename"], caption, row["document"], row["id"])
            else:
                self.say(chat, "Встреча не найдена.")
            return

        if text in ("/start", "/cancel"):
            self.drafts.pop(user, None)
            self.say(chat, "Архив встреч и база партнёров. Для отмены введите /cancel.", HOME)
            return
        draft = self.drafts.get(user, {})
        if draft.get("step") == "rename":
            if text == "Отмена":
                self.drafts.pop(user, None)
                self.say(chat, "Переименование отменено.", HOME)
            elif 0 < len(text) <= 200:
                meeting_id = draft["meeting_id"]
                with self.db:
                    self.db.execute("UPDATE meetings SET title = ? WHERE id = ?", (text, meeting_id))
                self.drafts.pop(user, None)
                self.say(chat, f"Тема обновлена. Открыть карточку /m{meeting_id}", HOME)
            else:
                self.say(chat, "Введите новую тему длиной до 200 символов.", ("Отмена",))
            return
        if text in HOME:
            if text == HOME[0]:
                self.drafts.pop(user, None)
                self.say(chat, "Пришлите конспект одним файлом DOCX до 10 МБ.")
            elif text == HOME[1]:
                self.drafts[user] = {"step": "archive_category"}
                self.say(chat, "Выберите категорию встреч.", (*CATEGORIES, ALL))
            else:
                self.drafts[user] = {"step": "partner_search"}
                self.say(chat, "Введите часть названия партнёра.")
            return

        if document := message.get("document"):
            name = document.get("file_name", "")
            if not name.lower().endswith(".docx") or document.get("file_size", 0) > LIMIT:
                self.say(chat, "Пришлите файл DOCX до 10 МБ.")
                return
            self.drafts[user] = {
                "step": "category", "filename": name, "file_id": document["file_id"],
                "upload_id": message["message_id"],
            }
            self.say(chat, "Выберите категорию встречи.", CATEGORIES)
            return

        step = draft.get("step")
        if step == "category" and text in CATEGORIES:
            draft.update(category=text, step="partner_pick")
            if text == CATEGORIES[-1]:
                draft.update(step="title", partner_id=None)
                self.say(chat, "Введите тему встречи.")
            else:
                self.say(chat, "Введите часть названия партнёра или выберите действие.",
                         (NEW_PARTNER, WITHOUT_PARTNER))
        elif step == "partner_pick" and text in (NEW_PARTNER, WITHOUT_PARTNER):
            draft.update(step="partner_name" if text == NEW_PARTNER else "title", partner_id=None)
            self.say(chat, "Введите название партнёра." if text == NEW_PARTNER else "Введите тему встречи.")
        elif step in ("partner_pick", "partner_search") and text:
            self.search_partners(chat, draft, text)
        elif step in ("partner_pick_result", "partner_search_result") and text in draft["matches"]:
            partner_id = draft["matches"][text]
            if step == "partner_pick_result":
                draft.update(step="title", partner_id=partner_id)
                self.say(chat, "Введите тему встречи.")
            else:
                self.show_archive(chat, draft, partner=partner_id)
        elif step in ("partner_pick_result", "partner_search_result") and text:
            self.search_partners(chat, draft, text)
        elif step == "partner_name" and 0 < len(text) <= 120:
            draft.update(step="title", partner_name=text)
            self.say(chat, "Введите тему встречи.")
        elif step == "title" and 0 < len(text) <= 200:
            draft.update(step="date", title=text)
            self.say(chat, "Введите дату в формате ДД.ММ.ГГГГ или нажмите «Сегодня».", ("Сегодня",))
        elif step == "date":
            self.save(chat, user, draft, text)
        elif step == "archive_category" and text in (*CATEGORIES, ALL):
            draft.update(step="archive_month", category=None if text == ALL else text)
            self.say(chat, "Введите месяц в формате ГГГГ-ММ или выберите «Все».", (ALL,))
        elif step == "archive_month" and (text == ALL or re.fullmatch(r"[0-9]{4}-(0[1-9]|1[0-2])", text)):
            self.show_archive(chat, draft, category=draft["category"], month=None if text == ALL else text)
        elif step == "more" and text == "Ещё" and draft["before"]:
            draft["before"] = self.list_meetings(chat, **draft["filters"], before=draft["before"])
        else:
            self.say(chat, "Выберите предложенное действие или введите данные по подсказке. Отмена — /cancel.")

    def show_archive(self, chat, draft, **filters):
        draft.update(step="more", filters=filters, before=self.list_meetings(chat, **filters))

    def search_partners(self, chat, draft, text):
        if text in (NEW_PARTNER, WITHOUT_PARTNER) and draft["step"].startswith("partner_pick"):
            draft.update(step="partner_name" if text == NEW_PARTNER else "title", partner_id=None)
            self.say(chat, "Введите название партнёра." if text == NEW_PARTNER else "Введите тему встречи.")
            return
        rows = self.db.execute("""
            SELECT id, name, category FROM partners
            WHERE instr(name_key, ?) > 0 ORDER BY name_key LIMIT 10
        """, (text.casefold(),)).fetchall()
        matches = {f"{row['id']}. {row['name']} · {row['category']}": row["id"] for row in rows}
        picking = draft["step"].startswith("partner_pick")
        draft.update(step="partner_pick_result" if picking else "partner_search_result", matches=matches)
        options = tuple(matches) + ((NEW_PARTNER, WITHOUT_PARTNER) if picking else HOME)
        self.say(chat, "Выберите партнёра или уточните поиск." if matches else "Партнёры не найдены.", options)

    def save(self, chat, user, draft, text):
        try:
            day = dt.datetime.now(self.timezone).date() if text == "Сегодня" else dt.datetime.strptime(text, "%d.%m.%Y").date()
        except ValueError:
            self.say(chat, "Введите корректную дату в формате ДД.ММ.ГГГГ.", ("Сегодня",))
            return
        try:
            data = self.api.download(draft["file_id"])
        except (URLError, TimeoutError, KeyError, ValueError):
            self.say(chat, "Файл не удалось сохранить. Повторите ввод даты или отправьте файл заново.", ("Сегодня",))
            return

        with self.db:
            partner_id = draft["partner_id"]
            if name := draft.get("partner_name"):
                self.db.execute("""
                    INSERT INTO partners(name, name_key, category) VALUES (?, ?, ?)
                    ON CONFLICT(name_key) DO NOTHING
                """, (name, name.casefold(), draft["category"]))
                partner_id = self.db.execute(
                    "SELECT id FROM partners WHERE name_key = ?", (name.casefold(),)
                ).fetchone()["id"]
            self.db.execute("""
                INSERT INTO meetings(title, day, category, partner_id, employee_id, upload_id,
                                     filename, file_id, document) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(employee_id, upload_id) DO NOTHING
            """, (draft["title"], day.isoformat(), draft["category"], partner_id,
                  user, draft["upload_id"], draft["filename"], draft["file_id"], data))
            meeting = self.db.execute(
                "SELECT id FROM meetings WHERE employee_id = ? AND upload_id = ?",
                (user, draft["upload_id"]),
            ).fetchone()
        self.drafts.pop(user, None)
        self.say(chat, f"Встреча сохранена. Открыть карточку /m{meeting['id']}", HOME)


def main():
    token = os.environ.get("BOT_TOKEN", "").strip()
    if not token:
        raise SystemExit("Укажите BOT_TOKEN.")
    try:
        allowed = {int(value) for value in os.environ.get("EMPLOYEE_IDS", "").split(",") if value.strip()}
    except ValueError:
        raise SystemExit("EMPLOYEE_IDS должен содержать Telegram ID через запятую.") from None
    try:
        timezone = ZoneInfo(os.environ.get("BOT_TIMEZONE", "Europe/Moscow"))
    except ZoneInfoNotFoundError:
        timezone = dt.timezone(dt.timedelta(hours=3))
        if os.environ.get("BOT_TIMEZONE", "Europe/Moscow") != "Europe/Moscow":
            raise SystemExit("Часовой пояс недоступен. Проверьте BOT_TIMEZONE и пакет tzdata.") from None
    path = Path(os.environ.get("CRM_DB_PATH", "data/crm.sqlite3"))
    path.parent.mkdir(parents=True, exist_ok=True)
    api = Telegram(token)
    crm = CRM(api, sqlite3.connect(path), allowed, timezone)
    offset = 0
    menu_registered = False
    print("Бот запущен.", flush=True)
    while True:
        try:
            if not menu_registered:
                api.call("setMyCommands", commands=[{"command": "start", "description": "🚀 Старт · открыть меню CRM"}])
                menu_registered = True
            updates = api.call("getUpdates", offset=offset, timeout=25, allowed_updates=["message", "callback_query"])
            for update in updates:
                if "message" in update:
                    crm.handle(update["message"])
                elif "callback_query" in update:
                    crm.handle_callback(update["callback_query"])
                offset = update["update_id"] + 1
        except (URLError, TimeoutError, OSError, KeyError, ValueError) as error:
            print(f"Ошибка Telegram ({type(error).__name__}). Повтор через 5 секунд.", flush=True)
            time.sleep(5)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nБот остановлен.")
