from __future__ import annotations

import logging
import runpy
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

import toop.bot as bot
from toop.config import settings


@pytest.fixture
def patched_main(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    """Patch every runtime dependency of bot.main() and return the mock app."""
    fake_settings = MagicMock(
        BOT_TOKEN="token",
        DATABASE_PATH="/tmp/toop-test.db",
        SESSION_WEEKDAY="Monday",
        SNAPSHOT_HOUR=12,
        SESSION_POLL_WEEKDAY="Thursday",
        SESSION_POLL_HOUR=20,
        SESSION_POLL_TZ="America/Vancouver",
        REVOTE_NUDGE_WEEKDAY="Tuesday",
        REVOTE_NUDGE_HOUR=19,
        ADMIN_TELEGRAM_ID=42,
        GROUP_CHAT_ID=-100123,
    )
    monkeypatch.setattr(bot, "settings", fake_settings)
    monkeypatch.setattr(bot, "get_connection", lambda _path: MagicMock())
    monkeypatch.setattr(bot, "init_db", lambda _conn: None)

    mock_app = MagicMock()
    mock_app.bot_data = {}
    fake_application = MagicMock()
    # builder().token().post_init().post_shutdown().build() returns the mock app.
    builder = fake_application.builder.return_value
    chain = builder.token.return_value.post_init.return_value
    chain.post_shutdown.return_value.build.return_value = mock_app
    monkeypatch.setattr(bot, "Application", fake_application)
    mock_app._builder = builder
    return mock_app


def test_main_registers_all_handlers_and_schedules_snapshot(
    patched_main: MagicMock,
) -> None:
    mock_app = patched_main
    mock_app.job_queue = MagicMock()

    bot.main()

    # 30 command + 15 callback-query + 1 poll-answer + 4 message + 1 widget handlers.
    assert mock_app.add_handler.call_count == 51
    assert mock_app.job_queue.run_daily.call_count == 4
    # Jobs must be scheduled on PTB's weekday numbering (0=Sunday..6=Saturday),
    # NOT datetime's Monday=0 — else every job fires a day early. With the fake
    # settings (session Monday, poll Thursday): snapshot→1 (Mon), poll→4 (Thu).
    days_by_name = {
        call.kwargs["name"]: call.kwargs["days"]
        for call in mock_app.job_queue.run_daily.call_args_list
        if "days" in call.kwargs
    }
    assert days_by_name["auto_snapshot"] == (1,)
    assert days_by_name["attendance_poll"] == (4,)
    assert days_by_name["revote_nudge"] == (2,)
    assert "conn" in mock_app.bot_data
    assert "started_at" in mock_app.bot_data
    # Command registration and the Mini App server start in post_init and stop
    # in post_shutdown.
    chain = mock_app._builder.token.return_value
    chain.post_init.assert_called_once_with(bot._post_init)
    chain.post_init.return_value.post_shutdown.assert_called_once_with(bot._stop_vote_app)
    mock_app.run_polling.assert_called_once()


def test_main_skips_scheduling_when_no_job_queue(patched_main: MagicMock) -> None:
    mock_app = patched_main
    mock_app.job_queue = None

    bot.main()

    # Handlers still register even without a job queue.
    assert mock_app.add_handler.call_count == 51
    mock_app.run_polling.assert_called_once()


async def test_register_commands_sets_default_and_admin_scopes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(bot, "settings", MagicMock(ADMIN_TELEGRAM_ID=42))
    app = MagicMock()
    app.bot.set_my_commands = AsyncMock()

    await bot._register_commands(app)

    # One call for the default (public) scope, one for the admin chat scope.
    assert app.bot.set_my_commands.await_count == 2
    public_call, admin_call = app.bot.set_my_commands.await_args_list
    public_cmds = public_call.args[0]
    admin_cmds = admin_call.args[0]
    public_names = {c.command for c in public_cmds}
    admin_names = {c.command for c in admin_cmds}
    assert public_names == {"start", "vote", "help"}
    # Admin scope shows the full list, including the public commands.
    assert public_names <= admin_names
    assert "backup_db" in admin_names
    assert admin_call.kwargs["scope"].chat_id == 42


async def test_register_commands_skips_admin_scope_when_unset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(bot, "settings", MagicMock(ADMIN_TELEGRAM_ID=0))
    app = MagicMock()
    app.bot.set_my_commands = AsyncMock()

    await bot._register_commands(app)

    # Only the default scope is registered when no admin is configured.
    assert app.bot.set_my_commands.await_count == 1


def test_registered_commands_match_the_command_list(patched_main: MagicMock) -> None:
    from telegram.ext import CommandHandler

    from toop.commands import COMMANDS

    mock_app = patched_main
    mock_app.job_queue = None

    bot.main()

    registered: set[str] = set()
    for call in mock_app.add_handler.call_args_list:
        handler = call.args[0]
        if isinstance(handler, CommandHandler):
            registered |= set(handler.commands)
    assert registered == {c.name for c in COMMANDS}


def test_dunder_main_module_imports() -> None:
    import toop.__main__ as entry

    assert entry.main is bot.main


def test_python_dash_m_toop_starts_the_bot(monkeypatch: pytest.MonkeyPatch) -> None:
    started = MagicMock()
    monkeypatch.setattr(bot, "main", started)
    monkeypatch.delitem(sys.modules, "toop.__main__", raising=False)
    runpy.run_module("toop", run_name="__main__")
    started.assert_called_once_with()


def test_python_dash_m_toop_bot_starts_polling(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Runs the real entry point; only Telegram's Application is replaced."""
    monkeypatch.setattr(settings, "BOT_TOKEN", "123:token")
    monkeypatch.setattr(settings, "ADMIN_TELEGRAM_ID", 42)
    monkeypatch.setattr(settings, "GROUP_CHAT_ID", -100123)
    monkeypatch.setattr(settings, "DATABASE_PATH", str(tmp_path / "toop.db"))
    application = MagicMock()
    chain = application.builder.return_value.token.return_value.post_init.return_value
    app = chain.post_shutdown.return_value.build.return_value
    app.bot_data = {}
    monkeypatch.setattr("telegram.ext.Application", application)
    # run_module executes a second copy; drop the imported one for its duration.
    monkeypatch.delitem(sys.modules, "toop.bot")
    try:
        runpy.run_module("toop.bot", run_name="__main__")
    finally:
        logging.basicConfig(force=True, handlers=[logging.NullHandler()])
        app.bot_data["conn"].close()
    app.run_polling.assert_called_once_with(allowed_updates=bot.ALLOWED_UPDATES)
    assert (tmp_path / "toop.db").exists()


def test_widget_queries_are_requested_and_handled_in_their_own_group(
    patched_main: MagicMock,
) -> None:
    from telegram import Update
    from telegram.ext import TypeHandler

    bot.main()

    # Telegram sends widget_query only when asked for by name; the rest keeps
    # Telegram's default set (no chat_member or reaction updates).
    assert "widget_query" in bot.ALLOWED_UPDATES
    assert Update.MESSAGE in bot.ALLOWED_UPDATES and Update.POLL_ANSWER in bot.ALLOWED_UPDATES
    assert Update.CHAT_MEMBER not in bot.ALLOWED_UPDATES
    patched_main.run_polling.assert_called_once_with(allowed_updates=bot.ALLOWED_UPDATES)
    # A TypeHandler matches every update; any group shared with other handlers
    # would let it swallow commands and callbacks.
    widget_calls = [
        c for c in patched_main.add_handler.call_args_list if isinstance(c.args[0], TypeHandler)
    ]
    assert len(widget_calls) == 1
    group = widget_calls[0].kwargs["group"]
    others = [
        c for c in patched_main.add_handler.call_args_list if c.kwargs.get("group", 0) == group
    ]
    assert others == widget_calls


def test_logs_never_contain_the_bot_token() -> None:
    import io
    import logging

    token = "123456:SECRET-token"
    stream = io.StringIO()
    bot.configure_logging(token, handlers=[logging.StreamHandler(stream)])
    try:
        url = f"https://api.telegram.org/bot{token}/getUpdates"
        logging.getLogger("httpx").info("HTTP Request: POST %s", url)
        logging.getLogger("telegram.ext").error("request to %s failed", url)
        try:
            raise RuntimeError(f"Invalid token: {token}")
        except RuntimeError:
            logging.getLogger("telegram.ext").exception("startup failed")
    finally:
        logging.basicConfig(force=True, handlers=[logging.NullHandler()])
    out = stream.getvalue()
    assert token not in out
    assert "getUpdates" in out and "<BOT_TOKEN>" in out  # the error line is kept, redacted
    assert "HTTP Request" not in out  # per-request httpx INFO lines are silenced
    assert "Invalid token: <BOT_TOKEN>" in out  # tracebacks are redacted too
