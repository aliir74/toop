from __future__ import annotations

import io
import json
import sqlite3
import time
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp import ClientSession
from aiohttp.test_utils import TestClient, TestServer
from PIL import Image
from telegram.error import BadRequest

from toop import bot, vote_app
from toop.config import settings
from toop.handlers import voting
from toop.handlers.voting import _send_next_prompt, handle_vote_callback
from toop.i18n import t
from toop.players import add_player, pause_player_pool, soft_remove_player
from toop.rating import INDICATORS

TOKEN = "123456:TEST-token"
VOTER = 1


def _init_data(user_id: object = VOTER, *, auth_date: float | None = None, **extra: str) -> str:
    fields = {
        "auth_date": str(int(time.time() if auth_date is None else auth_date)),
        "query_id": "AAE",
        "user": json.dumps({"id": user_id, "first_name": "A"}),
        **extra,
    }
    return vote_app.sign_init_data(fields, TOKEN)


def _auth(user_id: object = VOTER) -> dict[str, str]:
    return {"Authorization": "tma " + _init_data(user_id)}


def _seed(conn: sqlite3.Connection) -> None:
    add_player(conn, VOTER, "Alice", "alice")
    add_player(conn, 2, "Bob", "bob")
    add_player(conn, 3, "Carol", "carol")


def _scores(conn: sqlite3.Connection, player_id: int) -> dict[str, int]:
    rows = conn.execute(
        "SELECT indicator, score FROM scores WHERE voter_id=? AND player_id=?",
        (VOTER, player_id),
    ).fetchall()
    return {r["indicator"]: r["score"] for r in rows}


def _jpeg(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (900, 600), "orange").save(path, "JPEG")


