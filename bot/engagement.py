"""Daily team activity, partner follow-ups, and editorial suggestions."""
import datetime as dt

from aiogram import F, Router
from aiogram.enums import ChatType
from aiogram.fsm.state import State, StatesGroup

from bot.daily_joke import MOSCOW
from bot.weekly_tasks import menu, monday

router = Router(name="team_engagement")


class EngagementInput(StatesGroup):
    text = State()
    waiting = State()


async def employee(pool, who):
    return await pool.fetchrow("SELECT role,stream FROM employees WHERE telegram_id=$1 AND active",who)


async def collaborator(pool, who):
    return await pool.fetchval("SELECT approved FROM community_collaborators WHERE telegram_id=$1",who)


def today():
    return dt.datetime.now(MOSCOW).date()


def bounds(day):
    start = dt.datetime.combine(day, dt.time(), MOSCOW)
    return start, start + dt.timedelta(days=1)


def team_menu():
    return menu(("Поделиться результатом","eng:new:result"),("Что сделала команда","eng:summary:0"),
                ("Спасибо коллеге","eng:new:thanks"),("Вопрос к встрече тимлидов","eng:new:agenda"),
                ("Повестка тимлидов","eng:agenda"),("Новости HSE Fest","eng:hse"),
                ("Предложить шутку","eng:new:joke"),("Главное меню","home"))


@router.callback_query(F.message.chat.type == ChatType.PRIVATE, F.data == "eng:home")
async def engagement_home(query,pool):
    await query.answer()
    if await employee(pool,query.from_user.id):
        await query.message.answer("Команда · результаты и обсуждения",reply_markup=team_menu())


@router.callback_query(F.message.chat.type == ChatType.PRIVATE, F.data == "eng:today")
async def today_view(query,pool):
    await query.answer()
    who=query.from_user.id
    person=await employee(pool,who)
    if not person:
        return
    tasks=await pool.fetch("""
        SELECT id,description FROM weekly_tasks
        WHERE employee_id=$1 AND week_start=$2 AND NOT done AND skipped_reason IS NULL ORDER BY id LIMIT 6
    """,who,monday(0))
    steps=await pool.fetch("""
        SELECT id,next_step,due_on,waiting_until FROM meetings
        WHERE author_id=$1 AND deleted_at IS NULL AND completed_at IS NULL
          AND NULLIF(btrim(next_step),'') IS NOT NULL
        ORDER BY COALESCE(waiting_until,due_on) NULLS LAST,id LIMIT 8
    """,who)
    upcoming=await pool.fetch("""
        SELECT title,starts_at,weekday,local_time FROM team_meetings
        WHERE (starts_at>now() OR weekday IS NOT NULL) AND (audience='team' OR $1 IN ('admin','lead'))
        ORDER BY starts_at NULLS LAST LIMIT 6
    """,person["role"])
    lines=[f"Сегодня · {today():%d.%m.%Y} МСК", "", "Задачи этой недели"]
    buttons=[]
    for task in tasks:
        lines.append("• "+task["description"][:115])
        buttons.append((task["description"][:45],f"wt:item:{task['id']}"))
    if not tasks:
        lines.append("Открытых задач нет.")
    lines.extend(("","Следующие шаги"))
    for step in steps:
        due=step["due_on"]
        waiting=step["waiting_until"]
        status=(f"жду ответа до {waiting:%d.%m}" if waiting and waiting>today()
                else f"пора связаться · {waiting:%d.%m}" if waiting
                else "просрочено" if due and due<today()
                else f"срок {due:%d.%m}" if due else "без срока")
        lines.append(f"• {step['next_step'][:100]} · {status}")
        buttons.append((step["next_step"][:45],f"task:{step['id']}"))
    if not steps:
        lines.append("Открытых шагов нет.")
    lines.extend(("","Ближайшие встречи"))
    occurrences=[]
    now=dt.datetime.now(MOSCOW)
    for event in upcoming:
        instant=event["starts_at"]
        if instant is None:
            day=now.date()+dt.timedelta(days=(event["weekday"]-now.weekday())%7)
            instant=dt.datetime.combine(day,event["local_time"],MOSCOW)
            if instant<=now:
                instant+=dt.timedelta(days=7)
        occurrences.append((instant,event["title"]))
    lines.extend(f"• {name[:100]} · {instant.astimezone(MOSCOW):%d.%m %H:%M} МСК"
                 for instant,name in sorted(occurrences)[:3])
    if not occurrences:
        lines.append("Нет назначенных встреч.")
    buttons.extend((("Поделиться результатом","eng:new:result"),("Мои задачи","my_steps:0"),("Главное меню","home")))
    await query.message.answer("\n".join(lines),reply_markup=menu(*buttons))


