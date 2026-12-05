"""Weekly assignments, separate from meeting follow-ups."""
from datetime import date, datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

from aiogram import F, Router
from aiogram.enums import ChatType
from aiogram.filters import StateFilter
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

router = Router(name="weekly_tasks")
PAGE = 8
MANAGER = """
    actor.active AND target.active AND (
        actor.role = 'admin' OR
        (actor.role = 'lead' AND NULLIF(btrim(actor.stream), '') IS NOT NULL
         AND actor.stream <> 'Другое' AND target.stream = actor.stream)
    )
"""


class WeeklyInput(StatesGroup):
    text = State()
    skip = State()


def monday(offset):
    today = datetime.now(ZoneInfo("Europe/Moscow")).date()
    return today - timedelta(days=today.weekday()) + timedelta(weeks=offset)


def menu(*choices):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=label, callback_data=callback)]
        for label, callback in choices
    ])


async def allowed(pool, actor, target):
    return await pool.fetchval(f"""
        SELECT EXISTS (
            SELECT 1 FROM employees actor CROSS JOIN employees target
            WHERE actor.telegram_id=$1 AND target.telegram_id=$2 AND ({MANAGER})
        )
    """, actor, target)


async def display(message, pool, actor, target, week, page):
    if actor != target and not await allowed(pool, actor, target):
        await message.answer("Нет доступа к задачам этого сотрудника.")
        return
    rows = await pool.fetch("""
        SELECT id, description, done, skipped_reason FROM weekly_tasks
        WHERE employee_id=$1 AND week_start=$2
        ORDER BY done, id LIMIT 9 OFFSET $3
    """, target, monday(week), page * PAGE)
    name = await pool.fetchval("SELECT display_name FROM employees WHERE telegram_id=$1 AND active", target)
    if name is None:
        return
    start = monday(week)
    actions = [
        (("✓ " if row["done"] else "↷ " if row["skipped_reason"] else "○ ") + row["description"][:48], f"wt:item:{row['id']}")
        for row in rows[:PAGE]
    ]
    if await allowed(pool, actor, target):
        actions.append(("Добавить задачу", f"wt:add:{target}:{week}"))
    if page:
        actions.append(("← Предыдущая страница", f"wt:list:{target}:{week}:{page-1}"))
    if len(rows) > PAGE:
        actions.append(("Следующая страница →", f"wt:list:{target}:{week}:{page+1}"))
    actions.extend((
        ("Текущая неделя" if week else "Следующая неделя", f"wt:list:{target}:{1-week}:0"),
        ("Мои задачи", "my_steps:0"),
    ))
    suffix = "\nЗадач пока нет." if not rows else ""
    await message.answer(f"Задачи • {name}\n{start:%d.%m}–{start+timedelta(days=6):%d.%m.%Y}{suffix}",
                         reply_markup=menu(*actions))


@router.callback_query(F.message.chat.type == ChatType.PRIVATE,
                       F.data.regexp(r"^wt:list:\d{1,18}:[01]:\d{1,6}$"))
async def task_list(query, pool):
    await query.answer()
    if not await pool.fetchval("SELECT active FROM employees WHERE telegram_id=$1", query.from_user.id):
        return
    _, _, target, week, page = query.data.split(":")
    await display(query.message, pool, query.from_user.id, int(target), int(week), int(page))


@router.callback_query(F.message.chat.type == ChatType.PRIVATE, F.data.regexp(r"^wt:team:\d{1,6}$"))
async def team_list(query, pool):
    await query.answer()
    page = int(query.data.rsplit(":", 1)[1])
    rows = await pool.fetch(f"""
        SELECT target.telegram_id, target.display_name
        FROM employees actor CROSS JOIN employees target
        WHERE actor.telegram_id=$1 AND ({MANAGER})
        ORDER BY target.display_name, target.telegram_id LIMIT 9 OFFSET $2
    """, query.from_user.id, page * PAGE)
    choices = [(row["display_name"][:55] or "Сотрудник", f"wt:list:{row['telegram_id']}:0:0")
               for row in rows[:PAGE]]
    if page:
        choices.append(("← Назад", f"wt:team:{page-1}"))
    if len(rows) > PAGE:
        choices.append(("Дальше →", f"wt:team:{page+1}"))
    choices.append(("Мои задачи", "my_steps:0"))
    await query.message.answer(
        "Выберите сотрудника." if rows else "На этой странице нет доступных сотрудников.",
        reply_markup=menu(*choices))


