import asyncio
import datetime as dt
import io
import os
import re
from contextlib import suppress
from functools import partial
from hashlib import sha256
from pathlib import Path
from urllib.parse import quote, urlencode
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile

from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.redis import RedisStorage
from aiogram.types import (
    BotCommand, BotCommandScopeAllPrivateChats, BufferedInputFile, CopyTextButton,
    InlineKeyboardButton, InlineKeyboardMarkup,
)
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from pypdf.errors import PdfReadError

from bot.storage import extract_text, import_legacy, open_database
from bot.reporting import format_export
from bot.weekly_tasks import router as weekly_tasks_router
from bot.daily_joke import router as daily_joke_router
from bot.team_social import router as team_social_router
from bot.community import router as community_router, show_community, show_subscriber_coffee
from bot.engagement import router as engagement_router
from bot.admin_notices import admin_recipients, notify_admins
from bot.team_meetings import notification_worker, router as team_meetings_router
from bot.study_export import export_enabled, refresh_study_meeting, study_sheet_worker
from bot.ai_summary import MAX_INPUT, ai_enabled, summarize
from bot.helpdesk import BY_ID, MAX_QUESTION, TOPICS, find_topics, qwen_answer
from bot.meeting_review import review_draft
from bot.meeting_drafts import forget_draft, load_draft, track_meeting_draft
from bot.partner_import import apply_import, merge_partners, prepare_import, table_rows
from bot.partner_message_ai import TOPIC_MARKER, configuration as partner_ai_configuration, rewrite_partner_message
from worker.reminders import reminders, weekly_report


router = Router()
router.message.outer_middleware(track_meeting_draft)
router.callback_query.outer_middleware(track_meeting_draft)
STREAMS = ("Инфопартнёры", "Венчурный блок", "Бизнес-клубы", "Маркетинг")
REGISTRATION_STREAMS = (*STREAMS, "Другое")
LIMIT = 10 * 1024 * 1024
RESERVATIONS_ENABLED = os.getenv("RESERVATIONS_ENABLED", "").lower() == "true"
RESERVE_UPLOADS_ENABLED = os.getenv("RESERVE_UPLOADS_ENABLED", "").lower() == "true"


class Flow(StatesGroup):
    partner = State()
    new_partner = State()
    stream = State()
    date = State()
    summary = State()
    title = State()
    next_step = State()
    due = State()
    status = State()
    preview = State()
    note = State()
    search = State()


class Registration(StatesGroup):
    name = State()
    stream = State()
    role = State()
    custom_role = State()


class Materials(StatesGroup):
    upload = State()


class MeetingEdit(StatesGroup):
    value = State()


class Feedback(StatesGroup):
    description = State()


class PartnerContact(StatesGroup):
    value = State()


class PartnerAliases(StatesGroup):
    value = State()


class PartnerImport(StatesGroup):
    upload = State()
    confirm = State()


class PartnerMerge(StatesGroup):
    search = State()
    confirm = State()


class AIDraft(StatesGroup):
    text = State()
    confirm = State()


class HelpDesk(StatesGroup):
    question = State()


HELP_MODEL_SLOT = asyncio.Lock()
PARTNER_AI_SLOT = asyncio.Lock()


ROLE_NAMES = {"admin": "Администратор", "lead": "Тимлид", "member": "Участник"}

def keyboard(*choices, show_home=True):
    buttons = [InlineKeyboardButton(text=label, callback_data=value) for label, value in choices]
    rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
    if show_home:
        rows.append([InlineKeyboardButton(text="🏠 Меню", callback_data="home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def authorized(event, pool):
    chat = event.message.chat if hasattr(event, "message") and event.message else getattr(event, "chat", None)
    return chat and chat.type == "private" and await pool.fetchval(
        "SELECT role FROM employees WHERE telegram_id=$1 AND active", event.from_user.id)


async def home(message):
    async def show_home(text, reply_markup):
        await show_archive_screen(message, text, reply_markup)

    await send_home(show_home)


async def send_home(send):
    markup = keyboard(("Работа дня", "nav:work"), ("Команда", "nav:team"),
                      ("Канал и подписка", "community:home"), ("Профиль и помощь", "nav:more"), show_home=False)
    markup.inline_keyboard[:0] = [
        [InlineKeyboardButton(text="📝 Записать встречу", callback_data="new_meeting")],
        [InlineKeyboardButton(text="🤝 Воронка партнёров", callback_data="funnel")],
    ]
    await send("Партнёрская CRM\nСохраните конспект, следующий шаг и срок.", reply_markup=markup)


@router.callback_query(F.data.regexp(r"^nav:(work|team|social|more|access|reports|editor)$"))
async def navigation_section(query, state: FSMContext, pool):
    await query.answer()
    role = await authorized(query, pool)
    if not role:
        return
    section = query.data.split(":")[1]
    if section in {"access","reports","editor"} and role != "admin":
        return
    await state.clear()
    sections = {
        "work": ("Работа дня", [("Сегодня", "eng:today"), ("Мои задачи", "my_steps:0"),
                               ("Общие встречи", "tm:home"), ("Архив конспектов", "archive:0")]),
        "team": ("Команда", [("Результаты и повестка", "eng:home"), ("Общие встречи", "tm:home"),
                             ("Шутка и фото дня", "nav:social"), ("Кофе недели", "coffee:open")]),
        "social": ("Шутка и фото дня", [("Шутка дня", "joke:open"), ("Фото дня", "photo:home"),
                                        ("Предложить шутку", "eng:new:joke"), ("← Команда", "nav:team")]),
        "more": ("Профиль и помощь", [("Мой профиль", "profile"), ("Материалы", "materials:0"),
                                      ("Помощь по CRM", "helpdesk"), ("Обратная связь", "feedback")]),
        "access": ("Люди и доступ", [("Заявки на доступ", "access_requests"), ("Сотрудники", "employees:0"),
                                     ("← Мой профиль", "profile")]),
        "reports": ("CRM и отчёты", [("Сводка за неделю", "weekly_report"), ("Метрики пилота", "pilot_metrics"),
                                      ("Импорт партнёров", "partner_import"), ("Выгрузить конспекты", "exports"),
                                      ("← Мой профиль", "profile")]),
        "editor": ("Контент и обратная связь", [("Редакция канала", "community:review"),
                                               ("Очередь обратной связи", "fb_queue:pending:0"),
                                               ("Предложения шуток", "eng:jokes"),
                                               ("Статистика шутки дня", "joke:stats"), ("← Мой профиль", "profile")]),
    }
    title, choices = sections[section]
    if section == "work" and RESERVE_UPLOADS_ENABLED:
        choices.append(("Резервные конспекты", "reserve_uploads:0"))
    if section == "reports" and ai_enabled():
        choices.insert(-1, ("ИИ-черновик", "ai_draft"))
    descriptions = {
        "work": "Здесь ваши задачи, ближайшие встречи и архив конспектов.",
        "team": "Поделитесь результатом, предложите вопрос к встрече или откройте командные рубрики.",
        "social": "Откройте выпуск дня, предложите шутку или добавьте фото для команды.",
        "more": "Проверьте свой доступ, откройте материалы или отправьте отзыв.",
        "access": "Рассмотрите заявки и проверьте права сотрудников.",
        "reports": "Здесь статистика, импорт партнёров и выгрузка конспектов.",
        "editor": "Здесь черновики для канала, отзывы и предложения шуток.",
    }
    await show_archive_screen(query.message, title + "\n" + descriptions[section], keyboard(*choices))


@router.callback_query(F.data == "helpdesk")
async def open_helpdesk(query, state: FSMContext, pool):
    await query.answer()
    if not await authorized(query, pool):
        return
    await state.clear()
    await state.set_state(HelpDesk.question)
    await show_archive_screen(query.message,
        "❓ Помощь по боту\nНапиши вопрос о работе CRM. Например: «Как изменить дату встречи?»\n"
        "Для вопроса о кнопках и функциях не нужны сведения о партнёрах или конспекты.",
        keyboard(("📚 Все темы справки", "help_topics"), ("📝 Чек-лист конспекта", "help_topic:coaching"),
                 ("💬 Обратная связь", "feedback"), ("👤 Мой профиль", "profile")))


@router.callback_query(F.data == "help_topics")
async def help_topics(query, pool):
    await query.answer()
    if await authorized(query, pool):
        await show_archive_screen(query.message, "📚 Темы справки", keyboard(
            *[(topic["title"], f"help_topic:{topic['id']}") for topic in TOPICS],
            ("← Задать вопрос", "helpdesk")))


@router.callback_query(F.data.regexp(r"^help_topic:[a-z]{1,24}$"))
async def help_topic(query, pool):
    await query.answer()
    if not await authorized(query, pool):
        return
    topic = BY_ID.get(query.data.split(":")[1])
    if topic:
        await show_archive_screen(query.message, f"{topic['title']}\n\n{topic['text']}", keyboard(
            ("← Все темы", "help_topics"), ("Задать вопрос", "helpdesk")))


@router.message(HelpDesk.question, F.text, ~F.text.startswith("/"))
async def answer_help_question(message, pool):
    if not await authorized(message, pool):
        return
    question = message.text.strip()
    if not 1 <= len(question) <= MAX_QUESTION:
        await message.answer(f"Напиши вопрос длиной до {MAX_QUESTION} символов.",
                             reply_markup=keyboard(("Все темы", "help_topics")))
        return
    topics = find_topics(question)
    if not topics:
        await message.answer("В справке пока нет ответа. Попробуй назвать кнопку или опиши, что хочешь сделать.",
                             reply_markup=keyboard(("Все темы", "help_topics"), ("Обратная связь", "feedback")))
        return
    answer = None
    if not HELP_MODEL_SLOT.locked():
        async with HELP_MODEL_SLOT:
            answer = await asyncio.to_thread(qwen_answer, question, topics)
    if answer:
        text = f"{answer['title']}\n{answer['text']}"
    else:
        text = "\n\n".join(f"{topic['title']}\n{topic['text']}" for topic in topics[:2])
    await message.answer(text, reply_markup=keyboard(
        *[(topic["title"], f"help_topic:{topic['id']}") for topic in topics],
        ("← К помощи", "helpdesk")))


@router.message(CommandStart())
async def start(message, state: FSMContext, pool):
    if message.chat.type != "private":
        return
    await state.clear()
    entry = (message.text or "").split(maxsplit=1)[1:]
    if entry == ["coffee"]:
        await show_subscriber_coffee(message, pool, message.from_user)
        return
    if entry == ["community"]:
        await show_community(message, pool, message.from_user.id)
        return
    if await authorized(message, pool):
        await home(message)
        return
    await message.answer("Добро пожаловать!\n\nПодписчикам — канал, истории команды и розыгрыш кофе. "
                         "Участникам команды — конспекты встреч и работа с партнёрами. "
                         "Если хотите сотрудничать с нами и предлагать посты, выберите расширенную команду.",
                         reply_markup=keyboard(("Я в команде", "nav:request"), ("Я подписчик", "community:home"),
                                               ("Я из расширенной команды", "community:join"), show_home=False))


@router.callback_query(F.message.chat.type == "private", F.data == "nav:request")
async def navigation_registration(query, state: FSMContext, pool):
    await query.answer()
    if await authorized(query, pool):
        await state.clear()
        await home(query.message)
        return
    status = await pool.fetchval("SELECT status FROM access_requests WHERE telegram_id=$1", query.from_user.id)
    if status in {"pending", "approved"}:
        text = ("Заявка в команду ожидает решения администратора." if status == "pending"
                else "Доступ к CRM отключён. Обратитесь к администратору.")
        await query.message.answer(text, reply_markup=keyboard(("Я подписчик", "community:home"), show_home=False))
        return
    await query.message.answer("Участники команды ведут конспекты встреч и работают с партнёрами.",
                               reply_markup=keyboard(("Подать заявку в команду", "apply"),
                                                     ("Я подписчик", "community:home"), show_home=False))


@router.callback_query(F.data == "apply")
async def apply_for_access(query, state: FSMContext, pool):
    await query.answer()
    if not query.message or query.message.chat.type != "private" or await authorized(query, pool):
        return
    status = await pool.fetchval("SELECT status FROM access_requests WHERE telegram_id=$1", query.from_user.id)
    if status in {"pending", "approved"}:
        await query.message.answer("Заявка уже подана. По вопросам доступа обратись к администратору.")
        return
    await state.clear()
    await state.set_state(Registration.name)
    await query.message.answer("Шаг 1 из 3. Введи имя и фамилию.")


@router.message(Registration.name, F.text)
async def registration_name(message, state: FSMContext):
    name = message.text.strip()
    if not 2 <= len(name) <= 120:
        await message.answer("Введи имя и фамилию длиной от 2 до 120 символов.")
        return
    await state.update_data(display_name=name)
    await state.set_state(Registration.stream)
    await message.answer("Шаг 2 из 3. Выбери направление.", reply_markup=InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=stream, callback_data=f"regstream:{i}")]
                         for i, stream in enumerate(REGISTRATION_STREAMS)]))


@router.callback_query(StateFilter(Registration.stream), F.data.regexp(r"^regstream:[0-4]$"))
async def registration_stream(query, state: FSMContext):
    await query.answer()
    stream = REGISTRATION_STREAMS[int(query.data[-1])]
    await state.update_data(stream=stream)
    if stream == "Другое":
        await state.set_state(Registration.custom_role)
        await query.message.answer("Шаг 3 из 3. Напиши, какая у тебя роль в команде. Например: «Дизайнер» или «Организатор мероприятий».")
        return
    await state.set_state(Registration.role)
    await query.message.answer("Шаг 3 из 3. Выбери свою роль в команде.", reply_markup=InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=ROLE_NAMES[role], callback_data=f"regrole:{role}")
                          for role in ("member", "lead")]]))


def request_actions(user_id):
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Одобрить", callback_data=f"regapprove:{user_id}"),
        InlineKeyboardButton(text="Отклонить", callback_data=f"regreject:{user_id}"),
    ]])


@router.callback_query(StateFilter(Registration.role), F.data.regexp(r"^regrole:(member|lead)$"))
async def submit_registration(query, state: FSMContext, pool, bot: Bot, admin):
    await query.answer()
    await save_registration(query.message, query.from_user.id, state, pool, bot, admin, query.data.split(":")[1])


@router.message(Registration.custom_role, F.text)
async def custom_registration_role(message, state: FSMContext, pool, bot: Bot, admin):
    team_role = " ".join(message.text.split())
    if not 2 <= len(team_role) <= 100:
        await message.answer("Напиши роль в команде одним сообщением, от 2 до 100 символов.")
        return
    await save_registration(message, message.from_user.id, state, pool, bot, admin, "member", team_role)


async def save_registration(message, user_id, state, pool, bot, admin, role, team_role=None):
    data = await state.get_data()
    saved = await pool.fetchval("""
        INSERT INTO access_requests(telegram_id,display_name,requested_role,stream,team_role)
        VALUES ($1,$2,$3,$4,$5)
        ON CONFLICT(telegram_id) DO UPDATE SET
            display_name=EXCLUDED.display_name, requested_role=EXCLUDED.requested_role,
            stream=EXCLUDED.stream, team_role=EXCLUDED.team_role, status='pending'
        WHERE access_requests.status IN ('rejected', 'revoked')
        RETURNING telegram_id
    """, user_id, data["display_name"], role, data["stream"], team_role)
    await state.clear()
    if saved is None:
        await message.answer("Заявка уже подана.")
        return
    if not await notify_admins(bot, pool, admin, f"Заявка в CRM\n{data['display_name']} · {team_role or ROLE_NAMES[role]}\n{data['stream']}",
                                reply_markup=request_actions(user_id)):
        await message.answer("Заявка сохранена. Администратор увидит её в разделе «Заявки на доступ».")
        return
    await message.answer("Заявка отправлена. Доступ откроется после одобрения.")


@router.callback_query(F.data == "access_requests")
async def pending_requests(query, pool):
    await query.answer()
    if await authorized(query, pool) != "admin":
        return
    rows = await pool.fetch("SELECT * FROM access_requests WHERE status='pending' ORDER BY telegram_id LIMIT 30")
    if not rows:
        await query.message.answer("Новых заявок нет.", reply_markup=keyboard())
    for row in rows:
        await query.message.answer(f"{row['display_name']} · {row['team_role'] or ROLE_NAMES[row['requested_role']]}\n{row['stream']}",
                                   reply_markup=request_actions(row["telegram_id"]))


