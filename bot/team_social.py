import datetime as dt
from random import SystemRandom

from aiogram import F, Router
from aiogram.enums import ChatType
from aiogram.fsm.state import State, StatesGroup

from bot.daily_joke import JOKES, MOSCOW
from bot.weekly_tasks import menu

router = Router(name="team_social")
randomizer = SystemRandom()
ANNOUNCEMENT = ("☕ Кофе недели в Вышке! Каждую неделю среди записавшихся участников команды "
                "случайно выбирается один победитель. Кирилл угощает его кофе. Участие бесплатное и добровольное. "
                "Итог — в понедельник в 09:00 МСК. Можно выйти до конца недели.")


class PhotoInput(StatesGroup):
    photo = State()


def coffee_menu():
    return menu(("Участвовать", "coffee:join"), ("Выйти из розыгрыша", "coffee:leave"),
                ("Кофе недели", "coffee:open"))


def week_of(day):
    return day - dt.timedelta(days=day.weekday())


async def active(pool, user):
    return bool(await pool.fetchval("SELECT active FROM employees WHERE telegram_id=$1", user))


@router.callback_query(F.message.chat.type == ChatType.PRIVATE, F.data.in_({"coffee:open","coffee:join","coffee:leave"}))
async def coffee_action(query, pool):
    await query.answer()
    user = query.from_user.id
    if not await active(pool, user):
        return
    week = week_of(dt.datetime.now(MOSCOW).date())
    async with pool.acquire() as conn, conn.transaction():
        if query.data == "coffee:join":
            await conn.execute("INSERT INTO coffee_rounds(week_start) VALUES($1) ON CONFLICT DO NOTHING", week)
            await conn.execute("INSERT INTO coffee_entries VALUES($1,$2) ON CONFLICT DO NOTHING", week,user)
        elif query.data == "coffee:leave":
            await conn.execute("DELETE FROM coffee_entries WHERE week_start=$1 AND employee_id=$2", week,user)
        joined = await conn.fetchval("SELECT EXISTS(SELECT 1 FROM coffee_entries WHERE week_start=$1 AND employee_id=$2)",
                                     week,user)
        count = await conn.fetchval("""SELECT count(*) FROM coffee_entries c JOIN employees e ON e.telegram_id=c.employee_id
                                       WHERE c.week_start=$1 AND e.active""", week)
    text = f"{ANNOUNCEMENT}\n\nУчастников: {count}. " + ("Вы участвуете." if joined else "Вы пока не участвуете.")
    await query.message.answer(text, reply_markup=coffee_menu())


@router.callback_query(F.message.chat.type == ChatType.PRIVATE, F.data.in_({"photo:home","photo:add","photo:remove"}))
async def photo_action(query, state, pool):
    await query.answer()
    who=query.from_user.id
    if not await active(pool, who):
        return
    day=dt.datetime.now(MOSCOW).date()
    await state.clear()
    keys = menu(("Предложить фото", "photo:add"), ("Убрать моё фото за сегодня", "photo:remove"),
                ("Шутка дня", "joke:open"))
    if query.data == "photo:add":
        await state.set_state(PhotoInput.photo)
        await query.message.answer("Отправьте одно фото. Отправка означает согласие показать это фото подписчикам "
                                   "«Шутки дня» завтра после 09:00 МСК. Если на фото есть другие люди, "
                                   "сначала получите их согласие. До конца дня фото можно убрать.",
                                   reply_markup=menu(("Отмена", "photo:home")))
    elif query.data == "photo:remove":
        await pool.execute("DELETE FROM photo_of_day WHERE photo_day=$1 AND employee_id=$2", day,who)
        await query.message.answer("Ваше фото за сегодня убрано из будущего выпуска.", reply_markup=keys)
    else:
        await query.message.answer("Одно фото от участника за день. Фото попадают в следующий выпуск шутки дня в случайном порядке.",
                                   reply_markup=keys)