@pytest.fixture
def photos(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    folder = tmp_path / "photos"
    monkeypatch.setattr(settings, "PHOTOS_DIR", str(folder))
    vote_app._photo_cache.clear()
    return folder


@pytest.fixture
async def client(conn: sqlite3.Connection, photos: Path) -> AsyncIterator[TestClient]:
    _seed(conn)
    bot_data: dict[str, Any] = {"conn": conn}
    app = vote_app.build_app(conn, TOKEN, "en", bot_data)
    async with TestClient(TestServer(app)) as c:
        c.bot_data = bot_data  # type: ignore[attr-defined]
        yield c


# --- initData -------------------------------------------------------------


def test_signed_init_data_names_the_user() -> None:
    assert vote_app.verify_init_data(_init_data(), TOKEN) == VOTER


def test_newer_init_data_fields_are_part_of_the_signature() -> None:
    assert vote_app.verify_init_data(_init_data(signature="abc"), TOKEN) == VOTER


@pytest.mark.parametrize(
    "init_data",
    [
        "",
        "auth_date=1&user=%7B%22id%22%3A1%7D",  # no hash
        _init_data() + "0",  # tampered hash
        _init_data().replace("A%22", "B%22"),  # tampered field
        _init_data().rsplit("hash=", 1)[0] + "hash=%C2%B2",  # non-ASCII hash
    ],
)
def test_unsigned_or_tampered_init_data_is_refused(init_data: str) -> None:
    assert vote_app.verify_init_data(init_data, TOKEN) is None


def test_init_data_signed_for_another_bot_is_refused() -> None:
    assert vote_app.verify_init_data(_init_data(), "999:other") is None
    assert vote_app.verify_init_data(_init_data(), "") is None


def test_old_and_future_init_data_is_refused() -> None:
    now = time.time()
    old = _init_data(auth_date=now - vote_app.INIT_DATA_MAX_AGE - 5)
    future = _init_data(auth_date=now + vote_app.CLOCK_SKEW + 60)
    assert vote_app.verify_init_data(old, TOKEN, now) is None
    assert vote_app.verify_init_data(future, TOKEN, now) is None


@pytest.mark.parametrize("user_id", ["1", True, None])
def test_init_data_without_a_numeric_user_id_is_refused(user_id: object) -> None:
    assert vote_app.verify_init_data(_init_data(user_id), TOKEN) is None


def test_init_data_with_a_broken_user_or_date_is_refused() -> None:
    bad_user = vote_app.sign_init_data({"auth_date": str(int(time.time())), "user": "{"}, TOKEN)
    list_user = vote_app.sign_init_data({"auth_date": str(int(time.time())), "user": "[]"}, TOKEN)
    bad_date = vote_app.sign_init_data({"auth_date": "soon", "user": '{"id": 1}'}, TOKEN)
    assert vote_app.verify_init_data(bad_user, TOKEN) is None
    assert vote_app.verify_init_data(list_user, TOKEN) is None
    assert vote_app.verify_init_data(bad_date, TOKEN) is None


# --- the page -------------------------------------------------------------


def test_page_carries_labels_and_direction() -> None:
    fa = vote_app.build_page("fa")
    en = vote_app.build_page("en")
    assert 'dir="rtl"' in fa and 'lang="fa"' in fa
    assert 'dir="ltr"' in en
    assert "__CFG__" not in en
    assert t("vote.app_hint", "en") in en
    assert t("vote.app_hint", "fa") in fa


async def test_page_is_served_with_a_strict_policy(client: TestClient) -> None:
    resp = await client.get("/")
    assert resp.status == 200
    assert "telegram-web-app.js" in await resp.text()
    assert "frame-ancestors" in resp.headers["Content-Security-Policy"]


# --- the API --------------------------------------------------------------


@pytest.mark.parametrize(
    "headers",
    [{}, {"Authorization": "Bearer x"}, {"Authorization": "tma nope"}],
)
async def test_api_needs_telegrams_signature(client: TestClient, headers: dict[str, str]) -> None:
    assert (await client.post("/api/start", headers=headers)).status == 401
    assert (await client.post("/api/act", headers=headers, json={"q": "1n:2"})).status == 401
    assert (await client.get("/api/photo/2", headers=headers)).status == 401


async def test_api_is_for_players_on_the_roster(client: TestClient) -> None:
    assert (await client.post("/api/start", headers=_auth(77))).status == 403


async def test_a_removed_player_loses_access(client: TestClient, conn: sqlite3.Connection) -> None:
    soft_remove_player(conn, VOTER)
    assert (await client.post("/api/start", headers=_auth())).status == 403


async def test_no_photo_of_a_removed_player(
    client: TestClient, conn: sqlite3.Connection, photos: Path
) -> None:
    _jpeg(photos / "2.jpg")
    soft_remove_player(conn, 2)
    assert (await client.get("/api/photo/2", headers=_auth())).status == 404


async def test_a_card_left_open_on_a_paused_player_records_nothing(
    client: TestClient, conn: sqlite3.Connection
) -> None:
    pause_player_pool(conn, 2, datetime.now(UTC) + timedelta(days=7))
    for q in ("1r:2:555555", "1k:2"):
        body = await (await client.post("/api/act", headers=_auth(), json={"q": q})).json()
        assert body["p"] == 3
    assert _scores(conn, 2) == {}
    assert conn.execute("SELECT COUNT(*) FROM score_skips").fetchone()[0] == 0


async def test_start_shows_the_first_teammate(client: TestClient, photos: Path) -> None:
    _jpeg(photos / "2.jpg")
    body = await (await client.post("/api/start", headers=_auth())).json()
    assert body == {"p": 2, "n": "Bob", "ph": True, "left": 2}


async def test_an_easter_egg_rides_on_its_players_card(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(vote_app, "EASTER_EGGS", {2: "tiger"})
    first = await (await client.post("/api/start", headers=_auth())).json()
    assert first["p"] == 2 and first["egg"] == "tiger"
    nxt = await (await client.post("/api/act", headers=_auth(), json={"q": "1n:2"})).json()
    assert nxt["p"] == 3 and "egg" not in nxt


def test_page_knows_every_easter_egg() -> None:
    page = vote_app.build_page("fa")
    for egg in set(vote_app.EASTER_EGGS.values()):
        assert f"  {egg}() {{" in page


async def test_start_forgets_earlier_skips(client: TestClient) -> None:
    client.bot_data["widget_passed"] = {VOTER: {2}}  # type: ignore[attr-defined]
    body = await (await client.post("/api/start", headers=_auth())).json()
    assert body["p"] == 2
    assert client.bot_data["widget_passed"][VOTER] == set()  # type: ignore[attr-defined]


async def test_submit_saves_six_scores_and_moves_on(
    client: TestClient, conn: sqlite3.Connection
) -> None:
    resp = await client.post("/api/act", headers=_auth(), json={"q": "1r:2:543215"})
    body = await resp.json()
    assert _scores(conn, 2) == dict(zip(INDICATORS, [5, 4, 3, 2, 1, 5], strict=True))
    assert body == {"p": 3, "n": "Carol", "d": "Bob", "ph": False, "left": 1}
    assert resp.headers["Cache-Control"] == "no-store"


async def test_dont_know_and_skip_move_on(client: TestClient) -> None:
    body = await (await client.post("/api/act", headers=_auth(), json={"q": "1k:2"})).json()
    assert body["p"] == 3
    body = await (await client.post("/api/act", headers=_auth(), json={"q": "1n:3"})).json()
    assert body == {"e": 2, "left": 0}


async def test_rating_everyone_ends_the_deck(client: TestClient) -> None:
    await client.post("/api/act", headers=_auth(), json={"q": "1r:2:555555"})
    body = await (await client.post("/api/act", headers=_auth(), json={"q": "1r:3:444444"})).json()
    assert body == {"e": 1, "d": "Carol", "left": 0}


@pytest.mark.parametrize(
    "payload",
    [b"not json", b"[1]", b'{"q": 5}', b'{"q": "1r:2"}', b'{"q": "1r:1:555555"}'],
)
async def test_malformed_actions_are_refused(
    client: TestClient, conn: sqlite3.Connection, payload: bytes
) -> None:
    resp = await client.post("/api/act", headers=_auth(), data=payload)
    assert resp.status == 400
    assert conn.execute("SELECT COUNT(*) FROM scores").fetchone()[0] == 0


async def test_oversized_requests_are_refused(client: TestClient) -> None:
    resp = await client.post("/api/act", headers=_auth(), data=b"x" * (vote_app.MAX_BODY + 1))
    assert resp.status == 413


async def test_photo_is_a_square_jpeg(client: TestClient, photos: Path) -> None:
    _jpeg(photos / "2.jpg")
    resp = await client.get("/api/photo/2", headers=_auth())
    assert resp.status == 200
    assert resp.headers["Content-Type"] == "image/jpeg"
    assert resp.headers["Cache-Control"] == "no-store"  # removal must take effect at once
    with Image.open(io.BytesIO(await resp.read())) as img:
        assert img.size == (vote_app.PHOTO_SIZE, vote_app.PHOTO_SIZE)


@pytest.mark.parametrize("player", ["3", "77", "abc"])
async def test_photo_of_nobody_or_without_a_file_is_missing(
    client: TestClient, photos: Path, player: str
) -> None:
    _jpeg(photos / "77.jpg")  # a file, but not a player on the roster
    assert (await client.get(f"/api/photo/{player}", headers=_auth())).status == 404


def test_photo_is_cached_until_the_file_changes(photos: Path) -> None:
    _jpeg(photos / "2.jpg")
    first = vote_app.player_photo(2)
    assert first is not None
    assert vote_app.player_photo(2) is first


def test_an_unreadable_photo_is_skipped(photos: Path) -> None:
    photos.mkdir(parents=True)
    (photos / "2.jpg").write_bytes(b"not an image")
    assert vote_app.player_photo(2) is None


# --- /vote and the bot ----------------------------------------------------


def _ctx(conn: sqlite3.Connection) -> MagicMock:
    ctx = MagicMock()
    ctx.bot_data = {"conn": conn}
    ctx.bot.send_message = AsyncMock()
    ctx.bot.send_photo = AsyncMock()
    ctx.bot.edit_message_text = AsyncMock()
    ctx.bot.do_api_request = AsyncMock()
    return ctx


async def test_vote_opens_the_app_when_it_is_set_up(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(conn)
    monkeypatch.setattr(settings, "VOTE_APP_URL", "https://toop.example/")
    monkeypatch.setattr(settings, "VOTE_WIDGET", True)
    ctx = _ctx(conn)
    await _send_next_prompt(conn, ctx, chat_id=VOTER, voter_id=VOTER)
    ctx.bot.do_api_request.assert_not_called()
    kwargs = ctx.bot.send_message.await_args.kwargs
    assert kwargs["text"] == t("vote.app_prompt", count=2)
    first, second = kwargs["reply_markup"].inline_keyboard
    assert first[0].web_app.url == "https://toop.example/"
    assert second[0].callback_data == "v:cb"


async def test_a_refused_app_button_falls_back_to_the_star_card(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(conn)
    monkeypatch.setattr(settings, "VOTE_APP_URL", "http://not-https.example/")
    ctx = _ctx(conn)
    ctx.bot.send_message.side_effect = [BadRequest("Bad Request: inline keyboard button url"), None]
    await _send_next_prompt(conn, ctx, chat_id=VOTER, voter_id=VOTER)
    card = ctx.bot.send_message.await_args_list[1].kwargs
    assert card["reply_markup"].inline_keyboard[0][1].callback_data.startswith("v:c:2:")


async def test_use_buttons_turns_the_launcher_into_the_star_card(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(conn)
    monkeypatch.setattr(settings, "VOTE_APP_URL", "https://toop.example/")
    ctx = _ctx(conn)
    update = MagicMock()
    query = update.callback_query
    query.data, query.from_user.id = "v:cb", VOTER
    query.answer = AsyncMock()
    query.message.message_id, query.message.chat.id, query.message.photo = 50, VOTER, []
    query.message.chat.type = "private"
    await handle_vote_callback(update, ctx)
    query.answer.assert_awaited_once()
    kwargs = ctx.bot.edit_message_text.await_args.kwargs
    assert kwargs["message_id"] == 50
    assert kwargs["reply_markup"].inline_keyboard[0][1].callback_data.startswith("v:c:2:")
    assert voting.settings.VOTE_APP_URL  # the app stays on; only this card uses buttons


@pytest.mark.parametrize("case", ["group", "removed"])
async def test_use_buttons_is_ignored_outside_a_voters_private_chat(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    _seed(conn)
    if case == "removed":
        soft_remove_player(conn, VOTER)
    ctx = _ctx(conn)
    update = MagicMock()
    query = update.callback_query
    query.data, query.from_user.id = "v:cb", VOTER
    query.answer = AsyncMock()
    query.message.message_id, query.message.photo = 50, []
    query.message.chat.id = -100 if case == "group" else VOTER
    query.message.chat.type = "group" if case == "group" else "private"
    await handle_vote_callback(update, ctx)
    query.answer.assert_awaited_once()
    ctx.bot.edit_message_text.assert_not_called()
    ctx.bot.send_message.assert_not_called()


async def test_a_taken_port_does_not_stop_the_bot(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(vote_app, "start_server", AsyncMock(side_effect=OSError("in use")))
    monkeypatch.setattr(settings, "VOTE_APP_URL", "https://toop.example/")
    app = MagicMock(bot_data={"conn": conn})
    await bot._start_vote_app(app)
    assert bot.VOTE_APP_RUNNER not in app.bot_data


@pytest.mark.parametrize(("data", "reply"), [("v:cr:2:555555", None), ("v:cn:2", "skip")])
async def test_star_card_never_confirms_a_dropped_score(
    conn: sqlite3.Connection, data: str, reply: str | None
) -> None:
    _seed(conn)
    pause_player_pool(conn, 2, datetime.now(UTC) + timedelta(days=7))
    ctx = _ctx(conn)
    update = MagicMock()
    query = update.callback_query
    query.data, query.from_user.id = data, VOTER
    query.answer = AsyncMock()
    query.message.message_id, query.message.chat.id, query.message.photo = 50, VOTER, []
    await handle_vote_callback(update, ctx)
    expected = None if reply is None else t("vote.answer_skip")
    query.answer.assert_awaited_once_with(expected)
    assert _scores(conn, 2) == {}


async def test_bot_serves_the_app_only_when_it_is_set_up(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = MagicMock(cleanup=AsyncMock())
    start = AsyncMock(return_value=runner)
    monkeypatch.setattr(vote_app, "start_server", start)
    monkeypatch.setattr(bot, "_register_commands", AsyncMock())
    app = MagicMock(bot_data={"conn": conn})

    await bot._post_init(app)
    start.assert_not_called()
    await bot._stop_vote_app(app)

    monkeypatch.setattr(settings, "VOTE_APP_URL", "https://toop.example/")
    monkeypatch.setattr(settings, "VOTE_APP_PORT", 9090)
    await bot._post_init(app)
    assert start.await_args.args[1:] == ("0.0.0.0", 9090)
    assert app.bot_data[bot.VOTE_APP_RUNNER] is runner
    await bot._stop_vote_app(app)
    runner.cleanup.assert_awaited_once()
    assert bot.VOTE_APP_RUNNER not in app.bot_data


async def test_start_server_serves_the_page_on_a_local_port(conn: sqlite3.Connection) -> None:
    app = vote_app.build_app(conn, TOKEN, "en", {"conn": conn})
    runner = await vote_app.start_server(app, "127.0.0.1", 0)
    try:
        host, port = runner.addresses[0]
        async with ClientSession() as session, session.get(f"http://{host}:{port}/") as response:
            assert response.status == 200
            assert response.content_type == "text/html"
    finally:
        await runner.cleanup()
