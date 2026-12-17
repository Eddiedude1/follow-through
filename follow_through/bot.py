import asyncio
import logging
import subprocess
from pathlib import Path
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import anthropic
import telegram
from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import ApplicationBuilder, CallbackQueryHandler, CommandHandler, MessageHandler, filters

from follow_through import agent, config, db

logger = logging.getLogger(__name__)

# How many recent chat entries (user + bot turns) the agent gets as context,
# so replies like "that one is completed" can be resolved.
HISTORY_LIMIT = 10

# Single source of truth for the commands: drives /help and the menu Telegram
# shows when you type "/". A test keeps this in step with the registered handlers.
BOT_COMMANDS = [
    ("open", "List open commitments"),
    ("week", "What's due this week"),
    ("feedback", "Flag something that felt off (reply to a message)"),
    ("help", "Show available commands"),
]


def _is_authorized_chat(chat_id) -> bool:
    configured = config.TELEGRAM_CHAT_ID
    if not configured:
        return False
    return str(chat_id) == str(configured)


def _reply_text_or_fallback(text: str) -> str:
    if not text or not text.strip():
        return "(no response text)"
    # Replies go out as plain text, so markdown bold shows up as literal **.
    return text.replace("**", "")


def _remember(context, role: str, text: str) -> None:
    history = context.bot_data.setdefault("history", [])
    history.append({"role": role, "content": text})
    del history[:-HISTORY_LIMIT]


def _today() -> date:
    return datetime.now(ZoneInfo(config.TIMEZONE)).date()


def _format_commitment_line(commitment: dict, today: date) -> str:
    overdue = ", overdue" if commitment["due"] < today.isoformat() else ""
    return f"- #{commitment['id']} {commitment['act']} (due {commitment['due']}{overdue})"


def _build_commitment_keyboard(commitment_id: int) -> InlineKeyboardMarkup:
    buttons = [
        InlineKeyboardButton("Confirm", callback_data=f"confirm:{commitment_id}"),
        InlineKeyboardButton("Edit due date", callback_data=f"edit_due:{commitment_id}"),
        InlineKeyboardButton("Dismiss", callback_data=f"dismiss:{commitment_id}"),
        InlineKeyboardButton("Done", callback_data=f"done:{commitment_id}"),
    ]
    return InlineKeyboardMarkup([buttons])


def _build_done_dismiss_keyboard(commitment_id: int) -> InlineKeyboardMarkup:
    buttons = [
        InlineKeyboardButton("Edit due date", callback_data=f"edit_due:{commitment_id}"),
        InlineKeyboardButton("Dismiss", callback_data=f"dismiss:{commitment_id}"),
        InlineKeyboardButton("Done", callback_data=f"done:{commitment_id}"),
    ]
    return InlineKeyboardMarkup([buttons])


async def handle_done_reply(update, context) -> None:
    conn = context.bot_data["conn"]
    client = context.bot_data["client"]
    commitment_id = context.user_data.pop("pending_done")
    reaction_text = update.message.text

    message = (
        f"Commitment id {commitment_id} is done. "
        f"Her reaction: {reaction_text}. Call mark_done for it."
    )
    result = await asyncio.to_thread(agent.run_agent, conn, message, client)
    await update.message.reply_text(_reply_text_or_fallback(result.final_text))


async def handle_message(update, context) -> None:
    if not _is_authorized_chat(update.effective_chat.id):
        return

    conn = context.bot_data["conn"]

    if "pending_edit_due" in context.user_data:
        commitment_id = context.user_data["pending_edit_due"]
        new_due_text = update.message.text.strip()
        try:
            new_due = date.fromisoformat(new_due_text)
        except ValueError:
            await update.message.reply_text(
                "That doesn't look like a date. Please use YYYY-MM-DD."
            )
            return

        context.user_data.pop("pending_edit_due")
        db.update_commitment_due(conn, commitment_id, new_due.isoformat())

        reminder = db.get_unsent_reminder_for_commitment(conn, commitment_id)
        if reminder is not None:
            old_when = datetime.fromisoformat(reminder["when_ts"])
            new_when = old_when.replace(year=new_due.year, month=new_due.month, day=new_due.day)
            db.update_reminder_when(conn, reminder["id"], new_when.isoformat())

        await update.message.reply_text("Due date updated.")
        return

    if "pending_done" in context.user_data:
        await handle_done_reply(update, context)
        return

    client = context.bot_data["client"]
    before_ids = {c["id"] for c in db.list_open_commitments(conn)}
    history = list(context.bot_data.get("history", []))
    result = await asyncio.to_thread(
        agent.run_agent, conn, update.message.text, client, history=history
    )
    after = db.list_open_commitments(conn)
    new_commitments = [c for c in after if c["id"] not in before_ids]

    reply = _reply_text_or_fallback(result.final_text)
    _remember(context, "user", update.message.text)
    _remember(context, "assistant", reply)
    await update.message.reply_text(reply)
    for commitment in new_commitments:
        await update.message.reply_text(
            f"{commitment['act']} — due {commitment['due']}",
            reply_markup=_build_commitment_keyboard(commitment["id"]),
        )


