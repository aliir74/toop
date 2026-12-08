from __future__ import annotations

import sqlite3
from unittest.mock import AsyncMock, MagicMock

import pytest
from telegram.error import BadRequest

import toop.handlers.vote_widget as vw
from toop.config import settings
from toop.handlers import vote_card as vc
from toop.handlers import voting
from toop.handlers.voting import _send_next_prompt, handle_vote_callback
from toop.i18n import indicator_label_short, score_word, t
from toop.players import add_player
from toop.rating import INDICATORS

VOTER = 1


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


def _ctx(conn: sqlite3.Connection) -> MagicMock:
    ctx = MagicMock()
    ctx.bot_data = {"conn": conn}
    ctx.bot.send_message = AsyncMock()
    ctx.bot.send_photo = AsyncMock()
    ctx.bot.edit_message_text = AsyncMock()
    ctx.bot.edit_message_caption = AsyncMock()
    ctx.bot.delete_message = AsyncMock()
    ctx.bot.do_api_request = AsyncMock()
    ctx.tasks = []
    ctx.application.create_task = MagicMock(side_effect=lambda coro, **_: ctx.tasks.append(coro))
    return ctx


async def _run_tasks(ctx: MagicMock) -> None:
    while ctx.tasks:
        await ctx.tasks.pop(0)


def _tap(data: str, *, photo: bool = False, voter: int = VOTER) -> MagicMock:
    update = MagicMock()
    query = MagicMock()
    query.from_user = MagicMock(id=voter)
    query.data = data
    query.answer = AsyncMock()
    query.message = MagicMock(message_id=50)
    query.message.chat = MagicMock(id=voter)
    query.message.photo = [MagicMock()] if photo else []
    update.callback_query = query
    return update


def _buttons(markup: object) -> list[list[tuple[str, str]]]:
    return [[(b.text, b.callback_data) for b in row] for row in markup.inline_keyboard]


# --- the card itself ------------------------------------------------------


def test_empty_card_has_a_row_of_five_stars_per_skill() -> None:
    rows = _buttons(vc.card_keyboard(2, vc.EMPTY_PICKS, "en"))
    assert len(rows) == len(INDICATORS) + 2
    for row, indicator in zip(rows, INDICATORS, strict=False):
        assert row[0] == (indicator_label_short(indicator, "en"), "v:cl")
        assert [text for text, _ in row[1:]] == [vc.STAR_OFF] * 5
    assert rows[0][1][1] == "v:c:2:000000:01"
    assert rows[0][5][1] == "v:c:2:000000:05"
    assert rows[5][3][1] == "v:c:2:000000:53"
    assert rows[6] == [(t("vote.card_submit_progress", "en", done=0, total=6), "v:cr:2:000000")]
    assert rows[7] == [
        (t("vote.btn_dont_know", "en"), "v:ck:2"),
        (t("vote.btn_skip", "en"), "v:cn:2"),
    ]


def test_picked_stars_fill_and_each_button_carries_only_its_own_pick() -> None:
    rows = _buttons(vc.card_keyboard(2, "300000", "en"))
    assert [text for text, _ in rows[0][1:]] == [vc.STAR_ON] * 3 + [vc.STAR_OFF] * 2
    # Receive=4: the picks as drawn, then skill 1, score 4.
    assert rows[1][4][1] == "v:c:2:300000:14"
    assert rows[6][0] == (t("vote.card_submit_progress", "en", done=1, total=6), "v:cr:2:300000")


def test_a_full_card_offers_a_plain_submit() -> None:
    rows = _buttons(vc.card_keyboard(2, "543215", "en"))
    assert rows[6] == [(t("vote.card_submit", "en"), "v:cr:2:543215")]


def test_persian_rows_read_right_to_left() -> None:
    rows = _buttons(vc.card_keyboard(2, "200000", "fa"))
    assert rows[0][-1] == (indicator_label_short("attack", "fa"), "v:cl")
    # Stars fill from the skill name towards the left.
    assert [text for text, _ in rows[0][:-1]] == [vc.STAR_OFF] * 3 + [vc.STAR_ON] * 2


