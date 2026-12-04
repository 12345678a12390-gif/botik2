import asyncio
import logging
import os
import sqlite3

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandStart, CommandObject
from aiogram.types import (
    CallbackQuery,
    ChatJoinRequest,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

# ---------- НАСТРОЙКИ (через переменные окружения на хостинге) ----------
TOKEN = os.environ["BOT_TOKEN"]          # токен от @BotFather
CHANNEL = os.environ["CHANNEL_ID"].strip()  # @username канала или -100123...
if CHANNEL.lstrip("-").isdigit():
    CHANNEL = int(CHANNEL)
CHANNEL_LINK = os.getenv("CHANNEL_LINK", "").strip()  # ссылка-приглашение для кнопки «Подписаться»
DATA_DIR = os.getenv("DATA_DIR", ".")  # на Bothost это /app/data (сохраняется при перезапуске)
os.makedirs(DATA_DIR, exist_ok=True)
DB_PATH = os.getenv("DB_PATH", os.path.join(DATA_DIR, "bot.db"))

logging.basicConfig(level=logging.INFO)
router = Router()

# ---------- БАЗА ДАННЫХ ----------
conn = sqlite3.connect(DB_PATH, check_same_thread=False)
conn.row_factory = sqlite3.Row
conn.executescript(
    """
CREATE TABLE IF NOT EXISTS admins (user_id INTEGER PRIMARY KEY, name TEXT);
CREATE TABLE IF NOT EXISTS bans (user_id INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS posts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER, chat_id INTEGER, msg_id INTEGER, author TEXT,
    status TEXT DEFAULT 'pending', handled_by INTEGER,
    created TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS admin_msgs (post_id INTEGER, admin_id INTEGER, message_id INTEGER);
CREATE TABLE IF NOT EXISTS join_requests (user_id INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS user_msgs (chat_id INTEGER, message_id INTEGER, post_id INTEGER);
"""
)
conn.commit()


def q(sql, args=()):
    cur = conn.execute(sql, args)
    conn.commit()
    return cur


def is_admin(uid: int) -> bool:
    return q("SELECT 1 FROM admins WHERE user_id=?", (uid,)).fetchone() is not None


def author_name(u) -> str:
    return f"@{u.username}" if u.username else u.full_name


# ---------- КЛАВИАТУРЫ ----------
def post_kb(pid: int, author: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=f"№{pid} • {author}"[:60], callback_data="noop")],
            [
                InlineKeyboardButton(text="✅ Опубликовать", callback_data=f"pub:{pid}"),
                InlineKeyboardButton(text="❌ Отклонить", callback_data=f"rej:{pid}"),
            ],
            [InlineKeyboardButton(text="🚫 Отклонить и забанить", callback_data=f"ban:{pid}")],
            [InlineKeyboardButton(text="💬 Ответить автору", callback_data=f"ans:{pid}")],
        ]
    )


def panel_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📋 Очередь заявок", callback_data="queue")],
            [InlineKeyboardButton(text="👥 Админы", callback_data="admins")],
            [InlineKeyboardButton(text="🔄 Обновить", callback_data="refresh")],
        ]
    )


def stats_text() -> str:
    def cnt(sql):
        return q(sql).fetchone()[0]

    pending = cnt("SELECT COUNT(*) FROM posts WHERE status='pending'")
    published = cnt("SELECT COUNT(*) FROM posts WHERE status='published'")
    rejected = cnt("SELECT COUNT(*) FROM posts WHERE status='rejected'")
    admins = cnt("SELECT COUNT(*) FROM admins")
    bans = cnt("SELECT COUNT(*) FROM bans")
    return (
        "🛠 Админ-панель\n\n"
        f"⏳ В очереди: {pending}\n"
        f"✅ Опубликовано: {published}\n"
        f"❌ Отклонено: {rejected}\n"
        f"👥 Админов: {admins}\n"
        f"🚫 Забанено: {bans}\n\n"
        "💬 Чтобы ответить автору поста, нажми «Ответить автору» под его постом."
    )


# ---------- ПРОВЕРКА ПОДПИСКИ ----------
async def is_subscribed(bot: Bot, uid: int) -> bool:
    if is_admin(uid):
        return True
    # Подал заявку на вступление в канал — считаем подписанным
    if q("SELECT 1 FROM join_requests WHERE user_id=?", (uid,)).fetchone():
        return True
    try:
        member = await bot.get_chat_member(CHANNEL, uid)
    except TelegramAPIError as e:
        # Не смогли проверить (бот не админ канала / неверный CHANNEL_ID) — не блокируем людей
        logging.warning("Не смог проверить подписку: %s", e)
        return True
    if member.status in ("member", "administrator", "creator"):
        return True
    if member.status == "restricted":
        return bool(getattr(member, "is_member", False))
    return False