def _git_version() -> str:
    # Which code produced a given reply; saved with every feedback flag.
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=Path(__file__).parent,
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
        )
        return result.stdout.strip() or "unknown"
    except Exception:
        return "unknown"


async def handle_feedback(update, context) -> None:
    if not _is_authorized_chat(update.effective_chat.id):
        return

    parts = (update.message.text or "").split(maxsplit=1)
    note = parts[1].strip() if len(parts) > 1 else ""
    replied_to = update.message.reply_to_message
    replied_to_text = (replied_to.text or "") if replied_to is not None else ""

    if not note and not replied_to_text:
        await update.message.reply_text(
            "Reply to a message with /feedback and a few words, "
            "or send /feedback followed by what felt off."
        )
        return

    # Deliberately no model call and no entry in the chat history: flags are
    # about the conversation, so they must not become part of it.
    flag_id = db.insert_feedback(
        context.bot_data["conn"],
        note,
        replied_to_text,
        list(context.bot_data.get("history", [])),
        context.bot_data.get("code_version", "unknown"),
    )
    await update.message.reply_text(f"Logged #{flag_id}")


async def handle_help(update, context) -> None:
    if not _is_authorized_chat(update.effective_chat.id):
        return

    lines = [f"/{name} - {description}" for name, description in BOT_COMMANDS]
    await update.message.reply_text(
        "Commands:\n"
        + "\n".join(lines)
        + "\n\nOr just send a message: tell me what she mentioned, "
        "say when something is done, or ask me for ideas."
    )


async def handle_open(update, context) -> None:
    if not _is_authorized_chat(update.effective_chat.id):
        return

    conn = context.bot_data["conn"]
    commitments = db.list_open_commitments(conn)
    if not commitments:
        await update.message.reply_text("Nothing open right now.")
        return
    today = _today()
    for commitment in commitments:
        await update.message.reply_text(
            _format_commitment_line(commitment, today),
            reply_markup=_build_done_dismiss_keyboard(commitment["id"]),
        )


async def handle_week(update, context) -> None:
    if not _is_authorized_chat(update.effective_chat.id):
        return

    conn = context.bot_data["conn"]
    client = context.bot_data.get("client")

    today = _today()
    cutoff = (today + timedelta(days=7)).isoformat()
    due_this_week = [c for c in db.list_open_commitments(conn) if c["due"] <= cutoff]

    if due_this_week:
        lines = [_format_commitment_line(c, today) for c in due_this_week]
        week_text = "Due this week:\n" + "\n".join(lines)
    else:
        week_text = "Nothing due this week."
    await update.message.reply_text(week_text)
    shown = [week_text]

    suggestion = await asyncio.to_thread(agent.get_proactive_suggestion, conn, client)
    if suggestion is not None:
        idea_text = f"Idea: {suggestion}"
        await update.message.reply_text(idea_text)
        shown.append(idea_text)

    # Remember what the user saw, so a follow-up like "that one is done" has a referent.
    _remember(context, "user", "/week")
    _remember(context, "assistant", "\n\n".join(shown))


async def _handle_confirm(conn, query, commitment_id, context) -> None:
    await query.answer()
    await query.edit_message_text(
        "Confirmed.", reply_markup=_build_done_dismiss_keyboard(commitment_id)
    )


async def _handle_edit_due(conn, query, commitment_id, context) -> None:
    context.user_data["pending_edit_due"] = commitment_id
    await query.answer()
    await query.edit_message_text("What's the new due date? (YYYY-MM-DD)")


async def _handle_dismiss(conn, query, commitment_id, context) -> None:
    db.dismiss_commitment(conn, commitment_id)
    await query.answer()
    await query.edit_message_text("Dismissed.")


async def _handle_done(conn, query, commitment_id, context) -> None:
    context.user_data["pending_done"] = commitment_id
    await query.answer()
    await query.edit_message_text("How did it go? One line on her reaction.")


_BUTTON_HANDLERS = {
    "confirm": _handle_confirm,
    "edit_due": _handle_edit_due,
    "dismiss": _handle_dismiss,
    "done": _handle_done,
}


async def handle_button(update, context) -> None:
    if not _is_authorized_chat(update.effective_chat.id):
        return

    query = update.callback_query
    action, _, commitment_id_str = query.data.partition(":")
    commitment_id = int(commitment_id_str)
    conn = context.bot_data["conn"]
    await _BUTTON_HANDLERS[action](conn, query, commitment_id, context)