def test_bot_language_decides_the_direction_when_none_is_given(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "BOT_LANG", "fa")
    assert vc.card_keyboard(2, vc.EMPTY_PICKS).inline_keyboard[0][-1].callback_data == "v:cl"


def test_every_callback_fits_telegrams_64_bytes() -> None:
    longest = -(10**19)
    for row in vc.card_keyboard(longest, "555555", "fa").inline_keyboard:
        for button in row:
            assert len(button.callback_data.encode()) <= 64


def test_card_text_lists_each_pick_in_words() -> None:
    text = vc.card_text("Bob", "500002", lang="en")
    assert text.startswith(t("vote.card_prompt", "en", name="Bob"))
    assert f"{indicator_label_short('attack', 'en')}: {score_word(5, 'en')}" in text
    assert f"{indicator_label_short('positioning', 'en')}: {score_word(2, 'en')}" in text
    assert indicator_label_short("receive", "en") not in text


def test_card_text_escapes_names_for_telegram_html() -> None:
    text = vc.card_text("A*B_<i>&", vc.EMPTY_PICKS, saved="C_D*", lang="en")
    assert "<b>A*B_&lt;i&gt;&amp;</b>" in text
    assert t("vote.widget_saved", "en", name="C_D*") in text
    assert "<i>" not in text


async def test_cards_are_sent_as_html(conn: sqlite3.Connection) -> None:
    _seed(conn)
    ctx = _ctx(conn)
    await _send_next_prompt(conn, ctx, chat_id=VOTER, voter_id=VOTER)
    assert ctx.bot.send_message.await_args.kwargs["parse_mode"] == "HTML"


def test_card_text_confirms_the_teammate_just_saved() -> None:
    text = vc.card_text("Carol", vc.EMPTY_PICKS, saved="Bob", lang="en")
    assert text.splitlines()[0] == t("vote.widget_saved", "en", name="Bob")


@pytest.mark.parametrize("raw", ["", "12345", "1234567", "12345a", "123456\n", "600000"])
def test_malformed_picks_are_rejected(raw: str) -> None:
    assert vc.parse_picks(raw) is None


# --- the flow -------------------------------------------------------------


async def test_vote_sends_the_star_card(conn: sqlite3.Connection) -> None:
    _seed(conn)
    ctx = _ctx(conn)
    await _send_next_prompt(conn, ctx, chat_id=VOTER, voter_id=VOTER)
    kwargs = ctx.bot.send_message.await_args.kwargs
    assert kwargs["text"].startswith(t("vote.card_prompt", "en", name="Bob"))
    assert kwargs["reply_markup"].inline_keyboard[6][0].callback_data == "v:cr:2:000000"


async def test_star_tap_redraws_the_same_card(conn: sqlite3.Connection) -> None:
    _seed(conn)
    ctx = _ctx(conn)
    update = _tap("v:c:2:000000:04")
    await handle_vote_callback(update, ctx)
    update.callback_query.answer.assert_awaited_once_with()
    kwargs = ctx.bot.edit_message_text.await_args.kwargs
    assert kwargs["message_id"] == 50
    assert f"{indicator_label_short('attack', 'en')}: {score_word(4, 'en')}" in kwargs["text"]
    assert kwargs["reply_markup"].inline_keyboard[0][4].text == vc.STAR_ON
    assert _scores(conn, 2) == {}  # nothing is saved before «Submit»


async def test_quick_taps_on_a_stale_keyboard_keep_every_pick(conn: sqlite3.Connection) -> None:
    """Two taps before Telegram redraws: both buttons carry the picks as first
    drawn, and the second must not undo the first."""
    _seed(conn)
    ctx = _ctx(conn)
    await handle_vote_callback(_tap("v:c:2:333333:05"), ctx)
    await handle_vote_callback(_tap("v:c:2:333333:14"), ctx)
    kwargs = ctx.bot.edit_message_text.await_args.kwargs
    assert kwargs["reply_markup"].inline_keyboard[6][0].callback_data == "v:cr:2:543333"
    # Submit from the stale keyboard too: memory wins over the button.
    await handle_vote_callback(_tap("v:cr:2:333333"), ctx)
    assert _scores(conn, 2) == dict(zip(INDICATORS, [5, 4, 3, 3, 3, 3], strict=True))
    # The card now shows Carol, with nothing picked.
    assert ctx.bot_data["card_picks"] == {(VOTER, 50): (3, None)}