def sub_kb() -> InlineKeyboardMarkup:
    rows = []
    if CHANNEL_LINK:
        rows.append([InlineKeyboardButton(text="📢 Подписаться на канал", url=CHANNEL_LINK)])
    rows.append([InlineKeyboardButton(text="✅ Я подписался", callback_data="checksub")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


@router.chat_join_request()
async def on_join_request(req: ChatJoinRequest):
    """Человек подал заявку на вступление в канал — запоминаем его."""
    if isinstance(CHANNEL, int) and req.chat.id != CHANNEL:
        return
    q("INSERT OR IGNORE INTO join_requests (user_id) VALUES (?)", (req.from_user.id,))
    logging.info("Заявка на вступление от %s", req.from_user.id)


@router.callback_query(F.data == "checksub")
async def checksub(c: CallbackQuery, bot: Bot):
    if await is_subscribed(bot, c.from_user.id):
        await c.message.answer("✅ Подписка есть! Теперь отправь свой пост.")
        await c.answer()
    else:
        await c.answer("Ты ещё не подписан на канал", show_alert=True)


# ---------- КОМАНДЫ ----------
@router.message(CommandStart())
async def start(m: Message, bot: Bot):
    text = (
        "Привет! Это предложка канала «В Уфе любят» ❤️\n\n"
        "Отправь сюда пост (текст, фото, видео, голосовое — что угодно), "
        "и админы рассмотрят его. Если всё ок — выложим в канале."
    )
    if is_admin(m.from_user.id):
        return await m.answer(text + "\n\nТы админ — панель: /admin")
    if not await is_subscribed(bot, m.from_user.id):
        return await m.answer(
            text + "\n\n📢 Сначала подпишись на канал, потом отправляй посты.",
            reply_markup=sub_kb(),
        )
    await m.answer(text)


@router.message(Command("gazava67"))
async def get_admin(m: Message):
    q(
        "INSERT OR REPLACE INTO admins (user_id, name) VALUES (?, ?)",
        (m.from_user.id, m.from_user.full_name),
    )
    try:
        await m.delete()
    except TelegramAPIError:
        pass
    await m.answer("✅ Теперь ты админ. Панель: /admin")


@router.message(Command("admin"))
async def admin_panel(m: Message):
    if not is_admin(m.from_user.id):
        return
    await m.answer(stats_text(), reply_markup=panel_kb())


@router.message(Command("unban"))
async def unban(m: Message, command: CommandObject):
    if not is_admin(m.from_user.id):
        return
    if not command.args or not command.args.strip().isdigit():
        return await m.answer("Использование: /unban 123456789")
    q("DELETE FROM bans WHERE user_id=?", (int(command.args.strip()),))
    await m.answer("✅ Разбанен")


# ---------- ПРИЁМ ПОСТОВ ОТ ПОЛЬЗОВАТЕЛЕЙ ----------
async def push_to_admins(bot: Bot, pid, chat_id, msg_id, author, admin_ids):
    for a in admin_ids:
        try:
            sent = await bot.copy_message(
                a, chat_id, msg_id, reply_markup=post_kb(pid, author)
            )
            q("INSERT INTO admin_msgs VALUES (?,?,?)", (pid, a, sent.message_id))
        except TelegramAPIError as e:
            logging.warning("Не доставил админу %s: %s", a, e)


pending_admin = {}  # admin_id -> post_id (админ нажал «Ответить», ждём текст)
pending_user = {}   # user_id -> post_id (пользователь нажал «Ответить»)


def user_answer_kb(pid: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="💬 Ответить", callback_data=f"uans:{pid}")]]
    )


async def send_to_user(m: Message, bot: Bot, pid: int):
    """Ответ админа уходит автору заявки."""
    post = q("SELECT user_id FROM posts WHERE id=?", (pid,)).fetchone()
    if not post:
        return await m.answer("Заявка не найдена.")
    try:
        head = await bot.send_message(post["user_id"], f"💬 Ответ от админов по заявке №{pid}:")
        sent = await bot.copy_message(
            post["user_id"], m.chat.id, m.message_id, reply_markup=user_answer_kb(pid)
        )
        for mid in (head.message_id, sent.message_id):
            q("INSERT INTO user_msgs VALUES (?,?,?)", (post["user_id"], mid, pid))
        await m.answer("✅ Ответ отправлен")
    except TelegramAPIError:
        await m.answer("Не удалось отправить (возможно, пользователь заблокировал бота).")


