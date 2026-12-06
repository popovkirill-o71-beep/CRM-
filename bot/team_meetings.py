"""Team meeting polls, scheduling, and notifications."""
import asyncio
import logging
from datetime import datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

from aiogram import F, Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter, TelegramAPIError
from aiogram.fsm.state import State, StatesGroup

from bot.weekly_tasks import menu
from bot.daily_joke import enqueue_jokes, jokes_menu, send_discussion_joke
from bot.team_social import coffee_menu, enqueue_social
from bot.community import draw_community_coffee
from bot.engagement import enqueue_engagement, engagement_notice_menu

router = Router(name="team_meetings")
MOSCOW = ZoneInfo("Europe/Moscow")
WEEKDAYS = ("понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье")
log = logging.getLogger(__name__)


class MeetingInput(StatesGroup):
    title = State()
    slots = State()
    recurrence = State()


async def role(pool, who):
    return await pool.fetchval("SELECT role FROM employees WHERE active AND telegram_id=$1", who)


def when(instant):
    return instant.astimezone(MOSCOW).strftime("%d.%m.%Y %H:%M") + " МСК"


async def notify(conn, key, audience, body):
    await conn.execute("""
        INSERT INTO team_notifications(event_key,recipient,body)
        SELECT $1,telegram_id,$3 FROM employees WHERE active AND ($2='team' OR role IN ('admin','lead'))
        ON CONFLICT DO NOTHING
    """, key, audience, body)


@router.callback_query(F.message.chat.type == ChatType.PRIVATE, F.data == "tm:home")
async def meetings_home(query, pool):
    await query.answer()
    actor_role = await role(pool, query.from_user.id)
    if not actor_role:
        return
    rows = await pool.fetch("""
        SELECT id,title,audience,starts_at,weekday,local_time FROM team_meetings
        WHERE (audience='team' OR $1 IN ('admin','lead'))
          AND (starts_at>=now() OR weekday IS NOT NULL OR
              (starts_at IS NULL AND EXISTS (
                  SELECT 1 FROM team_meeting_slots WHERE meeting_id=team_meetings.id AND starts_at>now()
              )))
        ORDER BY (weekday IS NULL), COALESCE(starts_at,now()), id LIMIT 20
    """, actor_role)
    choices = [(row["title"][:46], f"tm:view:{row['id']}") for row in rows]
    if actor_role in {"admin", "lead"}:
        choices.append(("Запланировать общую встречу", "tm:new"))
    await query.message.answer("Общие встречи" if rows else "Нет запланированных встреч и открытых опросов.",
                               reply_markup=menu(*choices, ("Главное меню", "home")))


@router.callback_query(F.message.chat.type == ChatType.PRIVATE, F.data == "tm:new")
async def new_meeting(query, state, pool):
    await query.answer()
    if await role(pool, query.from_user.id) not in {"admin", "lead"}:
        return
    await state.clear()
    await state.set_state(MeetingInput.title)
    await query.message.answer("Введите тему общей встречи до 120 символов.",
                               reply_markup=menu(("Отмена", "tm:cancel")))


@router.message(MeetingInput.title, F.chat.type == ChatType.PRIVATE, F.text)
async def meeting_title(message, state, pool):
    if await role(pool, message.from_user.id) not in {"admin", "lead"}:
        await state.clear()
        return
    title = message.text.strip()
    if not title or len(title) > 120:
        await message.answer("Введите тему от 1 до 120 символов.")
        return
    await state.set_data({"title": title})
    await state.set_state(MeetingInput.slots)
    await message.answer("Отправьте время по Москве в формате ДД.ММ.ГГГГ ЧЧ:ММ. Одна строка назначает встречу, 2–5 строк создают опрос.",
                         reply_markup=menu(("Отмена", "tm:cancel")))


@router.message(MeetingInput.slots, F.chat.type == ChatType.PRIVATE, F.text)
async def meeting_slots(message, state, pool):
    lines = [line.strip() for line in message.text.splitlines() if line.strip()]
    try:
        times = sorted({datetime.strptime(line, "%d.%m.%Y %H:%M").replace(tzinfo=MOSCOW) for line in lines})
        if not 1 <= len(lines) <= 5 or len(times) != len(lines) or times[0] <= datetime.now(MOSCOW):
            raise ValueError
    except ValueError:
        await message.answer("Нужны 1–5 разных будущих дат в формате ДД.ММ.ГГГГ ЧЧ:ММ.")
        return
    title = (await state.get_data())["title"]
    async with pool.acquire() as conn, conn.transaction():
        if await role(conn, message.from_user.id) not in {"admin", "lead"}:
            await state.clear()
            return
        meeting_id = await conn.fetchval("""
            INSERT INTO team_meetings(title,organizer,audience,starts_at)
            VALUES($1,$2,'team',$3) RETURNING id
        """, title, message.from_user.id, times[0] if len(times)==1 else None)
        await conn.executemany("INSERT INTO team_meeting_slots(meeting_id,starts_at) VALUES($1,$2)",
                               [(meeting_id, instant) for instant in times])
        text = (f"Назначена общая встреча «{title}» • {when(times[0])}." if len(times)==1 else
                f"Открыт опрос о времени встречи «{title}». Можете выбрать несколько вариантов.")
        await notify(conn, f"meeting:{meeting_id}:created", "team", text + "\nОткройте раздел «Общие встречи».")
    await state.clear()
    await message.answer(text, reply_markup=menu(("Открыть встречу", f"tm:view:{meeting_id}")))