@router.callback_query(F.message.chat.type == ChatType.PRIVATE,F.data.in_({"eng:summary:0","eng:summary:1"}))
async def team_summary(query,pool):
    await query.answer()
    if not await employee(pool,query.from_user.id):
        return
    day=today()-dt.timedelta(days=int(query.data[-1]))
    start,end=bounds(day)
    numbers=await pool.fetchrow("""
        SELECT
          (SELECT count(*) FROM meetings WHERE NOT confidential AND deleted_at IS NULL
            AND created_at >= $1 AND created_at < $2) AS meetings,
          (SELECT count(*) FROM weekly_tasks WHERE completed_at >= $1 AND completed_at < $2) AS tasks,
          (SELECT count(*) FROM meetings WHERE NOT confidential AND deleted_at IS NULL
            AND completed_at >= $1 AND completed_at < $2) AS steps
    """,start,end)
    entries=await pool.fetch("""
        SELECT u.kind,u.body,e.display_name FROM team_updates u JOIN employees e ON e.telegram_id=u.author_id
        WHERE u.kind IN ('result','thanks') AND u.created_at >= $1 AND u.created_at < $2
        ORDER BY u.created_at DESC LIMIT 10
    """,start,end)
    lines=[f"Что сделала команда · {day:%d.%m.%Y}",
           f"Записали встреч: {numbers['meetings']} · Закрыли недельных задач: {numbers['tasks']} · Закрыли шагов: {numbers['steps']}"]
    lines.extend(f"{'Спасибо' if row['kind']=='thanks' else 'Результат'} · {row['display_name']}: {row['body'][:260]}"
                 for row in entries)
    if not entries:
        lines.append("Пока нет опубликованных результатов и благодарностей.")
    await query.message.answer("\n".join(lines),reply_markup=menu(
        ("Сегодня","eng:summary:0"),("Вчера","eng:summary:1"),("Поделиться результатом","eng:new:result"),
        ("Команда","eng:home")))


PROMPTS={
    "result":"Что получилось сегодня? Отправьте короткий результат. Его увидит команда.",
    "thanks":"Назовите коллегу и конкретную помощь, за которую хотите поблагодарить. Текст увидит команда.",
    "agenda":"Какой вопрос стоит обсудить на встрече тимлидов? Его увидят руководители вашего направления и администраторы.",
    "joke":"Пришлите шутку для следующей подборки. Администраторы увидят предложение в редакции.",
    "hse":"Пришлите новость HSE Fest: что произошло, когда, и при необходимости ссылку. Администратор проверит черновик до публикации.",
    "intro":"Напишите о себе: как к вам обращаться, что вы делаете в команде и один интересный факт. Это черновик для канала. Редактор сначала увидит текст."
}


@router.callback_query(F.message.chat.type == ChatType.PRIVATE,
                       F.data.regexp(r"^eng:new:(result|thanks|agenda|joke|hse|intro)$"))
async def start_update(query,state,pool):
    await query.answer()
    kind=query.data.rsplit(":",1)[1]
    who=query.from_user.id
    person=await employee(pool,who)
    if not person and not (kind in {"hse","intro"} and await collaborator(pool,who)):
        return
    await state.clear()
    await state.set_data({"kind":kind})
    await state.set_state(EngagementInput.text)
    await query.message.answer(PROMPTS[kind],reply_markup=menu(("Отмена","eng:cancel")))


@router.message(EngagementInput.text,F.chat.type == ChatType.PRIVATE,F.text)
async def save_update(message,state,pool):
    kind=(await state.get_data())["kind"]
    who=message.from_user.id
    person=await employee(pool,who)
    if not person and not (kind in {"hse","intro"} and await collaborator(pool,who)):
        await state.clear()
        return
    value=message.text.strip()
    limit=1000 if kind in {"hse","intro"} else 600
    if not 5<=len(value)<=limit or value.startswith("/"):
        await message.answer(f"Введите от 5 до {limit} символов.",reply_markup=menu(("Отмена","eng:cancel")))
        return
    if kind in {"hse","intro"}:
        label="HSE Fest" if kind=="hse" else "Знакомство с командой"
        await pool.execute("INSERT INTO community_drafts(author_id,body,editorial_kind) VALUES($1,$2,$3)",
                           who,label+"\n\n"+value,kind)
        result="Черновик отправлен в редакцию."
    else:
        await pool.execute("INSERT INTO team_updates(author_id,kind,body,stream) VALUES($1,$2,$3,$4)",
                           who,kind,value,person["stream"])
        result="Сохранено."
    await state.clear()
    await message.answer(result,reply_markup=menu(("Команда","eng:home"),("О команде и канале","community:home")))