async def handle_unsupported(update, context) -> None:
    # Photos, stickers, voice notes and files have no text for the agent to read.
    # Say so instead of leaving the owner wondering why nothing came back.
    if not _is_authorized_chat(update.effective_chat.id):
        return

    await update.message.reply_text(
        "I only read text messages for now. Type it out and I'll capture it."
    )


_GENERIC_ERROR_MESSAGE = "Something went wrong handling that. Try again?"
_CLAUDE_KEY_REJECTED_MESSAGE = (
    "I can't reach Claude: my API key was rejected (expired or revoked). "
    "Replace ANTHROPIC_API_KEY in .env on the Pi and restart follow-through-bot."
)
_CLAUDE_NO_CREDIT_MESSAGE = (
    "I can't reach Claude: the Anthropic account has no credit left. "
    "Add credit in the Anthropic console."
)
_CLAUDE_SPEND_LIMIT_MESSAGE = (
    "I can't reach Claude: the Anthropic spend limit has been reached. "
    "Raise it, or wait for it to reset, in the Anthropic console."
)


def _claude_failure_message(error: BaseException | None) -> str | None:
    # A rejected key or an empty balance fails every message until someone acts,
    # so say so plainly. Any other error keeps the generic reply.
    if isinstance(error, (anthropic.AuthenticationError, anthropic.PermissionDeniedError)):
        return _CLAUDE_KEY_REJECTED_MESSAGE
    if isinstance(error, anthropic.APIStatusError) and error.status_code == 402:
        return _CLAUDE_NO_CREDIT_MESSAGE
    if isinstance(error, anthropic.BadRequestError):
        text = str(error).lower()
        if "credit balance" in text:
            return _CLAUDE_NO_CREDIT_MESSAGE
        if "usage limits" in text:
            return _CLAUDE_SPEND_LIMIT_MESSAGE
    return None


async def handle_error(update, context) -> None:
    logger.error("Unhandled exception in bot handler", exc_info=context.error)
    if update is not None and getattr(update, "effective_chat", None) is not None:
        try:
            await update.effective_chat.send_message(
                _claude_failure_message(context.error) or _GENERIC_ERROR_MESSAGE
            )
        except Exception:
            pass


async def _register_commands(application) -> None:
    # Populates the "/" menu in Telegram. A convenience only, so never let a
    # failure here (e.g. a network blip at startup) stop the bot.
    try:
        await application.bot.set_my_commands(
            [telegram.BotCommand(name, description) for name, description in BOT_COMMANDS]
        )
    except Exception as e:
        logger.warning("Could not register the Telegram command menu: %s", e)


def send_reminder(reminder: dict) -> None:
    async def _send():
        bot_client = telegram.Bot(token=config.TELEGRAM_BOT_TOKEN)
        await bot_client.send_message(chat_id=config.TELEGRAM_CHAT_ID, text=reminder["text"])

    asyncio.run(_send())


def build_app():
    conn = db.connect(config.DB_PATH)
    db.init_schema(conn)
    client = anthropic.Anthropic(api_key=config.ANTHROPIC_API_KEY)

    app = (
        ApplicationBuilder()
        .token(config.TELEGRAM_BOT_TOKEN)
        .connect_timeout(20.0)
        .read_timeout(20.0)
        .write_timeout(20.0)
        .pool_timeout(5.0)
        .get_updates_connect_timeout(20.0)
        .get_updates_read_timeout(20.0)
        .get_updates_write_timeout(20.0)
        .get_updates_pool_timeout(5.0)
        .post_init(_register_commands)
        .build()
    )
    app.bot_data["conn"] = conn
    app.bot_data["client"] = client
    app.bot_data["code_version"] = _git_version()

    app.add_handler(CommandHandler("feedback", handle_feedback))
    app.add_handler(CommandHandler("help", handle_help))
    app.add_handler(CommandHandler("open", handle_open))
    app.add_handler(CommandHandler("week", handle_week))
    app.add_handler(CallbackQueryHandler(handle_button))
    app.add_handler(
        MessageHandler(filters.UpdateType.MESSAGE & filters.TEXT & ~filters.COMMAND, handle_message)
    )
    app.add_handler(
        MessageHandler(
            filters.UpdateType.MESSAGE
            & ~filters.TEXT
            & ~filters.COMMAND
            & ~filters.StatusUpdate.ALL,
            handle_unsupported,
        )
    )
    app.add_error_handler(handle_error)

    return app


def main() -> None:
    app = build_app()
    app.run_polling()


if __name__ == "__main__":
    main()
