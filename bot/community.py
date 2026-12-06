"""Community functions, isolated from CRM employee permissions."""
import datetime as dt
import logging
import os
from random import SystemRandom
from urllib.parse import urlsplit

from aiogram import F, Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError, TelegramForbiddenError
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from bot.daily_joke import MOSCOW
from bot.team_social import excluded_from_draw, week_of
from bot.weekly_tasks import menu

router = Router(name="community")
log = logging.getLogger(__name__)
rng = SystemRandom()


class CommunityInput(StatesGroup):
    introduction = State()
    draft = State()
    draft_photo = State()


async def is_admin(pool, user):
    return bool(await pool.fetchval("SELECT active AND role='admin' FROM employees WHERE telegram_id=$1",user))


def channel_url():
    value = os.getenv("CRM_COMMUNITY_CHANNEL_URL","")
    parsed = urlsplit(value)
    return value if parsed.scheme == "https" and parsed.hostname == "t.me" and parsed.path != "/" else ""


async def show_community(message, pool, user):
    buttons = [
        [InlineKeyboardButton(text="☕ Кофе в Вышке", callback_data="community:coffee")],
        [InlineKeyboardButton(text="Я из расширенной команды", callback_data="community:join")],
    ]
    if await pool.fetchval("""
        SELECT EXISTS(SELECT 1 FROM employees WHERE active AND telegram_id=$1)
            OR EXISTS(SELECT 1 FROM community_collaborators WHERE approved AND telegram_id=$1)
    """,user):
        buttons.append([InlineKeyboardButton(text="Предложить пост", callback_data="community:draft")])
        buttons.append([InlineKeyboardButton(text="Знакомство для канала", callback_data="eng:new:intro")])
    if await is_admin(pool, user):
        buttons.append([InlineKeyboardButton(text="Редакция и заявки", callback_data="community:review")])
    if link := channel_url():
        buttons.insert(0, [InlineKeyboardButton(text="Открыть канал команды", url=link)])
    await message.answer("Подписчикам\nВ канале — знакомства, истории команды и комментарии. "
                         "Кнопка «Кофе в Вышке» открывает бесплатный еженедельный розыгрыш. "
                         "Если хотите помогать с постами, подайте заявку в расширенную команду.",
                         reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))


@router.callback_query(F.message.chat.type == ChatType.PRIVATE, F.data == "community:home")
async def community_home(query, pool):
    await query.answer()
    await show_community(query.message,pool,query.from_user.id)


RAFFLE_LINK = "https://t.me/VasheIdeihsespb_bot?start=coffee"


async def show_subscriber_coffee(message,pool,user,action="community:coffee"):
    link=channel_url()
    if not link:
        await message.answer("Розыгрыш откроется после запуска канала команды.",
                             reply_markup=menu(("О команде","community:home")))
        return
    who=user.id
    eligible=who not in excluded_from_draw()
    week=week_of(dt.datetime.now(MOSCOW).date())
    result_day=week+dt.timedelta(days=7)
    changed=None
    async with pool.acquire() as conn, conn.transaction():
        if action=="community:enter" and eligible:
            await conn.execute("""
                INSERT INTO community_subscribers(telegram_id,display_name) VALUES($1,$2)
                ON CONFLICT(telegram_id) DO UPDATE SET display_name=EXCLUDED.display_name
            """,who,user.full_name)
            changed=await conn.fetchval("""
                INSERT INTO community_coffee_entries(week_start,telegram_id) VALUES($1,$2)
                ON CONFLICT DO NOTHING RETURNING telegram_id
            """,week,who)
        elif action=="community:leave":
            await conn.execute("DELETE FROM community_coffee_entries WHERE week_start=$1 AND telegram_id=$2",week,who)
        joined=eligible and await conn.fetchval("""
            SELECT EXISTS(SELECT 1 FROM community_coffee_entries WHERE week_start=$1 AND telegram_id=$2)
        """,week,who)
    if not eligible:
        text="☕ Кофе в Вышке\nАккаунты организатора не участвуют в розыгрыше."
    elif joined:
        title="🎉 Ура, вы участвуете!" if changed else "✅ Вы уже участвуете в розыгрыше."
        text=(f"{title}\n\nИтоги — {result_day:%d.%m.%Y} в 09:00 МСК в канале. "
              "Если выиграете, бот напишет вам лично. Дополнительных действий не требуется.")
    elif action=="community:leave":
        text="Вы вышли из розыгрыша на эту неделю. Можно записаться снова до конца недели."
    else:
        text=(f"☕ Розыгрыш кофе в Вышке\n\nОдин бесплатный кофе в неделю. "
              f"Нажмите «Участвовать», чтобы записаться. Итоги — {result_day:%d.%m.%Y} в 09:00 МСК в канале. "
              "Победителю бот напишет лично.")
    buttons=[]
    if eligible:
        buttons.append([InlineKeyboardButton(text="Выйти из розыгрыша" if joined else "☕ Участвовать",
                                             callback_data="community:leave" if joined else "community:enter")])
    buttons.extend(([InlineKeyboardButton(text="📣 Подписаться на канал и следить за итогами",url=link)],
                    [InlineKeyboardButton(text="← О команде",callback_data="community:home")]))
    await message.answer(text,reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))