@router.callback_query(F.message.chat.type == ChatType.PRIVATE,F.data == "eng:hse")
async def hse_news(query,pool):
    await query.answer()
    if not await employee(pool,query.from_user.id):
        return
    rows=await pool.fetch("""
        SELECT body FROM community_drafts WHERE editorial_kind='hse' AND approved_at IS NOT NULL
          AND rejected_at IS NULL ORDER BY approved_at DESC LIMIT 3
    """)
    text="Новости HSE Fest"
    if rows:
        text+="\n\n"+"\n\n".join(row["body"][:1000] for row in rows)
    else:
        text+="\n\nОдобренных новостей пока нет."
    await query.message.answer(text,reply_markup=menu(("Предложить новость","eng:new:hse"),("Команда","eng:home")))


@router.callback_query(F.message.chat.type == ChatType.PRIVATE,F.data == "eng:jokes")
async def joke_suggestions(query,pool):
    await query.answer()
    person=await employee(pool,query.from_user.id)
    if not person or person["role"]!="admin":
        return
    rows=await pool.fetch("""
        SELECT u.body,e.display_name FROM team_updates u JOIN employees e ON e.telegram_id=u.author_id
        WHERE u.kind='joke' ORDER BY u.created_at DESC LIMIT 5
    """)
    text="Предложения шуток"
    text+="\n\n"+("\n\n".join(f"{r['display_name']}: {r['body']}" for r in rows) if rows else "Пока пусто.")
    await query.message.answer(text)


async def agenda(pool, who, person):
    rows=await pool.fetch("""
        SELECT u.body,e.display_name FROM team_updates u JOIN employees e ON e.telegram_id=u.author_id
        WHERE u.kind='agenda' AND u.created_at >= $1 AND ($2='admin' OR u.stream=$3)
        ORDER BY u.created_at DESC LIMIT 6
    """,dt.datetime.now(MOSCOW)-dt.timedelta(days=7),person["role"],person["stream"])
    counts=await pool.fetchrow("""
        SELECT count(*) FILTER(WHERE NOT task.done AND task.skipped_reason IS NULL) AS open,
               count(*) FILTER(WHERE task.skipped_reason IS NOT NULL) AS skipped
        FROM weekly_tasks task JOIN employees e ON e.telegram_id=task.employee_id AND e.active
        WHERE task.week_start=$1 AND ($2='admin' OR e.stream=$3)
    """,monday(0),person["role"],person["stream"])
    overdue=await pool.fetchval("""
        SELECT count(*) FROM meetings m JOIN employees e ON e.telegram_id=m.author_id AND e.active
        WHERE m.deleted_at IS NULL AND m.completed_at IS NULL AND NOT m.confidential
          AND NULLIF(btrim(m.next_step),'') IS NOT NULL
          AND COALESCE(m.waiting_until,m.due_on)<$1 AND ($2='admin' OR e.stream=$3)
    """,today(),person["role"],person["stream"])
    return ("Повестка тимлидов · вопросы за 7 дней\n"
            f"Открытых задач: {counts['open']} · Пропусков: {counts['skipped']} · Просроченных шагов: {overdue}\n\n"+
            ("\n".join(f"• {row['display_name']}: {row['body'][:320]}" for row in rows) if rows else "Вопросов пока нет."))


@router.callback_query(F.message.chat.type == ChatType.PRIVATE,F.data == "eng:agenda")
async def agenda_view(query,pool):
    await query.answer()
    who=query.from_user.id
    person=await employee(pool,who)
    if not person or person["role"] not in {"admin","lead"}:
        await query.message.answer("Сводка доступна тимлидам и администраторам.")
        return
    await query.message.answer(await agenda(pool,who,person),reply_markup=team_menu())