@router.callback_query(F.data.regexp(r"^reg(approve|reject):[0-9]{1,18}$"))
async def decide_registration(query, pool, bot: Bot):
    if await authorized(query, pool) != "admin":
        await query.answer("Доступно администратору.", show_alert=True)
        return
    action, raw_id = query.data.split(":")
    user_id = int(raw_id)
    approved = action == "regapprove"
    async with pool.acquire() as conn, conn.transaction():
        row = await conn.fetchrow("""
            UPDATE access_requests SET status=$2 WHERE telegram_id=$1 AND status='pending' RETURNING *
        """, user_id, "approved" if approved else "rejected")
        if row and approved:
            await conn.execute("""
                INSERT INTO employees(telegram_id,display_name,role,stream,team_role) VALUES($1,$2,$3,$4,$5)
                ON CONFLICT(telegram_id) DO UPDATE SET display_name=EXCLUDED.display_name,
                    role=EXCLUDED.role, stream=EXCLUDED.stream, team_role=EXCLUDED.team_role, active=TRUE
                WHERE employees.role <> 'admin'
            """, user_id, row["display_name"], row["requested_role"], row["stream"], row["team_role"])
    await query.answer()
    if row is None:
        await query.message.edit_text("Заявка уже обработана.")
        return
    decision = "одобрена" if approved else "отклонена"
    await query.message.edit_text(f"Заявка {decision}. {row['display_name']} · {row['team_role'] or ROLE_NAMES[row['requested_role']]}")
    if approved:
        await send_onboarding(bot, pool, user_id)
    else:
        with suppress(TelegramAPIError):
            await bot.send_message(user_id, "Твоя заявка отклонена.")


async def send_onboarding(bot, pool, user_id):
    materials = await pool.fetch("""
        SELECT visible.filename, original.content
        FROM visible_team_materials AS visible JOIN team_materials AS original USING (id)
        WHERE visible.onboarding ORDER BY visible.id
    """)
    with suppress(TelegramAPIError):
        text = "Твоя заявка одобрена. Доступ к CRM открыт."
        if materials:
            text += " Ниже — материалы о нашей команде и работе с партнёрами."
        await bot.send_message(user_id, text)
    for material in materials:
        with suppress(TelegramAPIError):
            await bot.send_document(user_id, BufferedInputFile(material["content"], filename=material["filename"]))
    with suppress(TelegramAPIError):
        await send_home(partial(bot.send_message, user_id))


@router.callback_query(F.data == "profile")
async def profile(query, pool):
    await query.answer()
    role = await authorized(query, pool)
    if role:
        await show_profile(query.message, query.from_user, role, pool)


@router.message(Command("profile"))
async def profile_command(message, pool):
    role = await authorized(message, pool)
    if role:
        await show_profile(message, message.from_user, role, pool)


async def show_profile(message, user, role, pool):
    row = await pool.fetchrow("SELECT display_name,stream,team_role FROM employees WHERE telegram_id=$1", user.id)
    choices = (("Люди и доступ", "nav:access"), ("CRM и отчёты", "nav:reports"),
               ("Контент и обратная связь", "nav:editor")) if role == "admin" else ()
    if role == "lead":
        choices += (("Выгрузить конспекты", "exports"), ("Повестка тимлидов", "eng:agenda"))
    choices += (("Профиль и помощь", "nav:more"),)
    name = row["display_name"] or user.full_name
    await message.answer(f"{name}\nРоль: {row['team_role'] or ROLE_NAMES[role]}\nНаправление: {row['stream'] or '—'}\nСтатус: доступ открыт",
                         reply_markup=keyboard(*choices))


@router.callback_query(F.data == "ai_draft")
async def begin_ai_draft(query, state: FSMContext, pool):
    await query.answer()
    if not ai_enabled() or await authorized(query, pool) != "admin":
        return
    await state.clear()
    await state.set_state(AIDraft.text)
    await show_archive_screen(query.message,
        "✨ ИИ-черновик конспекта\n"
        "Пришлите текст без имён, контактов и конфиденциальных сведений, до 4 000 символов. "
        "Перед отправкой в OpenAI бот покажет текст для подтверждения.",
        keyboard(("← Отмена", "profile")))


@router.message(AIDraft.text, F.text)
async def preview_ai_input(message, state: FSMContext, pool):
    if not ai_enabled() or await authorized(message, pool) != "admin":
        return
    text = message.text.strip()
    if not 1 <= len(text) <= MAX_INPUT:
        await message.answer("Пришлите текст до 4 000 символов.")
        return
    await state.update_data(ai_input=text, ai_source_message=message.message_id)
    await state.set_state(AIDraft.confirm)
    await message.answer(text)
    await message.answer(
        "Отправить показанный текст в OpenAI API для создания черновика?",
        reply_markup=keyboard(("Подтвердить отправку", f"ai_confirm:{message.message_id}"), ("Отмена", "ai_cancel")))


@router.callback_query(StateFilter(AIDraft.text, AIDraft.confirm), F.data == "ai_cancel")
async def cancel_ai_draft(query, state: FSMContext, pool):
    await query.answer()
    if await authorized(query, pool) == "admin":
        await state.clear()
        await show_archive_screen(query.message, "Создание черновика отменено.", keyboard(("← Мой профиль", "profile")))


@router.callback_query(StateFilter(AIDraft.confirm), F.data.regexp(r"^ai_confirm:[0-9]{1,18}$"))
async def generate_ai_draft(query, state: FSMContext, pool):
    await query.answer()
    if not ai_enabled() or await authorized(query, pool) != "admin":
        await state.clear()
        return
    draft = await state.get_data()
    if draft.get("ai_source_message") != int(query.data.split(":")[1]):
        return
    text = draft["ai_input"]
    await state.clear()
    await show_archive_screen(query.message, "Готовлю черновик конспекта…", keyboard())
    try:
        result = await asyncio.to_thread(summarize, text)
    except (OSError, ValueError, KeyError, TypeError):
        await show_archive_screen(query.message, "ИИ не смог подготовить черновик. Можно попробовать ещё раз.",
                                  keyboard(("Повторить", "ai_draft")))
        return
    await show_archive_screen(query.message,
        "✨ Черновик конспекта\nПроверьте факты перед сохранением встречи.\n\n" + result[:3500],
        keyboard(("📝 Встреча с партнёром", "meeting"), ("💬 Обсуждение команды", "team"),
                 ("Новый черновик", "ai_draft")))


@router.callback_query(F.data == "weekly_report")
async def show_weekly_report(query, pool):
    await query.answer()
    if await authorized(query, pool) != "admin":
        return
    day = today()
    report = await weekly_report(pool, day - dt.timedelta(days=day.weekday()), day)
    await show_archive_screen(query.message, report, keyboard(("← Мой профиль", "profile")))


@router.callback_query(F.data.regexp(r"^pilot_metrics(?::(7|30|90))?$"))
async def show_pilot_metrics(query, pool):
    await query.answer()
    if await authorized(query, pool) != "admin":
        return
    _, *period = query.data.split(":")
    days = int(period[0]) if period else 30
    end = today()
    start = end - dt.timedelta(days=days - 1)
    report = await pilot_metrics(pool, start, end)
    await show_archive_screen(query.message, report, keyboard(
        *[(f"{span} дн.", f"pilot_metrics:{span}") for span in (7, 30, 90) if span != days],
        ("← Мой профиль", "profile")))


async def pilot_metrics(pool, start, end):
    totals = await pool.fetchrow("""
        WITH period AS (
            SELECT author_id,day,(created_at AT TIME ZONE 'Europe/Moscow')::date AS saved_day
            FROM meetings WHERE deleted_at IS NULL AND day BETWEEN $1 AND $2
        )
        SELECT count(*) AS meetings,count(DISTINCT author_id) AS authors,
            count(*) FILTER(WHERE saved_day >= day) AS measured,
            count(*) FILTER(WHERE saved_day = day) AS same_day,
            count(*) FILTER(WHERE saved_day = day + 1) AS next_day
        FROM period
    """, start, end)
    streams = await pool.fetch("""
        SELECT stream,count(*) AS meetings,count(DISTINCT author_id) AS authors
        FROM meetings WHERE deleted_at IS NULL AND day BETWEEN $1 AND $2
        GROUP BY stream ORDER BY count(*) DESC,stream
    """, start, end)
    merged = await pool.fetchval("""
        SELECT count(*) FROM partner_merges
        WHERE (merged_at AT TIME ZONE 'Europe/Moscow')::date BETWEEN $1 AND $2
    """, start, end)
    lines = [
        f"📈 Метрики пилота · {start:%d.%m}–{end:%d.%m.%Y}", "",
        f"Встреч в CRM: {totals['meetings']}",
        f"Сотрудников сохранили встречи: {totals['authors']}",
        f"Объединено карточек-дублей: {merged}", "",
    ]
    measured = totals["measured"]
    if measured:
        same, following = totals["same_day"], totals["next_day"]
        lines.extend([
            f"Скорость записи · {measured} встреч с известным временем сохранения",
            f"• В день встречи: {same} из {measured} ({same / measured:.0%})",
            f"• На следующий день: {following}",
            f"• Позже: {measured - same - following}",
        ])
    else:
        lines.append("Скорость записи появится после сохранения новых встреч.")
    if totals["meetings"] > measured:
        lines.append(f"Вне расчёта скорости: {totals['meetings'] - measured}.")
    if streams:
        lines.extend(("", "Активность по направлениям"))
        lines.extend(f"• {row['stream']}: {row['meetings']} встреч · авторов: {row['authors']}" for row in streams)
    return "\n".join(lines)


@router.callback_query(F.data == "partner_import")
async def begin_partner_import(query, state: FSMContext, pool):
    await query.answer()
    if await authorized(query, pool) != "admin":
        return
    await state.clear()
    await state.set_state(PartnerImport.upload)
    await show_archive_screen(query.message,
        "Пришлите XLSX или Word с таблицей до 500 строк.\n"
        "Первая строка: «Название», «Направление», «Статус». "
        "Если указано только название, бот поставит «Другое» и «Лид».",
        keyboard(("← Мой профиль", "profile")))


@router.message(PartnerImport.upload, F.document)
async def preview_partner_import(message, state: FSMContext, pool, bot: Bot):
    if await authorized(message, pool) != "admin":
        return
    doc = message.document
    name = doc.file_name or ""
    if not name.lower().endswith((".xlsx", ".docx")) or (doc.file_size or 0) > LIMIT:
        await message.answer("Пришлите XLSX или DOCX до 10 МБ.")
        return
    try:
        file = await bot.get_file(doc.file_id)
        buffer = await bot.download_file(file.file_path, destination=io.BytesIO())
        if buffer.getbuffer().nbytes > LIMIT:
            raise ValueError("Файл превышает 10 МБ.")
        rows = await asyncio.to_thread(table_rows, name, buffer.getvalue())
        existing = await pool.fetch("SELECT name_key AS key FROM partners UNION SELECT alias_key FROM partner_aliases")
        ready, skipped = prepare_import(rows, (row["key"] for row in existing), REGISTRATION_STREAMS, STATUSES)
    except ValueError as error:
        await message.answer(str(error)[:300])
        return
    except (TelegramAPIError, OSError, BadZipFile, ParseError, KeyError):
        await message.answer("Не удалось прочитать таблицу. Проверьте, что файл открывается.")
        return
    lines = [f"Предпросмотр: к добавлению {len(ready)}, пропущено {len(skipped)}."]
    if ready:
        lines.extend(("", "Новые карточки", *[f"• {row[0]}" for row in ready[:8]]))
    if skipped:
        lines.extend(("", "Примеры пропущенных строк", *skipped[:8]))
    choices = [("Загрузить другую таблицу", "partner_import")]
    if ready:
        await state.update_data(partner_import_rows=ready)
        await state.set_state(PartnerImport.confirm)
        choices.insert(0, ("✅ Добавить новые карточки", "partner_import_confirm"))
    await message.answer("\n".join(lines), reply_markup=keyboard(*choices))


@router.callback_query(StateFilter(PartnerImport.confirm), F.data == "partner_import_confirm")
async def confirm_partner_import(query, state: FSMContext, pool):
    await query.answer()
    if await authorized(query, pool) != "admin":
        return
    rows = (await state.get_data())["partner_import_rows"]
    await show_archive_screen(query.message, "Сначала сохраняю резервную копию базы. Это может занять около минуты.", keyboard())
    if not await wait_for_import_backup(pool):
        await show_archive_screen(query.message, "Не удалось подтвердить резервную копию. Импорт ждёт повторного подтверждения.",
                                  keyboard(("Повторить импорт", "partner_import_confirm"),
                                           ("Загрузить другую таблицу", "partner_import")))
        return
    count = await apply_import(pool, rows)
    await state.clear()
    await show_archive_screen(query.message, f"Импорт завершён. Добавлено карточек: {count}.",
                              keyboard(("🤝 Партнёры и заметки", "partners")))


async def wait_for_import_backup(pool, timeout=75):
    request = await pool.fetchval("INSERT INTO backup_requests DEFAULT VALUES RETURNING id")
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if await pool.fetchval("SELECT completed_at IS NOT NULL FROM backup_requests WHERE id=$1", request):
            return True
        await asyncio.sleep(2)
    return False


EXPORT_STREAMS = ("Все направления", *STREAMS, "Вся команда")


@router.callback_query(F.data.regexp(r"^(exports|export_period:[0-5]|export_make:[0-5]:(7|30|90))$"))
async def export_meetings(query, pool):
    role = await authorized(query, pool)
    if role not in {"admin", "lead"}:
        await query.answer("Выгрузка доступна администратору и тимлидам.", show_alert=True)
        return
    await query.answer()
    if query.data == "exports" and role == "admin":
        await show_archive_screen(query.message, "Выберите направление для выгрузки.", keyboard(
            *[(stream, f"export_period:{i}") for i, stream in enumerate(EXPORT_STREAMS)],
            ("← Мой профиль", "profile"),
        ))
        return
    action, *args = query.data.split(":")
    index = int(args[0]) if args and role == "admin" else 0
    if action != "export_make":
        await show_archive_screen(query.message, "За какой период выгрузить конспекты?", keyboard(
            *[(f"Последние {days} дн.", f"export_make:{index}:{days}") for days in (7, 30, 90)],
            ("← Назад", "exports" if role == "admin" else "profile"),
        ))
        return
    if role == "lead":
        stream = await pool.fetchval("SELECT stream FROM employees WHERE telegram_id=$1 AND active", query.from_user.id)
        if not stream or stream == "Другое":
            await query.message.answer("Для выгрузки нужен назначенный стрим.", reply_markup=keyboard())
            return
    else:
        stream = EXPORT_STREAMS[index] if index else None
    start = today() - dt.timedelta(days=int(args[1]) - 1)
    streams = [stream, "Венчурные партнёры"] if stream == "Венчурный блок" else ([stream] if stream else None)
    rows = await pool.fetch("""
        SELECT m.partner_id,p.name AS partner_name,m.title,m.day,m.stream,m.summary,m.next_step,m.due_on
        FROM meetings m LEFT JOIN partners p ON p.id=m.partner_id
        WHERE m.deleted_at IS NULL AND NOT m.confidential AND m.day BETWEEN $1 AND $2
          AND ($3::text[] IS NULL OR m.stream=ANY($3))
        ORDER BY lower(p.name) NULLS LAST,m.partner_id,m.day DESC,m.id DESC LIMIT 1001
    """, start, today(), streams)
    if not rows:
        await query.message.answer("За этот период нет встреч для выгрузки.", reply_markup=keyboard())
        return
    if len(rows) > 1000:
        await query.message.answer("Слишком много встреч. Выберите меньший период.", reply_markup=keyboard())
        return
    content = format_export(rows)
    if len(content) > LIMIT:
        await query.message.answer("Выгрузка превышает 10 МБ. Выберите меньший период.", reply_markup=keyboard())
        return
    await query.message.answer_document(BufferedInputFile(content, filename=f"crm-meetings-{start}.md"),
                                        caption=f"Выгрузка конспектов · {len(rows)} встреч",
                                        reply_markup=keyboard(("К выгрузкам", "exports")))