@router.message(PhotoInput.photo, F.chat.type == ChatType.PRIVATE, F.photo)
async def photo_received(message, state, pool):
    who=message.from_user.id
    if not await active(pool, who):
        await state.clear()
        return
    await pool.execute("""
        INSERT INTO photo_of_day(photo_day,employee_id,file_id) VALUES($1,$2,$3)
        ON CONFLICT(photo_day,employee_id) DO UPDATE SET file_id=EXCLUDED.file_id
    """, dt.datetime.now(MOSCOW).date(),who,message.photo[-1].file_id)
    await state.clear()
    await message.answer("Фото добавлено в очередь на следующий выпуск.",
                         reply_markup=menu(("Убрать моё фото за сегодня","photo:remove")))


async def enqueue_social(pool):
    now=dt.datetime.now(MOSCOW)
    if now.hour < 9:
        return
    day=now.date()
    async with pool.acquire() as conn, conn.transaction():
        intro = await conn.fetchval("""
            INSERT INTO team_social_runs(event_key)
            SELECT 'coffee:intro' WHERE EXISTS (
                SELECT 1 FROM team_social_runs WHERE event_key='coffee:configured'
                AND (created_at AT TIME ZONE 'Europe/Moscow')::date +
                    CASE WHEN (created_at AT TIME ZONE 'Europe/Moscow')::time >= time '09:00' THEN 1 ELSE 0 END <= $1
            )
            ON CONFLICT DO NOTHING RETURNING event_key
        """,day)
        if intro:
            await conn.execute("""
                INSERT INTO team_notifications(event_key,recipient,body)
                SELECT 'coffee:intro',telegram_id,$1 FROM employees WHERE active
                ON CONFLICT DO NOTHING
            """,ANNOUNCEMENT)
        week=week_of(day)
        rounds=await conn.fetch("""
            SELECT week_start FROM coffee_rounds WHERE week_start<$1 AND drawn_at IS NULL FOR UPDATE
        """,week)
        for draw in rounds:
            period=draw["week_start"]
            entries=await conn.fetch("""
                SELECT e.telegram_id,e.display_name FROM coffee_entries c
                JOIN employees e ON e.telegram_id=c.employee_id
                WHERE c.week_start=$1 AND e.active
            """,period)
            winner=randomizer.choice(entries) if entries else None
            await conn.execute("UPDATE coffee_rounds SET drawn_at=now(),winner=$2 WHERE week_start=$1",
                               period,winner["telegram_id"] if winner else None)
            if winner:
                await conn.execute("""
                    INSERT INTO team_notifications(event_key,recipient,body)
                    SELECT $1,e.telegram_id,$2 FROM employees e
                    WHERE e.active AND (e.role='admin' OR EXISTS (
                        SELECT FROM coffee_entries c WHERE c.employee_id=e.telegram_id AND c.week_start=$3
                    )) ON CONFLICT DO NOTHING
                """,f"coffee:draw:{period}",f"☕ Победитель «Кофе недели»: {winner['display_name']}. Напишите Кириллу, чтобы договориться о кофе в Вышке.",period)
        launched=await conn.fetchval("SELECT launched_on FROM daily_joke_launch WHERE singleton")
        if launched is None or not 0 < (day-launched).days <= len(JOKES):
            return
        photo_launch=await conn.fetchval("""
            INSERT INTO team_social_runs(event_key) VALUES($1) ON CONFLICT DO NOTHING RETURNING event_key
        """, f"photos:{day}")
        if not photo_launch:
            return
        photos=list(await conn.fetch("""
            SELECT p.file_id FROM photo_of_day p JOIN employees e ON e.telegram_id=p.employee_id
            WHERE p.photo_day=$1 AND e.active
        """, day-dt.timedelta(days=1)))
        randomizer.shuffle(photos)
        for i, photo in enumerate(photos,1):
            await conn.execute("""
                INSERT INTO team_notifications(event_key,recipient,body,photo_file_id,due_at)
                SELECT $1,e.telegram_id,$2,$3,now()+$4*interval '1 millisecond'
                FROM employees e LEFT JOIN daily_joke_subscriptions s ON s.employee_id=e.telegram_id
                WHERE e.active AND COALESCE(s.enabled,true) ON CONFLICT DO NOTHING
            """,f"photo:daily:{day}:{i:03}",f"📸 Фото дня • {i}/{len(photos)}",photo["file_id"],i)
