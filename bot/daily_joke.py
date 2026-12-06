import datetime as dt
import os

from aiogram.types import LinkPreviewOptions
from zoneinfo import ZoneInfo

from aiogram import F, Router
from aiogram.enums import ChatType

from bot.weekly_tasks import menu

router = Router(name="daily_joke")
MOSCOW = ZoneInfo("Europe/Moscow")
JOKES = (
    "На собеседовании в стартапе кандидату дают пазл, собранный наполовину. Один достраивает картинку — его берут в разработку. Второй находит две лишние детали — в тестирование. Третий разбирает всё и просит оригинал картинки — в аналитику. Четвёртый фотографирует незаконченное и отправляет инвесторам с подписью «Запустили первую версию». Его сделали руководителем проекта.\n\nПо мотивам: https://www.anekdot.ru/id/960230/",
    "В бухгалтерии завис сервер.\n— Мы потеряли все документы?\n— Только сегодняшние. Ночью как обычно сделалась копия, восстановим состояние на вчерашний вечер.\nБухгалтер подумала:\n— Отлично. Тогда сегодня отпустите всех пораньше, а завтра восстановите уже сегодняшнее.\nАдмин впервые пожалел, что назвал резервное копирование машиной времени.\n\nПо мотивам истории Вадима Александровича: https://www.anekdot.ru/special/intel0711.html",
    "В пожарную часть пришёл новичок. Через неделю его спрашивают, как устроился.\n— Отлично! Коллеги дружные, форма красивая, кормят нормально. Уже подумал, что нашёл работу мечты.\n— А минусы?\n— Только один. Как на работу вызывают, так сразу хочется уволиться.\n\nПо мотивам: https://www.anekdot.ru/an/an0003/jfx000319%3B100.html",
    "На защите проекта:\n— Почему у вашей команды один слайд вместо двадцати?\n— После первой репетиции мы убрали всё лишнее.\n— А что осталось?\n— Вопросы.\n— Показывайте.\nНа слайде: «Кто должен был сделать презентацию?»",
    "Один студент пишет в командный чат: «Ребята, кто-нибудь может заменить меня на паре по тайм-менеджменту?»\nДругой отвечает: «Почему сам не идёшь?»\n«Поставил её на то же время, что и консультацию по организации работы. Обе обязательные. Теперь ищу третью — по делегированию».",
    "Руководитель открывает встречу:\n— Сегодня обсуждаем, как сократить количество встреч. Я подготовил повестку на час.\nНовичок поднимает руку:\n— Можно я отвечу одним сообщением?\nВсе замолчали. Наконец руководитель кивнул:\n— Хорошая идея. Запланируем на следующую неделю отдельный пилот.",
    "В офисе поменяли пароль от Wi-Fi на «СпроситеУАдминистратора». Через неделю администратор повесил записку: «Пароль написан на стене». Теперь к нему приходят уточнять, на какой.\nВ пятницу он поменял пароль на «НаСтене». К понедельнику распечатали карту офиса.",
)
INTRO = "😄 Шутка дня • пробный выпуск\n\n⏳ Поставил задаче срок «вчера». Впервые дедлайн наступил раньше постановки задачи.\n\nХотите получать новые выпуски? Включите подписку. Без неё это единственное сообщение."


def jokes_menu():
    return menu(("Открыть шутку дня", "joke:open"),
                ("Подписаться", "joke:on"), ("Отписаться", "joke:off"), ("Фото дня", "photo:home"))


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
        if now.hour < 9:
            return
        launched = await conn.fetchval("SELECT launched_on FROM daily_joke_launch WHERE singleton")
        joke_index = (day - launched).days
        if not 0 < joke_index <= len(JOKES):
            return
        await conn.execute("""
            INSERT INTO team_notifications(event_key,recipient,body)
            SELECT $1,e.telegram_id,$2 FROM employees e LEFT JOIN daily_joke_subscriptions s
            ON s.employee_id=e.telegram_id WHERE e.active AND COALESCE(s.enabled,true)
            ON CONFLICT DO NOTHING
        """, f"joke:daily:{day.isoformat()}", "😄 Шутка дня\n\n" + JOKES[joke_index - 1])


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
        text = "😄 Шутка дня\n\n" + JOKES[max(0, index - 1) % len(JOKES)]
    else:
        enabled = query.data == "joke:on"
        await pool.execute("""
            INSERT INTO daily_joke_subscriptions(employee_id,enabled) VALUES($1,$2)
            ON CONFLICT (employee_id) DO UPDATE SET enabled=EXCLUDED.enabled
        """, actor, enabled)
        text = ("Подписка включена. Выпуски приходят в 09:00 МСК."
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
               (SELECT count(*) FROM employees e LEFT JOIN daily_joke_subscriptions s ON e.telegram_id=s.employee_id
                WHERE COALESCE(s.enabled,true) AND e.active) AS subscribers
    """, dt.datetime.now(MOSCOW).date())
    await query.message.answer(f"Шутка дня · последние 7 дней\nОткрытий по дням: {counts['opens']}\n"
                               f"Уникальных читателей: {counts['people']}\nПодписчиков сейчас: {counts['subscribers']}")


async def send_discussion_joke(bot,pool,now):
    group=os.getenv("CRM_JOKE_DISCUSSION_ID")
    if not group or not 9 <= now.hour < 12:
        return
    day=now.date()
    async with pool.acquire() as conn, conn.transaction():
        start=await conn.fetchval("SELECT launched_on FROM daily_joke_launch WHERE singleton")
        index=(day-start).days-1 if start else -1
        if not 0 <= index < len(JOKES):
            return
        inserted=await conn.fetchval("""
            INSERT INTO team_social_runs(event_key) VALUES($1) ON CONFLICT DO NOTHING
            RETURNING event_key
        """,f"discussion:joke:{day}")
        if inserted:
            await bot.send_message(int(group),"😄 Шутка дня\n\n"+JOKES[index],
                                   link_preview_options=LinkPreviewOptions(is_disabled=True))