async def send_to_admins(m: Message, bot: Bot, pid: int):
    """Ответ пользователя уходит всем админам."""
    author = author_name(m.from_user)
    for a in [x["user_id"] for x in q("SELECT user_id FROM admins").fetchall()]:
        try:
            head = await bot.send_message(a, f"💬 {author} ответил по заявке №{pid}:")
            copy = await bot.copy_message(
                a,
                m.chat.id,
                m.message_id,
                reply_markup=InlineKeyboardMarkup(
                    inline_keyboard=[
                        [InlineKeyboardButton(text="💬 Ответить автору", callback_data=f"ans:{pid}")]
                    ]
                ),
            )
            for mid in (head.message_id, copy.message_id):
                q("INSERT INTO admin_msgs VALUES (?,?,?)", (pid, a, mid))
        except TelegramAPIError as e:
            logging.warning("Не доставил ответ админу %s: %s", a, e)
    await m.answer("✅ Отправил админам")


@router.callback_query(F.data.regexp(r"^ans:\d+$"))
async def ans_start(c: CallbackQuery):
    if not is_admin(c.from_user.id):
        return await c.answer("Ты не админ", show_alert=True)
    pid = int(c.data.split(":")[1])
    pending_admin[c.from_user.id] = pid
    await c.message.answer(
        f"✍️ Напиши ответ автору заявки №{pid} одним сообщением.\nОтмена: /cancel"
    )
    await c.answer()


@router.callback_query(F.data.regexp(r"^uans:\d+$"))
async def uans_start(c: CallbackQuery):
    pid = int(c.data.split(":")[1])
    pending_user[c.from_user.id] = pid
    await c.message.answer("✍️ Напиши ответ одним сообщением.\nОтмена: /cancel")
    await c.answer()


@router.message(Command("cancel"))
async def cancel(m: Message):
    pending_admin.pop(m.from_user.id, None)
    pending_user.pop(m.from_user.id, None)
    await m.answer("Отменено.")


async def admin_reply(m: Message, bot: Bot):
    """Запасной способ: админ отвечает через reply на сообщение с постом."""
    r = q(
        "SELECT post_id FROM admin_msgs WHERE admin_id=? AND message_id=?",
        (m.from_user.id, m.reply_to_message.message_id),
    ).fetchone()
    if not r:
        return await m.answer("Не нашёл заявку. Нажми «💬 Ответить автору» под постом.")
    await send_to_user(m, bot, r["post_id"])


async def user_reply(m: Message, bot: Bot) -> bool:
    """Запасной способ: пользователь отвечает через reply на сообщение админов."""
    r = q(
        "SELECT post_id FROM user_msgs WHERE chat_id=? AND message_id=?",
        (m.chat.id, m.reply_to_message.message_id),
    ).fetchone()
    if not r:
        return False
    await send_to_admins(m, bot, r["post_id"])
    return True


@router.message(F.chat.type == "private")
async def on_post(m: Message, bot: Bot):
    if m.text and m.text.startswith("/"):
        return
    uid = m.from_user.id
    if q("SELECT 1 FROM bans WHERE user_id=?", (uid,)).fetchone():
        return await m.answer("🚫 Ты заблокирован в предложке.")
    if uid in pending_admin and is_admin(uid):
        return await send_to_user(m, bot, pending_admin.pop(uid))
    if uid in pending_user:
        return await send_to_admins(m, bot, pending_user.pop(uid))
    if m.reply_to_message:
        if is_admin(uid):
            return await admin_reply(m, bot)
        if await user_reply(m, bot):
            return
    if not await is_subscribed(bot, uid):
        return await m.answer(
            "📢 Чтобы отправить пост, нужно быть подписанным на канал (или подать заявку на вступление).\n"
            "Сделай это, нажми «Я подписался» и отправь пост ещё раз.",
            reply_markup=sub_kb(),
        )
    admins = [r["user_id"] for r in q("SELECT user_id FROM admins").fetchall()]
    if not admins:
        return await m.answer("Предложка пока не работает, попробуй позже.")
    author = author_name(m.from_user)
    pid = q(
        "INSERT INTO posts (user_id, chat_id, msg_id, author) VALUES (?,?,?,?)",
        (uid, m.chat.id, m.message_id, author),
    ).lastrowid
    await push_to_admins(bot, pid, m.chat.id, m.message_id, author, admins)
    await m.answer("✅ Принято! Админы рассмотрят твой пост, я напишу о решении.")


# ---------- РЕШЕНИЯ АДМИНОВ ----------
@router.callback_query(F.data == "noop")
async def noop(c: CallbackQuery):
    await c.answer()