async def visible(pool, who, meeting_id):
    return await pool.fetchrow("""
        SELECT m.*, e.role AS actor_role FROM team_meetings m CROSS JOIN employees e
        WHERE m.id=$2 AND e.telegram_id=$1 AND e.active AND
              (m.audience='team' OR e.role IN ('admin','lead'))
    """, who, meeting_id)


async def render(message, pool, who, meeting_id):
    row = await visible(pool, who, meeting_id)
    if not row:
        await message.answer("Встреча недоступна.")
        return
    choices = []
    if row["weekday"] is not None:
        summary = f"Каждую неделю: {WEEKDAYS[row['weekday']]}, {row['local_time']:%H:%M} МСК. Напоминание за час."
        if row["actor_role"] == "admin":
            choices.append(("Изменить расписание", f"tm:rec:{meeting_id}"))
    elif row["starts_at"]:
        summary = "Назначена: " + when(row["starts_at"])
    else:
        slots = await pool.fetch("""
            SELECT s.id,s.starts_at,count(v.employee_id) AS votes,
                   bool_or(v.employee_id=$2) AS selected
            FROM team_meeting_slots s LEFT JOIN team_meeting_votes v ON v.slot_id=s.id
            WHERE s.meeting_id=$1 AND s.starts_at>now()
            GROUP BY s.id ORDER BY s.starts_at
        """, meeting_id, who)
        summary = "Отметьте время, когда вам удобно. Повторное нажатие снимает отметку."
        for slot in slots:
            label = ("✓ " if slot["selected"] else "") + when(slot["starts_at"]) + f" • {slot['votes']}"
            choices.append((label, f"tm:vote:{slot['id']}"))
            if row["actor_role"] == "admin" or (row["actor_role"] == "lead" and row["organizer"] == who):
                choices.append(("Назначить " + when(slot["starts_at"]), f"tm:pick:{slot['id']}"))
    await message.answer(row["title"] + "\n" + summary, reply_markup=menu(*choices, ("Общие встречи", "tm:home")))


@router.callback_query(F.message.chat.type == ChatType.PRIVATE, F.data.regexp(r"^tm:view:\d{1,18}$"))
async def view_meeting(query, pool):
    await query.answer()
    await render(query.message, pool, query.from_user.id, int(query.data.rsplit(":",1)[1]))


@router.callback_query(F.message.chat.type == ChatType.PRIVATE, F.data.regexp(r"^tm:(vote|pick):\d{1,18}$"))
async def select_slot(query, pool):
    await query.answer()
    _, action, raw_id = query.data.split(":")
    actor = query.from_user.id
    async with pool.acquire() as conn, conn.transaction():
        row = await conn.fetchrow("""
            SELECT m.*,e.role AS actor_role,s.starts_at AS slot_start
            FROM team_meeting_slots s JOIN team_meetings m ON m.id=s.meeting_id
            CROSS JOIN employees e
            WHERE s.id=$2 AND e.telegram_id=$1 AND e.active
              AND m.audience='team' AND m.starts_at IS NULL AND s.starts_at>now()
            FOR UPDATE OF m
        """, actor, int(raw_id))
        if not row:
            await query.message.answer("Опрос закрыт или вариант уже недоступен.")
            return
        if action == "vote":
            removed = await conn.fetchval("DELETE FROM team_meeting_votes WHERE slot_id=$1 AND employee_id=$2 RETURNING slot_id",
                                          int(raw_id), actor)
            if not removed:
                await conn.execute("INSERT INTO team_meeting_votes(slot_id,employee_id) VALUES($1,$2)", int(raw_id), actor)
        elif row["actor_role"] == "admin" or (row["actor_role"] == "lead" and row["organizer"] == actor):
            await conn.execute("UPDATE team_meetings SET starts_at=$2 WHERE id=$1", row["id"], row["slot_start"])
            await notify(conn, f"meeting:{row['id']}:confirmed", "team",
                         f"Выбрано время общей встречи «{row['title']}» • {when(row['slot_start'])}.")
        else:
            await query.message.answer("Назначить время может организатор или администратор.")
            return
    await render(query.message, pool, actor, row["id"])


@router.callback_query(F.message.chat.type == ChatType.PRIVATE, F.data.regexp(r"^tm:rec:\d{1,18}$"))
async def change_recurring(query, state, pool):
    await query.answer()
    if await role(pool, query.from_user.id) != "admin":
        return
    await state.set_data({"meeting_id": int(query.data.rsplit(":",1)[1])})
    await state.set_state(MeetingInput.recurrence)
    await query.message.answer("Укажите день и время по Москве, например: суббота 21:00.",
                               reply_markup=menu(("Отмена", "tm:cancel")))


