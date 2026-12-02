"""Rate a whole player in one Bot API 10.4 HTML widget.

The widget's code (vote_widget.html) is fixed once sent; only its state changes.
The state names the player on screen, so one card cycles through the queue:
the bot answers each tap with the next state (the fast channel, delivered at
once) and also writes it with editMessageWidgetData (the durable copy, which
Telegram can take tens of seconds to apply). `q` orders states, so the widget
ignores an edit that lands after a newer answer.

python-telegram-bot 22.x predates Bot API 10.4, so every widget method goes
through Bot.do_api_request and widget_query updates arrive in Update.api_kwargs.
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import re
import sqlite3
import time
from collections.abc import MutableMapping
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import Any

from PIL import Image, ImageOps, UnidentifiedImageError
from telegram import Update
from telegram.error import BadRequest, TelegramError, TimedOut
from telegram.ext import ContextTypes

from toop.i18n import indicator_label, score_word, t
from toop.photos import photo_path
from toop.rating import INDICATORS
from toop.sessions import get_active_session
from toop.voting_queue import (
    is_active_player,
    is_rateable,
    record_score,
    record_skip,
    select_score_targets,
)

logger = logging.getLogger(__name__)

TEMPLATE_PATH = Path(__file__).resolve().parent.parent / "vote_widget.html"
STATE_VERSION = 1
MAX_NAME_CHARS = 64
# sendWidget has been slow since launch (one send took about a minute). Waiting
# that long stalls every other update, and a timed-out send may still land, so
# give up waiting early and never follow a timeout with a second card.
SEND_READ_TIMEOUT = 20.0
EDIT_READ_TIMEOUT = 90.0
# Since 2026-11-13 Telegram refuses every widget from a general bot with
# INPUT_MEDIA_WIDGET_NOT_ALLOWED (tdlib/telegram-bot-api#947). After that
# refusal the bot goes straight to the button card for a while, then tries a
# widget again, so the star widget comes back by itself once Telegram allows it.
WIDGET_RETRY_SECONDS = 6 * 60 * 60
_WIDGETS_OFF_KEY = "widgets_off_until"

# Request format v1: "1r:<player>:<six 1-5 digits>" submits, "1k:<player>" is
# ندیدمش, "1n:<player>" moves on. <player> is negative for a ghost player
# (no Telegram account yet). The leading version digit lets a later format
# coexist with cards already sitting in chats, whose code can never change.
_QUERY_RE = re.compile(r"1([rkn]):(-?\d{1,20})(?::([1-5]{6}))?")


@cache
def build_widget_html(lang: str) -> str:
    """The widget's HTML in one language. Labels come from the i18n catalog;
    player names never do (they travel in the state and render as text only)."""
    rtl = lang == "fa"
    config = {
        "S": [indicator_label(ind, lang) for ind in INDICATORS],
        "L": [score_word(n, lang) for n in range(1, 6)],
        "rtl": rtl,
        "t": {
            "title": t("vote.widget_title", lang),
            "submit": t("vote.widget_submit", lang),
            "dk": t("vote.btn_dont_know", lang),
            "skip": t("vote.btn_skip", lang),
            "saved": t("vote.widget_saved", lang),
            "saving": t("vote.widget_saving", lang),
            "slow": t("vote.widget_slow", lang),
            "fast": t("vote.widget_fast", lang),
            "err": t("vote.widget_error", lang),
            "endTitle": t("vote.widget_end_title", lang),
            "endBody": t("vote.widget_end_body", lang),
            "skipTitle": t("vote.widget_end_skipped_title", lang),
            "skipBody": t("vote.widget_end_skipped_body", lang),
        },
    }
    # The sandbox ignores CSS `direction`, so right-to-left is laid out by hand.
    cfg_js = json.dumps(config, ensure_ascii=False).replace("</", "<\\/")
    return (
        TEMPLATE_PATH.read_text(encoding="utf-8")
        .replace("__CFG__", cfg_js)
        .replace("__ROW__", "row-reverse" if rtl else "row")
        .replace("__ALIGN__", "right" if rtl else "left")
    )


_last_seq = 0


def _seq() -> int:
    """Milliseconds since the epoch, made strictly increasing. Two taps handled
    in the same millisecond must still order, or the older card's edit would
    not be skipped."""
    global _last_seq
    _last_seq = max(time.time_ns() // 1_000_000, _last_seq + 1)
    return _last_seq


def rating_state(player_id: int, name: str, photo: str | None = None) -> dict[str, Any]:
    state = {"v": STATE_VERSION, "q": _seq(), "p": player_id, "n": name[:MAX_NAME_CHARS]}
    if photo is not None:
        state["i"] = photo
    return state


def end_state(*, skipped_some: bool = False) -> dict[str, Any]:
    """The last card. e=2 when the voter passed over (⏭) whoever is left, so it
    doesn't claim they rated everyone."""
    return {"v": STATE_VERSION, "q": _seq(), "e": 2 if skipped_some else 1}