@router.callback_query(F.message.chat.type == ChatType.PRIVATE,
                       F.data.in_({"community:coffee","community:enter","community:leave"}))
async def subscriber_coffee(query,pool):
    await query.answer()
    await show_subscriber_coffee(query.message,pool,query.from_user,query.data)


@router.callback_query(F.message.chat.type == ChatType.PRIVATE,
                       F.data.in_({"community:join","community:draft","community:cancel"}))
async def start_community_input(query,state,pool):
    await query.answer()
    who=query.from_user.id
    if query.data == "community:cancel":
        if await state.get_state() in {item.state for item in CommunityInput.__all_states__}:
            await state.clear()
        await show_community(query.message,pool,who)
        return
    if query.data == "community:draft":
        if not await pool.fetchval("""
            SELECT EXISTS(SELECT FROM employees WHERE telegram_id=$1 AND active)
                OR EXISTS(SELECT FROM community_collaborators WHERE telegram_id=$1 AND approved)
        """,who):
            await query.message.answer("Предложения доступны команде и одобренным участникам расширенной команды.")
            return
        await state.set_state(CommunityInput.draft)
        text="Пришлите текст до 1200 символов или одно фото с подписью от 5 до 1024 символов. Это предложение для публикации в канале. Редактор сначала увидит предпросмотр."
    else:
        if await pool.fetchval("SELECT approved FROM community_collaborators WHERE telegram_id=$1",who):
            await query.message.answer("Вы уже в расширенной команде.", reply_markup=menu(("Предложить пост","community:draft")))
            return
        await state.set_state(CommunityInput.introduction)
        text="Напишите до 1200 символов: кто вы и что хотели бы делать вместе с командой. Заявку увидят администраторы."
    await query.message.answer(text,reply_markup=menu(("Отмена","community:cancel")))


@router.message(CommunityInput.introduction, F.chat.type == ChatType.PRIVATE, F.text)
@router.message(CommunityInput.draft, F.chat.type == ChatType.PRIVATE, F.text)
async def save_community_input(message,state,pool):
    text=message.text.strip()
    if not 5 <= len(text) <= 1200 or text.startswith("/"):
        await message.answer("Введите от 5 до 1200 символов.",reply_markup=menu(("Отмена","community:cancel")))
        return
    who=message.from_user.id
    if await state.get_state() == CommunityInput.introduction.state:
        await pool.execute("""
            INSERT INTO community_collaborators(telegram_id,display_name,introduction) VALUES($1,$2,$3)
            ON CONFLICT(telegram_id) DO UPDATE SET display_name=EXCLUDED.display_name,introduction=EXCLUDED.introduction
            WHERE NOT community_collaborators.approved
        """,who,message.from_user.full_name,text)
        result="Заявка отправлена администраторам."
    else:
        inserted=await pool.fetchval("""
            INSERT INTO community_drafts(author_id,body)
            SELECT $1,$2 WHERE EXISTS(SELECT FROM employees WHERE telegram_id=$1 AND active)
                OR EXISTS(SELECT FROM community_collaborators WHERE telegram_id=$1 AND approved)
            RETURNING id
        """,who,text)
        result=f"Черновик №{inserted} отправлен редактору." if inserted else "Сейчас у вас нет доступа к редакции."
    await state.clear()
    await message.answer(result,reply_markup=menu(("О команде","community:home")))


@router.callback_query(F.message.chat.type == ChatType.PRIVATE, F.data == "community:review")
async def editor(queue,pool):
    await queue.answer()
    if not await is_admin(pool,queue.from_user.id):
        return
    candidates=await pool.fetch("""
        SELECT telegram_id,display_name FROM community_collaborators WHERE NOT approved ORDER BY telegram_id LIMIT 10
    """)
    drafts=await pool.fetch("""
        SELECT id,body FROM community_drafts WHERE rejected_at IS NULL AND published_at IS NULL ORDER BY id LIMIT 10
    """)
    choices=[(f"Заявка: {item['display_name'][:40]}",f"community:person:{item['telegram_id']}") for item in candidates]
    choices.extend((f"Пост №{item['id']}: {item['body'][:35]}",f"community:post:{item['id']}") for item in drafts)
    await queue.message.answer("Редакция и заявки" if choices else "Новых заявок и черновиков нет.",
                               reply_markup=menu(*choices,("О команде","community:home")))