@router.callback_query(F.data.regexp(r"^my_steps:[0-9]{1,9}$"))
async def my_steps(query, pool):
    await query.answer()
    if not await authorized(query, pool):
        return
    page = int(query.data.split(":")[1])
    rows = await pool.fetch("""
        SELECT id,title,next_step,due_on FROM meetings
        WHERE author_id=$1 AND deleted_at IS NULL AND completed_at IS NULL
          AND NULLIF(btrim(next_step), '') IS NOT NULL
        ORDER BY due_on NULLS LAST, day DESC, id DESC LIMIT 9 OFFSET $2
    """, query.from_user.id, page * 8)
    lines = ["✅ Мои следующие шаги"]
    choices = [("Задачи на неделю", f"wt:list:{query.from_user.id}:0:0")]
    if await authorized(query, pool) in {"admin", "lead"}:
        choices.append(("Задачи сотрудников", "wt:team:0"))
    for index, row in enumerate(rows[:8], 1):
        due = row["due_on"]
        when = f"{due:%d.%m.%Y}" if due else "без срока"
        if due and due < today():
            when += " · просрочено"
        lines.append(f"{index}. {row['next_step'][:110]} · {when}")
        choices.append((f"{index}. {row['title'][:40]}", f"task:{row['id']}"))
    if page:
        choices.append(("← Предыдущая", f"my_steps:{page - 1}"))
    if len(rows) > 8:
        choices.append(("Следующая →", f"my_steps:{page + 1}"))
    if not rows:
        lines.append("Открытых шагов на этой странице нет.")
    await show_archive_screen(query.message, "\n".join(lines), keyboard(*choices))


@router.callback_query(F.data.regexp(r"^task:[0-9]{1,18}$"))
async def open_step(query, pool):
    await query.answer()
    if not await authorized(query, pool):
        return
    meeting_id = int(query.data.split(":")[1])
    row = await pool.fetchrow("""
        SELECT title,next_step,due_on FROM meetings
        WHERE id=$1 AND author_id=$2 AND deleted_at IS NULL AND completed_at IS NULL
          AND NULLIF(btrim(next_step), '') IS NOT NULL
    """, meeting_id, query.from_user.id)
    choices = [("← К моим шагам", "my_steps:0")]
    if row is None:
        await show_archive_screen(query.message, "Этот шаг больше не открыт.", keyboard(*choices))
        return
    due = f"{row['due_on']:%d.%m.%Y}" if row["due_on"] else "без срока"
    revision = f"{row['due_on']:%Y%m%d}" if row["due_on"] else "0"
    choices[:0] = [
        ("✅ Сделано", f"task_done:{meeting_id}"),
        ("⏰ Отложить на день", f"task_delay:{meeting_id}:1:{revision}"),
        ("⏰ Отложить на 3 дня", f"task_delay:{meeting_id}:3:{revision}"),
        ("⏰ Отложить на неделю", f"task_delay:{meeting_id}:7:{revision}"),
        ("Жду ответа", f"eng:wait:{meeting_id}"),
        ("📄 Открыть встречу", f"m:{meeting_id}"),
    ]
    await show_archive_screen(query.message, f"{row['title']}\n\n{row['next_step']}\nСрок: {due}", keyboard(*choices))


@router.callback_query(F.data.regexp(r"^(task_done:[0-9]{1,18}|task_delay:[0-9]{1,18}:[137]:(0|[0-9]{8}))$"))
async def update_step(query, pool):
    if not await authorized(query, pool):
        await query.answer()
        return
    action, raw_id, *delay = query.data.split(":")
    previous_due = None
    if delay and delay[1] != "0":
        try:
            previous_due = dt.datetime.strptime(delay[1], "%Y%m%d").date()
        except ValueError:
            await query.answer("Откройте шаг заново.")
            return
    changed = await change_followup(
        pool, int(raw_id), query.from_user.id, int(delay[0]) if delay else None, previous_due)
    await query.answer()
    if changed is None:
        text = "Шаг уже изменился или закрыт. Откройте список ещё раз."
    elif action == "task_done":
        text = "✅ Шаг отмечен выполненным."
    else:
        text = f"⏰ Новый срок: {changed['due_on']:%d.%m.%Y}."
    await show_archive_screen(query.message, text, keyboard(("← К моим шагам", "my_steps:0")))


async def change_followup(pool, meeting_id, user_id, delay_days=None, previous_due=None):
    if delay_days is None:
        return await pool.fetchrow("""
            UPDATE meetings SET completed_at=now()
            WHERE id=$1 AND author_id=$2 AND deleted_at IS NULL AND completed_at IS NULL
              AND NULLIF(btrim(next_step), '') IS NOT NULL RETURNING due_on
        """, meeting_id, user_id)
    return await pool.fetchrow("""
        UPDATE meetings SET due_on=GREATEST(due_on, $3::date) + $4::integer, reminded_at=NULL, waiting_until=NULL
        WHERE id=$1 AND author_id=$2 AND deleted_at IS NULL AND completed_at IS NULL
          AND due_on IS NOT DISTINCT FROM $5::date
          AND NULLIF(btrim(next_step), '') IS NOT NULL RETURNING due_on
    """, meeting_id, user_id, today(), delay_days, previous_due)


FEEDBACK_KINDS = {"bug": "Ошибка", "idea": "Улучшение", "kirill": "О Кирилле", "team": "О работе команды"}
FEEDBACK_STATUSES = {"pending": "На рассмотрении", "approved": "Одобрено", "rejected": "Отклонено",
                     "working": "В работе", "done": "Готово"}


@router.callback_query(F.data == "feedback")
async def feedback_menu(query, state: FSMContext, pool):
    await query.answer()
    if not await authorized(query, pool):
        return
    await state.clear()
    await show_archive_screen(query.message, "💬 Обратная связь\nЧто хотите сообщить?", keyboard(
        ("🐞 Сообщить об ошибке", "fb_new:bug"), ("💡 Предложить улучшение", "fb_new:idea"),
        ("О Кирилле", "fb_new:kirill"), ("О работе команды", "fb_new:team"),
        ("Мои обращения", "fb_mine:0")))


@router.callback_query(F.data.in_({f"fb_new:{kind}" for kind in FEEDBACK_KINDS}))
async def feedback_begin(query, state: FSMContext, pool):
    await query.answer()
    if not await authorized(query, pool):
        return
    kind = query.data.split(":")[1]
    await state.clear()
    await state.set_state(Feedback.description)
    await state.update_data(feedback_kind=kind)
    prompt = {
        "bug": "Опишите, что сделали, что ожидали и что произошло.",
        "idea": "Опишите, что изменить и как это поможет в работе.\n\nЗа каждое полезное предложение по улучшению бота Кирилл подарит шоколадку, кофе или другой небольшой подарок на ваш выбор.",
        "kirill": "Расскажите, что в работе Кирилла вам помогает и что можно улучшить. Обращение не анонимное: администраторы увидят ваше имя и текст.",
        "team": "Расскажите, что в работе команды получается и что стоит изменить. Обращение не анонимное: администраторы увидят ваше имя и текст.",
    }[kind]
    await show_archive_screen(query.message, prompt + "\nДо 2 000 символов одним сообщением.",
                              keyboard(("← Отмена", "feedback")))


@router.message(Feedback.description, F.text)
async def feedback_submit(message, state: FSMContext, pool, bot: Bot, admin):
    if not await authorized(message, pool):
        return
    description = message.text.strip()
    if not 5 <= len(description) <= 2000:
        await message.answer("Опишите обращение одним сообщением длиной от 5 до 2 000 символов.")
        return
    kind = (await state.get_data())["feedback_kind"]
    row = await pool.fetchrow("""
        INSERT INTO product_feedback(author_id,telegram_message_id,kind,description)
        VALUES ($1,$2,$3,$4) ON CONFLICT (author_id,telegram_message_id) DO NOTHING RETURNING id
    """, message.from_user.id, message.message_id, kind, description)
    await state.clear()
    if row is None:
        await message.answer("Обращение уже отправлено.", reply_markup=keyboard(("Мои обращения", "fb_mine:0")))
        return
    feedback_id = row["id"]
    await message.answer(f"Обращение №{feedback_id} отправлено на рассмотрение.",
                         reply_markup=keyboard(("Мои обращения", "fb_mine:0")))
    await notify_admins(bot, pool, admin, f"💬 Обращение №{feedback_id} · {FEEDBACK_KINDS[kind]}\n"
                        f"От: {message.from_user.full_name}\n\n{description}",
                        reply_markup=keyboard(("Рассмотреть", f"fb_review:{feedback_id}")))


@router.callback_query(F.data.regexp(r"^fb_mine:[0-9]{1,9}$"))
async def feedback_mine(query, pool):
    await query.answer()
    if not await authorized(query, pool):
        return
    page = int(query.data.split(":")[1])
    rows = await pool.fetch("""
        SELECT id,kind,description,status FROM product_feedback
        WHERE author_id=$1 ORDER BY id DESC LIMIT 9 OFFSET $2
    """, query.from_user.id, page * 8)
    lines = ["Мои обращения"]
    for row in rows[:8]:
        lines.append(f"№{row['id']} · {FEEDBACK_KINDS[row['kind']]} · {FEEDBACK_STATUSES[row['status']]}\n{row['description'][:180]}")
    if not rows:
        lines.append("На этой странице обращений нет.")
    choices = [("← Обратная связь", "feedback")]
    if page:
        choices.insert(0, ("← Предыдущая", f"fb_mine:{page - 1}"))
    if len(rows) > 8:
        choices.insert(0, ("Следующая →", f"fb_mine:{page + 1}"))
    await show_archive_screen(query.message, "\n\n".join(lines), keyboard(*choices))


@router.callback_query(F.data.regexp(r"^fb_queue:(pending|approved|rejected|working|done):[0-9]{1,9}$"))
async def feedback_queue(query, pool):
    await query.answer()
    if await authorized(query, pool) != "admin":
        return
    _, status, raw_page = query.data.split(":")
    page = int(raw_page)
    rows = await pool.fetch("""
        SELECT id,kind,description FROM product_feedback
        WHERE status=$1 ORDER BY id LIMIT 9 OFFSET $2
    """, status, page * 8)
    choices = [(f"№{row['id']} · {FEEDBACK_KINDS[row['kind']]} · {row['description'][:30]}", f"fb_review:{row['id']}")
               for row in rows[:8]]
    if page:
        choices.append(("← Предыдущая", f"fb_queue:{status}:{page - 1}"))
    if len(rows) > 8:
        choices.append(("Следующая →", f"fb_queue:{status}:{page + 1}"))
    choices.extend((label, f"fb_queue:{key}:0") for key, label in FEEDBACK_STATUSES.items() if key != status)
    text = f"💬 Обратная связь · {FEEDBACK_STATUSES[status]}"
    if not rows:
        text += "\nНа этой странице обращений нет."
    await show_archive_screen(query.message, text, keyboard(*choices))


async def show_feedback_review(message, pool, feedback_id):
    row = await pool.fetchrow("""
        SELECT f.*,e.display_name FROM product_feedback f
        JOIN employees e ON e.telegram_id=f.author_id WHERE f.id=$1
    """, feedback_id)
    if row is None:
        await show_archive_screen(message, "Обращение не найдено.", keyboard(("← К очереди", "fb_queue:pending:0")))
        return
    status = row["status"]
    actions = {
        "pending": (("✅ Одобрить", "approved"), ("Отклонить", "rejected")),
        "approved": (("Взять в работу", "working"),),
        "working": (("Отметить готовым", "done"),),
    }
    choices = [(label, f"fb_set:{feedback_id}:{target}") for label, target in actions.get(status, ())]
    choices.append(("← К очереди", f"fb_queue:{status}:0"))
    await show_archive_screen(message, f"Обращение №{feedback_id} · {FEEDBACK_KINDS[row['kind']]}\n"
                              f"Автор: {row['display_name'] or row['author_id']}\n"
                              f"Статус: {FEEDBACK_STATUSES[status]}\n\n{row['description']}", keyboard(*choices))


@router.callback_query(F.data.regexp(r"^fb_review:[0-9]{1,18}$"))
async def feedback_review(query, pool):
    await query.answer()
    if await authorized(query, pool) == "admin":
        await show_feedback_review(query.message, pool, int(query.data.split(":")[1]))


@router.callback_query(F.data.regexp(r"^fb_set:[0-9]{1,18}:(approved|rejected|working|done)$"))
async def feedback_decide(query, pool, bot: Bot):
    if await authorized(query, pool) != "admin":
        await query.answer()
        return
    _, raw_id, status = query.data.split(":")
    feedback_id = int(raw_id)
    row = await change_feedback_status(pool, feedback_id, status, query.from_user.id)
    await query.answer("Статус обновлён." if row else "Обращение уже обработано.")
    await show_feedback_review(query.message, pool, feedback_id)
    if row and status in {"approved", "rejected", "done"}:
        with suppress(TelegramAPIError):
            await bot.send_message(row["author_id"], f"Обращение №{feedback_id}: {FEEDBACK_STATUSES[status]}.")


async def change_feedback_status(pool, feedback_id, status, admin_id):
    previous = {"approved": "pending", "rejected": "pending", "working": "approved", "done": "working"}[status]
    return await pool.fetchrow("""
        UPDATE product_feedback SET status=$2,
            decided_by=CASE WHEN status='pending' THEN $4 ELSE decided_by END,
            decided_at=CASE WHEN status='pending' THEN now() ELSE decided_at END
        WHERE id=$1 AND status=$3 AND EXISTS (
            SELECT 1 FROM employees WHERE telegram_id=$4 AND role='admin' AND active
        ) RETURNING author_id
    """, feedback_id, status, previous, admin_id)


@router.callback_query(F.data.regexp(r"^employees:[0-9]{1,9}$"))
async def list_employees(query, pool):
    await query.answer()
    if await authorized(query, pool) != "admin":
        return
    page = int(query.data.split(":")[1])
    rows = await pool.fetch("""
        SELECT telegram_id, display_name, role FROM employees
        WHERE active AND role <> 'admin'
        ORDER BY display_name, telegram_id LIMIT 11 OFFSET $1
    """, page * 10)
    choices = [
        (f"{row['display_name'][:36] or row['telegram_id']} · {ROLE_NAMES[row['role']]}",
         f"employee:{row['telegram_id']}")
        for row in rows[:10]
    ]
    if page:
        choices.append(("← Предыдущая", f"employees:{page - 1}"))
    if len(rows) > 10:
        choices.append(("Следующая →", f"employees:{page + 1}"))
    await query.message.answer("Сотрудники с доступом к CRM" if rows else "На этой странице сотрудников нет.",
                               reply_markup=keyboard(*choices))


@router.callback_query(F.data.regexp(r"^employee:[0-9]{1,18}$"))
async def employee_access(query, pool):
    await query.answer()
    if await authorized(query, pool) != "admin":
        return
    user_id = int(query.data.split(":")[1])
    row = await pool.fetchrow("""
        SELECT display_name, role, stream, team_role FROM employees
        WHERE telegram_id=$1 AND active AND role <> 'admin'
    """, user_id)
    if row is None:
        await query.message.answer("Доступ сотрудника уже закрыт.", reply_markup=keyboard(("👥 Сотрудники", "employees:0")))
        return
    await query.message.answer(
        f"{row['display_name'] or user_id}\nРоль: {row['team_role'] or ROLE_NAMES[row['role']]}\nНаправление: {row['stream'] or '—'}\n\n"
        "Если отозвать доступ, сотруднику понадобится новая заявка. Его записи сохранятся.",
        reply_markup=keyboard(("Подтвердить отзыв доступа", f"revoke:{user_id}"), ("Отмена", "employees:0")))


@router.callback_query(F.data.regexp(r"^revoke:[0-9]{1,18}$"))
async def revoke_access(query, pool):
    await query.answer()
    if await authorized(query, pool) != "admin":
        return
    user_id = int(query.data.split(":")[1])
    async with pool.acquire() as conn, conn.transaction():
        await conn.fetchval("SELECT telegram_id FROM access_requests WHERE telegram_id=$1 FOR UPDATE", user_id)
        revoked = await conn.fetchval("""
            UPDATE employees SET active=FALSE
            WHERE telegram_id=$1 AND active AND role <> 'admin' RETURNING telegram_id
        """, user_id)
        if revoked is not None:
            await conn.execute("UPDATE access_requests SET status='revoked' WHERE telegram_id=$1", user_id)
    await query.message.edit_text(
        "Доступ отозван. Сотрудник может подать новую заявку." if revoked is not None else "Доступ уже закрыт или сотрудник недоступен.",
        reply_markup=keyboard(("👥 Сотрудники", "employees:0")))


@router.callback_query(F.data.regexp(r"^materials:[0-9]{1,9}$"))
async def list_materials(query, state: FSMContext, pool):
    await query.answer()
    role = await authorized(query, pool)
    if not role:
        return
    if await state.get_state() == Materials.upload.state:
        await state.clear()
    page = int(query.data.split(":")[1])
    rows = await pool.fetch("""
        SELECT id, filename FROM visible_team_materials ORDER BY id DESC LIMIT 11 OFFSET $1
    """, page * 10)
    choices = [(f"📄 {row['filename'][:50]}", f"material:{row['id']}") for row in rows[:10]]
    if page:
        choices.append(("← Предыдущая", f"materials:{page - 1}"))
    if len(rows) > 10:
        choices.append(("Следующая →", f"materials:{page + 1}"))
    if role == "admin":
        choices.append(("➕ Загрузить материал", "material_upload"))
        choices.append(("📨 Для новых сотрудников", "material_onboarding"))
    text = f"Материалы команды · страница {page + 1}" if rows else "На этой странице пока нет материалов."
    await query.message.answer(text, reply_markup=keyboard(*choices))