# The state travels as chat_data and as answer data, both capped at 1024 bytes,
# and the widget can't load images from anywhere, so a photo rides along as a
# tiny inline WebP. 700 bytes of base64 leaves room for the rest of the state
# (a 64-character Persian name is 128 bytes).
THUMB_MAX_B64 = 700
_THUMB_STEPS = ((48, 45), (48, 30), (40, 45), (40, 30), (32, 30))
_thumb_cache: dict[int, tuple[float, str | None]] = {}


def player_thumbnail(telegram_id: int) -> str | None:
    """A data: URL for the player's /set_photo backup, or None without one.
    Cached until the backup file changes."""
    path = photo_path(telegram_id)
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return None
    cached = _thumb_cache.get(telegram_id)
    if cached is not None and cached[0] == mtime:
        return cached[1]
    thumb = None
    try:
        with Image.open(path) as img:
            face = ImageOps.exif_transpose(img).convert("RGB")
        for size, quality in _THUMB_STEPS:
            buf = io.BytesIO()
            ImageOps.fit(face, (size, size)).save(buf, "WEBP", quality=quality, method=6)
            encoded = base64.b64encode(buf.getvalue()).decode()
            if len(encoded) <= THUMB_MAX_B64:
                thumb = "data:image/webp;base64," + encoded
                break
    except (OSError, UnidentifiedImageError) as exc:
        logger.warning("could not make a thumbnail for %s: %s", telegram_id, exc)
    _thumb_cache[telegram_id] = (mtime, thumb)
    return thumb


STATE_MAX_BYTES = 1024


def dump_state(state: dict[str, Any]) -> str:
    """The state as Telegram stores it. Both chat_data and answer data are
    capped at 1024 bytes, so a photo that would push it over is left out:
    the card still works, just without the avatar."""
    text = json.dumps(state, ensure_ascii=False)
    if len(text.encode()) > STATE_MAX_BYTES and "i" in state:
        text = json.dumps({k: v for k, v in state.items() if k != "i"}, ensure_ascii=False)
    return text


def _player_name(conn: sqlite3.Connection, telegram_id: int) -> str | None:
    row = conn.execute(
        "SELECT display_name FROM players WHERE telegram_id=?", (telegram_id,)
    ).fetchone()
    return None if row is None else row["display_name"]


def next_state(
    conn: sqlite3.Connection,
    voter_id: int,
    exclude: int,
    *,
    require_other: bool,
    passed: frozenset[int] | set[int] = frozenset(),
) -> dict[str, Any]:
    """The card for whoever the queue offers next, or the end card.

    require_other mirrors the button flow's ⏭: moving on from the only player
    left must not hand back the same player. `passed` holds everyone the voter
    has ⏭-ed on this card; without it the queue offers the last-but-one
    player again, and two ⏭ taps bounce between the same two people."""
    for target in select_score_targets(conn, voter_id, exclude_player=exclude, limit=-1):
        if target.player_id in passed or (require_other and target.player_id == exclude):
            continue
        name = _player_name(conn, target.player_id)
        if name is None:
            continue
        return rating_state(target.player_id, name, player_thumbnail(target.player_id))
    return end_state(skipped_some=bool(passed))