@router.message(MeetingInput.recurrence, F.chat.type == ChatType.PRIVATE, F.text)
async def save_recurring(message, state, pool):
    try:
        day, clock = message.text.lower().split()
        weekday = WEEKDAYS.index(day)
        local_time = datetime.strptime(clock, "%H:%M").time()
    except ValueError:
        await message.answer("Введите день недели и время в формате ЧЧ:ММ.")
        return
    data = await state.get_data()
    async with pool.acquire() as conn, conn.transaction():
        row = await conn.fetchrow("""
            UPDATE team_meetings m SET weekday=$2,local_time=$3
            FROM employees e WHERE m.id=$1 AND m.weekday IS NOT NULL AND e.telegram_id=$4 AND e.active AND e.role='admin'
            RETURNING m.title,m.audience
        """, data["meeting_id"], weekday, local_time, message.from_user.id)
        if row:
            await conn.execute("DELETE FROM team_notifications WHERE event_key LIKE $1 AND sent_at IS NULL",
                               f"meeting:{data['meeting_id']}:reminder:%")
            await notify(conn, f"schedule:{uuid4().hex}", row["audience"],
                         f"«{row['title']}»: новое расписание — {day}, {clock} МСК.")
    await state.clear()
    await message.answer("Расписание обновлено." if row else "Расписание недоступно.",
                         reply_markup=menu(("Общие встречи", "tm:home")))


@router.callback_query(F.message.chat.type == ChatType.PRIVATE, F.data == "tm:cancel")
async def cancel_meeting(query, state):
    await query.answer()
    if await state.get_state() in {s.state for s in MeetingInput.__all_states__}:
        await state.clear()
    await query.message.answer("Ввод отменён.", reply_markup=menu(("Общие встречи", "tm:home")))


async def notification_worker(bot, pool):
    while True:
        try:
            await enqueue_jokes(pool)
            await enqueue_social(pool)
            now = datetime.now(MOSCOW)
            rows = await pool.fetch("""
                SELECT id,title,audience,starts_at,weekday,local_time FROM team_meetings
                WHERE weekday IS NOT NULL OR starts_at BETWEEN now() AND now() + interval '1 hour'
            """)
            for row in rows:
                start = row["starts_at"]
                if row["weekday"] is not None:
                    day = now.date() + timedelta(days=(row["weekday"] - now.weekday()) % 7)
                    start = datetime.combine(day, row["local_time"], MOSCOW)
                if timedelta() < start - now <= timedelta(hours=1):
                    await notify(pool, f"meeting:{row['id']}:reminder:{int(start.timestamp())}", row["audience"],
                                 f"Напоминание: «{row['title']}» • {when(start)}.")
            pending = await pool.fetch("""
                SELECT n.event_key,n.recipient,n.body,n.photo_file_id FROM team_notifications n
                JOIN employees e ON e.telegram_id=n.recipient AND e.active
                WHERE n.sent_at IS NULL AND n.due_at<=now()
                  AND (n.event_key NOT LIKE 'joke:daily:%' AND n.event_key NOT LIKE 'photo:daily:%' OR (
                      (n.event_key=$1 OR n.event_key LIKE $2) AND NOT EXISTS (
                          SELECT 1 FROM daily_joke_subscriptions s WHERE s.employee_id=n.recipient AND NOT s.enabled)
                  )) ORDER BY n.due_at,n.event_key LIMIT 60
            """, f"joke:daily:{now.date().isoformat()}", f"photo:daily:{now.date().isoformat()}:%")
            for row in pending:
                try:
                    key = row["event_key"]
                    if row["photo_file_id"]:
                        await bot.send_photo(row["recipient"], row["photo_file_id"], caption=row["body"])
                    else:
                        markup = (jokes_menu() if key.startswith("joke:") else coffee_menu() if key.startswith("coffee:")
                                  else engagement_notice_menu(key) if key.startswith("eng:") else None)
                        await bot.send_message(row["recipient"], row["body"], reply_markup=markup)
                except TelegramRetryAfter:
                    break
                except TelegramForbiddenError:
                    log.info("Recipient blocked team bot; notification closed")
                except TelegramAPIError:
                    await pool.execute("""
                        UPDATE team_notifications SET due_at=now() + interval '5 minutes'
                        WHERE event_key=$1 AND recipient=$2
                    """, row["event_key"], row["recipient"])
                    continue
                await pool.execute("UPDATE team_notifications SET sent_at=now() WHERE event_key=$1 AND recipient=$2",
                                   row["event_key"], row["recipient"])
        except Exception:
            log.exception("Team notification worker failed")
        try:
            await draw_community_coffee(bot, pool)
        except Exception:
            log.exception("Community coffee worker failed")
        try:
            await enqueue_engagement(pool, datetime.now(MOSCOW))
        except Exception:
            log.exception("Daily engagement queue failed")
        try:
            await send_discussion_joke(bot, pool, datetime.now(MOSCOW))
        except Exception:
            log.exception("Discussion joke was not sent")
        await asyncio.sleep(30)