async def test_a_second_submit_from_the_stale_keyboard_is_ignored(
    conn: sqlite3.Connection,
) -> None:
    _seed(conn)
    ctx = _ctx(conn)
    await handle_vote_callback(_tap("v:c:2:333333:05"), ctx)
    await handle_vote_callback(_tap("v:c:2:333333:14"), ctx)
    await handle_vote_callback(_tap("v:cr:2:333333"), ctx)
    edits = ctx.bot.edit_message_text.await_count
    duplicate = _tap("v:cr:2:333333")
    await handle_vote_callback(duplicate, ctx)
    duplicate.callback_query.answer.assert_awaited_once_with()
    assert _scores(conn, 2) == dict(zip(INDICATORS, [5, 4, 3, 3, 3, 3], strict=True))
    assert ctx.bot.edit_message_text.await_count == edits


async def test_a_second_skip_does_not_skip_the_next_teammate(conn: sqlite3.Connection) -> None:
    _seed(conn)
    ctx = _ctx(conn)
    await handle_vote_callback(_tap("v:cn:2"), ctx)
    edits = ctx.bot.edit_message_text.await_count
    await handle_vote_callback(_tap("v:cn:2"), ctx)
    # The card stays on Carol instead of ending the queue.
    assert ctx.bot.edit_message_text.await_count == edits
    assert vw._passed_players(ctx, VOTER) == {2}


async def test_taps_on_a_finished_card_are_ignored(conn: sqlite3.Connection) -> None:
    add_player(conn, VOTER, "Alice", "alice")
    add_player(conn, 2, "Bob", "bob")
    ctx = _ctx(conn)
    await handle_vote_callback(_tap("v:cr:2:543215"), ctx)
    assert ctx.bot_data["card_picks"][(VOTER, 50)] == (None, None)
    late = _tap("v:ck:2")
    await handle_vote_callback(late, ctx)
    late.callback_query.answer.assert_awaited_once_with()
    assert conn.execute("SELECT COUNT(*) FROM score_skips").fetchone()[0] == 0