@router.callback_query(F.message.chat.type == ChatType.PRIVATE,F.data.regexp(r"^eng:wait:\d{1,18}$"))
async def wait_for_reply(query,state,pool):
    await query.answer()
    identifier=int(query.data.rsplit(":",1)[1])
    if not await employee(pool,query.from_user.id) or not await pool.fetchval("""
        SELECT 1 FROM meetings WHERE id=$1 AND author_id=$2 AND deleted_at IS NULL AND completed_at IS NULL
          AND NULLIF(btrim(next_step),'') IS NOT NULL
    """,identifier,query.from_user.id):
        return
    await state.set_data({"meeting_id":identifier})
    await state.set_state(EngagementInput.waiting)
    await query.message.answer("Когда напомнить связаться снова? Введите дату ДД.ММ.ГГГГ.",
                               reply_markup=menu(("Отмена","eng:cancel")))


@router.message(EngagementInput.waiting,F.chat.type == ChatType.PRIVATE,F.text)
async def save_wait(message,state,pool):
    try:
        target=dt.datetime.strptime(message.text.strip(),"%d.%m.%Y").date()
        if target<=today():
            raise ValueError
    except ValueError:
        await message.answer("Введите будущую дату в формате ДД.ММ.ГГГГ.",reply_markup=menu(("Отмена","eng:cancel")))
        return
    identifier=(await state.get_data())["meeting_id"]
    result=await pool.fetchval("""
        UPDATE meetings SET waiting_until=$3,reminded_at=NULL
        WHERE id=$1 AND author_id=$2 AND deleted_at IS NULL AND completed_at IS NULL
          AND NULLIF(btrim(next_step),'') IS NOT NULL AND EXISTS (
             SELECT FROM employees WHERE telegram_id=$2 AND active)
        RETURNING id
    """,identifier,message.from_user.id,target)
    await state.clear()
    await message.answer(f"Жду ответа. Напоминание {target:%d.%m.%Y}." if result else "Шаг больше не доступен.",
                         reply_markup=menu(("Сегодня","eng:today")))


@router.callback_query(F.message.chat.type == ChatType.PRIVATE,F.data == "eng:cancel")
async def cancel(query,state):
    await query.answer()
    if await state.get_state() in {value.state for value in EngagementInput.__all_states__}:
        await state.clear()
    await query.message.answer("Ввод отменён.",reply_markup=menu(("Сегодня","eng:today"),("О команде","community:home")))


async def enqueue_engagement(pool, now):
    day=now.date()
    if now.weekday()<5 and now.hour>=9:
        await pool.execute("""
            INSERT INTO team_notifications(event_key,recipient,body)
            SELECT $1,e.telegram_id,'Доброе утро! Откройте «Сегодня», чтобы посмотреть текущие задачи и встречи.'
            FROM employees e WHERE e.active AND (
                EXISTS(SELECT FROM weekly_tasks t WHERE t.employee_id=e.telegram_id AND t.week_start=$2
                       AND NOT t.done AND t.skipped_reason IS NULL)
                OR EXISTS(SELECT FROM meetings m WHERE m.author_id=e.telegram_id AND m.deleted_at IS NULL
                          AND m.completed_at IS NULL AND NULLIF(btrim(m.next_step),'') IS NOT NULL
                          AND COALESCE(m.waiting_until,m.due_on)<=$3)
            ) ON CONFLICT DO NOTHING
        """,f"eng:morning:{day}",monday(0),day)
    event=await pool.fetchrow("SELECT weekday,local_time FROM team_meetings WHERE recurring_key='lead-weekly'")
    if event and event["weekday"]==day.weekday():
        start=dt.datetime.combine(day,event["local_time"],MOSCOW)
        if dt.timedelta()<start-now<=dt.timedelta(hours=1):
            people=await pool.fetch("SELECT telegram_id,role,stream FROM employees WHERE active AND role IN ('admin','lead')")
            for person in people:
                user=person["telegram_id"]
                key=f"eng:agenda:{int(start.timestamp())}"
                if await pool.fetchval("SELECT EXISTS(SELECT FROM team_notifications WHERE event_key=$1 AND recipient=$2)",key,user):
                    continue
                await pool.execute("""
                    INSERT INTO team_notifications(event_key,recipient,body) VALUES($1,$2,$3) ON CONFLICT DO NOTHING
                """,key,user,await agenda(pool,user,person))


def engagement_notice_menu(key):
    return menu(("Открыть сегодня","eng:today")) if key.startswith("eng:morning:") else menu(("Повестка","eng:agenda"))
