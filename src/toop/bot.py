from __future__ import annotations

import logging
from datetime import UTC, datetime, time
from zoneinfo import ZoneInfo

from telegram import BotCommand, BotCommandScopeChat, BotCommandScopeDefault, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    MessageHandler,
    PollAnswerHandler,
    TypeHandler,
    filters,
)

from toop import vote_app
from toop.commands import menu_commands
from toop.config import settings
from toop.db import get_connection, init_db
from toop.handlers.alerts import dk_alert_job
from toop.handlers.change_player import (
    handle_change_player,
    handle_change_promote_callback,
    handle_change_remove_callback,
)
from toop.handlers.events import (
    handle_pause_events,
    handle_pause_events_dur_callback,
    handle_resume_events,
)
from toop.handlers.health import handle_coverage, handle_health
from toop.handlers.help import handle_help
from toop.handlers.ops import handle_backup_db, handle_version
from toop.handlers.poll import handle_poll_answer, weekly_attendance_job
from toop.handlers.revote import handle_revote_ping, revote_nudge_job
from toop.handlers.roster import (
    handle_add_ghost,
    handle_add_pick_callback,
    handle_add_player,
    handle_add_player_text,
    handle_contacts,
    handle_disable_callback,
    handle_disable_voting,
    handle_dk_report,
    handle_enable_callback,
    handle_enable_voting,
    handle_link_ghost_callback,
    handle_link_player,
    handle_link_real_callback,
    handle_list_players,
    handle_pause_dur_callback,
    handle_pause_pick_callback,
    handle_pause_voting,
    handle_remove_callback,
    handle_remove_player,
    handle_rename,
    handle_rename_callback,
    handle_rename_text,
    handle_set_photo,
    handle_set_photo_callback,
    handle_set_photo_photo,
    handle_set_photo_text,
    handle_unset_photo,
    handle_unset_photo_callback,
)
from toop.handlers.sessions import (
    handle_list_sessions,
    handle_open_session,
)
from toop.handlers.snapshot import (
    auto_snapshot_job,
    handle_publish,
    handle_snapshot,
    handle_swap,
)
from toop.handlers.vote_widget import handle_widget_query
from toop.handlers.voting import (
    handle_nudge,
    handle_start,
    handle_vote_callback,
    handle_vote_command,
)
from toop.sessions import to_ptb_weekday

logger = logging.getLogger(__name__)


async def _register_commands(app: Application) -> None:
    """Push the command list to Telegram so the `/` menu stays in sync.

    Public commands go to the default scope (every user); the full list goes to
    the admin's private chat — a chat-scope set_my_commands replaces the default
    for that chat, so the admin needs the public commands included too. Admin id
    of 0 (unset) skips the admin scope entirely.
    """

    def _to_bot_commands(admin: bool) -> list[BotCommand]:
        return [BotCommand(c.name, c.short()) for c in menu_commands(admin=admin)]

    await app.bot.set_my_commands(_to_bot_commands(admin=False), scope=BotCommandScopeDefault())
    admin_id = settings.ADMIN_TELEGRAM_ID
    if admin_id != 0:
        await app.bot.set_my_commands(
            _to_bot_commands(admin=True), scope=BotCommandScopeChat(chat_id=admin_id)
        )


# Telegram's default update set (everything but chat_member and the reaction
# updates) plus widget_query, which Bot API 10.4 only sends when asked for by
# name. The widget handler sits alone in its own group: a TypeHandler matches
# every update, and in a shared group it would swallow commands and callbacks.
_DEFAULT_EXCLUDED_UPDATES = frozenset(
    {Update.CHAT_MEMBER, Update.MESSAGE_REACTION, Update.MESSAGE_REACTION_COUNT}
)
VOTE_APP_RUNNER = "vote_app_runner"

ALLOWED_UPDATES = [u for u in Update.ALL_TYPES if u not in _DEFAULT_EXCLUDED_UPDATES] + [
    "widget_query"
]
WIDGET_HANDLER_GROUP = 10


class _RedactingFormatter(logging.Formatter):
    """Replace the bot token in the fully formatted log line, traceback
    included. Telegram API URLs carry it (``/bot<token>/getMe``), and PTB's
    InvalidToken error quotes it, so any logger could otherwise leak it."""

    def __init__(self, fmt: str, token: str) -> None:
        super().__init__(fmt)
        self._token = token

    def format(self, record: logging.LogRecord) -> str:
        text = super().format(record)
        return text.replace(self._token, "<BOT_TOKEN>") if self._token else text