async def item(pool, actor, task_id):
    return await pool.fetchrow(f"""
        SELECT task.*, ({MANAGER}) AS can_edit
        FROM weekly_tasks task
        JOIN employees target ON target.telegram_id=task.employee_id
        JOIN employees actor ON actor.telegram_id=$1 AND actor.active
        WHERE task.id=$2 AND target.active AND (actor.telegram_id=target.telegram_id OR ({MANAGER}))
    """, actor, task_id)


@router.callback_query(F.message.chat.type == ChatType.PRIVATE, F.data.regexp(r"^wt:item:\d{1,18}$"))
async def task_item(query, pool):
    await query.answer()
    task_id = int(query.data.rsplit(":", 1)[1])
    row = await item(pool, query.from_user.id, task_id)
    if not row:
        await query.message.answer("Задача недоступна.")
        return
    buttons = [("Вернуть в работу" if row["done"] else "Выполнено",
                f"wt:done:{task_id}:{int(not row['done'])}")]
    if row["employee_id"] == query.from_user.id and not row["done"] and not row["skipped_reason"]:
        buttons.append(("Пропустить и уведомить", f"wt:skip:{task_id}"))
    if row["skipped_reason"]:
        buttons[0] = ("Вернуть в работу", f"wt:done:{task_id}:0")
    if row["can_edit"]:
        buttons.append(("Изменить текст", f"wt:edit:{task_id}"))
    buttons.append(("К недельным задачам", f"wt:list:{row['employee_id']}:0:0"))
    status = "Выполнена" if row["done"] else f"Пропущена: {row['skipped_reason']}" if row["skipped_reason"] else "Открыта"
    await query.message.answer(f"{status}\n{row['description']}", reply_markup=menu(*buttons))


@router.callback_query(F.message.chat.type == ChatType.PRIVATE,
                       F.data.regexp(r"^wt:done:\d{1,18}:[01]$"))
async def task_done(query, pool):
    await query.answer()
    _, _, task_id, done = query.data.split(":")
    result = await pool.fetchval(f"""
        UPDATE weekly_tasks task SET done=$3, skipped_reason=NULL, updated_at=now(),
            completed_at=CASE WHEN $3 THEN COALESCE(task.completed_at,now()) ELSE NULL END
        FROM employees actor, employees target
        WHERE task.id=$2 AND actor.telegram_id=$1 AND actor.active
          AND target.telegram_id=task.employee_id AND target.active
          AND (actor.telegram_id=target.telegram_id OR ({MANAGER}))
        RETURNING task.id
    """, query.from_user.id, int(task_id), done == "1")
    await query.message.answer(("Задача выполнена." if done == "1" else "Задача снова открыта.")
                               if result else "Задача недоступна.")


@router.callback_query(F.message.chat.type == ChatType.PRIVATE,
                       F.data.regexp(r"^wt:(add:\d{1,18}:[01]|edit:\d{1,18})$"))
async def start_input(query, state, pool):
    await query.answer()
    _, operation, raw_id, *week = query.data.split(":")
    identifier = int(raw_id)
    if operation == "add":
        can_edit = await allowed(pool, query.from_user.id, identifier)
        data = {"target": identifier, "week_start": monday(int(week[0])).isoformat()}
    else:
        row = await item(pool, query.from_user.id, identifier)
        can_edit = row and row["can_edit"]
        data = {"task_id": identifier}
    if not can_edit:
        await query.message.answer("Нет доступа для изменения.")
        return
    await state.set_data(data)
    await state.set_state(WeeklyInput.text)
    await query.message.answer("Отправьте текст задачи до 400 символов.",
                               reply_markup=menu(("Отмена", "wt:cancel")))


@router.callback_query(F.message.chat.type == ChatType.PRIVATE, F.data == "wt:cancel")
async def cancel_input(query, state):
    await query.answer()
    if await state.get_state() in {WeeklyInput.text.state, WeeklyInput.skip.state}:
        await state.clear()
    await query.message.answer("Ввод отменён.", reply_markup=menu(("Мои задачи", "my_steps:0")))