@router.callback_query(F.data.regexp(r"^(pub|rej|ban):\d+$"))
async def decide(c: CallbackQuery, bot: Bot):
    if not is_admin(c.from_user.id):
        return await c.answer("Ты не админ", show_alert=True)
    act, pid = c.data.split(":")
    pid = int(pid)
    status = "published" if act == "pub" else "rejected"

    # Атомарно: кто первый нажал, тот и обработал заявку
    cur = q(
        "UPDATE posts SET status=?, handled_by=? WHERE id=? AND status='pending'",
        (status, c.from_user.id, pid),
    )
    if cur.rowcount == 0:
        return await c.answer("Заявку уже обработал другой админ", show_alert=True)

    post = q("SELECT * FROM posts WHERE id=?", (pid,)).fetchone()

    if act == "pub":
        try:
            await bot.copy_message(CHANNEL, post["chat_id"], post["msg_id"])
        except TelegramAPIError as e:
            q("UPDATE posts SET status='pending', handled_by=NULL WHERE id=?", (pid,))
            return await c.answer(
                f"Не вышло опубликовать (бот админ в канале?): {e}"[:190],
                show_alert=True,
            )
    if act == "ban":
        q("INSERT OR IGNORE INTO bans (user_id) VALUES (?)", (post["user_id"],))

    label = {"pub": "✅ Опубликовал", "rej": "❌ Отклонил", "ban": "🚫 Забанил"}[act]
    done_kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=f"{label}: {c.from_user.full_name}"[:60], callback_data="noop"
                )
            ],
            [InlineKeyboardButton(text="💬 Ответить автору", callback_data=f"ans:{pid}")],
        ]
    )
    for r in q("SELECT admin_id, message_id FROM admin_msgs WHERE post_id=?", (pid,)).fetchall():
        try:
            await bot.edit_message_reply_markup(
                chat_id=r["admin_id"], message_id=r["message_id"], reply_markup=done_kb
            )
        except TelegramAPIError:
            pass

    try:
        if act == "pub":
            await bot.send_message(post["user_id"], "🎉 Твой пост опубликован в канале!")
        elif act == "rej":
            await bot.send_message(post["user_id"], "😔 Твой пост не прошёл модерацию.")
    except TelegramAPIError:
        pass
    await c.answer("Готово")


# ---------- АДМИН-ПАНЕЛЬ ----------
@router.callback_query(F.data == "refresh")
async def refresh(c: CallbackQuery):
    if not is_admin(c.from_user.id):
        return await c.answer()
    try:
        await c.message.edit_text(stats_text(), reply_markup=panel_kb())
    except TelegramAPIError:
        pass
    await c.answer("Обновлено")


@router.callback_query(F.data == "queue")
async def queue(c: CallbackQuery, bot: Bot):
    if not is_admin(c.from_user.id):
        return await c.answer()
    rows = q("SELECT * FROM posts WHERE status='pending' ORDER BY id LIMIT 20").fetchall()
    if not rows:
        return await c.answer("Очередь пуста 🎉", show_alert=True)
    await c.answer()
    for p in rows:
        await push_to_admins(bot, p["id"], p["chat_id"], p["msg_id"], p["author"], [c.from_user.id])


def admins_kb() -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text=f"❌ {r['name']}"[:60], callback_data=f"deladm:{r['user_id']}")]
        for r in q("SELECT user_id, name FROM admins").fetchall()
    ]
    rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="refresh")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


@router.callback_query(F.data == "admins")
async def show_admins(c: CallbackQuery):
    if not is_admin(c.from_user.id):
        return await c.answer()
    await c.message.edit_text("👥 Админы (нажми, чтобы снять права):", reply_markup=admins_kb())
    await c.answer()


@router.callback_query(F.data.regexp(r"^deladm:\d+$"))
async def del_admin(c: CallbackQuery):
    if not is_admin(c.from_user.id):
        return await c.answer()
    q("DELETE FROM admins WHERE user_id=?", (int(c.data.split(":")[1]),))
    await c.message.edit_text("👥 Админы (нажми, чтобы снять права):", reply_markup=admins_kb())
    await c.answer("Права сняты")


# ---------- ЗАПУСК ----------
async def main():
    bot = Bot(TOKEN, session=AiohttpSession(timeout=120))
    dp = Dispatcher()
    dp.include_router(router)
    for _ in range(5):
        try:
            await bot.delete_webhook(drop_pending_updates=True)
            break
        except TelegramAPIError as e:
            logging.warning("Не достучался до Telegram (%s), пробую ещё раз...", e)
            await asyncio.sleep(5)
    try:
        await dp.start_polling(bot)
    finally:
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
