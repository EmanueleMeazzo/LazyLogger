"""Telegram transport: auth, commands, and the enqueue-only message handler.

Messages are not processed here. ``handle_message`` stores the raw update in
the durable capture queue, reacts 👀 and wakes the worker; ``pipeline.py``
does the rest. Commands are interactive and still call the agent directly.
"""

from __future__ import annotations

import asyncio
import json
from functools import wraps
from typing import TYPE_CHECKING, Callable

import structlog
from telegram import Update
from telegram.constants import ChatAction
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from .briefings import briefing, research
from .pipeline import ask_agent
from .utils import split_message, to_local, today_daily_note_path

if TYPE_CHECKING:
    from .config import Settings
    from .services import Services

logger = structlog.get_logger()

TROUBLE_REPLY = "I'm having trouble right now. Please try again in a moment."


def _check_authorized(update: Update, settings: Settings) -> bool:
    """IDs are authoritative when configured; usernames are only a fallback.

    A username can be changed and then claimed by someone else, so once
    TELEGRAM_AUTHORIZED_USER_IDS is set, usernames are deliberately ignored.
    """
    user = update.effective_user
    allowed_ids = settings.get_authorized_user_ids()
    if allowed_ids:
        authorized = user.id in allowed_ids
    else:
        authorized = bool(
            user.username and user.username.lower() in settings.get_authorized_users()
        )
    if authorized:
        return True
    logger.warning(
        "Unauthorized access attempt",
        user_id=user.id,
        username=user.username,
        first_name=user.first_name,
        last_name=user.last_name,
    )
    return False


def _require_auth(handler: Callable) -> Callable:
    """Decorator that rejects unauthorized users before the handler runs."""

    @wraps(handler)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        settings: Settings = context.application.bot_data["settings"]
        if not _check_authorized(update, settings):
            await _reply_with_typing(update, "Sorry, I'm not available for public use.")
            return
        return await handler(update, context)

    return wrapper


def _services(context: ContextTypes.DEFAULT_TYPE) -> Services:
    return context.application.bot_data["services"]


async def _send_response(update: Update, text: str) -> None:
    """Send a response, splitting into multiple messages if needed."""
    for chunk in split_message(text):
        await update.message.reply_text(chunk)


async def _reply_with_typing(update: Update, text: str) -> None:
    await update.message.chat.send_action(ChatAction.TYPING)
    await _send_response(update, text)


async def _invoke_and_reply(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    prompt: str,
) -> None:
    """Send typing indicator, invoke the agent, and reply (with error handling)."""
    services = _services(context)
    await update.message.chat.send_action(ChatAction.TYPING)
    try:
        response = await ask_agent(
            services, update.effective_chat.id, update.message.date, prompt
        )
        await _send_response(update, response)
    except Exception:
        logger.exception("Error invoking agent")
        await _reply_with_typing(update, TROUBLE_REPLY)


# --- Command Handlers ---


@_require_auth
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _reply_with_typing(
        update,
        "Hi! I'm LazyLogger, your personal archive assistant.\n\n"
        "Send me any message and I'll help you take notes, "
        "search your vault, or organize your thoughts.\n\n"
        "Recordings of longer meetings and audio captioned #meeting get full transcripts.\n\n"
        "Commands:\n"
        "/today - Show or create today's daily note\n"
        "/search <query> - Search the archive\n"
        "/brief [week] - Review today or the past seven days\n"
        "/research <topic> [since:YYYY-MM-DD] - Export matching links\n"
        "/read <path> - Read a specific note\n"
        "/status - Check agent health\n"
        "/help - Show this message"
    )


@_require_auth
async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _reply_with_typing(
        update,
        "Available commands:\n"
        "/today - Show or create today's daily note\n"
        "/search <query> - Search the archive\n"
        "/brief [week] - Review today or the past seven days\n"
        "/research <topic> [since:YYYY-MM-DD] - Export matching links\n"
        "/read <path> - Read a specific note\n"
        "/status - Check agent health\n"
        "/help - Show this message\n\n"
        "For meeting minutes, caption an audio file #meeting or #riunione.\n\n"
        "Or just send a natural language message:\n"
        '- "Add to today\'s notes: meeting with Silvia"\n'
        '- "What did I write about SOFIA last week?"\n'
        '- "Create a note called Projects/NewIdea"\n\n'
        "Plain statements are saved as memories in today's note. To force a question/lookup "
        'instead, end with "?" or start with "ask:" (e.g. "ask: my notes on SOFIA").\n\n'
        "👀 on your message means it's queued; ✍ means it's in the vault."
    )


