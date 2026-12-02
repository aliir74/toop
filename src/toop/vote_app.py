"""The rating Mini App: a swipe deck of teammate cards, served by the bot itself.

Telegram stopped letting general bots send HTML widgets on 2026-11-13
(handlers/vote_widget.py), so the star card moved into a Mini App, which any
bot may open. /vote sends a «⭐ امتیاز بده» button (handlers/voting.py) that
opens VOTE_APP_URL; that address reaches this server through the cloudflared
sidecar in docker-compose.yml.

The page (vote_app.html) shows one teammate at a time: a photo, a 1-5 slider
per skill, and ✅ / 🤷 / ⏭. Every action is a request in the widget's format
("1r:<player>:<six digits>", "1k:<player>", "1n:<player>"), so it is recorded
by the widget's own apply_query/next_state, with the same queue, the same skip
memory and the same end card.

Who is voting comes only from Telegram's signed initData, checked with the bot
token on every request; the request body never names the voter.
"""

from __future__ import annotations

import hashlib
import hmac
import io
import json
import logging
import sqlite3
import time
from functools import cache
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode

from aiohttp import web
from PIL import Image, ImageOps, UnidentifiedImageError

from toop.handlers.vote_widget import apply_query, next_state, passed_players
from toop.i18n import indicator_label_short, score_word, t
from toop.photos import photo_path
from toop.rating import INDICATORS
from toop.voting_queue import is_active_player, select_score_targets

logger = logging.getLogger(__name__)

TEMPLATE_PATH = Path(__file__).resolve().parent / "vote_app.html"
# initData is signed when Telegram opens the app. A voter can leave the app open
# for a while, so allow a day; older data is refused and the page asks for a reopen.
INIT_DATA_MAX_AGE = 24 * 60 * 60
CLOCK_SKEW = 60
PHOTO_SIZE = 480
MAX_BODY = 1024

# Easter eggs: a player's card gets a little extra on the page. Keyed by
# Telegram id, since display names change. The page knows each egg by name.
EASTER_EGGS: dict[int, str] = {
    1246051367: "tiger",  # Morteza (@mortyz40): the group's «ببر پرنده»
}

# aiohttp's typed app keys: the bot's shared objects, set by build_app().
CONN_KEY = web.AppKey("conn", sqlite3.Connection)
TOKEN_KEY = web.AppKey("token", str)
LANG_KEY = web.AppKey("lang", str)
BOT_DATA_KEY = web.AppKey("bot_data", dict)

# Same-origin page plus Telegram's script; nothing else may load or be posted to.
CSP = (
    "default-src 'self'; script-src 'self' 'unsafe-inline' https://telegram.org; "
    "style-src 'self' 'unsafe-inline'; img-src 'self' blob: data:; connect-src 'self'; "
    "frame-ancestors https://web.telegram.org https://*.telegram.org"
)