@router.callback_query(F.data.in_({"material_upload", "material_onboarding"}))
async def begin_material_upload(query, state: FSMContext, pool):
    await query.answer()
    if await authorized(query, pool) != "admin":
        return
    await state.clear()
    await state.set_state(Materials.upload)
    onboarding = query.data == "material_onboarding"
    await state.update_data(onboarding=onboarding)
    text = "Пришли документ как файл до 10 МБ. "
    text += ("Он появится в материалах команды и будет отправляться новым сотрудникам после одобрения."
             if onboarding else "Его смогут скачать все сотрудники с доступом.")
    await show_archive_screen(query.message, text, keyboard(("← К материалам", "materials:0")))


@router.message(Materials.upload)
async def upload_material(message, state: FSMContext, pool, bot: Bot):
    if await authorized(message, pool) != "admin":
        await state.clear()
        return
    doc = message.document
    if doc is None or (doc.file_size or 0) > LIMIT:
        await message.answer("Пришли документ как файл до 10 МБ.")
        return
    try:
        file = await bot.get_file(doc.file_id)
        buffer = await bot.download_file(file.file_path, destination=io.BytesIO())
        content = buffer.getvalue()
    except (TelegramAPIError, OSError):
        await message.answer("Не удалось загрузить файл. Пришли его ещё раз.")
        return
    if len(content) > LIMIT:
        await message.answer("Файл превышает 10 МБ.")
        return
    onboarding = (await state.get_data()).get("onboarding", False)
    await pool.execute("""
        INSERT INTO team_materials(filename, content, uploaded_by, telegram_message_id, onboarding)
        VALUES ($1,$2,$3,$4,$5) ON CONFLICT (uploaded_by, telegram_message_id) DO NOTHING
    """, doc.file_name or "material", content, message.from_user.id, message.message_id, onboarding)
    await state.clear()
    await message.answer("Материал сохранён и доступен сотрудникам.",
                         reply_markup=keyboard(("📎 Открыть материалы", "materials:0"),
                                               ("➕ Загрузить ещё", "material_onboarding" if onboarding else "material_upload")))


@router.callback_query(F.data.regexp(r"^material:[0-9]{1,18}$"))
async def open_material(query, pool):
    await query.answer()
    if not await authorized(query, pool):
        return
    row = await pool.fetchrow("SELECT filename, content FROM team_materials WHERE id=$1",
                              int(query.data.split(":")[1]))
    markup = keyboard(("📎 К списку материалов", "materials:0"))
    if row is None:
        await query.message.answer("Материал не найден.", reply_markup=markup)
        return
    await query.message.answer_document(BufferedInputFile(row["content"], filename=row["filename"]),
                                        reply_markup=markup)


@router.callback_query(F.data == "home")
async def back(query, state: FSMContext, pool):
    await query.answer()
    if await authorized(query, pool):
        await state.clear()
        await home(query.message)


@router.callback_query(F.data == "new_meeting")
async def new_meeting(query, state: FSMContext, pool):
    await query.answer()
    if not await authorized(query, pool):
        return
    draft = await load_draft(state)
    choices = [("Встреча с партнёром", "meeting"), ("Обсуждение команды", "team")]
    if draft:
        choices.insert(0, ("↩️ Продолжить черновик", "resume_meeting"))
    await show_archive_screen(query.message, "Какую встречу хотите добавить?", keyboard(*choices))


@router.callback_query(F.data == "resume_meeting")
async def resume_meeting(query, state: FSMContext, pool):
    await query.answer()
    if not await authorized(query, pool):
        return
    draft = await load_draft(state)
    if not draft:
        await show_archive_screen(query.message, "Черновиков пока нет.", keyboard(("Новая встреча", "new_meeting")))
        return
    saved = await pool.fetchval(
        "SELECT id FROM meetings WHERE source_key=$1 AND author_id=$2", draft["source_key"], query.from_user.id)
    if saved:
        await state.clear()
        await forget_draft(state, draft["source_key"])
        await query.message.answer("Встреча уже сохранена.", reply_markup=keyboard(("Открыть", f"m:{saved}")))
        return
    if not draft.get("title"):
        draft["title"] = f"{draft.get('partner_name') or draft['stream']} — {draft['day']}"
    draft["draft_edit"] = None
    await state.set_data(draft)
    await preview(query.message, state)


@router.callback_query(F.data.in_({"meeting", "partners", "reserve", "team", "search"}))
async def begin(query, state: FSMContext, pool):
    if query.data == "reserve" and not RESERVATIONS_ENABLED:
        await query.answer("Функция пока на паузе.")
        return
    await query.answer()
    if not await authorized(query, pool):
        return
    await state.clear()
    await state.update_data(mode=query.data)
    await begin_mode(query, state, pool, query.data)


async def begin_mode(query, state, pool, mode):
    if mode == "search":
        await state.set_state(Flow.search)
        await show_archive_screen(query.message, "Введите слово из темы или конспекта.", keyboard())
    elif mode == "team":
        await choose_stream(query.message, state, internal=True)
    else:
        await state.set_state(Flow.partner)
        recent = await pool.fetch("""
            SELECT p.id, p.name FROM partners p
            JOIN meetings m ON m.partner_id=p.id
            WHERE m.author_id=$1 AND m.deleted_at IS NULL
            GROUP BY p.id ORDER BY max(m.day) DESC LIMIT 5
        """, query.from_user.id)
        choices = [(row["name"], f"p:{row['id']}") for row in recent]
        await show_archive_screen(query.message,
            "Введите название партнёра, Telegram или телефон. Можно выбрать из недавних.",
            keyboard(*choices, ("➕ Новый партнёр", "new")))


@router.callback_query(F.data.regexp(r"^reserve_uploads:[0-9]{1,6}$"))
async def reserve_uploads(query, pool):
    await query.answer()
    if not RESERVE_UPLOADS_ENABLED or not await authorized(query, pool):
        return
    page = int(query.data.split(":")[1])
    rows = await pool.fetch("""
        SELECT id,filename,title FROM reserve_uploads WHERE author_id=$1 AND meeting_id IS NULL
        ORDER BY id DESC LIMIT 11 OFFSET $2
    """, query.from_user.id, page * 10)
    choices = [((row["title"] or row["filename"])[:54], f"reserve_pick:{row['id']}") for row in rows[:10]]
    if page:
        choices.append(("← Предыдущая", f"reserve_uploads:{page - 1}"))
    if len(rows) > 10:
        choices.append(("Следующая →", f"reserve_uploads:{page + 1}"))
    await show_archive_screen(query.message,
        "📥 Выберите конспект из резерва." if rows else "На этой странице нет резервных конспектов.",
        keyboard(*choices))


@router.callback_query(F.data.regexp(r"^reserve_pick:[0-9]{1,18}(?::(?:meeting|team))?$"))
async def reserve_pick(query, state: FSMContext, pool):
    await query.answer()
    if not RESERVE_UPLOADS_ENABLED or not await authorized(query, pool):
        return
    _, upload_id, *choice = query.data.split(":")
    row = await pool.fetchrow("""
        SELECT id,source_key,filename,title FROM reserve_uploads
        WHERE id=$1 AND author_id=$2 AND meeting_id IS NULL
    """, int(upload_id), query.from_user.id)
    if row is None:
        await query.message.answer("Этот резервный конспект больше не доступен.")
        return
    if not choice:
        await show_archive_screen(query.message, f"{row['filename']}\nКак сохранить конспект?", keyboard(
            ("Встреча с партнёром", f"reserve_pick:{upload_id}:meeting"),
            ("Обсуждение команды", f"reserve_pick:{upload_id}:team"),
            ("← К конспектам", "reserve_uploads:0")))
        return
    mode = choice[0]
    await state.clear()
    await state.update_data(mode=mode, reserve_upload_id=row["id"], reserve_use_original=True,
                            confidential=True, source_key=row["source_key"], title=row["title"],
                            filename=row["filename"], file_id=None, summary="")
    await begin_mode(query, state, pool, mode)


@router.message(Flow.partner, F.text)
async def find_partner(message, state: FSMContext, pool):
    if not await authorized(message, pool):
        return
    search = " ".join(message.text.casefold().split())
    telegram = normalize_telegram_contact(search)
    digits = re.sub(r"\D", "", search) if re.fullmatch(r"[+0-9() .-]+", search) else ""
    rows = await pool.fetch("""
        SELECT id,name FROM partners p
        WHERE strpos(name_key,$1)>0 OR EXISTS(
            SELECT 1 FROM partner_aliases a WHERE a.partner_id=p.id AND strpos(a.alias_key,$1)>0
        ) OR telegram_username=$2
          OR (length($3::text)>=4 AND strpos(phone_number,$3)>0)
        ORDER BY name LIMIT 12
    """, search, telegram, digits)
    choices = [(r["name"], f"p:{r['id']}") for r in rows]
    choices.append(("➕ Новый партнёр", "new"))
    if (await state.get_data()).get("draft_edit"):
        choices.append(("← К карточке", "draft_back:preview"))
    await message.answer("Выберите партнёра." if rows else "Совпадений нет. Уточните название или создайте карточку.",
                           reply_markup=keyboard(*choices))


@router.callback_query(StateFilter(Flow.partner), F.data == "new")
async def new_partner(query, state: FSMContext, pool):
    await query.answer()
    if await authorized(query, pool):
        await state.set_state(Flow.new_partner)
        data = await state.get_data()
        back = draft_back(data, "partner") if data.get("mode") == "meeting" else None
        await show_archive_screen(query.message, "Введите название партнёра.", keyboard(*([back] if back else [])))


@router.message(Flow.new_partner, F.text)
async def enter_partner(message, state: FSMContext, pool):
    name = message.text.strip()
    if not await authorized(message, pool) or not 0 < len(name) <= 120:
        return
    await state.update_data(new_partner_name=name)
    await choose_stream(message, state)


async def choose_stream(message, state, internal=False):
    await state.set_state(Flow.stream)
    data = await state.get_data()
    streams = (*STREAMS, "Вся команда") if internal else STREAMS
    choices = [(name, f"s:{i}") for i, name in enumerate(streams)]
    if data.get("draft_edit"):
        choices.append(("← К карточке", "draft_back:preview"))
    elif data.get("mode") == "meeting":
        choices.append(("← К выбору партнёра", "draft_back:partner"))
    await show_archive_screen(message, "Выберите направление.", keyboard(*choices))


@router.callback_query(StateFilter(Flow.stream), F.data.regexp(r"^s:[0-4]$"))
async def select_stream(query, state: FSMContext, pool):
    await query.answer()
    if not await authorized(query, pool):
        return
    data = await state.get_data()
    index = int(query.data[2:])
    if index == 4 and data["mode"] != "team":
        return
    stream = (*STREAMS, "Вся команда")[index]
    if data["mode"] == "team":
        await state.update_data(stream=stream)
        await after_draft_field(query.message, state, choose_date)
    else:
        name = data.get("new_partner_name") or data["partner_name"]
        name_key = " ".join(name.casefold().split())
        async with pool.acquire() as conn, conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 921))", name_key)
            partner = await conn.fetchrow("""
                SELECT p.* FROM partner_aliases a JOIN partners p ON p.id=a.partner_id
                WHERE a.alias_key=$1 ORDER BY p.id LIMIT 1
            """, name_key)
            if partner is None:
                partner = await conn.fetchrow("""
                    INSERT INTO partners(name,name_key,stream) VALUES($1,$2,$3)
                    ON CONFLICT(name_key) DO UPDATE SET name_key=EXCLUDED.name_key RETURNING *
                """, name, name_key, stream)
        await partner_action(query.message, state, pool, partner)


@router.callback_query(StateFilter(Flow.partner), F.data.regexp(r"^p:[0-9]{1,18}$"))
async def select_partner(query, state: FSMContext, pool):
    await query.answer()
    if not await authorized(query, pool):
        return
    partner = await pool.fetchrow("SELECT * FROM partners WHERE id=$1", int(query.data[2:]))
    if partner:
        await partner_action(query.message, state, pool, partner)


async def partner_action(message, state, pool, partner):
    data = await state.get_data()
    await state.update_data(partner_id=partner["id"], partner_name=partner["name"], stream=partner["stream"])
    if data["mode"] == "meeting":
        if data.get("partner_id") != partner["id"]:
            await state.update_data(status=None)
        await after_draft_field(message, state, choose_date)
    elif data["mode"] == "reserve":
        if not RESERVATIONS_ENABLED:
            await state.clear()
            await home(message)
            return
        await message.answer(f"{partner['name']}\nСтатус: {partner['status']}",
                             reply_markup=keyboard(("✋ Забронировать", f"book:{partner['id']}")))
    else:
        user = message.chat.id
        role = await pool.fetchval("SELECT role FROM employees WHERE telegram_id=$1", user)
        await show_partner_card(message, pool, partner, user, role)


FUNNEL_STAGE = "COALESCE(NULLIF(btrim(p.status), ''), 'Лид')"
FUNNEL_VISIBLE = "NOT EXISTS (SELECT FROM partner_merges m WHERE m.source_id=p.id)"
FUNNEL_CAN_EDIT = """
    e.active AND (e.role='admin' OR p.owner_id=e.telegram_id OR
        (e.role='lead' AND e.stream NOT IN ('','Другое') AND e.stream=p.stream))
"""


@router.callback_query(F.data == "funnel")
async def partner_funnel(query, state: FSMContext, pool):
    await query.answer()
    if not await authorized(query, pool):
        return
    await state.clear()
    rows = await pool.fetch(f"""
        SELECT {FUNNEL_STAGE} AS stage, count(*) AS total FROM partners p
        WHERE {FUNNEL_VISIBLE} GROUP BY 1
    """)
    counts = {row["stage"]:row["total"] for row in rows}
    choices = [(f"{label} · {counts.get(label,0)}", f"funnel_stage:{index}:0")
               for index,label in enumerate(STATUSES)]
    choices.append(("Найти или добавить партнёра", "partners"))
    if RESERVATIONS_ENABLED:
        choices.append(("Хочу написать", "reserve"))
    await show_archive_screen(query.message, "Воронка партнёров\nВыберите этап, чтобы открыть карточки.", keyboard(*choices))


@router.callback_query(F.data.regexp(r"^funnel_stage:[0-6]:\d{1,6}$"))
async def funnel_stage(query, pool):
    await query.answer()
    if not await authorized(query,pool):
        return
    _, index, raw_page = query.data.split(":")
    page = int(raw_page)
    stage = STATUSES[int(index)]
    rows = await pool.fetch(f"""
        SELECT p.id,p.name FROM partners p WHERE {FUNNEL_STAGE}=$1 AND {FUNNEL_VISIBLE}
        ORDER BY p.last_contact_at DESC NULLS LAST,p.name,p.id LIMIT 9 OFFSET $2
    """,stage,page*8)
    choices=[(row["name"][:46],f"partner_card:{row['id']}") for row in rows[:8]]
    if page:
        choices.append(("← Предыдущая",f"funnel_stage:{index}:{page-1}"))
    if len(rows)>8:
        choices.append(("Следующая →",f"funnel_stage:{index}:{page+1}"))
    choices.append(("К этапам воронки","funnel"))
    await show_archive_screen(query.message,f"Воронка · {stage}"+("\nНет карточек на этой странице." if not rows else ""),
                              keyboard(*choices))


async def can_move_partner(pool,actor,partner_id):
    return await pool.fetchval(f"""
        SELECT EXISTS(SELECT FROM partners p CROSS JOIN employees e
            WHERE p.id=$1 AND e.telegram_id=$2 AND ({FUNNEL_CAN_EDIT}) AND {FUNNEL_VISIBLE})
    """,partner_id,actor)


@router.callback_query(F.data.regexp(r"^funnel_move:\d{1,18}(?::[0-6])?$"))
async def move_partner(query,pool):
    await query.answer()
    if not await authorized(query,pool):
        return
    _, raw_id, *stages=query.data.split(":")
    partner_id=int(raw_id)
    actor=query.from_user.id
    if not stages:
        if not await can_move_partner(pool,actor,partner_id):
            await query.message.answer("Этап меняет ответственный, тимлид направления или администратор.")
            return
        choices=[(stage,f"funnel_move:{partner_id}:{index}") for index,stage in enumerate(STATUSES)]
        await show_archive_screen(query.message,"Выберите новый этап партнёра.",
                                  keyboard(*choices,("← К карточке",f"partner_card:{partner_id}")))
        return
    stage=STATUSES[int(stages[0])]
    changed=await pool.fetchval(f"""
        UPDATE partners p SET status=$3 FROM employees e WHERE p.id=$1 AND e.telegram_id=$2
          AND ({FUNNEL_CAN_EDIT}) AND {FUNNEL_VISIBLE} RETURNING p.id
    """,partner_id,actor,stage)
    await query.message.answer(f"Новый этап: {stage}." if changed else "Карточка недоступна для изменения.",
                               reply_markup=keyboard(("Открыть карточку",f"partner_card:{partner_id}"),("К воронке","funnel")))