@router.message(StateFilter(WeeklyInput.text), F.chat.type == ChatType.PRIVATE, F.text)
async def save_input(message, state, pool):
    description = message.text.strip()
    if not description or len(description) > 400:
        await message.answer("Введите от 1 до 400 символов.")
        return
    if description.startswith("/"):
        await state.clear()
        await message.answer("Ввод отменён.", reply_markup=menu(("Мои задачи", "my_steps:0")))
        return
    data = await state.get_data()
    actor = message.from_user.id
    if "task_id" in data:
        row = await pool.fetchrow(f"""
            UPDATE weekly_tasks task SET description=$3, updated_at=now()
            FROM employees actor, employees target
            WHERE task.id=$2 AND actor.telegram_id=$1
              AND target.telegram_id=task.employee_id AND ({MANAGER})
            RETURNING task.id
        """, actor, data["task_id"], description)
    else:
        row = await pool.fetchrow(f"""
            INSERT INTO weekly_tasks(employee_id, week_start, description, created_by)
            SELECT target.telegram_id, $3, $4, actor.telegram_id
            FROM employees actor CROSS JOIN employees target
            WHERE actor.telegram_id=$1 AND target.telegram_id=$2 AND ({MANAGER})
            RETURNING id
        """, actor, data["target"], date.fromisoformat(data["week_start"]), description)
    await state.clear()
    if row:
        await message.answer("Задача сохранена.", reply_markup=menu(("Открыть задачу", f"wt:item:{row['id']}")))
    else:
        await message.answer("Права изменились. Задача не сохранена.")


@router.callback_query(F.message.chat.type == ChatType.PRIVATE, F.data.regexp(r"^wt:skip:\d{1,18}$"))
async def start_skip(query, state, pool):
    await query.answer()
    task_id = int(query.data.rsplit(":", 1)[1])
    row = await item(pool, query.from_user.id, task_id)
    if not row or row["employee_id"] != query.from_user.id or row["done"] or row["skipped_reason"]:
        await query.message.answer("Эту задачу нельзя отметить как пропущенную.")
        return
    await state.set_data({"task_id": task_id})
    await state.set_state(WeeklyInput.skip)
    await query.message.answer("Напишите причину или выберите «Без подробностей». Администраторы и тимлид вашего направления получат уведомление.",
                               reply_markup=menu(("Без подробностей", "wt:skip_private"), ("Отмена", "wt:cancel")))


async def record_skip(message, actor_id, reason, state, pool):
    task_id = (await state.get_data()).get("task_id")
    async with pool.acquire() as conn, conn.transaction():
        row = await conn.fetchrow("""
            UPDATE weekly_tasks task SET skipped_reason=$3, updated_at=now()
            FROM employees employee
            WHERE task.id=$2 AND task.employee_id=$1 AND employee.telegram_id=$1
              AND employee.active AND NOT task.done AND task.skipped_reason IS NULL
            RETURNING task.description, employee.display_name, employee.stream
        """, actor_id, task_id, reason)
        if row:
            notice = f"{row['display_name']} пропускает задачу «{row['description']}». Причина: {reason}."
            await conn.execute("""
                INSERT INTO team_notifications(event_key,recipient,body)
                SELECT $1,telegram_id,$2 FROM employees WHERE active AND telegram_id<>$4 AND (
                    role='admin' OR (role='lead' AND stream=$3 AND stream NOT IN ('','Другое')))
                ON CONFLICT DO NOTHING
            """, f"skip:{task_id}:{uuid4().hex}", notice, row["stream"], actor_id)
    await state.clear()
    await message.answer("Пропуск отмечен. Уведомление поставлено в очередь."
                         if row else "Задача уже закрыта или недоступна.")


@router.callback_query(StateFilter(WeeklyInput.skip), F.message.chat.type == ChatType.PRIVATE,
                       F.data == "wt:skip_private")
async def skip_private(query, state, pool):
    await query.answer()
    await record_skip(query.message, query.from_user.id, "Без подробностей", state, pool)


@router.message(StateFilter(WeeklyInput.skip), F.chat.type == ChatType.PRIVATE, F.text)
async def skip_with_reason(message, state, pool):
    reason = message.text.strip()
    if not reason or len(reason) > 200 or reason.startswith("/"):
        await message.answer("Укажите до 200 символов или нажмите «Без подробностей».")
        return
    await record_skip(message, message.from_user.id, reason, state, pool)