def verify_init_data(init_data: str, bot_token: str, now: float | None = None) -> int | None:
    """The Telegram user id from Mini App initData, or None when the signature,
    the age or the user field is wrong. Telegram's recipe: HMAC-SHA256 of the
    sorted "key=value" lines (all fields but `hash`), keyed with
    HMAC-SHA256("WebAppData", bot token)."""
    if not init_data or not bot_token:
        return None
    fields = dict(parse_qsl(init_data, keep_blank_values=True))
    received = fields.pop("hash", "")
    check = "\n".join(f"{key}={value}" for key, value in sorted(fields.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    expected = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    # Bytes, not str: compare_digest raises on a non-ASCII str, which would be a 500.
    if not hmac.compare_digest(expected.encode(), received.encode()):
        return None
    try:
        auth_date = int(fields.get("auth_date", ""))
        user = json.loads(fields.get("user", ""))
    except ValueError:
        return None
    now = time.time() if now is None else now
    if not now - INIT_DATA_MAX_AGE <= auth_date <= now + CLOCK_SKEW:
        return None
    user_id = user.get("id") if isinstance(user, dict) else None
    return user_id if isinstance(user_id, int) and not isinstance(user_id, bool) else None


def sign_init_data(fields: dict[str, str], bot_token: str) -> str:
    """initData signed like Telegram signs it. For tests and local checks only:
    the bot never needs to sign anything in production."""
    check = "\n".join(f"{key}={value}" for key, value in sorted(fields.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    digest = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode({**fields, "hash": digest})


@cache
def build_page(lang: str) -> str:
    """The page in one language. Labels come from the i18n catalog; player names
    arrive later through the API and are only ever set as text."""
    config = {
        "skills": [indicator_label_short(ind, lang) for ind in INDICATORS],
        "words": [score_word(n, lang) for n in range(1, 6)],
        "t": {
            key: t(f"vote.{name}", lang)
            for key, name in {
                "submit": "widget_submit",
                "dk": "btn_dont_know",
                "skip": "btn_skip",
                "saved": "widget_saved",
                "err": "widget_error",
                "endTitle": "widget_end_title",
                "endBody": "widget_end_body",
                "skipTitle": "widget_end_skipped_title",
                "skipBody": "widget_end_skipped_body",
                "hint": "app_hint",
                "left": "app_left",
                "incomplete": "app_incomplete",
                "close": "app_close",
                "outside": "app_outside",
            }.items()
        },
    }
    cfg_js = json.dumps(config, ensure_ascii=False).replace("</", "<\\/")
    rtl = lang == "fa"
    return (
        TEMPLATE_PATH.read_text(encoding="utf-8")
        .replace("__CFG__", cfg_js)
        .replace("__LANG__", lang)
        .replace("__DIR__", "rtl" if rtl else "ltr")
    )


def _players_left(conn: sqlite3.Connection, voter_id: int, passed: set[int]) -> int:
    targets = select_score_targets(conn, voter_id, limit=-1)
    return len({tg.player_id for tg in targets} - passed)


def app_state(
    conn: sqlite3.Connection, voter_id: int, state: dict[str, Any], passed: set[int]
) -> dict[str, Any]:
    """The widget state as the page wants it: the inline thumbnail swapped for a
    has-photo flag (the page loads a sharper photo itself) and a players-left
    count for the header."""
    out = {key: state[key] for key in ("p", "n", "d", "e") if key in state}
    if "p" in out:
        out["ph"] = photo_path(out["p"]).is_file()
        if out["p"] in EASTER_EGGS:
            out["egg"] = EASTER_EGGS[out["p"]]
    out["left"] = _players_left(conn, voter_id, passed)
    return out


_photo_cache: dict[int, tuple[float, bytes | None]] = {}


def player_photo(telegram_id: int) -> bytes | None:
    """A square JPEG of the player's /set_photo backup, or None without one.
    Cached until the file changes."""
    path = photo_path(telegram_id)
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return None
    cached = _photo_cache.get(telegram_id)
    if cached is not None and cached[0] == mtime:
        return cached[1]
    data = None
    try:
        with Image.open(path) as img:
            face = ImageOps.exif_transpose(img).convert("RGB")
        buf = io.BytesIO()
        ImageOps.fit(face, (PHOTO_SIZE, PHOTO_SIZE)).save(buf, "JPEG", quality=82)
        data = buf.getvalue()
    except (OSError, UnidentifiedImageError) as exc:
        logger.warning("could not read the photo of %s: %s", telegram_id, exc)
    _photo_cache[telegram_id] = (mtime, data)
    return data


def _voter(request: web.Request) -> int:
    """The voter from the `Authorization: tma <initData>` header. 401 when the
    data is not Telegram's, 403 when the user is not on the roster."""
    scheme, _, init_data = request.headers.get("Authorization", "").partition(" ")
    voter_id = (
        verify_init_data(init_data, request.app[TOKEN_KEY]) if scheme.lower() == "tma" else None
    )
    if voter_id is None:
        raise web.HTTPUnauthorized()
    if not is_active_player(request.app[CONN_KEY], voter_id):
        raise web.HTTPForbidden()
    return voter_id


def _json(body: dict[str, Any]) -> web.Response:
    return web.json_response(body, headers={"Cache-Control": "no-store"})


async def page(request: web.Request) -> web.Response:
    return web.Response(
        text=build_page(request.app[LANG_KEY]),
        content_type="text/html",
        headers={"Content-Security-Policy": CSP, "Cache-Control": "no-cache"},
    )


async def start(request: web.Request) -> web.Response:
    """The first card. Opening the app starts a new pass over the queue, so it
    forgets earlier ⏭s, as a new button card does."""
    voter_id = _voter(request)
    conn = request.app[CONN_KEY]
    passed = passed_players(request.app[BOT_DATA_KEY], voter_id)
    passed.clear()
    state = next_state(conn, voter_id, voter_id, require_other=True, passed=passed)
    return _json(app_state(conn, voter_id, state, passed))


async def act(request: web.Request) -> web.Response:
    """Record one ✅ / 🤷 / ⏭ and return the next card."""
    voter_id = _voter(request)
    try:
        body = await request.json()
    except ValueError:
        raise web.HTTPBadRequest() from None
    query = body.get("q") if isinstance(body, dict) else None
    if not isinstance(query, str):
        raise web.HTTPBadRequest()
    conn = request.app[CONN_KEY]
    passed = passed_players(request.app[BOT_DATA_KEY], voter_id)
    state = apply_query(conn, voter_id, query, passed)
    if state is None:
        raise web.HTTPBadRequest()
    return _json(app_state(conn, voter_id, state, passed))


async def photo(request: web.Request) -> web.Response:
    """A teammate's photo, only for active players and only of active players."""
    _voter(request)
    try:
        player_id = int(request.match_info["player"])
    except ValueError:
        raise web.HTTPNotFound() from None
    data = player_photo(player_id) if is_active_player(request.app[CONN_KEY], player_id) else None
    if data is None:
        raise web.HTTPNotFound()
    return web.Response(body=data, content_type="image/jpeg", headers={"Cache-Control": "no-store"})


def build_app(
    conn: sqlite3.Connection,
    bot_token: str,
    lang: str,
    bot_data: dict[str, Any],
) -> web.Application:
    """The Mini App's web app. `bot_data` is the bot's, so the app and the
    button card share one ⏭ memory per voter."""
    app = web.Application(client_max_size=MAX_BODY)
    app[CONN_KEY] = conn
    app[TOKEN_KEY] = bot_token
    app[LANG_KEY] = lang
    app[BOT_DATA_KEY] = bot_data
    app.router.add_get("/", page)
    app.router.add_post("/api/start", start)
    app.router.add_post("/api/act", act)
    app.router.add_get("/api/photo/{player}", photo)
    return app


async def start_server(
    app: web.Application, host: str, port: int
) -> web.AppRunner:  # pragma: no cover - binds a real socket; the bot wires it in
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    await web.TCPSite(runner, host, port).start()
    logger.info("vote app listening on %s:%s", host, port)
    return runner