@router.callback_query(F.data.regexp(r"^partner_record:\d{1,18}$"))
async def record_partner_meeting(query,state: FSMContext,pool):
    await query.answer()
    if not await authorized(query,pool):
        return
    partner_id=int(query.data.split(":")[1])
    partner=await pool.fetchrow(f"SELECT p.id,p.name,p.stream FROM partners p WHERE p.id=$1 AND {FUNNEL_VISIBLE}",partner_id)
    if not partner:
        await query.message.answer("Карточка недоступна. Откройте её заново.",reply_markup=keyboard(("Воронка","funnel")))
        return
    if await load_draft(state):
        await show_archive_screen(query.message,"У вас есть незавершённый конспект.",
                                  keyboard(("Продолжить черновик","resume_meeting"),("Новая встреча","new_meeting")))
        return
    await state.clear()
    await state.update_data(mode="meeting")
    await partner_action(query.message,state,pool,partner)


@router.callback_query(F.data.regexp(r"^partner_card:[0-9]{1,18}$"))
async def open_partner_card(query, state: FSMContext, pool):
    await query.answer()
    role = await authorized(query, pool)
    if not role:
        return
    partner_id = int(query.data.split(":")[1])
    partner = await pool.fetchrow("""
        SELECT id,name,stream,status,telegram_username,phone_number,owner_id FROM partners
        WHERE id=coalesce((SELECT target_id FROM partner_merges WHERE source_id=$1),$1)
    """, partner_id)
    if not partner:
        await query.message.answer("Партнёр не найден.", reply_markup=keyboard())
        return
    await state.clear()
    await show_partner_card(query.message, pool, partner, query.from_user.id, role)


@router.callback_query(F.data.regexp(r"^merge_partner:[0-9]{1,18}$"))
async def begin_partner_merge(query, state: FSMContext, pool):
    await query.answer()
    if await authorized(query, pool) != "admin":
        return
    target_id = int(query.data.split(":")[1])
    target = await pool.fetchval("SELECT name FROM partners WHERE id=$1", target_id)
    if target is None:
        return
    await state.clear()
    await state.update_data(merge_target=target_id)
    await state.set_state(PartnerMerge.search)
    await show_archive_screen(query.message, f"Основная карточка: {target}\nВведите название карточки-дубля.",
                              keyboard(("← Отмена", f"partner_card:{target_id}")))


@router.message(PartnerMerge.search, F.text)
async def find_partner_duplicate(message, state: FSMContext, pool):
    if await authorized(message, pool) != "admin":
        return
    target_id = (await state.get_data())["merge_target"]
    rows = await pool.fetch("""
        SELECT id,name FROM partners WHERE id<>$1 AND strpos(name_key,$2)>0 ORDER BY name LIMIT 10
    """, target_id, " ".join(message.text.casefold().split()))
    choices = [(row["name"][:55], f"merge_pick:{row['id']}") for row in rows]
    choices.append(("← Отмена", f"partner_card:{target_id}"))
    await message.answer("Выберите дубль." if rows else "Дубли не найдены. Уточните название.",
                         reply_markup=keyboard(*choices))


@router.callback_query(StateFilter(PartnerMerge.search), F.data.regexp(r"^merge_pick:[0-9]{1,18}$"))
async def preview_partner_merge(query, state: FSMContext, pool):
    await query.answer()
    if await authorized(query, pool) != "admin":
        return
    target_id = (await state.get_data())["merge_target"]
    source_id = int(query.data.split(":")[1])
    if target_id == source_id:
        return
    rows = await pool.fetch("SELECT id,name FROM partners WHERE id=ANY($1::bigint[])", [source_id, target_id])
    names = {row["id"]: row["name"] for row in rows}
    if len(names) != 2:
        await show_archive_screen(query.message, "Одна из карточек уже недоступна.", keyboard())
        return
    await state.update_data(merge_source=source_id)
    await state.set_state(PartnerMerge.confirm)
    await show_archive_screen(query.message,
        f"Перенести встречи и заметки из «{names[source_id]}» в «{names[target_id]}»?\n"
        "Название дубля останется доступно в поиске как алиас. Статус основной карточки сохранится.",
        keyboard(("Подтвердить объединение", f"merge_confirm:{source_id}:{target_id}"),
                 ("← Отмена", f"partner_card:{target_id}")))


@router.callback_query(StateFilter(PartnerMerge.confirm), F.data.regexp(r"^merge_confirm:[0-9]{1,18}:[0-9]{1,18}$"))
async def confirm_partner_merge(query, state: FSMContext, pool):
    await query.answer()
    if await authorized(query, pool) != "admin":
        return
    _, source_text, target_text = query.data.split(":")
    source, target = int(source_text), int(target_text)
    data = await state.get_data()
    if (source, target) != (data.get("merge_source"), data.get("merge_target")):
        return
    result = await merge_partners(pool, query.from_user.id, source, target)
    await state.clear()
    outcomes = {"merged": "Карточки объединены.", "missing": "Карточки уже изменились. Откройте их заново.",
                "reservation": "У карточек разные активные брони. Сначала согласуйте ответственного.",
                "denied": "Объединение недоступно."}
    await show_archive_screen(query.message, outcomes[result], keyboard(("🤝 К карточке", f"partner_card:{target}")))


async def show_partner_card(message, pool, partner, user_id, role, view=None):
    partner_id = partner["id"]
    access = (partner_id, user_id, role == "admin")
    if view == "details":
        await show_partner_details(message,pool,partner,user_id,role)
        return
    meetings = await pool.fetch("""
        SELECT id,title,day FROM meetings WHERE partner_id=$1 AND deleted_at IS NULL
          AND (NOT confidential OR author_id=$2 OR $3)
        ORDER BY day DESC,id DESC LIMIT 8
    """, *access)
    if view == "history":
        notes = await pool.fetch("""
            SELECT body FROM notes WHERE partner_id=$1 AND deleted_at IS NULL
              AND (NOT confidential OR author_id=$2 OR $3) ORDER BY id DESC LIMIT 5
        """,*access)
        lines=[partner["name"], "Последние заметки"]
        lines.extend([f"• {row['body'][:200]}" for row in notes] or ["Пока нет заметок."])
        choices=[("Добавить заметку",f"note:{partner_id}")]
        choices.extend((f"{row['day']:%d.%m.%Y} · {row['title'][:37]}",f"pm:{row['id']}:{partner_id}") for row in meetings)
        if not meetings:
            lines.append("Встреч пока нет.")
        choices.append(("← К карточке",f"partner_card:{partner_id}"))
        await show_archive_screen(message,"\n".join(lines),keyboard(*choices))
        return
    step = await pool.fetchrow("""
        SELECT id,next_step,COALESCE(waiting_until,due_on) AS due_on,waiting_until
        FROM meetings WHERE partner_id=$1 AND deleted_at IS NULL
          AND (NOT confidential OR author_id=$2 OR $3) AND NULLIF(btrim(next_step), '') IS NOT NULL
          AND completed_at IS NULL
        ORDER BY COALESCE(waiting_until,due_on) NULLS LAST, day DESC, id DESC LIMIT 1
    """, *access)
    last_contact = f"{meetings[0]['day']:%d.%m.%Y}" if meetings else "пока нет встреч"
    lines=[partner["name"], f"Этап: {partner['status'] or 'Лид'} · {partner['stream'] or 'Без направления'}",
           f"Последний контакт: {last_contact}"]
    if partner.get("owner_id"):
        owner=await pool.fetchval("SELECT display_name FROM employees WHERE telegram_id=$1 AND active",partner["owner_id"])
        lines.append(f"Ответственный: {owner}" if owner else "Ответственный недоступен.")
    choices=[("📝 Записать встречу",f"partner_record:{partner_id}"),("Подготовиться",f"prep:{partner_id}"),
             ("История и заметки",f"partner_view:{partner_id}:history"),("Контакты и настройки",f"partner_view:{partner_id}:details")]
    if step:
        deadline=step["due_on"]
        due=f" · {deadline:%d.%m.%Y}" if deadline else ""
        if step["waiting_until"]:
            due += " · ждём ответа" if deadline>today() else " · пора связаться"
        elif deadline and deadline<today():
            due += " · просрочено"
        lines.extend(("",f"Следующий шаг{due}",step["next_step"][:350]))
        choices.append(("Встреча со следующим шагом",f"pm:{step['id']}:{partner_id}"))
    else:
        lines.append("Следующий шаг пока не указан.")
    if await can_move_partner(pool,user_id,partner_id):
        choices.append(("Изменить этап",f"funnel_move:{partner_id}"))
    choices.append(("← Воронка","funnel"))
    await show_archive_screen(message,"\n".join(lines),keyboard(*choices))


async def show_partner_details(message,pool,partner,user_id,role):
    partner_id=partner["id"]
    lines=[partner["name"]]
    if username:=partner.get("telegram_username"):
        lines.append(f"Telegram: @{username}")
    if phone:=partner.get("phone_number"):
        lines.append(f"Телефон: {phone}")
    if len(lines)==1:
        lines.append("Контакты пока не указаны.")
    choices=[("Изменить контакты",f"pc:{partner_id}"),("Написать партнёру",f"partner_message:{partner_id}")]
    if await can_manage_aliases(pool,user_id,partner_id):
        choices.extend((("Алиасы",f"aliases:{partner_id}"),("Ответственный",f"partner_owner:{partner_id}:0")))
    if role=="admin":
        choices.append(("Объединить с дублем",f"merge_partner:{partner_id}"))
    choices.append(("← К карточке",f"partner_card:{partner_id}"))
    await show_archive_screen(message,"\n".join(lines),keyboard(*choices))


@router.callback_query(F.data.regexp(r"^partner_view:\d{1,18}:(history|details)$"))
async def partner_card_section(query,pool,state: FSMContext):
    await query.answer()
    role=await authorized(query,pool)
    if not role:
        return
    _,raw_id,view=query.data.split(":")
    partner=await pool.fetchrow(f"SELECT p.* FROM partners p WHERE p.id=$1 AND {FUNNEL_VISIBLE}",int(raw_id))
    if not partner:
        await query.message.answer("Карточка недоступна.",reply_markup=keyboard(("Воронка","funnel")))
        return
    await state.clear()
    await show_partner_card(query.message,pool,partner,query.from_user.id,role,view)


@router.callback_query(F.data.regexp(r"^prep:[0-9]{1,18}$"))
async def prepare_partner_meeting(query, pool):
    await query.answer()
    role = await authorized(query, pool)
    if not role:
        return
    partner_id = int(query.data.split(":")[1])
    partner = await pool.fetchrow("SELECT name FROM partners WHERE id=$1", partner_id)
    if not partner:
        await query.message.answer("Карточка партнёра не найдена.", reply_markup=keyboard(("Партнёры", "partners")))
        return
    access = (partner_id, query.from_user.id, role == "admin")
    last = await pool.fetchrow("""
        SELECT id,title,day,summary FROM meetings WHERE partner_id=$1 AND deleted_at IS NULL
          AND (NOT confidential OR author_id=$2 OR $3)
        ORDER BY day DESC,id DESC LIMIT 1
    """, *access)
    steps = await pool.fetch("""
        SELECT id,next_step,due_on FROM meetings WHERE partner_id=$1 AND deleted_at IS NULL
          AND (NOT confidential OR author_id=$2 OR $3) AND NULLIF(btrim(next_step), '') IS NOT NULL
          AND completed_at IS NULL
        ORDER BY due_on NULLS LAST, day DESC, id DESC LIMIT 3
    """, *access)
    lines = [f"📋 Подготовка к встрече с партнёром «{partner['name']}»"]
    choices = []
    if last:
        lines.append(f"Последняя встреча · {last['day']:%d.%m.%Y}\n{last['title']}")
        summary = last["summary"].strip()
        if summary:
            lines.append(summary[:600] + ("…" if len(summary) > 600 else ""))
        choices.append(("Открыть последнюю встречу", f"pm:{last['id']}:{partner_id}"))
    else:
        lines.append("Доступных встреч с партнёром пока нет.")
    if steps:
        lines.append("Открытые следующие шаги")
        for index, step in enumerate(steps, start=1):
            deadline = step["due_on"]
            due = f"до {deadline:%d.%m.%Y}" if deadline else "без срока"
            lines.append(f"{index}. {step['next_step'][:240]} · {due}")
            if not last or step["id"] != last["id"]:
                choices.append((f"Встреча по шагу {index}", f"pm:{step['id']}:{partner_id}"))
    else:
        lines.append("Открытых следующих шагов пока нет.")
    choices.append(("← К партнёру", f"partner_card:{partner_id}"))
    choices.insert(0, ("✉️ Написать партнёру", f"partner_message:{partner_id}"))
    await show_archive_screen(query.message, "\n\n".join(lines), keyboard(*choices))


def partner_message_topic(partner_name, meeting):
    topic = " ".join(meeting["title"].split()).strip(" «»")
    if topic.casefold() == f"{partner_name} — {meeting['day'].isoformat()}".casefold():
        return ""
    if len(topic) > 90:
        topic = topic[:90].rsplit(" ", 1)[0] + "…"
    return topic


def partner_message_text(partner_name, meeting):
    if not meeting:
        return "Здравствуйте! Хотелось бы обсудить возможное сотрудничество. Удобно созвониться на этой неделе?"
    topic = partner_message_topic(partner_name, meeting)
    first_line = "Спасибо за встречу."
    if topic:
        first_line += f" Хотелось бы вернуться к теме «{topic}»."
    question = ("Удобно уточнить следующий шаг и сроки?" if meeting["has_open_step"]
                else "Удобно продолжить обсуждение на этой неделе?")
    return f"Здравствуйте! {first_line} {question}"


@router.callback_query(F.data.regexp(r"^partner_message:[0-9]{1,18}(:ai)?$"))
async def draft_partner_message(query, pool):
    _, raw_id, *action = query.data.split(":")
    role = await authorized(query, pool)
    ai_available = role == "admin" and partner_ai_configuration() is not None
    await query.answer("Улучшаю черновик…" if action and ai_available else None)
    if not role:
        return
    partner_id = int(raw_id)
    partner = await pool.fetchrow("SELECT name,telegram_username,phone_number FROM partners WHERE id=$1", partner_id)
    if not partner:
        await query.message.answer("Карточка партнёра не найдена.", reply_markup=keyboard(("Партнёры", "partners")))
        return
    meeting = await pool.fetchrow("""
        SELECT title,day,completed_at IS NULL AND NULLIF(btrim(next_step), '') IS NOT NULL AS has_open_step
        FROM meetings WHERE partner_id=$1 AND deleted_at IS NULL AND NOT confidential
        ORDER BY day DESC,id DESC LIMIT 1
    """, partner_id)
    draft = partner_message_text(partner["name"], meeting)
    improved = None
    if action and ai_available and not PARTNER_AI_SLOT.locked():
        kind = "intro" if not meeting else "next_step" if meeting["has_open_step"] else "followup"
        topic = partner_message_topic(partner["name"], meeting) if meeting else ""
        async with PARTNER_AI_SLOT:
            improved = await asyncio.to_thread(rewrite_partner_message, kind, bool(topic))
        if improved:
            draft = improved.replace(TOPIC_MARKER, topic)
    choices = [("← К партнёру", f"partner_card:{partner_id}")]
    if ai_available and not improved:
        choices.insert(0, ("✨ Улучшить черновик", f"partner_message:{partner_id}:ai"))
    if improved:
        choices.insert(0, ("Обычный шаблон", f"partner_message:{partner_id}"))
    markup = keyboard(*choices)
    buttons = [InlineKeyboardButton(text="Копировать", copy_text=CopyTextButton(text=draft))]
    contact = (normalize_telegram_contact(partner["telegram_username"] or "") or
               normalize_phone_contact(partner["phone_number"] or ""))
    if contact:
        url = f"https://t.me/{contact}?{urlencode({'text': draft}, quote_via=quote)}"
        buttons.insert(0, InlineKeyboardButton(text="Открыть чат с черновиком", url=url))
    markup.inline_keyboard.insert(0, buttons)
    footer = "ИИ сейчас недоступен. Показан обычный шаблон.\n" if action and ai_available and not improved else ""
    await show_archive_screen(query.message,
        f"✉️ Черновик для «{partner['name']}»\n\n{draft}\n\n{footer}Проверьте текст перед отправкой.", markup)