def configure_logging(token: str, handlers: list[logging.Handler] | None = None) -> None:
    """INFO logging with the bot token redacted. httpx logs every request URL at
    INFO, so it is raised to WARNING: one line per poll was noise that also
    carried the token."""
    logging.basicConfig(level=logging.INFO, handlers=handlers, force=True)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    formatter = _RedactingFormatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s", token)
    for handler in logging.getLogger().handlers:
        handler.setFormatter(formatter)


async def _start_vote_app(app: Application) -> None:
    """Serve the rating Mini App (toop/vote_app.py) when VOTE_APP_URL is set."""
    if not settings.VOTE_APP_URL:
        return
    web_app = vote_app.build_app(
        app.bot_data["conn"], settings.BOT_TOKEN, settings.BOT_LANG, app.bot_data
    )
    try:
        app.bot_data[VOTE_APP_RUNNER] = await vote_app.start_server(
            web_app, settings.VOTE_APP_HOST, settings.VOTE_APP_PORT
        )
    except OSError as exc:
        # A taken port must not stop the bot: /vote's «با دکمه‌ها» still works.
        logger.error("vote app could not start on port %s: %s", settings.VOTE_APP_PORT, exc)


async def _stop_vote_app(app: Application) -> None:
    runner = app.bot_data.pop(VOTE_APP_RUNNER, None)
    if runner is not None:
        await runner.cleanup()


async def _post_init(app: Application) -> None:
    await _register_commands(app)
    await _start_vote_app(app)