def apply_query(
    conn: sqlite3.Connection, voter_id: int, data: str, passed: set[int] | None = None
) -> dict[str, Any] | None:
    """Record one widget request and return the state the card shows next, or
    None for a request to ignore (not a voter, malformed, or about themselves).
    `data` is untrusted: the voter comes only from Telegram's `from`. `passed`
    collects the players this voter ⏭-ed, and is updated in place."""
    passed = set() if passed is None else passed
    if not is_active_player(conn, voter_id):
        return None
    match = _QUERY_RE.fullmatch(data)
    if match is None:
        return None
    action, player_id, digits = match.group(1), int(match.group(2)), match.group(3)
    if player_id == voter_id:
        return None
    name = _player_name(conn, player_id)
    if name is None or not is_rateable(conn, player_id):
        # The player left the roster, or was paused, while their card was on
        # screen: record nothing and move on.
        return next_state(conn, voter_id, player_id, require_other=True, passed=passed)
    if action == "r":
        if digits is None:
            return None
        for indicator, digit in zip(INDICATORS, digits, strict=True):
            record_score(conn, voter_id, player_id, indicator, int(digit))
        # Straight on to the next player; `d` names who was just saved, so the
        # new card can confirm it in one line.
        state = next_state(conn, voter_id, player_id, require_other=True, passed=passed)
        return {**state, "d": name[:MAX_NAME_CHARS]}
    if digits is not None:
        return None
    if action == "k":
        active = get_active_session(conn)
        # One skip row, as the button flow records: it hides the whole player
        # for SKIP_COOLDOWN_DAYS and keeps the don't-know rate's units unchanged.
        record_skip(
            conn, voter_id, player_id, INDICATORS[0], session_id=active.id if active else None
        )
        return next_state(conn, voter_id, player_id, require_other=False, passed=passed)
    passed.add(player_id)
    return next_state(conn, voter_id, player_id, require_other=True, passed=passed)


def widgets_off(context: ContextTypes.DEFAULT_TYPE) -> bool:
    """True while Telegram is known to refuse widgets from this bot."""
    until = context.bot_data.get(_WIDGETS_OFF_KEY)
    return until is not None and time.monotonic() < until


async def send_widget_card(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, player_id: int, name: str, lang: str
) -> bool:
    """Send a rating card for one player. False means Telegram refused it, so
    the caller falls back to the button card. A timeout counts as sent: the
    widget may still land, and a fallback would stack a second card under it.
    Forbidden (the voter never started the bot) propagates to the caller.

    A new card starts a new pass over the queue, so it forgets earlier ⏭s."""
    _passed_players(context, chat_id).clear()
    try:
        await context.bot.do_api_request(
            "sendWidget",
            api_kwargs={
                "chat_id": chat_id,
                "html": build_widget_html(lang),
                "allow_queries": True,
                "chat_data": dump_state(rating_state(player_id, name, player_thumbnail(player_id))),
                "caption": t("vote.widget_caption", lang),
            },
            read_timeout=SEND_READ_TIMEOUT,
        )
    except TimedOut:
        logger.warning("sendWidget to %s timed out; assuming it landed", chat_id)
        return True
    except BadRequest as exc:
        logger.warning("sendWidget to %s refused, using button card: %s", chat_id, exc)
        if "WIDGET_NOT_ALLOWED" in str(exc).upper():
            context.bot_data[_WIDGETS_OFF_KEY] = time.monotonic() + WIDGET_RETRY_SECONDS
        return False
    return True