@_require_auth
async def cmd_today(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    path = today_daily_note_path()
    prompt = (
        f"Read today's daily note at '{path}'. "
        "If it doesn't exist, create it using the daily note template."
    )
    await _invoke_and_reply(update, context, prompt)


@_require_auth
async def cmd_search(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = " ".join(context.args) if context.args else ""
    if not query:
        await _reply_with_typing(update, "Usage: /search <query>")
        return

    await _invoke_and_reply(
        update,
        context,
        f"Find notes matching: {query}. Use structured filters "
        "(person/project/tag/type/date/section) when the query implies them.",
    )


@_require_auth
async def cmd_brief(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.message.chat_id != update.effective_user.id:
        await update.message.reply_text("Use /brief in a private chat.")
        return
    if context.args and context.args != ["week"]:
        await update.message.reply_text("Usage: /brief or /brief week")
        return
    try:
        text = await asyncio.to_thread(
            briefing, _services(context).knowledge, to_local(update.message.date).date(),
            week=bool(context.args),
        )
    except Exception:
        logger.exception("Could not prepare briefing")
        text = TROUBLE_REPLY
    await update.message.reply_text(text or "No captures in this period.", disable_web_page_preview=True)


@_require_auth
async def cmd_research(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.message.chat_id != update.effective_user.id:
        await update.message.reply_text("Use /research in a private chat.")
        return
    try:
        document, caption = await asyncio.to_thread(
            research, _services(context).knowledge, context.args or [], to_local(update.message.date).date()
        )
    except ValueError:
        await update.message.reply_text("Usage: /research <topic> [since:YYYY-MM-DD]")
        return
    except Exception:
        logger.exception("Could not prepare research selection")
        await update.message.reply_text(TROUBLE_REPLY)
        return
    if document:
        await update.message.reply_document(
            document=document.encode(), filename="LazyLogger-Research.md", caption=caption
        )
    else:
        await update.message.reply_text(caption)


@_require_auth
async def cmd_read(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    path = " ".join(context.args) if context.args else ""
    if not path:
        await _reply_with_typing(update, "Usage: /read <path/to/note>")
        return

    await _invoke_and_reply(update, context, f"Read the note at: {path}")


@_require_auth
async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    services = _services(context)
    tool_names = [t.name for t in services.tools]
    counts = await asyncio.to_thread(services.queue.counts)
    await _reply_with_typing(
        update,
        "Status: Running\n"
        f"Tools loaded: {len(tool_names)}\n"
        f"Tools: {', '.join(tool_names) if tool_names else 'none'}\n"
        f"Capture queue: {counts['pending'] + counts['processing']} waiting, "
        f"{counts['failed']} failed\n"
        f"Your Telegram user ID: {update.effective_user.id} "
        "(put it in TELEGRAM_AUTHORIZED_USER_IDS)"
    )


# --- Messages: queue, then let the worker process ---


@_require_auth
async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Persist the raw update before anything can fail, react 👀, wake the worker."""
    message = update.message
    if message is None:
        return
    services = _services(context)
    try:
        job_id = await asyncio.to_thread(
            services.queue.enqueue,
            message.chat_id,
            message.message_id,
            json.loads(update.to_json()),
        )
    except Exception:
        logger.exception("Could not queue message", message_id=message.message_id)
        await _reply_with_typing(update, "I couldn't save that message. Please send it again.")
        return

    if job_id is None:
        logger.info("Ignoring a redelivered message", message_id=message.message_id)
        return
    try:
        await message.set_reaction("👀")
    except Exception:
        logger.debug("Could not set reaction", exc_info=True)
    if services.worker is not None:
        services.worker.notify()


def build_application(settings: Settings) -> Application:
    """Build the Telegram Application with all handlers registered."""
    app = Application.builder().token(settings.telegram_bot_token).build()

    # Store settings in bot_data for access in handlers
    app.bot_data["settings"] = settings

    # Register command handlers
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("today", cmd_today))
    app.add_handler(CommandHandler("search", cmd_search))
    app.add_handler(CommandHandler("read", cmd_read))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("brief", cmd_brief))
    app.add_handler(CommandHandler("research", cmd_research))

    # Natural language, audio, photos, and non-audio file attachments
    message_filter = (
        (
            filters.TEXT
            | filters.VOICE
            | filters.AUDIO
            | filters.PHOTO
            | filters.Document.AUDIO
            | filters.Document.ALL
        )
        & ~filters.COMMAND
    )
    app.add_handler(MessageHandler(message_filter, handle_message))

    return app