@router.callback_query(F.message.chat.type == ChatType.PRIVATE,
                       F.data.regexp(r"^community:(person|approve|post|publish|reject|photo|teamnews):\d{1,18}$"))
async def editor_action(query,pool,bot,state):
    await query.answer()
    if not await is_admin(pool,query.from_user.id):
        return
    _, action, raw_id=query.data.split(":")
    identifier=int(raw_id)
    if action=="person":
        row=await pool.fetchrow("SELECT * FROM community_collaborators WHERE telegram_id=$1 AND NOT approved",identifier)
        if row:
            await query.message.answer(f"Заявка расширенной команды • {row['display_name']}\n\n{row['introduction']}",
                reply_markup=menu(("Одобрить заявку",f"community:approve:{identifier}"),("Назад","community:review")))
    elif action=="approve":
        changed=await pool.fetchval("""
            UPDATE community_collaborators SET approved=true WHERE telegram_id=$1 AND NOT approved RETURNING telegram_id
        """,identifier)
        if changed:
            try:
                await bot.send_message(identifier,"Вы приняты в расширенную команду. Теперь можно предлагать посты.",
                                       reply_markup=menu(("О команде","community:home")))
            except TelegramAPIError:
                log.info("Could not deliver collaborator approval notice")
        await query.message.answer("Заявка одобрена." if changed else "Заявка уже обработана.")
    elif action=="post":
        await show_draft(query.message,pool,identifier)
    elif action=="photo":
        body=await pool.fetchval("""
            SELECT body FROM community_drafts WHERE id=$1 AND published_at IS NULL AND rejected_at IS NULL
        """,identifier)
        if body is None:
            await query.message.answer("Черновик уже обработан.")
        elif len(body)>1024:
            await query.message.answer("Подпись к фото может быть не длиннее 1024 символов. Попросите автора прислать короткий черновик.")
        else:
            await state.set_data({"draft_id":identifier})
            await state.set_state(CommunityInput.draft_photo)
            await query.message.answer("Пришлите одно фото. Текст черновика сохранится.",
                                       reply_markup=menu(("Отмена","community:cancel")))
    elif action=="teamnews":
        result=await pool.fetchval("""
            UPDATE community_drafts SET approved_at=COALESCE(approved_at,now()) WHERE id=$1
            AND editorial_kind='hse' AND rejected_at IS NULL RETURNING id
        """,identifier)
        await query.message.answer("Новость видна сотрудникам в разделе HSE Fest." if result else "Новость недоступна.")
    elif action=="reject":
        result=await pool.fetchval("""
            UPDATE community_drafts SET rejected_at=now() WHERE id=$1 AND published_at IS NULL
            AND rejected_at IS NULL RETURNING id
        """,identifier)
        await query.message.answer("Черновик отклонён." if result else "Черновик уже обработан.")
    else:
        channel=os.getenv("CRM_COMMUNITY_CHANNEL_ID","")
        if not channel:
            await query.message.answer("Канал ещё не подключён. Черновик сохранён в очереди.")
            return
        target=int(channel) if channel.lstrip("-").isdigit() else channel
        async with pool.acquire() as conn, conn.transaction():
            row=await conn.fetchrow("""
                SELECT body,photo_file_id FROM community_drafts WHERE id=$1 AND published_at IS NULL
                AND rejected_at IS NULL FOR UPDATE
            """,identifier)
            if not row:
                await query.message.answer("Черновик уже обработан.")
                return
            try:
                if row["photo_file_id"]:
                    await bot.send_photo(target,row["photo_file_id"],caption=row["body"])
                else:
                    await bot.send_message(target,row["body"])
            except TelegramAPIError:
                await query.message.answer("Не удалось опубликовать пост. Проверьте права бота в канале.")
                return
            await conn.execute("UPDATE community_drafts SET approved_at=now(),published_at=now() WHERE id=$1",identifier)
        await query.message.answer("Пост опубликован.")