@dataclass
class _CardEdits:
    """Orders the background edits of one card. Telegram applies edits to the
    same message in whatever order they finish, and one can take most of a
    minute, so an older state could land last and come back when the card is
    reopened. Edits run one at a time, and one that a newer state has already
    replaced is skipped."""

    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    latest: int = 0
    caption_cleared: bool = False


def _card_edits(context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int) -> _CardEdits:
    cards: dict[tuple[int, int], _CardEdits] = context.bot_data.setdefault("widget_edits", {})
    return cards.setdefault((chat_id, message_id), _CardEdits())


async def _persist_state(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    message_id: int,
    state: dict[str, Any],
    edits: _CardEdits,
) -> None:
    """Write the state into the message, so it survives the widget being
    reopened. Runs as a background task: the edit can take most of a minute."""
    async with edits.lock:
        if state["q"] != edits.latest:
            return
        if not edits.caption_cleared:
            # The caption asks voters whose app can't draw widgets to update. A
            # tap proves this app can, so the hint only clutters the card now.
            edits.caption_cleared = True
            try:
                # No caption argument removes the caption.
                await context.bot.edit_message_caption(
                    chat_id=chat_id, message_id=message_id, read_timeout=EDIT_READ_TIMEOUT
                )
            except TelegramError as exc:
                logger.info("could not clear widget caption %s/%s: %s", chat_id, message_id, exc)
        try:
            await context.bot.do_api_request(
                "editMessageWidgetData",
                api_kwargs={
                    "chat_id": chat_id,
                    "message_id": message_id,
                    "chat_data": dump_state(state),
                },
                read_timeout=EDIT_READ_TIMEOUT,
            )
        except BadRequest as exc:
            if "not modified" not in str(exc).lower():
                logger.warning("editMessageWidgetData %s/%s failed: %s", chat_id, message_id, exc)
        except TelegramError as exc:
            logger.warning("editMessageWidgetData %s/%s failed: %s", chat_id, message_id, exc)


def passed_players(bot_data: MutableMapping[str, Any], voter_id: int) -> set[int]:
    """Players this voter ⏭-ed since their latest card was sent or the Mini App
    was opened. In memory: a restart forgets them, which only means a skipped
    player can come back."""
    passed: dict[int, set[int]] = bot_data.setdefault("widget_passed", {})
    return passed.setdefault(voter_id, set())


def _passed_players(context: ContextTypes.DEFAULT_TYPE, voter_id: int) -> set[int]:
    return passed_players(context.bot_data, voter_id)


async def handle_widget_query(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Answer a tap on a rating widget. Registered as a TypeHandler in its own
    group, so it sees every update and returns at once for anything else."""
    raw = (update.api_kwargs or {}).get("widget_query")
    if not isinstance(raw, dict) or not raw.get("id"):
        return
    conn: sqlite3.Connection = context.bot_data["conn"]
    voter_id = (raw.get("from") or {}).get("id")
    state = None
    if isinstance(voter_id, int):
        state = apply_query(
            conn, voter_id, str(raw.get("data", "")), _passed_players(context, voter_id)
        )
    # Every query gets an answer within 15 seconds, or the widget shows a timeout.
    answer: dict[str, Any] = {"widget_query_id": raw["id"]}
    if state is not None:
        answer["data"] = dump_state(state)
    try:
        await context.bot.do_api_request("answerWidgetQuery", api_kwargs=answer)
    except TelegramError as exc:
        logger.warning("answerWidgetQuery failed: %s", exc)
    chat_id = (raw.get("chat") or {}).get("id")
    message_id = raw.get("message_id")
    if state is not None and isinstance(chat_id, int) and isinstance(message_id, int):
        edits = _card_edits(context, chat_id, message_id)
        edits.latest = state["q"]
        context.application.create_task(
            _persist_state(context, chat_id, message_id, state, edits), update=update
        )
