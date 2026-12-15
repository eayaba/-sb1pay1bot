import logging
import os
import time

import aiosqlite
from telegram import Update
from telegram.error import Forbidden, TelegramError
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CommandHandler,
    ContextTypes,
)

# ---------------------------------------------------------------------------
# Configuration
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
# Database helpers
# ---------------------------------------------------------------------------

async def init_db() -> None:
    """Create the users table if it does not exist."""
    os.makedirs("/data", exist_ok=True)
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("PRAGMA journal_mode=WAL;")
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id        INTEGER PRIMARY KEY,
                chat_id        INTEGER NOT NULL,
                username       TEXT,
                first_name     TEXT,
                started_at     INTEGER NOT NULL,
                followup_5m_sent INTEGER DEFAULT 0,
                last_sent_at   INTEGER,
                next_send_at   INTEGER,
                is_active      INTEGER DEFAULT 1,
                blocked        INTEGER DEFAULT 0
            )
            """
        )
        await db.commit()
    logger.info("Database initialised at %s", DB_PATH)


async def get_user(user_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            "SELECT * FROM users WHERE user_id = ?", (user_id,)
        )
        return await cursor.fetchone()


async def upsert_user(user_id: int, chat_id: int, username, first_name, now: int) -> None:
    """
    Insert a new user or update an existing one.

    Scheduling rules:
    - New user: first follow-up after 5 minutes.
    - Existing active user who has not received the 5-minute message yet:
      keep or reset the 5-minute schedule.
    - Existing active user already in the 2-hour loop: keep current schedule.
    - User who had stopped (/stop) and now restarts: next message 2 hours later,
      so resuming does not immediately trigger a backlog.
    """
    existing = await get_user(user_id)

    if existing is None:
        next_send = now + 300  # 5 minutes
        followup_5m_sent = 0
    else:
        if existing["is_active"] == 0:
            # Reactivating after /stop
            next_send = now + 7200
            followup_5m_sent = existing["followup_5m_sent"]
        elif existing["followup_5m_sent"] == 0:
            # Still waiting for the first follow-up
            next_send = now + 300
            followup_5m_sent = 0
        else:
            # Already in the 2-hour loop; preserve the existing schedule
            next_send = existing["next_send_at"]
            followup_5m_sent = existing["followup_5m_sent"]

    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            INSERT INTO users (
                user_id, chat_id, username, first_name,
                started_at, followup_5m_sent, next_send_at,
                is_active, blocked
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, 1, 0)
            ON CONFLICT(user_id) DO UPDATE SET
                chat_id        = excluded.chat_id,
                username       = excluded.username,
                first_name     = excluded.first_name,
                followup_5m_sent = excluded.followup_5m_sent,
                next_send_at   = excluded.next_send_at,
                is_active      = 1,
                blocked        = 0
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
        await db.commit()


# ---------------------------------------------------------------------------
# Handlers
# ---------------------------------------------------------------------------

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    chat_id = update.effective_chat.id
    now = int(time.time())

    await upsert_user(user.id, chat_id, user.username, user.first_name, now)
    await update.message.reply_text(WELCOME_MESSAGE)
    logger.info("User %s started/resumed the bot", user.id)


async def stop(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE users SET is_active = 0 WHERE user_id = ?", (user_id,)
        )
        await db.commit()
    await update.message.reply_text(
        "Automated messages have been stopped. You can resume at any time with /resume."
    )
    logger.info("User %s stopped automated messages", user_id)


async def resume(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    now = int(time.time())
    existing = await get_user(user_id)

    if existing is None:
        await update.message.reply_text(
            "Please use /start first to register with the bot."
        )
        return

    # Schedule the next message 2 hours from now, or 5 minutes if the first
    # follow-up has not yet been delivered.
    next_send = now + (300 if existing["followup_5m_sent"] == 0 else 7200)

    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            UPDATE users
               SET is_active = 1, blocked = 0, next_send_at = ?
             WHERE user_id = ?
            """,
            (next_send, user_id),
        )
        await db.commit()
    await update.message.reply_text("Automated messages have been resumed.")
    logger.info("User %s resumed automated messages", user_id)


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    text = (
        "Available commands:\n"
        "/start - Register and activate welcome messages\n"
        "/stop - Stop automated messages\n"
        "/resume - Resume automated messages\n"
        "/help - Show this help message"
    )
    await update.message.reply_text(text)


# ---------------------------------------------------------------------------
# Scheduled message delivery
# ---------------------------------------------------------------------------

async def check_and_send(context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Runs every minute. Finds users whose next_send_at has passed and sends
    the appropriate message. Because the schedule is stored in SQLite, this
    survives bot restarts.
    """
    now = int(time.time())
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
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
        due_users = await cursor.fetchall()

    for row in due_users:
        await _send_scheduled(context, row, now)


async def _send_scheduled(context: ContextTypes.DEFAULT_TYPE, row, now: int) -> None:
    user_id = row["user_id"]
    chat_id = row["chat_id"]
    followup_5m_sent = row["followup_5m_sent"]

    if followup_5m_sent == 0:
        message = FIVE_MIN_MESSAGE
    else:
        message = TWO_HOUR_MESSAGE

    try:
        await context.bot.send_message(chat_id=chat_id, text=message)

        # Only advance the schedule after a successful send.
        next_send = now + 7200
        async with aiosqlite.connect(DB_PATH) as db:
            if followup_5m_sent == 0:
                await db.execute(
                    """
                    UPDATE users
                       SET followup_5m_sent = 1,
                           last_sent_at = ?,
                           next_send_at = ?
                     WHERE user_id = ?
                    """,
                    (now, next_send, user_id),
                )
            else:
                await db.execute(
                    """
                    UPDATE users
                       SET last_sent_at = ?,
                           next_send_at = ?
                     WHERE user_id = ?
                    """,
                    (now, next_send, user_id),
                )
            await db.commit()

        logger.info("Sent scheduled message to user %s", user_id)

    except Forbidden:
        # User blocked the bot; deactivate so we do not keep trying.
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute(
                "UPDATE users SET blocked = 1, is_active = 0 WHERE user_id = ?",
                (user_id,),
            )
            await db.commit()
        logger.warning("User %s blocked the bot; deactivated", user_id)

    except TelegramError as exc:
        # Temporary Telegram failure: do not advance next_send_at, so the
        # message will be retried on the next minute tick.
        logger.error("Failed to send to user %s: %s", user_id, exc)


# ---------------------------------------------------------------------------
# Application entry point
# ---------------------------------------------------------------------------

async def post_init(application: Application) -> None:
    """Runs after the application is built, before polling starts."""
    await init_db()
    await application.bot.set_my_commands(
        [
            ("start", "Register and activate welcome messages"),
            ("stop", "Stop automated messages"),
            ("resume", "Resume automated messages"),
            ("help", "Show available commands"),
        ]
    )
    logger.info("Bot @%s is ready", (await application.bot.get_me()).username)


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

    # One lightweight tick per minute checks the database for due messages.
    # This is restart-safe and avoids in-memory job loss.
    application.job_queue.run_repeating(check_and_send, interval=60, first=10)

    application.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