async def test_card_memory_drops_the_oldest_cards(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(conn)
    monkeypatch.setattr(voting, "CARD_MEMORY_MAX", 2)
    ctx = _ctx(conn)
    for message_id in (1, 2, 3):
        update = _tap("v:c:2:000000:04")
        update.callback_query.message.message_id = message_id
        await handle_vote_callback(update, ctx)
    assert list(ctx.bot_data["card_picks"]) == [(VOTER, 2), (VOTER, 3)]


async def test_after_a_restart_the_button_picks_are_used(conn: sqlite3.Connection) -> None:
    _seed(conn)
    ctx = _ctx(conn)
    await handle_vote_callback(_tap("v:cr:2:543215"), ctx)
    assert _scores(conn, 2) == dict(zip(INDICATORS, [5, 4, 3, 2, 1, 5], strict=True))


async def test_a_star_tap_meant_for_the_previous_teammate_is_ignored(
    conn: sqlite3.Connection,
) -> None:
    _seed(conn)
    ctx = _ctx(conn)
    ctx.bot_data["card_picks"] = {(VOTER, 50): (3, None)}
    update = _tap("v:c:2:000000:04")
    await handle_vote_callback(update, ctx)
    update.callback_query.answer.assert_awaited_once_with()
    assert ctx.bot_data["card_picks"][(VOTER, 50)] == (3, None)
    ctx.bot.edit_message_text.assert_not_awaited()


async def test_star_tap_on_a_photo_card_edits_the_caption(conn: sqlite3.Connection) -> None:
    _seed(conn)
    ctx = _ctx(conn)
    await handle_vote_callback(_tap("v:c:2:000000:04", photo=True), ctx)
    ctx.bot.edit_message_text.assert_not_awaited()
    assert "caption" in ctx.bot.edit_message_caption.await_args.kwargs


@pytest.mark.parametrize(
    ("error", "logged"),
    [("Message is not modified: specified new message content", False), ("boom", True)],
)
async def test_failed_redraw_never_sends_a_second_card(
    conn: sqlite3.Connection, caplog: pytest.LogCaptureFixture, error: str, logged: bool
) -> None:
    _seed(conn)
    ctx = _ctx(conn)
    ctx.bot.edit_message_text.side_effect = BadRequest(error)
    await handle_vote_callback(_tap("v:c:2:000000:04"), ctx)
    ctx.bot.send_message.assert_not_awaited()
    assert ("failed to redraw rating card" in caplog.text) is logged


async def test_star_tap_for_a_removed_player_does_nothing(conn: sqlite3.Connection) -> None:
    _seed(conn)
    ctx = _ctx(conn)
    update = _tap("v:c:99:000000:04")
    await handle_vote_callback(update, ctx)
    update.callback_query.answer.assert_awaited_once_with()
    ctx.bot.edit_message_text.assert_not_awaited()


@pytest.mark.parametrize(
    "data",
    [
        "v:c:2",
        "v:c:2:9",
        "v:cr:2:12",
        "v:c:x:000000:04",
        "v:cn",
        "v:c:2:000000",
        "v:c:2:000000:4",
        "v:c:2:000000:64",
        "v:c:2:000000:06",
        "v:c:2:000000:0x",
        "v:c:2:000000:0²",
        "v:c:2:000000:²1",
    ],
)
async def test_malformed_card_taps_are_ignored(conn: sqlite3.Connection, data: str) -> None:
    _seed(conn)
    ctx = _ctx(conn)
    update = _tap(data)
    await handle_vote_callback(update, ctx)
    update.callback_query.answer.assert_awaited_once_with()
    ctx.bot.edit_message_text.assert_not_awaited()
    ctx.bot.send_message.assert_not_awaited()


async def test_label_tap_explains_the_stars(conn: sqlite3.Connection) -> None:
    update = _tap("v:cl")
    await handle_vote_callback(update, _ctx(conn))
    update.callback_query.answer.assert_awaited_once_with(t("vote.card_label_hint", "en"))


async def test_submit_needs_all_six(conn: sqlite3.Connection) -> None:
    _seed(conn)
    ctx = _ctx(conn)
    update = _tap("v:cr:2:500000")
    await handle_vote_callback(update, ctx)
    update.callback_query.answer.assert_awaited_once_with(t("vote.card_incomplete", "en"))
    assert _scores(conn, 2) == {}


async def test_submit_saves_six_scores_and_turns_into_the_next_teammate(
    conn: sqlite3.Connection,
) -> None:
    _seed(conn)
    ctx = _ctx(conn)
    update = _tap("v:cr:2:543215")
    await handle_vote_callback(update, ctx)
    update.callback_query.answer.assert_awaited_once_with(t("vote.answer_recorded", "en"))
    assert _scores(conn, 2) == dict(zip(INDICATORS, [5, 4, 3, 2, 1, 5], strict=True))
    kwargs = ctx.bot.edit_message_text.await_args.kwargs
    assert kwargs["message_id"] == 50
    assert kwargs["text"].splitlines()[0] == t("vote.widget_saved", "en", name="Bob")
    assert t("vote.card_prompt", "en", name="Carol") in kwargs["text"]
    assert kwargs["reply_markup"].inline_keyboard[6][0].callback_data == "v:cr:3:000000"


async def test_next_teammate_with_a_photo_replaces_the_card(conn: sqlite3.Connection) -> None:
    _seed(conn)
    conn.execute("UPDATE players SET photo_file_id='carol-photo' WHERE telegram_id=3")
    ctx = _ctx(conn)
    await handle_vote_callback(_tap("v:cr:2:543215"), ctx)
    ctx.bot.delete_message.assert_awaited_once_with(chat_id=VOTER, message_id=50)
    assert ctx.bot.send_photo.await_args.kwargs["photo"] == "carol-photo"


async def test_dont_know_hides_the_teammate(conn: sqlite3.Connection) -> None:
    _seed(conn)
    ctx = _ctx(conn)
    update = _tap("v:ck:2")
    await handle_vote_callback(update, ctx)
    update.callback_query.answer.assert_awaited_once_with(t("vote.answer_dk", "en"))
    assert conn.execute("SELECT player_id FROM score_skips").fetchone()["player_id"] == 2
    assert (
        t("vote.card_prompt", "en", name="Carol")
        in ctx.bot.edit_message_text.await_args.kwargs["text"]
    )


async def test_rating_everyone_ends_the_queue(conn: sqlite3.Connection) -> None:
    add_player(conn, VOTER, "Alice", "alice")
    add_player(conn, 2, "Bob", "bob")
    ctx = _ctx(conn)
    await handle_vote_callback(_tap("v:cr:2:543215"), ctx)
    assert ctx.bot.edit_message_text.await_args.kwargs["text"] == t("vote.no_prompts", "en")


async def test_skipping_never_bounces_between_two_teammates(conn: sqlite3.Connection) -> None:
    _seed(conn)
    ctx = _ctx(conn)
    await handle_vote_callback(_tap("v:cn:2"), ctx)
    assert (
        t("vote.card_prompt", "en", name="Carol")
        in ctx.bot.edit_message_text.await_args.kwargs["text"]
    )
    update = _tap("v:cn:3")
    await handle_vote_callback(update, ctx)
    update.callback_query.answer.assert_awaited_once_with(t("vote.answer_skip", "en"))
    # Bob was skipped on this card, so the queue ends instead of offering him again.
    skipped = (
        f"{t('vote.widget_end_skipped_title', 'en')}\n{t('vote.widget_end_skipped_body', 'en')}"
    )
    assert ctx.bot.edit_message_text.await_args.kwargs["text"] == skipped


async def test_a_fresh_card_forgets_earlier_skips(conn: sqlite3.Connection) -> None:
    _seed(conn)
    ctx = _ctx(conn)
    await handle_vote_callback(_tap("v:cn:2"), ctx)
    await _send_next_prompt(conn, ctx, chat_id=VOTER, voter_id=VOTER)
    assert vw._passed_players(ctx, VOTER) == set()


async def test_taps_from_someone_off_the_roster_are_ignored(conn: sqlite3.Connection) -> None:
    _seed(conn)
    ctx = _ctx(conn)
    update = _tap("v:cr:2:543215", voter=42)
    await handle_vote_callback(update, ctx)
    update.callback_query.answer.assert_awaited_once_with()
    assert _scores(conn, 2) == {}
    ctx.bot.edit_message_text.assert_not_awaited()


# --- widgets switched off by Telegram -------------------------------------


async def test_a_not_allowed_refusal_pauses_widgets_and_sends_the_star_card(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(conn)
    monkeypatch.setattr(settings, "VOTE_WIDGET", True)
    ctx = _ctx(conn)
    ctx.bot.do_api_request.side_effect = BadRequest("Input_media_widget_not_allowed")
    await _send_next_prompt(conn, ctx, chat_id=VOTER, voter_id=VOTER)
    await _run_tasks(ctx)
    assert vw.widgets_off(ctx)
    assert ctx.bot.send_message.await_args.kwargs["reply_markup"].inline_keyboard[0][1].text == (
        vc.STAR_OFF
    )
    # The next /vote skips the doomed widget call and sends the card at once.
    ctx.bot.do_api_request.reset_mock()
    await _send_next_prompt(conn, ctx, chat_id=VOTER, voter_id=VOTER)
    assert ctx.tasks == []
    ctx.bot.do_api_request.assert_not_called()
    assert ctx.bot.send_message.await_count == 2


async def test_widgets_are_tried_again_after_the_pause(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = _ctx(conn)
    ctx.bot.do_api_request.side_effect = BadRequest("Input_media_widget_not_allowed")
    assert await vw.send_widget_card(ctx, 7, 2, "Bob", "en") is False
    now = vw.time.monotonic()
    monkeypatch.setattr(vw.time, "monotonic", lambda: now + vw.WIDGET_RETRY_SECONDS + 1)
    assert not vw.widgets_off(ctx)


async def test_other_refusals_do_not_pause_widgets(conn: sqlite3.Connection) -> None:
    ctx = _ctx(conn)
    ctx.bot.do_api_request.side_effect = BadRequest("Input_media_widget_too_large")
    assert await vw.send_widget_card(ctx, 7, 2, "Bob", "en") is False
    assert not vw.widgets_off(ctx)