def main() -> None:
    """Entry point for the توپ bot."""
    configure_logging(settings.BOT_TOKEN)

    settings.require_runtime()
    conn = get_connection(settings.DATABASE_PATH)
    init_db(conn)

    app = (
        Application.builder()
        .token(settings.BOT_TOKEN)
        .post_init(_post_init)
        .post_shutdown(_stop_vote_app)
        .build()
    )
    app.bot_data["conn"] = conn
    app.bot_data["started_at"] = datetime.now(UTC)

    app.add_handler(CommandHandler("add_player", handle_add_player))
    app.add_handler(CommandHandler("remove_player", handle_remove_player))
    app.add_handler(CommandHandler("pause_voting", handle_pause_voting))
    app.add_handler(CommandHandler("disable_voting", handle_disable_voting))
    app.add_handler(CommandHandler("enable_voting", handle_enable_voting))
    app.add_handler(CommandHandler("dk_report", handle_dk_report))
    app.add_handler(CommandHandler("add_ghost", handle_add_ghost))
    app.add_handler(CommandHandler("link_player", handle_link_player))
    app.add_handler(CommandHandler("list_players", handle_list_players))
    app.add_handler(CommandHandler("rename", handle_rename))
    app.add_handler(CommandHandler("set_photo", handle_set_photo))
    app.add_handler(CommandHandler("unset_photo", handle_unset_photo))
    app.add_handler(CommandHandler("contacts", handle_contacts))
    app.add_handler(CommandHandler("open_session", handle_open_session))
    app.add_handler(CommandHandler("sessions", handle_list_sessions))
    app.add_handler(CommandHandler("pause_events", handle_pause_events))
    app.add_handler(CommandHandler("resume_events", handle_resume_events))
    app.add_handler(CommandHandler("start", handle_start))
    app.add_handler(CommandHandler("vote", handle_vote_command))
    app.add_handler(CommandHandler("help", handle_help))
    app.add_handler(CommandHandler("nudge", handle_nudge))
    app.add_handler(CommandHandler("revote_ping", handle_revote_ping))
    app.add_handler(CommandHandler("snapshot", handle_snapshot))
    app.add_handler(CommandHandler("swap", handle_swap))
    app.add_handler(CommandHandler("change_player", handle_change_player))
    app.add_handler(CommandHandler("publish", handle_publish))
    app.add_handler(CommandHandler("health", handle_health))
    app.add_handler(CommandHandler("coverage", handle_coverage))
    app.add_handler(CommandHandler("version", handle_version))
    app.add_handler(CommandHandler("backup_db", handle_backup_db))

    if app.job_queue is not None:
        weekday = to_ptb_weekday(settings.SESSION_WEEKDAY)
        app.job_queue.run_daily(
            auto_snapshot_job,
            time=time(hour=settings.SNAPSHOT_HOUR, minute=0, tzinfo=UTC),
            days=(weekday,),
            name="auto_snapshot",
        )
        logger.info(
            "auto_snapshot scheduled: weekday=%s hour=%s UTC",
            settings.SESSION_WEEKDAY,
            settings.SNAPSHOT_HOUR,
        )
        app.job_queue.run_daily(
            dk_alert_job,
            time=time(hour=settings.SNAPSHOT_HOUR, minute=0, tzinfo=UTC),
            name="dk_alert",
        )
        logger.info("dk_alert scheduled daily at hour=%s UTC", settings.SNAPSHOT_HOUR)
        poll_weekday = to_ptb_weekday(settings.SESSION_POLL_WEEKDAY)
        app.job_queue.run_daily(
            weekly_attendance_job,
            time=time(
                hour=settings.SESSION_POLL_HOUR, minute=0, tzinfo=ZoneInfo(settings.SESSION_POLL_TZ)
            ),
            days=(poll_weekday,),
            name="attendance_poll",
        )
        logger.info(
            "attendance_poll scheduled: weekday=%s hour=%s %s",
            settings.SESSION_POLL_WEEKDAY,
            settings.SESSION_POLL_HOUR,
            settings.SESSION_POLL_TZ,
        )
        revote_weekday = to_ptb_weekday(settings.REVOTE_NUDGE_WEEKDAY)
        app.job_queue.run_daily(
            revote_nudge_job,
            time=time(
                hour=settings.REVOTE_NUDGE_HOUR,
                minute=0,
                tzinfo=ZoneInfo(settings.SESSION_POLL_TZ),
            ),
            days=(revote_weekday,),
            name="revote_nudge",
        )
        logger.info(
            "revote_nudge scheduled: weekday=%s hour=%s %s",
            settings.REVOTE_NUDGE_WEEKDAY,
            settings.REVOTE_NUDGE_HOUR,
            settings.SESSION_POLL_TZ,
        )
    app.add_handler(PollAnswerHandler(handle_poll_answer))
    app.add_handler(CallbackQueryHandler(handle_vote_callback, pattern=r"^v:"))
    app.add_handler(CallbackQueryHandler(handle_rename_callback, pattern=r"^rename:"))
    app.add_handler(CallbackQueryHandler(handle_set_photo_callback, pattern=r"^setphoto:"))
    app.add_handler(CallbackQueryHandler(handle_unset_photo_callback, pattern=r"^unsetphoto:"))
    app.add_handler(CallbackQueryHandler(handle_remove_callback, pattern=r"^rmpick:"))
    app.add_handler(CallbackQueryHandler(handle_disable_callback, pattern=r"^dispick:"))
    app.add_handler(CallbackQueryHandler(handle_change_remove_callback, pattern=r"^cprm:"))
    app.add_handler(CallbackQueryHandler(handle_change_promote_callback, pattern=r"^cpadd:"))
    app.add_handler(CallbackQueryHandler(handle_enable_callback, pattern=r"^enpick:"))
    app.add_handler(CallbackQueryHandler(handle_pause_pick_callback, pattern=r"^pausepick:"))
    app.add_handler(CallbackQueryHandler(handle_pause_dur_callback, pattern=r"^pausedur:"))
    app.add_handler(CallbackQueryHandler(handle_pause_events_dur_callback, pattern=r"^evpausedur:"))
    app.add_handler(CallbackQueryHandler(handle_link_ghost_callback, pattern=r"^lnkghost:"))
    app.add_handler(CallbackQueryHandler(handle_link_real_callback, pattern=r"^lnkreal:"))
    app.add_handler(CallbackQueryHandler(handle_add_pick_callback, pattern=r"^addpick:"))
    # Lower-priority groups so /commands still reach their CommandHandler above.
    # Each consumes a private text only when its own flow is pending; rename and
    # add live in separate groups so both get to inspect every private message.
    app.add_handler(
        MessageHandler(filters.TEXT & filters.ChatType.PRIVATE, handle_rename_text),
        group=1,
    )
    app.add_handler(
        MessageHandler(filters.TEXT & filters.ChatType.PRIVATE, handle_add_player_text),
        group=2,
    )
    # /set_photo: a private photo fulfils a pending capture; a private text while
    # pending nudges or cancels. Separate groups so each sees every DM message.
    app.add_handler(
        MessageHandler(filters.PHOTO & filters.ChatType.PRIVATE, handle_set_photo_photo),
        group=3,
    )
    app.add_handler(
        MessageHandler(filters.TEXT & filters.ChatType.PRIVATE, handle_set_photo_text),
        group=4,
    )

    app.add_handler(TypeHandler(Update, handle_widget_query), group=WIDGET_HANDLER_GROUP)

    logger.info(
        "توپ starting (admin=%s, group=%s)",
        settings.ADMIN_TELEGRAM_ID,
        settings.GROUP_CHAT_ID,
    )
    app.run_polling(allowed_updates=ALLOWED_UPDATES)  # pragma: no cover


if __name__ == "__main__":  # pragma: no cover
    main()