@router.callback_query(F.data.regexp(r"^partner_owner:[0-9]{1,18}:[0-9]{1,6}(:[0-9]{1,18})?$"))
async def partner_owner(query, pool):
    await query.answer()
    _, raw_partner, raw_page, *choice = query.data.split(":")
    partner_id, page = int(raw_partner), int(raw_page)
    if not await authorized(query, pool) or not await can_manage_aliases(pool, query.from_user.id, partner_id):
        return
    if choice:
        owner = int(choice[0]) or None
        saved = await pool.fetchval("""
            UPDATE partners SET owner_id=$2 WHERE id=$1
              AND ($2::bigint IS NULL OR EXISTS (SELECT 1 FROM employees WHERE telegram_id=$2 AND active))
            RETURNING id
        """, partner_id, owner)
        text = "Ответственный обновлён." if saved else "Сотрудник больше недоступен."
        await show_archive_screen(query.message, text, keyboard(("← К партнёру", f"partner_card:{partner_id}")))
        return
    rows = await pool.fetch("""
        SELECT telegram_id,display_name,role FROM employees WHERE active
        ORDER BY display_name,telegram_id LIMIT 11 OFFSET $1
    """, page * 10)
    buttons = [(row["display_name"][:48] or ROLE_NAMES[row["role"]],
                f"partner_owner:{partner_id}:{page}:{row['telegram_id']}") for row in rows[:10]]
    if page:
        buttons.append(("← Предыдущая", f"partner_owner:{partner_id}:{page - 1}"))
    if len(rows) > 10:
        buttons.append(("Следующая →", f"partner_owner:{partner_id}:{page + 1}"))
    buttons.extend((("Снять назначение", f"partner_owner:{partner_id}:{page}:0"),
                    ("← К партнёру", f"partner_card:{partner_id}")))
    await show_archive_screen(query.message, "Кто отвечает за партнёра?", keyboard(*buttons))


async def can_manage_aliases(pool, user_id, partner_id):
    return await pool.fetchval("""
        SELECT EXISTS (
            SELECT 1 FROM employees e CROSS JOIN partners p
            WHERE e.telegram_id=$1 AND e.active AND p.id=$2
              AND (e.role='admin' OR (e.role='lead' AND e.stream=p.stream))
        )
    """, user_id, partner_id)


@router.callback_query(F.data.regexp(r"^aliases:[0-9]{1,18}$"))
async def partner_aliases(query, state: FSMContext, pool):
    await query.answer()
    partner_id = int(query.data.split(":")[1])
    if not await authorized(query, pool) or not await can_manage_aliases(pool, query.from_user.id, partner_id):
        return
    await state.clear()
    await show_partner_aliases(query.message, pool, partner_id)


async def show_partner_aliases(message, pool, partner_id):
    rows = await pool.fetch("""
        SELECT alias_key, substr(md5(alias_key), 1, 16) AS button_key
        FROM partner_aliases WHERE partner_id=$1 ORDER BY alias_key
    """, partner_id)
    choices = [("➕ Добавить алиас", f"alias_add:{partner_id}")]
    choices.extend((f"🗑 {row['alias_key'][:45]}", f"alias_del:{partner_id}:{row['button_key']}") for row in rows)
    choices.append(("← К партнёру", f"partner_card:{partner_id}"))
    text = "🏷 Алиасы партнёра\nДобавьте другое написание, сокращение или прежнее название."
    if not rows:
        text += "\nАлиасов пока нет."
    await show_archive_screen(message, text, keyboard(*choices))


@router.callback_query(F.data.regexp(r"^alias_add:[0-9]{1,18}$"))
async def begin_partner_alias(query, state: FSMContext, pool):
    await query.answer()
    partner_id = int(query.data.split(":")[1])
    if not await authorized(query, pool) or not await can_manage_aliases(pool, query.from_user.id, partner_id):
        return
    await state.clear()
    await state.update_data(alias_partner=partner_id)
    await state.set_state(PartnerAliases.value)
    await show_archive_screen(query.message, "Напишите алиас одним сообщением, до 100 символов.",
                              keyboard(("← Отмена", f"aliases:{partner_id}")))


async def add_partner_alias(pool, user_id, partner_id, alias):
    if not await can_manage_aliases(pool, user_id, partner_id):
        return "denied"
    async with pool.acquire() as conn, conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 921))", alias)
        if await conn.fetchval("SELECT EXISTS (SELECT 1 FROM partners WHERE name_key=$1)", alias):
            return "name"
        if await conn.fetchval("SELECT EXISTS (SELECT 1 FROM partner_aliases WHERE alias_key=$1)", alias):
            return "alias"
        await conn.fetchval("SELECT id FROM partners WHERE id=$1 FOR NO KEY UPDATE", partner_id)
        if await conn.fetchval("SELECT count(*) FROM partner_aliases WHERE partner_id=$1", partner_id) >= 20:
            return "limit"
        await conn.execute("INSERT INTO partner_aliases(partner_id,alias_key) VALUES ($1,$2)", partner_id, alias)
    return "added"


@router.message(PartnerAliases.value, F.text)
async def save_partner_alias(message, state: FSMContext, pool):
    if not await authorized(message, pool):
        return
    partner_id = (await state.get_data())["alias_partner"]
    alias = " ".join(message.text.casefold().split())
    if not 2 <= len(alias) <= 100:
        await message.answer("Алиас должен содержать от 2 до 100 символов.")
        return
    result = await add_partner_alias(pool, message.from_user.id, partner_id, alias)
    texts = {"added": "Алиас добавлен. Теперь по нему можно найти партнёра.",
             "name": "Такое название уже есть в справочнике.",
             "alias": "Этот алиас уже используется.",
             "limit": "Достигнут лимит в 20 алиасов для партнёра.",
             "denied": "Для этого партнёра изменение алиасов недоступно."}
    if result in {"added", "denied", "limit"}:
        await state.clear()
    await message.answer(texts[result], reply_markup=keyboard(("← К алиасам", f"aliases:{partner_id}")))


@router.callback_query(F.data.regexp(r"^alias_del:[0-9]{1,18}:[0-9a-f]{16}$"))
async def delete_partner_alias(query, pool):
    await query.answer()
    _, raw_id, key = query.data.split(":")
    partner_id = int(raw_id)
    if not await authorized(query, pool) or not await can_manage_aliases(pool, query.from_user.id, partner_id):
        return
    await pool.execute("DELETE FROM partner_aliases WHERE partner_id=$1 AND substr(md5(alias_key),1,16)=$2",
                       partner_id, key)
    await show_partner_aliases(query.message, pool, partner_id)


def normalize_telegram_contact(value):
    match = re.fullmatch(r"(?:https://t\.me/|t\.me/|@)?([a-z][a-z0-9_]{3,31})/?", value.lower())
    return match[1] if match else None


def normalize_phone_contact(value):
    if not re.fullmatch(r"\+[0-9() .-]+", value):
        return None
    normalized = "+" + re.sub(r"[^0-9]", "", value)
    return normalized if re.fullmatch(r"\+[1-9][0-9]{6,14}", normalized) else None


@router.callback_query(F.data.regexp(r"^pc:[0-9]{1,18}(:(telegram|phone))?$"))
async def partner_contacts(query, state: FSMContext, pool):
    await query.answer()
    if not await authorized(query, pool):
        return
    _, raw_id, *fields = query.data.split(":")
    partner_id = int(raw_id)
    partner = await pool.fetchrow("SELECT name,telegram_username,phone_number FROM partners WHERE id=$1", partner_id)
    if not partner:
        await query.message.answer("Партнёр не найден.", reply_markup=keyboard())
        return
    await state.clear()
    if not fields:
        contact = f"@{partner['telegram_username']}" if partner["telegram_username"] else "—"
        await show_archive_screen(query.message,
                                  f"Контакты · {partner['name']}\nTelegram: {contact}\nТелефон: {partner['phone_number'] or '—'}",
                                  keyboard(("✈️ Указать Telegram", f"pc:{partner_id}:telegram"),
                                           ("☎️ Указать телефон", f"pc:{partner_id}:phone"),
                                           ("← К партнёру", f"partner_card:{partner_id}")))
        return
    field = fields[0]
    await state.update_data(contact_partner=partner_id, contact_field=field)
    await state.set_state(PartnerContact.value)
    prompt = ("Пришлите @имя или ссылку https://t.me/имя." if field == "telegram"
              else "Пришлите рабочий номер в международном формате, начиная с +.")
    await show_archive_screen(query.message, prompt + "\nЧтобы удалить значение, отправьте «–».",
                              keyboard(("← К контактам", f"pc:{partner_id}")))


@router.message(PartnerContact.value, F.text)
async def save_partner_contact(message, state: FSMContext, pool):
    if not await authorized(message, pool):
        return
    data = await state.get_data()
    partner_id, field = data["contact_partner"], data["contact_field"]
    value = message.text.strip()
    clear = value in {"-", "–", "—"}
    normalize = normalize_telegram_contact if field == "telegram" else normalize_phone_contact
    normalized = None if clear else normalize(value)
    if not clear and normalized is None:
        prompt = "Проверьте @имя или ссылку на профиль t.me." if field == "telegram" else "Введите номер с кодом страны, начиная с +."
        await message.answer(prompt, reply_markup=keyboard(("← К контактам", f"pc:{partner_id}")))
        return
    column = {"telegram": "telegram_username", "phone": "phone_number"}[field]
    changed = await pool.fetchval(f"""
        UPDATE partners SET {column}=$2 WHERE id=$1 AND EXISTS (
            SELECT 1 FROM employees WHERE telegram_id=$3 AND active
        ) RETURNING id
    """, partner_id, normalized, message.from_user.id)
    await state.clear()
    await message.answer("Контакт сохранён." if changed else "Контакт недоступен.",
                         reply_markup=keyboard(("← К партнёру", f"partner_card:{partner_id}"),
                                               ("Контакты", f"pc:{partner_id}")))


@router.callback_query(F.data.regexp(r"^book:[0-9]{1,18}$"))
async def reserve(query, state: FSMContext, pool, reservation_days):
    if not RESERVATIONS_ENABLED:
        await query.answer("Функция пока на паузе.")
        return
    await query.answer()
    if not await authorized(query, pool):
        return
    data = await state.get_data()
    if data.get("mode") != "reserve" or data.get("partner_id") != int(query.data[5:]):
        return
    row = await pool.fetchrow("""
        INSERT INTO reservations(partner_id,owner_id,expires_at)
        VALUES($1,$2,now()+make_interval(days=>$3))
        ON CONFLICT(partner_id) DO UPDATE SET owner_id=EXCLUDED.owner_id,expires_at=EXCLUDED.expires_at
        WHERE reservations.expires_at<=now() OR reservations.owner_id=EXCLUDED.owner_id
        RETURNING expires_at
    """, data["partner_id"], query.from_user.id, reservation_days)
    if row:
        await query.message.answer(f"Партнёр забронирован на {reservation_days} дн.", reply_markup=keyboard())
    else:
        owner = await pool.fetchrow("""
            SELECT e.display_name, e.telegram_id FROM reservations r
            JOIN employees e ON e.telegram_id=r.owner_id WHERE r.partner_id=$1
        """, data["partner_id"])
        name = (owner["display_name"] or str(owner["telegram_id"])) if owner else "другой сотрудник"
        await query.message.answer(f"Партнёра уже ведёт {name}.", reply_markup=keyboard())


@router.callback_query(F.data.regexp(r"^note:[0-9]{1,18}$"))
async def begin_note(query, state: FSMContext, pool):
    await query.answer()
    if await authorized(query, pool):
        partner_id = int(query.data[5:])
        if not await pool.fetchval("SELECT 1 FROM partners WHERE id=$1", partner_id):
            return
        await state.clear()
        await state.update_data(partner_id=partner_id)
        await state.set_state(Flow.note)
        await query.message.answer("Отправьте текст заметки.", reply_markup=keyboard(
            ("← К партнёру", f"partner_card:{partner_id}")))


@router.message(Flow.note, F.text)
async def save_note(message, state: FSMContext, pool):
    if not await authorized(message, pool):
        return
    data = await state.get_data()
    await pool.execute("INSERT INTO notes(partner_id,author_id,body) VALUES($1,$2,$3)",
                       data["partner_id"], message.from_user.id, message.text)
    await state.clear()
    await message.answer("Заметка сохранена.", reply_markup=keyboard(
        ("← К партнёру", f"partner_card:{data['partner_id']}")))


async def choose_date(message, state):
    await state.set_state(Flow.date)
    data = await state.get_data()
    await show_archive_screen(message, "Когда была встреча? Можно ввести дату ДД.ММ.ГГГГ.",
        keyboard(("Сегодня", "d:0"), ("Вчера", "d:1"),
                 draft_back(data, "stream" if data["mode"] == "team" else "partner")))


def today():
    return dt.datetime.now(dt.timezone(dt.timedelta(hours=3))).date()


@router.callback_query(StateFilter(Flow.date), F.data.in_({"d:0", "d:1"}))
async def date_button(query, state: FSMContext, pool):
    await query.answer()
    if await authorized(query, pool):
        await ask_summary(query.message, state, today() - dt.timedelta(days=int(query.data[-1])))


@router.message(Flow.date, F.text)
async def date_text(message, state: FSMContext, pool):
    if not await authorized(message, pool):
        return
    try:
        day = dt.datetime.strptime(message.text.strip(), "%d.%m.%Y").date()
    except ValueError:
        await message.answer("Введите дату в формате ДД.ММ.ГГГГ.")
        return
    await ask_summary(message, state, day)


async def ask_summary(message, state, day):
    await state.update_data(day=day.isoformat())
    await after_draft_field(message, state, summary_prompt)


async def summary_prompt(message, state):
    data = await state.get_data()
    await state.set_state(Flow.summary)
    choices = [draft_back(data, "date")]
    if data.get("filename"):
        choices.insert(0, ("Оставить текущий конспект", "draft_keep_summary"))
    await show_archive_screen(message, "Отправьте конспект текстом или файлом DOCX, PDF, MD или TXT до 10 МБ.",
                              keyboard(*choices))


@router.callback_query(StateFilter(Flow.summary), F.data == "draft_keep_summary")
async def keep_summary(query, state: FSMContext, pool):
    await query.answer()
    if not await authorized(query, pool):
        return
    data = await state.get_data()
    if not data.get("filename"):
        return
    if not data.get("title"):
        await state.update_data(title=f"{data.get('partner_name') or data['stream']} — {data['day']}")
    await after_draft_field(query.message, state, title_prompt)


@router.message(Flow.summary, F.text | F.document)
async def summary(message, state: FSMContext, pool):
    if not await authorized(message, pool):
        return
    if message.document:
        doc = message.document
        if (doc.file_size or 0) > LIMIT:
            await message.answer("Файл превышает 10 МБ.")
            return
        name = doc.file_name or "summary"
        if not name.lower().endswith((".docx", ".pdf", ".md", ".txt")):
            await message.answer("Поддерживаются DOCX, PDF, TXT и MD.")
            return
        await state.update_data(filename=name, file_id=doc.file_id, summary="")
    else:
        await state.update_data(filename="summary.md", file_id=None, summary=message.text)
    data = await state.get_data()
    title = data.get("title") or f"{data.get('partner_name') or data['stream']} — {data['day']}"
    if data.get("reserve_upload_id"):
        await state.update_data(title=title, reserve_use_original=False)
    else:
        await state.update_data(title=title, source_key=f"telegram:{message.chat.id}:{message.message_id}")
    await after_draft_field(message, state, title_prompt)


async def title_prompt(message, state):
    data = await state.get_data()
    await state.set_state(Flow.title)
    await show_archive_screen(message, f"Тема: {data['title']}\nОставьте её или отправьте свою.",
                              keyboard(("Оставить тему", "keep_title"), draft_back(data, "summary")))


@router.callback_query(StateFilter(Flow.title), F.data == "keep_title")
async def keep_title(query, state: FSMContext, pool):
    await query.answer()
    if await authorized(query, pool):
        await after_draft_field(query.message, state, ask_next_step)


@router.message(Flow.title, F.text)
async def new_title(message, state: FSMContext, pool):
    if await authorized(message, pool) and 0 < len(message.text.strip()) <= 200:
        await state.update_data(title=message.text.strip())
        await after_draft_field(message, state, ask_next_step)