async def draw_community_coffee(bot,pool):
    now=dt.datetime.now(MOSCOW)
    if now.hour < 9 or not channel_url():
        return
    week=week_of(now.date())
    previous=week-dt.timedelta(days=7)
    async with pool.acquire() as conn, conn.transaction():
        if await conn.fetchval("SELECT pg_try_advisory_xact_lock(195043181)") and not await conn.fetchval(
            "SELECT EXISTS(SELECT 1 FROM community_coffee_draws WHERE week_start=$1)",previous
        ):
            candidates=await conn.fetch("""
                SELECT telegram_id FROM community_coffee_entries
                WHERE week_start=$1 AND NOT telegram_id=ANY($2::bigint[])
            """,previous,excluded_from_draw())
            if candidates:
                await conn.execute("INSERT INTO community_coffee_draws(week_start,winner) VALUES($1,$2)",
                                   previous,rng.choice(candidates)["telegram_id"])
    pending=await pool.fetch("""
        SELECT week_start,winner FROM community_coffee_draws
        WHERE notified_at IS NULL AND retry_at<=now() ORDER BY week_start
    """)
    for row in pending:
        try:
            await bot.send_message(row["winner"],"☕ Вы выиграли кофе в Вышке! Напишите команде через канал, чтобы договориться, где забрать приз.")
        except TelegramForbiddenError:
            log.info("Community coffee winner blocked the bot")
        except TelegramAPIError:
            await pool.execute("UPDATE community_coffee_draws SET retry_at=now()+interval '5 minutes' WHERE week_start=$1",
                               row["week_start"])
            continue
        await pool.execute("UPDATE community_coffee_draws SET notified_at=now() WHERE week_start=$1",row["week_start"])

    channel=os.getenv("CRM_COMMUNITY_CHANNEL_ID")
    if not channel:
        return
    async with pool.acquire() as conn, conn.transaction():
        if not await conn.fetchval("""
            SELECT EXISTS(SELECT FROM community_coffee_draws WHERE week_start=$1 AND notified_at IS NOT NULL)
        """,previous):
            return
        if not await conn.fetchval("""
            INSERT INTO team_social_runs(event_key) VALUES($1) ON CONFLICT DO NOTHING RETURNING event_key
        """,f"community:coffee:result:{previous}"):
            return
        end=previous+dt.timedelta(days=6)
        await bot.send_message(
            int(channel) if channel.lstrip("-").isdigit() else channel,
            f"☕ Итоги розыгрыша за {previous:%d.%m}–{end:%d.%m}. Победитель выбран. "
            "Проверьте личный чат с ботом. Уже можно записаться на следующую неделю.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="Участвовать на этой неделе",url=RAFFLE_LINK)
            ]]))



async def show_draft(message,pool,identifier):
    row=await pool.fetchrow("""
        SELECT body,photo_file_id,editorial_kind FROM community_drafts
        WHERE id=$1 AND published_at IS NULL AND rejected_at IS NULL
    """,identifier)
    if not row:
        await message.answer("Черновик уже обработан.")
        return
    choices=[("Опубликовать в канале",f"community:publish:{identifier}"),
             ("Добавить или заменить фото",f"community:photo:{identifier}")]
    if row["editorial_kind"]=="hse":
        choices.append(("Показать новость команде",f"community:teamnews:{identifier}"))
    keys=menu(*choices,("Отклонить",f"community:reject:{identifier}"),("Назад","community:review"))
    if row["photo_file_id"]:
        await message.answer_photo(row["photo_file_id"],caption=row["body"],reply_markup=keys)
    else:
        await message.answer("Предпросмотр поста\n\n"+row["body"],reply_markup=keys)


@router.message(CommunityInput.draft, F.chat.type == ChatType.PRIVATE, F.photo)
async def photo_draft(message,state,pool):
    body=(message.caption or "").strip()
    if not 5 <= len(body) <= 1024:
        await message.answer("Пришлите фото с подписью длиной от 5 до 1024 символов.",
                             reply_markup=menu(("Отмена","community:cancel")))
        return
    draft=await pool.fetchval("""
        INSERT INTO community_drafts(author_id,body,photo_file_id)
        SELECT $1,$2,$3 WHERE EXISTS(SELECT FROM employees WHERE telegram_id=$1 AND active)
            OR EXISTS(SELECT FROM community_collaborators WHERE telegram_id=$1 AND approved)
        RETURNING id
    """,message.from_user.id,body,message.photo[-1].file_id)
    await state.clear()
    await message.answer(f"Черновик №{draft} с фото отправлен редактору." if draft else "Сейчас у вас нет доступа к редакции.",
                         reply_markup=menu(("О команде","community:home")))


@router.message(CommunityInput.draft_photo, F.chat.type == ChatType.PRIVATE, F.photo)
async def editor_photo(message,state,pool):
    if not await is_admin(pool,message.from_user.id):
        await state.clear()
        return
    draft=(await state.get_data())["draft_id"]
    saved=await pool.fetchval("""
        UPDATE community_drafts SET photo_file_id=$2 WHERE id=$1
        AND published_at IS NULL AND rejected_at IS NULL AND char_length(body)<=1024 RETURNING id
    """,draft,message.photo[-1].file_id)
    await state.clear()
    if saved:
        await show_draft(message,pool,draft)
    else:
        await message.answer("Черновик уже обработан или его текст слишком длинный для подписи.")
