import asyncio
import logging
import os
import sqlite3
import time

from telegram import Update
from telegram.error import Forbidden, TelegramError
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CommandHandler,
    ContextTypes,
)

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

BOT_TOKEN = os.environ["BOT_TOKEN"]
DB_PATH = "/data/bot.db"

WELCOME_MESSAGE = (
    "Welcome! 👋\n\n"
    "Thank you for connecting with us.\n\n"
    "We are delighted to have you here. Stay connected for useful information, "
    "updates and interesting insights.\n\n"
    "We appreciate your presence. Enjoy your time with us! 💙"
)

FIVE_MIN_MESSAGE = (
    "Hello! Are you still online? 😊\n\n"
    "Nice having you here!\n\n"
    "Stay tuned for more information, updates and insights. "
    "We are glad to have you with us. 💙"
)

TWO_HOUR_MESSAGE = (
    "Hello again! 👋\n\n"
    "We are glad to have you here.\n\n"
    "Stay connected for more information, useful updates and insights. "
    "Thank you for being part of our community! 💙"
)

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Database (built-in sqlite3 — no external dependency)
# ---------------------------------------------------------------------------

def _db_connect() -> sqlite3.Connection:
    os.makedirs("/data", exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    return conn


def init_db_sync() -> None:
    conn = _db_connect()
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id          INTEGER PRIMARY KEY,
                chat_id          INTEGER NOT NULL,
                username         TEXT,
                first_name       TEXT,
                started_at       INTEGER NOT NULL,
                followup_5m_sent INTEGER DEFAULT 0,
                last_sent_at     INTEGER,
                next_send_at     INTEGER,
                is_active        INTEGER DEFAULT 1,
                blocked          INTEGER DEFAULT 0
            )
            """
        )
        conn.commit()
    finally:
        conn.close()
    logger.info("Database initialised at %s", DB_PATH)


async def init_db() -> None:
    await asyncio.to_thread(init_db_sync)


def _get_user_sync(user_id: int):
    conn = _db_connect()
    try:
        cur = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,))
        return cur.fetchone()
    finally:
        conn.close()


async def get_user(user_id: int):
    return await asyncio.to_thread(_get_user_sync, user_id)


def _upsert_user_sync(user_id, chat_id, username, first_name, now) -> None:
    conn = _db_connect()
    try:
        row = conn.execute(
            "SELECT * FROM users WHERE user_id = ?", (user_id,)
        ).fetchone()

        if row is None:
            next_send = now + 300
            followup_5m_sent = 0
        else:
            if row["is_active"] == 0:
                next_send = now + 7200
                followup_5m_sent = row["followup_5m_sent"]
            elif row["followup_5m_sent"] == 0:
                next_send = now + 300
                followup_5m_sent = 0
            else:
                next_send = row["next_send_at"]
                followup_5m_sent = row["followup_5m_sent"]

        conn.execute(
            """
            INSERT INTO users (
                user_id, chat_id, username, first_name,
                started_at, followup_5m_sent, next_send_at,
                is_active, blocked
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, 1, 0)
            ON CONFLICT(user_id) DO UPDATE SET
                chat_id          = excluded.chat_id,
                username         = excluded.username,
                first_name       = excluded.first_name,
                followup_5m_sent = excluded.followup_5m_sent,
                next_send_at     = excluded.next_send_at,
                is_active        = 1,
                blocked          = 0
            """,
            (
                user_id,
                chat_id,
                username,
                first_name,
                now,
                followup_5m_sent,
                next_send,
            ),
        )
        conn.commit()
    finally:
        conn.close()


async def upsert_user(user_id, chat_id, username, first_name, now) -> None:
    await asyncio.to_thread(
        _upsert_user_sync, user_id, chat_id, username, first_name, now
    )


def _set_active_sync(user_id: int, active: int, next_send_at=None) -> None:
    conn = _db_connect()
    try:
        if next_send_at is None:
            conn.execute(
                "UPDATE users SET is_active = ? WHERE user_id = ?",
                (active, user_id),
            )
        else:
            conn.execute(
                "UPDATE users SET is_active = ?, blocked = 0, next_send_at = ? "
                "WHERE user_id = ?",
                (active, next_send_at, user_id),
            )
        conn.commit()
    finally:
        conn.close()


async def set_active(user_id: int, active: int, next_send_at=None) -> None:
    await asyncio.to_thread(_set_active_sync, user_id, active, next_send_at)


def _due_users_sync(now: int):
    conn = _db_connect()
    try:
        cur = conn.execute(
            """
            SELECT user_id, chat_id, followup_5m_sent, last_sent_at
              FROM users
             WHERE is_active = 1
               AND blocked = 0
               AND next_send_at IS NOT NULL
               AND next_send_at <= ?
            """,
            (now,),
        )
        return cur.fetchall()
    finally:
        conn.close()


async def get_due_users(now: int):
    return await asyncio.to_thread(_due_users_sync, now)


def _mark_sent_sync(user_id: int, now: int, was_first: bool) -> None:
    conn = _db_connect()
    try:
        next_send = now + 7200
        if was_first:
            conn.execute(
                "UPDATE users SET followup_5m_sent = 1, last_sent_at = ?, "
                "next_send_at = ? WHERE user_id = ?",
                (now, next_send, user_id),
            )
        else:
            conn.execute(
                "UPDATE users SET last_sent_at = ?, next_send_at = ? "
                "WHERE user_id = ?",
                (now, next_send, user_id),
            )
        conn.commit()
    finally:
        conn.close()


async def mark_sent(user_id: int, now: int, was_first: bool) -> None:
    await asyncio.to_thread(_mark_sent_sync, user_id, now, was_first)


def _mark_blocked_sync(user_id: int) -> None:
    conn = _db_connect()
    try:
        conn.execute(
            "UPDATE users SET blocked = 1, is_active = 0 WHERE user_id = ?",
            (user_id,),
        )
        conn.commit()
    finally:
        conn.close()


async def mark_blocked(user_id: int) -> None:
    await asyncio.to_thread(_mark_blocked_sync, user_id)


# ---------------------------------------------------------------------------
# Command handlers
# ---------------------------------------------------------------------------

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    chat_id = update.effective_chat.id
    now = int(time.time())

    await upsert_user(user.id, chat_id, user.username, user.first_name, now)
    await update.message.reply_text(WELCOME_MESSAGE)
    logger.info("User %s started/resumed", user.id)


async def stop(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    await set_active(user_id, 0)
    await update.message.reply_text(
        "Automated messages have been stopped. You can resume at any time with /resume."
    )
    logger.info("User %s stopped", user_id)


async def resume(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    existing = await get_user(user_id)

    if existing is None:
        await update.message.reply_text(
            "Please use /start first to register with the bot."
        )
        return

    now = int(time.time())
    next_send = now + (300 if existing["followup_5m_sent"] == 0 else 7200)
    await set_active(user_id, 1, next_send_at=next_send)
    await update.message.reply_text("Automated messages have been resumed.")
    logger.info("User %s resumed", user_id)


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "Available commands:\n"
        "/start - Register and activate welcome messages\n"
        "/stop - Stop automated messages\n"
        "/resume - Resume automated messages\n"
        "/help - Show this help message"
    )


# ---------------------------------------------------------------------------
# Scheduled sender (plain asyncio — no job_queue, no extra dependency)
# ---------------------------------------------------------------------------

async def check_and_send(application: Application) -> None:
    now = int(time.time())
    due = await get_due_users(now)

    for row in due:
        user_id = row["user_id"]
        chat_id = row["chat_id"]
        was_first = row["followup_5m_sent"] == 0
        message = FIVE_MIN_MESSAGE if was_first else TWO_HOUR_MESSAGE

        try:
            await application.bot.send_message(chat_id=chat_id, text=message)
            await mark_sent(user_id, now, was_first)
            logger.info("Sent scheduled message to %s", user_id)
        except Forbidden:
            await mark_blocked(user_id)
            logger.warning("User %s blocked the bot; deactivated", user_id)
        except TelegramError as exc:
            logger.error("Send failed for %s: %s", user_id, exc)


async def scheduler_loop(application: Application) -> None:
    await asyncio.sleep(10)
    while True:
        try:
            await check_and_send(application)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("Scheduler loop error: %s", exc)
        await asyncio.sleep(60)


# ---------------------------------------------------------------------------
# Startup + main
# ---------------------------------------------------------------------------

async def post_init(application: Application) -> None:
    await init_db()
    await application.bot.set_my_commands(
        [
            ("start", "Register and activate welcome messages"),
            ("stop", "Stop automated messages"),
            ("resume", "Resume automated messages"),
            ("help", "Show available commands"),
        ]
    )
    me = await application.bot.get_me()
    logger.info("Bot @%s is ready", me.username)
    application.bot_data["scheduler_task"] = asyncio.create_task(
        scheduler_loop(application)
    )


def main() -> None:
    application = (
        ApplicationBuilder()
        .token(BOT_TOKEN)
        .post_init(post_init)
        .build()
    )

    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("stop", stop))
    application.add_handler(CommandHandler("resume", resume))
    application.add_handler(CommandHandler("help", help_command))

    application.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