async def ask_next_step(message, state):
    await state.set_state(Flow.next_step)
    data = await state.get_data()
    await show_archive_screen(message, "Напишите следующий шаг или пропустите.",
                              keyboard(("Без следующего шага", "skip_step"), draft_back(data, "title")))


@router.callback_query(StateFilter(Flow.next_step), F.data == "skip_step")
async def skip_step(query, state: FSMContext, pool):
    await query.answer()
    if await authorized(query, pool):
        await state.update_data(next_step=None, due_on=None)
        await after_draft_field(query.message, state, ask_status)


@router.message(Flow.next_step, F.text)
async def next_step(message, state: FSMContext, pool):
    if await authorized(message, pool):
        value = message.text.strip()
        if not 0 < len(value) <= 400:
            await message.answer("Введите следующий шаг длиной до 400 символов.")
            return
        await state.update_data(next_step=value)
        if (await state.get_data()).get("draft_edit") == "next":
            await after_draft_field(message, state, ask_status)
        else:
            await due_prompt(message, state)


async def due_prompt(message, state):
    await state.set_state(Flow.due)
    data = await state.get_data()
    await show_archive_screen(message, "Выберите срок или введите дату ДД.ММ.ГГГГ.",
        keyboard(("Через 3 дня", "due:3"), ("Через неделю", "due:7"),
                 ("Без срока", "due:none"), draft_back(data, "next")))


@router.callback_query(StateFilter(Flow.due), F.data.in_({"due:3", "due:7", "due:none"}))
async def due_button(query, state: FSMContext, pool):
    await query.answer()
    if await authorized(query, pool):
        value = query.data[4:]
        due = None if value == "none" else (today() + dt.timedelta(days=int(value))).isoformat()
        await state.update_data(due_on=due)
        await after_draft_field(query.message, state, ask_status)


@router.message(Flow.due, F.text)
async def due_text(message, state: FSMContext, pool):
    if not await authorized(message, pool):
        return
    try:
        day = dt.datetime.strptime(message.text.strip(), "%d.%m.%Y").date()
    except ValueError:
        await message.answer("Введите дату в формате ДД.ММ.ГГГГ.")
        return
    await state.update_data(due_on=day.isoformat())
    await after_draft_field(message, state, ask_status)


STATUSES = ("Лид", "Первый контакт", "Переговоры", "Договорились", "Активный партнёр", "Пауза", "Отказ")


async def ask_status(message, state):
    data = await state.get_data()
    if not data.get("partner_id"):
        await preview(message, state)
        return
    await state.set_state(Flow.status)
    await show_archive_screen(message, "Выберите статус партнёра.", keyboard(
        *[(name, f"status:{i}") for i, name in enumerate(STATUSES)], ("Без изменений", "status:skip"),
        draft_back(data, "due" if data.get("next_step") else "next")))


@router.callback_query(StateFilter(Flow.status, Flow.preview), F.data.regexp(r"^status:([0-6]|skip)$"))
async def status(query, state: FSMContext, pool):
    await query.answer()
    if await authorized(query, pool):
        index = query.data.split(":")[1]
        if index != "skip":
            await state.update_data(status=STATUSES[int(index)])
        else:
            await state.update_data(status=None)
        await state.update_data(draft_edit=None)
        await preview(query.message, state)


async def preview(message, state):
    data = await state.get_data()
    confidentiality = "Да" if data.get("confidential") else "Нет"
    text = "\n".join([
        "Проверьте карточку встречи", data["title"], data["day"], data["stream"],
        f"Партнёр: {data.get('partner_name') or '—'}",
        f"Сотрудников отмечено: {len(data.get('participants', []))}",
        f"Конспект: {data['filename']}",
        f"Следующий шаг: {data.get('next_step') or '—'}",
        f"Срок: {data.get('due_on') or '—'}",
        f"Статус: {data.get('status') or 'без изменений'}",
        f"Конфиденциально: {confidentiality}",
    ])
    await show_archive_screen(message, text, keyboard(
        ("✅ Сохранить", "save"), ("✏️ Изменить поле", "draft_fields"),
        ("📝 Проверить конспект", "draft_review"),
        ("👥 Кто был на встрече", "draft_people:0"),
        ("🔒 Конфиденциальность", "private")))
    await state.set_state(Flow.preview)


@router.callback_query(StateFilter(Flow.preview), F.data.regexp(r"^draft_people:[0-9]{1,6}(:[0-9]{1,18})?$"))
async def draft_participants(query, state: FSMContext, pool):
    await query.answer()
    if not await authorized(query, pool):
        return
    _, page_text, *selected_id = query.data.split(":")
    page = int(page_text)
    data = await state.get_data()
    selected = set(data.get("participants", []))
    if selected_id:
        employee_id = int(selected_id[0])
        if employee_id in selected:
            selected.remove(employee_id)
        elif len(selected) < 30 and await pool.fetchval(
            "SELECT 1 FROM employees WHERE telegram_id=$1 AND active", employee_id
        ):
            selected.add(employee_id)
        await state.update_data(participants=sorted(selected))
    rows = await pool.fetch("""
        SELECT telegram_id,display_name,role FROM employees WHERE active
        ORDER BY (telegram_id=$1) DESC,display_name,telegram_id LIMIT 11 OFFSET $2
    """, query.from_user.id, page * 10)
    choices = []
    for row in rows[:10]:
        employee_id = row["telegram_id"]
        name = ("Я" if employee_id == query.from_user.id else
                row["display_name"] or ROLE_NAMES[row["role"]])
        prefix = "✅" if employee_id in selected else "☐"
        choices.append((f"{prefix} {name[:40]}", f"draft_people:{page}:{employee_id}"))
    if page:
        choices.append(("← Предыдущая", f"draft_people:{page - 1}"))
    if len(rows) > 10:
        choices.append(("Следующая →", f"draft_people:{page + 1}"))
    choices.append(("Готово · к карточке", "draft_back:preview"))
    await show_archive_screen(query.message, f"👥 Кто был на встрече?\nВыбрано сотрудников: {len(selected)}.",
                              keyboard(*choices))


@router.callback_query(StateFilter(Flow.preview), F.data.in_({"private", "retitle"}))
async def edit_preview(query, state: FSMContext, pool):
    await query.answer()
    if not await authorized(query, pool):
        return
    if query.data == "private":
        data = await state.get_data()
        await state.update_data(confidential=not data.get("confidential", False))
        await preview(query.message, state)
    else:
        await state.update_data(draft_edit="title")
        await title_prompt(query.message, state)


def draft_back(data, step):
    return ("← К карточке", "draft_back:preview") if data.get("draft_edit") else ("← Назад", f"draft_back:{step}")


async def after_draft_field(message, state, default_prompt):
    if (await state.get_data()).get("draft_edit"):
        await state.update_data(draft_edit=None)
        await preview(message, state)
    else:
        await default_prompt(message, state)


@router.callback_query(StateFilter(Flow.preview), F.data == "draft_fields")
async def draft_fields(query, state: FSMContext, pool):
    await query.answer()
    if not await authorized(query, pool):
        return
    data = await state.get_data()
    fields = [("Дата", "date"), ("Тема", "title"), ("Конспект", "summary"), ("Следующий шаг", "next")]
    fields.insert(0, ("Партнёр", "partner") if data["mode"] == "meeting" else ("Направление", "stream"))
    if data.get("next_step"):
        fields.append(("Срок", "due"))
    if data.get("partner_id"):
        fields.append(("Статус партнёра", "status"))
    await show_archive_screen(query.message, "Что исправить перед сохранением?", keyboard(
        *[(label, f"draft_edit:{field}") for label, field in fields], ("← К карточке", "draft_back:preview")))


@router.callback_query(F.data.regexp(r"^draft_(edit|back):(partner|stream|date|summary|title|next|due|status|preview)$"))
async def draft_navigation(query, state: FSMContext, pool):
    await query.answer()
    if not await authorized(query, pool):
        return
    data = await state.get_data()
    if data.get("mode") not in {"meeting", "team"}:
        return
    action, field = query.data.split(":")
    if action == "draft_edit":
        if await state.get_state() != Flow.preview.state:
            return
        if field == "due" and not data.get("next_step"):
            return
        await state.update_data(draft_edit=field)
    if field == "preview":
        if data.get("filename"):
            await state.update_data(draft_edit=None)
            await preview(query.message, state)
        return
    if field == "partner":
        await state.set_state(Flow.partner)
        choices = [("➕ Новый партнёр", "new")]
        if data.get("partner_id"):
            choices.insert(0, (data["partner_name"], f"p:{data['partner_id']}"))
        if data.get("draft_edit") or action == "draft_edit":
            choices.append(("← К карточке", "draft_back:preview"))
        await show_archive_screen(query.message, "Введите название или выберите партнёра.", keyboard(*choices))
        return
    if field == "stream":
        await choose_stream(query.message, state, internal=data["mode"] == "team")
        return
    if field in {"summary", "title", "next", "due", "status"} and not data.get("filename") and field != "summary":
        return
    if field == "summary" and not data.get("day"):
        return
    prompts = {"date": choose_date, "summary": summary_prompt, "title": title_prompt,
               "next": ask_next_step, "due": due_prompt, "status": ask_status}
    await prompts[field](query.message, state)


async def read_draft(bot, data, pool, author):
    if data.get("reserve_use_original"):
        content = await pool.fetchval("""
            SELECT content FROM reserve_uploads
            WHERE id=$1 AND author_id=$2 AND source_key=$3 AND meeting_id IS NULL
        """, data["reserve_upload_id"], author, data["source_key"])
        if content is None:
            raise ValueError("Reserve attachment is unavailable")
    elif data.get("file_id"):
        file = await bot.get_file(data["file_id"])
        buffer = await bot.download_file(file.file_path, destination=io.BytesIO())
        content = buffer.getvalue()
    else:
        text = data["summary"]
        return text, text.encode()
    text = await asyncio.to_thread(extract_text, data["filename"], content)
    return text, content


@router.callback_query(StateFilter(Flow.preview), F.data == "draft_review")
async def draft_review(query, state: FSMContext, pool, bot: Bot):
    await query.answer("Проверяю конспект…")
    if not await authorized(query, pool):
        return
    data = await state.get_data()
    try:
        text, _ = await read_draft(bot, data, pool, query.from_user.id)
    except (TelegramAPIError, ValueError, OSError, KeyError, BadZipFile, ParseError, PdfReadError):
        await query.message.answer("Конспект не удалось прочитать. Вернитесь к карточке и проверьте файл.")
        return
    if await state.get_state() != Flow.preview.state or await state.get_data() != data:
        return
    result = review_draft(text, next_step=data.get("next_step"), due_on=data.get("due_on"),
                          internal=data.get("mode") == "team")
    await show_archive_screen(query.message, result, keyboard(
        ("← К карточке", "draft_back:preview"), ("✏️ Изменить поле", "draft_fields")))


@router.callback_query(StateFilter(Flow.preview), F.data == "save")
async def save(query, state: FSMContext, pool, bot: Bot, admin):
    await query.answer()
    if not await authorized(query, pool):
        return
    data = await state.get_data()
    try:
        text, content = await read_draft(bot, data, pool, query.from_user.id)
    except (TelegramAPIError, ValueError, OSError, KeyError, BadZipFile, ParseError, PdfReadError):
        await query.message.answer("Конспект не удалось обработать. Проверьте формат файла или попробуйте ещё раз.")
        return
    day = dt.date.fromisoformat(data["day"])
    due = dt.date.fromisoformat(data["due_on"]) if data.get("due_on") else None
    async with pool.acquire() as conn, conn.transaction():
        if data.get("reserve_upload_id") and not await conn.fetchval("""
            SELECT 1 FROM reserve_uploads WHERE id=$1 AND author_id=$2 AND source_key=$3 AND meeting_id IS NULL
            FOR UPDATE
        """, data["reserve_upload_id"], query.from_user.id, data["source_key"]):
            await state.clear()
            await forget_draft(state, data["source_key"])
            await query.message.answer("Этот резервный конспект уже обработан.", reply_markup=keyboard())
            return
        meeting_id = await conn.fetchval("""
            INSERT INTO meetings(partner_id,title,stream,day,author_id,confidential,summary,next_step,due_on,source_key)
            VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10)
            ON CONFLICT(source_key) DO NOTHING RETURNING id
        """, data.get("partner_id"), data["title"], data["stream"], day, query.from_user.id,
            data.get("confidential", False), text.replace(chr(0), ""), data.get("next_step"), due, data["source_key"])
        if meeting_id:
            await conn.execute("INSERT INTO attachments(meeting_id,filename,content) VALUES($1,$2,$3)",
                               meeting_id, data["filename"], content)
            if data.get("reserve_upload_id"):
                await conn.execute("UPDATE reserve_uploads SET meeting_id=$1,content=NULL WHERE id=$2",
                                   meeting_id, data["reserve_upload_id"])
            if data.get("participants"):
                await conn.execute("""
                    INSERT INTO meeting_participants(meeting_id,employee_id)
                    SELECT $1, telegram_id FROM employees WHERE active AND telegram_id=ANY($2::bigint[])
                    ON CONFLICT DO NOTHING
                """, meeting_id, data["participants"])
            if data.get("partner_id"):
                await conn.execute("""
                    UPDATE partners SET last_contact_at=GREATEST(last_contact_at,$1),status=COALESCE($2,status)
                    WHERE id=$3
                """, day, data.get("status"), data["partner_id"])
        else:
            meeting_id = await conn.fetchval("SELECT id FROM meetings WHERE source_key=$1", data["source_key"])
            await state.clear()
            await forget_draft(state, data["source_key"])
            await query.message.answer("Встреча уже сохранена.", reply_markup=keyboard(("Открыть", f"m:{meeting_id}")))
            return
    await state.clear()
    await forget_draft(state, data["source_key"])
    admin_targets = await admin_recipients(pool, admin)
    recipients = set(admin_targets)
    if not data.get("confidential") and data["stream"] != "Вся команда":
        leads = await pool.fetch("SELECT telegram_id FROM employees WHERE active AND role='lead' AND stream=$1",
                                 data["stream"])
        recipients.update(row["telegram_id"] for row in leads)
    for recipient in recipients - {query.from_user.id}:
        try:
            await bot.send_document(recipient, BufferedInputFile(content, filename=data["filename"]),
                                    caption=f"Встреча: {data.get('partner_name') or data['stream']} — {day} — {query.from_user.full_name}\n{data['title']}\n{text[:250]}\nСледующий шаг: {(data.get('next_step') or '—')[:160]}",
                                    reply_markup=keyboard(("Открыть", f"m:{meeting_id}")))
        except TelegramAPIError:
            if recipient in admin_targets:
                await query.message.answer("Встреча сохранена. Уведомление руководителю не доставлено.")
    await query.message.answer("Встреча сохранена.", reply_markup=keyboard(("Открыть", f"m:{meeting_id}")))


@router.message(Flow.search, F.text)
async def search(message, pool):
    role = await authorized(message, pool)
    if not role:
        return
    rows = await pool.fetch("""
        SELECT id,title,day FROM meetings
        WHERE deleted_at IS NULL AND (NOT confidential OR author_id=$2 OR $3)
          AND to_tsvector('russian',title || ' ' || summary) @@ plainto_tsquery('russian',$1)
        ORDER BY day DESC,id DESC LIMIT 15
    """, message.text, message.from_user.id, role == "admin")
    await message.answer("Результаты поиска" if rows else "Совпадений нет.", reply_markup=keyboard(
        *[(f"{r['day']} · {r['title'][:42]}", f"m:{r['id']}") for r in rows],
        ("← Новый поиск", "search")))


ARCHIVE_FILTERS = {
    "all": ("Все встречи", None),
    "info": ("Инфопартнёры", ["Инфопартнёры"]),
    "venture": ("Венчурный блок", ["Венчурный блок", "Венчурные партнёры"]),
    "clubs": ("Бизнес-клубы", ["Бизнес-клубы"]),
    "marketing": ("Маркетинг", ["Маркетинг"]),
    "team": ("Без партнёра", None),
}


