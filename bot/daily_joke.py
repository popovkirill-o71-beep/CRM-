import datetime as dt
from zoneinfo import ZoneInfo

from aiogram import F, Router
from aiogram.enums import ChatType

from bot.weekly_tasks import menu

router = Router(name="daily_joke")
MOSCOW = ZoneInfo("Europe/Moscow")
JOKES = (
    "Поставил задаче срок «вчера». Впервые дедлайн наступил раньше постановки задачи.",
    "Самая короткая встреча: «Могли бы это обсудить письмом?» — «Да».",
    "У списка дел есть удивительное свойство: чем аккуратнее его сортируешь, тем позже начинаешь делать.",
    "Календарь предложил найти свободное окно. Показал субботу. Мы оба сделали вид, что не заметили.",
    "Как понять, что задача большая? Сначала появляется подзадача «понять задачу».",
    "Отложил задачу на завтра. Завтра попросило больше так не делать.",
    "Сегодня план такой: сначала сделать план. Первый пункт уже почти выполнен.",
    "Встреча закончилась вовремя. Команда назначила отдельную встречу, чтобы понять, как это получилось.",
    "У задачи был статус «Почти готово». Через неделю у статуса появился собственный статус.",
    "Попросил календарь оставить время на работу. Он создал встречу «Оставить время на работу».",
    "Список задач сказал: «Выберите приоритет». Я выбрал обед.",
    "Нашёл способ всегда укладываться в дедлайны: теперь записываю, когда успел.",
    "Мой самый надёжный бэкап — коллега, который помнит, что я обещал.",
    "На встрече договорились не плодить чаты. Для контроля создали общий чат.",
    "Утренняя сводка: кофе уже в работе, остальные задачи на рассмотрении.",
)
INTRO = "😄 Шутка дня • пробный выпуск\n\n⏳ Поставил задаче срок «вчера». Впервые дедлайн наступил раньше постановки задачи.\n\nХотите получать новые выпуски? Включите подписку. Без неё это единственное сообщение."


def jokes_menu():
    return menu(("Открыть шутку дня", "joke:open"),
                ("Подписаться", "joke:on"), ("Отписаться", "joke:off"))


async def enqueue_jokes(pool):
    now = dt.datetime.now(MOSCOW)
    day = now.date()
    async with pool.acquire() as conn, conn.transaction():
        launch = await conn.fetchval("""
            INSERT INTO daily_joke_launch(singleton, launched_on)
            VALUES (true,$1) ON CONFLICT DO NOTHING RETURNING launched_on
        """, day)
        if launch:
            await conn.execute("""
                INSERT INTO team_notifications(event_key,recipient,body)
                SELECT 'joke:intro',telegram_id,$1 FROM employees WHERE active
                ON CONFLICT DO NOTHING
            """, INTRO)
        if now.hour < 12:
            return
        launched = await conn.fetchval("SELECT launched_on FROM daily_joke_launch WHERE singleton")
        joke_index = (day - launched).days
        if not 0 < joke_index < len(JOKES):
            return
        await conn.execute("""
            INSERT INTO team_notifications(event_key,recipient,body)
            SELECT $1,e.telegram_id,$2 FROM employees e JOIN daily_joke_subscriptions s
            ON s.employee_id=e.telegram_id WHERE e.active AND s.enabled
            ON CONFLICT DO NOTHING
        """, f"joke:daily:{day.isoformat()}", "😄 Шутка дня\n\n" + JOKES[joke_index])


@router.callback_query(F.message.chat.type == ChatType.PRIVATE, F.data.in_({"joke:open","joke:on","joke:off"}))
async def joke_action(query, pool):
    actor = query.from_user.id
    if not await pool.fetchval("SELECT active FROM employees WHERE telegram_id=$1", actor):
        await query.answer("Доступно участникам команды.", show_alert=True)
        return
    await query.answer()
    day = dt.datetime.now(MOSCOW).date()
    if query.data == "joke:open":
        start = await pool.fetchval("SELECT launched_on FROM daily_joke_launch WHERE singleton")
        index = max(0, (day - start).days) if start else 0
        await pool.execute("""
            INSERT INTO daily_joke_views(viewed_on,employee_id) VALUES($1,$2) ON CONFLICT DO NOTHING
        """, day, actor)
        text = "😄 Шутка дня\n\n" + JOKES[index % len(JOKES)]
    else:
        enabled = query.data == "joke:on"
        await pool.execute("""
            INSERT INTO daily_joke_subscriptions(employee_id,enabled) VALUES($1,$2)
            ON CONFLICT (employee_id) DO UPDATE SET enabled=EXCLUDED.enabled
        """, actor, enabled)
        text = ("Подписка включена. Следующий выпуск придёт в 12:00 МСК."
                if enabled else "Подписка отключена. Шутку дня можно открыть в меню.")
    await query.message.answer(text, reply_markup=jokes_menu())


@router.callback_query(F.message.chat.type == ChatType.PRIVATE, F.data == "joke:stats")
async def joke_stats(query, pool):
    await query.answer()
    if not await pool.fetchval("SELECT active AND role='admin' FROM employees WHERE telegram_id=$1", query.from_user.id):
        return
    counts = await pool.fetchrow("""
        SELECT (SELECT count(*) FROM daily_joke_views WHERE viewed_on >= $1::date - 6) AS opens,
               (SELECT count(DISTINCT employee_id) FROM daily_joke_views WHERE viewed_on >= $1::date - 6) AS people,
               (SELECT count(*) FROM daily_joke_subscriptions s JOIN employees e ON e.telegram_id=s.employee_id
                WHERE s.enabled AND e.active) AS subscribers
    """, dt.datetime.now(MOSCOW).date())
    await query.message.answer(f"Шутка дня · последние 7 дней\nОткрытий по дням: {counts['opens']}\n"
                               f"Уникальных читателей: {counts['people']}\nПодписчиков сейчас: {counts['subscribers']}")