@router.callback_query(F.data.regexp(r"^archive:(?:(all|info|venture|clubs|marketing|team):)?[0-9]{1,9}$"))
async def archive(query, pool):
    await query.answer()
    role = await authorized(query, pool)
    if not role:
        return
    _, *parts, page_text = query.data.split(":")
    selected = parts[0] if parts else "all"
    page = int(page_text)
    label, streams = ARCHIVE_FILTERS[selected]
    page_size = 10
    rows = await pool.fetch("""
        SELECT id, title, day FROM meetings
        WHERE deleted_at IS NULL AND (NOT confidential OR author_id=$1 OR $2)
          AND ($3::text[] IS NULL OR stream=ANY($3))
          AND (NOT $4 OR partner_id IS NULL)
        ORDER BY day DESC, id DESC LIMIT $5 OFFSET $6
    """, query.from_user.id, role == "admin", streams, selected == "team", page_size + 1, page * page_size)
    choices = [(f"{row['day']:%d.%m.%Y} · {row['title'][:42]}", f"am:{row['id']}:{selected}:{page}")
               for row in rows[:page_size]]
    if page:
        choices.append(("← Предыдущая", f"archive:{selected}:{page - 1}"))
    if len(rows) > page_size:
        choices.append(("Следующая →", f"archive:{selected}:{page + 1}"))
    choices.extend((("🔎 Найти встречу", "search"), ("🔽 Фильтры", "archive_filters")))
    title = f"📂 {label} · страница {page + 1}"
    if not rows:
        title += "\nНа этой странице встреч нет."
    await show_archive_screen(query.message, title, keyboard(*choices))


@router.callback_query(F.data == "archive_filters")
async def archive_filters(query, pool):
    await query.answer()
    if not await authorized(query, pool):
        return
    await show_archive_screen(query.message, "🔽 Какие встречи показать?", keyboard(
        *[(label, f"archive:{key}:0") for key, (label, _) in ARCHIVE_FILTERS.items()]
    ))


async def show_archive_screen(message, title, markup):
    if message.text is None or not message.from_user or not message.from_user.is_bot:
        await message.answer(title, reply_markup=markup)
        return
    try:
        await message.edit_text(title, reply_markup=markup)
    except TelegramBadRequest as error:
        if "message is not modified" in str(error).lower():
            return
        if "message can't be edited" not in str(error).lower():
            raise
        await message.answer(title, reply_markup=markup)


@router.callback_query(F.data.regexp(r"^(m:[0-9]{1,18}|pm:[0-9]{1,18}:[0-9]{1,18}|am:[0-9]{1,18}:(all|info|venture|clubs|marketing|team):[0-9]{1,9})$"))
async def open_meeting(query, pool):
    await query.answer()
    role = await authorized(query, pool)
    if not role:
        return
    source, raw_id, *context = query.data.split(":")
    meeting_id = int(raw_id)
    choices = []
    if source == "am":
        selected, page = context
        choices.append(("← К списку встреч", f"archive:{selected}:{page}"))
    elif source == "pm":
        choices.append(("← К партнёру", f"partner_card:{context[0]}"))
    row = await pool.fetchrow("""
        SELECT m.title,m.day,m.author_id,m.stream,m.next_step,m.due_on,m.confidential,m.partner_id,
               p.name AS partner_name,a.filename,a.content
        FROM meetings m
        JOIN attachments a ON a.meeting_id=m.id
        LEFT JOIN partners p ON p.id=m.partner_id
        WHERE m.id=$1 AND m.deleted_at IS NULL AND (NOT m.confidential OR m.author_id=$2 OR $3)
        ORDER BY a.id LIMIT 1
    """, meeting_id, query.from_user.id, role == "admin")
    if row:
        if role == "admin" and export_enabled() and not row["confidential"] and row["title"].startswith("[ДЗ3] "):
            choices.append(("В учебный реестр", f"study_export:{meeting_id}"))
        if row["partner_id"] and source != "pm":
            choices.append(("🤝 Партнёр", f"partner_card:{row['partner_id']}"))
        if role == "admin" or row["author_id"] == query.from_user.id:
            choices.append(("✏️ Редактировать", f"editm:{meeting_id}"))
            choices.append(("🗑 Удалить встречу", f"delete:{meeting_id}"))
        details = [row["title"], f"{row['day']:%d.%m.%Y} · {row['stream']}"]
        if row["partner_name"]:
            details.append(f"Партнёр: {row['partner_name']}")
        if row["next_step"]:
            details.append(f"Следующий шаг: {row['next_step']}")
        if row["due_on"]:
            details.append(f"Срок: {row['due_on']:%d.%m.%Y}")
        if row["confidential"]:
            details.append("🔒 Конфиденциально")
        participants = await pool.fetch("""
            SELECT e.display_name, e.role FROM meeting_participants mp
            JOIN employees e ON e.telegram_id=mp.employee_id WHERE mp.meeting_id=$1
            ORDER BY e.display_name,e.telegram_id
        """, meeting_id)
        if participants:
            names = ", ".join(p["display_name"] or ROLE_NAMES[p["role"]] for p in participants)
            details.insert(2, f"Участники: {names[:220]}")
        await query.message.answer_document(BufferedInputFile(row["content"], filename=row["filename"]),
                                            caption="\n".join(details)[:900], reply_markup=keyboard(*choices))
    else:
        await query.message.answer("Встреча недоступна.", reply_markup=keyboard(*choices))



@router.callback_query(F.data.regexp(r"^study_export:[0-9]{1,18}$"))
async def export_study_meeting(query, pool):
    await query.answer()
    if await authorized(query, pool) != "admin" or not export_enabled():
        return
    meeting_id = int(query.data.split(":")[1])
    result = await refresh_study_meeting(pool, meeting_id, create=True)
    if result and result[0] == "invalid":
        await query.message.answer("Нужна учебная встреча [ДЗ3] с партнёром, следующим шагом и сроком.")
        return
    if result is None:
        await query.message.answer("Не удалось подтвердить выгрузку. Повторите попытку. Встреча сохранена в CRM.")
        return
    status, url = result
    message = {"created":"Строка добавлена.", "updated":"Строка обновлена."}.get(status, "Строка уже есть в реестре.")
    await query.message.answer(f"{message} Запись №{meeting_id}.\n{url}")


EDIT_FIELDS = {
    "title": ("Тема", "Введите новую тему встречи, до 200 символов."),
    "day": ("Дата", "Введите дату встречи в формате ДД.ММ.ГГГГ."),
    "partner": ("Партнёр", "Введите часть названия партнёра или его алиас. Чтобы убрать привязку, отправьте «–»."),
    "next_step": ("Следующий шаг", "Введите следующий шаг, до 400 символов. Чтобы очистить шаг и срок, отправьте «–»."),
    "due_on": ("Срок", "Введите срок в формате ДД.ММ.ГГГГ. Чтобы убрать срок, отправьте «–»."),
}


@router.callback_query(F.data.regexp(r"^editm:[0-9]{1,18}(:(title|day|partner|next_step|due_on))?$"))
async def edit_meeting(query, state: FSMContext, pool):
    role = await authorized(query, pool)
    if not role:
        await query.answer()
        return
    _, raw_id, *fields = query.data.split(":")
    meeting_id = int(raw_id)
    title = await pool.fetchval("""
        SELECT title FROM meetings WHERE id=$1 AND deleted_at IS NULL
          AND (author_id=$2 OR $3)
    """, meeting_id, query.from_user.id, role == "admin")
    if title is None:
        await query.answer("Встреча недоступна для редактирования.", show_alert=True)
        return
    await query.answer()
    await state.clear()
    if not fields:
        await query.message.answer(f"Что изменить во встрече «{title}»?", reply_markup=keyboard(
            *[(label, f"editm:{meeting_id}:{key}") for key, (label, _) in EDIT_FIELDS.items()],
            ("К карточке", f"m:{meeting_id}"),
        ))
        return
    field = fields[0]
    await state.set_state(MeetingEdit.value)
    await state.update_data(meeting_id=meeting_id, field=field)
    await query.message.answer(EDIT_FIELDS[field][1], reply_markup=keyboard(
        ("← К полям встречи", f"editm:{meeting_id}")))


@router.message(MeetingEdit.value, F.text)
async def change_meeting_value(message, state: FSMContext, pool):
    role = await authorized(message, pool)
    if not role:
        return
    data = await state.get_data()
    field = data["field"]
    meeting_id = data["meeting_id"]
    value = message.text.strip()
    clear = value in {"-", "–", "—"}
    if field in {"day", "due_on"} and not (field == "due_on" and clear):
        try:
            value = dt.datetime.strptime(value, "%d.%m.%Y").date()
        except ValueError:
            await message.answer(EDIT_FIELDS[field][1])
            return
    if field in {"title", "next_step"} and not 0 < len(value) <= (200 if field == "title" else 400):
        await message.answer(EDIT_FIELDS[field][1])
        return
    if field == "partner" and not clear:
        rows = await pool.fetch("""
            SELECT id,name FROM partners p
            WHERE strpos(name_key,$1)>0 OR EXISTS(
                SELECT 1 FROM partner_aliases a WHERE a.partner_id=p.id AND strpos(a.alias_key,$1)>0
            ) ORDER BY name LIMIT 10
        """, value.casefold())
        await message.answer("Выберите партнёра." if rows else "Партнёр не найден. Уточните название.", reply_markup=keyboard(
            *[(row["name"], f"emp:{meeting_id}:{row['id']}") for row in rows],
            ("← К полям встречи", f"editm:{meeting_id}"),
        ))
        return
    new_value = None if clear and field in {"partner", "next_step", "due_on"} else value
    await store_meeting_edit(message, state, pool, message.from_user.id, role, meeting_id, field, new_value)


@router.callback_query(StateFilter(MeetingEdit.value), F.data.regexp(r"^emp:[0-9]{1,18}:[0-9]{1,18}$"))
async def change_meeting_partner(query, state: FSMContext, pool):
    await query.answer()
    role = await authorized(query, pool)
    if not role:
        return
    _, meeting_id, partner_id = query.data.split(":")
    data = await state.get_data()
    if data.get("field") != "partner" or data.get("meeting_id") != int(meeting_id):
        return
    await store_meeting_edit(query.message, state, pool, query.from_user.id, role,
                             int(meeting_id), "partner", int(partner_id))


async def store_meeting_edit(message, state, pool, user_id, role, meeting_id, field, value):
    updates = {
        "title": "title=$4",
        "day": "day=$4",
        "partner": "partner_id=$4, stream=COALESCE((SELECT stream FROM partners WHERE id=$4), stream)",
        "next_step": "next_step=$4::text, due_on=CASE WHEN $4::text IS NULL THEN NULL ELSE due_on END, "
                     "reminded_at=CASE WHEN next_step IS DISTINCT FROM $4::text THEN NULL ELSE reminded_at END, "
                     "completed_at=CASE WHEN next_step IS DISTINCT FROM $4::text THEN NULL ELSE completed_at END",
        "due_on": "due_on=$4::date, reminded_at=CASE WHEN due_on IS DISTINCT FROM $4::date THEN NULL ELSE reminded_at END",
    }
    async with pool.acquire() as conn, conn.transaction():
        old = await conn.fetchrow("""
            SELECT partner_id, next_step FROM meetings
            WHERE id=$1 AND deleted_at IS NULL AND (author_id=$2 OR $3) FOR UPDATE
        """, meeting_id, user_id, role == "admin")
        if old is None:
            await state.clear()
            await message.answer("Встреча недоступна для редактирования.", reply_markup=keyboard())
            return
        if field == "due_on" and value is not None and not old["next_step"]:
            await message.answer("Сначала укажите следующий шаг.", reply_markup=keyboard(
                ("Указать следующий шаг", f"editm:{meeting_id}:next_step"),
                ("← К полям встречи", f"editm:{meeting_id}")))
            return
        ids = []
        if field in {"day", "partner"}:
            ids = sorted({item for item in (old["partner_id"], value if field == "partner" else None) if item is not None})
            if ids:
                await conn.fetch("SELECT id FROM partners WHERE id=ANY($1::bigint[]) ORDER BY id FOR NO KEY UPDATE", ids)
        await conn.execute(f"""
            UPDATE meetings SET {updates[field]}
            WHERE id=$1 AND deleted_at IS NULL AND (author_id=$2 OR $3)
        """, meeting_id, user_id, role == "admin", value)
        if ids:
            await conn.execute("""
                UPDATE partners p SET last_contact_at=(
                    SELECT max(day) FROM meetings WHERE partner_id=p.id AND deleted_at IS NULL
                ) WHERE p.id=ANY($1::bigint[])
            """, ids)
    await state.clear()
    await message.answer("Изменение сохранено.", reply_markup=keyboard(
        ("Открыть встречу", f"m:{meeting_id}"), ("✏️ Изменить ещё", f"editm:{meeting_id}")))


@router.callback_query(F.data.regexp(r"^delete:[0-9]{1,18}$"))
async def confirm_delete(query, pool):
    role = await authorized(query, pool)
    if not role:
        await query.answer()
        return
    meeting_id = int(query.data.split(":")[1])
    title = await pool.fetchval("""
        SELECT title FROM meetings WHERE id=$1 AND deleted_at IS NULL
          AND (author_id=$2 OR $3)
    """, meeting_id, query.from_user.id, role == "admin")
    if title is None:
        await query.answer("Встреча недоступна для удаления.", show_alert=True)
        return
    await query.answer()
    await query.message.answer(f"Удалить встречу «{title}» из архива?", reply_markup=keyboard(
        ("🗑 Подтвердить удаление", f"remove:{meeting_id}"), ("Отмена", "home")))


@router.callback_query(F.data.regexp(r"^remove:[0-9]{1,18}$"))
async def delete_meeting(query, pool):
    role = await authorized(query, pool)
    if not role:
        await query.answer()
        return
    meeting_id = int(query.data.split(":")[1])
    row = await pool.fetchrow("""
        UPDATE meetings SET deleted_at=now()
        WHERE id=$1 AND deleted_at IS NULL AND (author_id=$2 OR $3)
        RETURNING id
    """, meeting_id, query.from_user.id, role == "admin")
    await query.answer()
    await query.message.edit_text(
        "Встреча удалена из архива." if row else "Встреча недоступна или уже удалена.",
        reply_markup=keyboard())


async def seed_onboarding_materials(pool, admin, directory):
    if not directory.is_dir():
        return
    for file in sorted(directory.iterdir()):
        if file.suffix.lower() not in {".pdf", ".docx"} or not file.is_file() or file.stat().st_size > LIMIT:
            continue
        content = file.read_bytes()
        message_id = -int.from_bytes(sha256(content).digest()[:7], "big") - 1
        async with pool.acquire() as conn, conn.transaction():
            existing = await conn.fetchval("SELECT id FROM team_materials WHERE content=$1 ORDER BY id LIMIT 1", content)
            if existing is not None:
                await conn.execute("UPDATE team_materials SET onboarding=TRUE WHERE id=$1", existing)
            else:
                await conn.execute("""
                    INSERT INTO team_materials(filename,content,uploaded_by,telegram_message_id,onboarding)
                    VALUES($1,$2,$3,$4,TRUE)
                    ON CONFLICT(uploaded_by,telegram_message_id) DO UPDATE SET onboarding=TRUE
                """, file.name, content, admin, message_id)
        print(f"Материал для новых сотрудников: {file.name}", flush=True)


async def main():
    ready = Path("/tmp/crm-ready")
    ready.unlink(missing_ok=True)
    admin = int(os.environ["ADMIN_TELEGRAM_ID"])
    pool = await open_database(admin)
    storage = RedisStorage.from_url(os.environ["REDIS_URL"])
    dispatcher = Dispatcher(storage=storage, events_isolation=storage.create_isolation())
    dispatcher.include_router(engagement_router)
    dispatcher.include_router(community_router)
    dispatcher.include_router(team_social_router)
    dispatcher.include_router(daily_joke_router)
    dispatcher.include_router(team_meetings_router)
    dispatcher.include_router(weekly_tasks_router)
    dispatcher.include_router(router)
    try:
        if legacy := os.getenv("LEGACY_DB"):
            print(f"Перенесено встреч: {await import_legacy(pool, legacy)}", flush=True)
        await seed_onboarding_materials(pool, admin, Path("/legacy/team-materials"))
        async with Bot(os.environ["BOT_TOKEN"]) as bot:
            with suppress(TelegramAPIError):
                await bot.set_my_commands([
                    BotCommand(command="start", description="Главное меню CRM"),
                    BotCommand(command="profile", description="Мой профиль"),
                ], scope=BotCommandScopeAllPrivateChats())
            ready.touch()
            task = asyncio.create_task(reminders(bot, pool, admin))
            notifications = asyncio.create_task(notification_worker(bot, pool))
            study_refresh = asyncio.create_task(study_sheet_worker(pool))
            try:
                await dispatcher.start_polling(bot, pool=pool, admin=admin, close_bot_session=False,
                                               reservation_days=int(os.environ.get("RESERVATION_DAYS", "14")))
            finally:
                task.cancel()
                notifications.cancel()
                study_refresh.cancel()
                await asyncio.gather(task, notifications, study_refresh, return_exceptions=True)
    finally:
        ready.unlink(missing_ok=True)
        await pool.close()


if __name__ == "__main__":
    asyncio.run(main())
