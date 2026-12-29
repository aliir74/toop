from __future__ import annotations

import logging
import sqlite3
from collections.abc import Awaitable, Callable

from telegram import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    MaybeInaccessibleMessage,
    Update,
    User,
    WebAppInfo,
)
from telegram.constants import ChatType, ParseMode
from telegram.error import BadRequest, Forbidden, TelegramError
from telegram.ext import ContextTypes

from toop.admin import require_admin
from toop.config import settings
from toop.contacts import get_contact, upsert_contact
from toop.handlers import vote_card
from toop.handlers.vote_widget import (
    _passed_players,
    apply_query,
    send_widget_card,
    widgets_off,
)
from toop.i18n import t
from toop.players import Player, sync_player_username
from toop.sessions import get_active_session
from toop.voting_queue import (
    is_active_player,
    is_rateable,
    record_score,
    record_skip,
    select_next_score_target,
    select_score_targets,
)

logger = logging.getLogger(__name__)

CALLBACK_PREFIX = "v:"
# «با دکمه‌ها» under the Mini App button: rate with the button card instead.
BUTTONS_ACTION = "cb"
GROUP_VOTE_NUDGE_TTL = 10  # seconds before the transient group nudge is deleted

# Short ASCII codes for callback_data (Telegram's 64-byte limit + long Persian).
# Display labels for indicators and scores live in the i18n catalog.
INDICATOR_CODE: dict[str, str] = {
    "attack": "atk",
    "receive": "rcv",
    "block": "blk",
    "setting": "set",
    "serve": "srv",
    "positioning": "pos",
}
CODE_INDICATOR: dict[str, str] = {code: ind for ind, code in INDICATOR_CODE.items()}


def _conn(context: ContextTypes.DEFAULT_TYPE) -> sqlite3.Connection:
    conn = context.bot_data.get("conn")
    if conn is None:
        raise RuntimeError("DB connection missing from bot_data")
    return conn


def _get_player(conn: sqlite3.Connection, telegram_id: int) -> Player | None:
    row = conn.execute(
        "SELECT telegram_id, username, display_name, is_calibrating, active, "
        "in_pool, pool_paused_until, is_ghost, photo_file_id "
        "FROM players WHERE telegram_id=?",
        (telegram_id,),
    ).fetchone()
    if row is None:
        return None
    return Player(
        telegram_id=row["telegram_id"],
        username=row["username"],
        display_name=row["display_name"],
        is_calibrating=bool(row["is_calibrating"]),
        active=bool(row["active"]),
        in_pool=bool(row["in_pool"]),
        pool_paused_until=row["pool_paused_until"],
        is_ghost=bool(row["is_ghost"]),
        photo_file_id=row["photo_file_id"],
    )


async def _send_card(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    text: str,
    keyboard: InlineKeyboardMarkup,
    photo_file_id: str | None,
) -> None:
    """Send a fresh rating card: a photo message (photo + caption + buttons) when
    the player has a photo, else the text prompt. A stale file_id (only possible
    if the bot was recreated from scratch) falls back to the text card so voting
    never blocks on a bad photo — the admin can re-upload from data/photos/."""
    if photo_file_id is not None:
        try:
            await context.bot.send_photo(
                chat_id=chat_id,
                photo=photo_file_id,
                caption=text,
                parse_mode=ParseMode.HTML,
                reply_markup=keyboard,
            )
            return
        except BadRequest as exc:
            logger.warning("stale photo file_id in chat %s, falling back to text: %s", chat_id, exc)
    await context.bot.send_message(
        chat_id=chat_id,
        text=text,
        parse_mode=ParseMode.HTML,
        reply_markup=keyboard,
    )


def _is_not_modified(exc: BadRequest) -> bool:
    """The edit was a no-op because the card already shows this text. Sending a
    fresh message on that error stacks a duplicate card on every repeat tap."""
    return "not modified" in str(exc).lower()


async def _show_no_prompts(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    edit_message_id: int | None,
    current_is_photo: bool,
    text: str | None = None,
) -> None:
    """Render the terminal 'nothing left to rate' state. Editing a photo card's
    text is impossible, so a photo card is deleted then replaced with text."""
    text = t("vote.no_prompts") if text is None else text
    if edit_message_id is not None:
        if current_is_photo:
            await _safe_delete(context, chat_id, edit_message_id)
        else:
            try:
                await context.bot.edit_message_text(
                    chat_id=chat_id, message_id=edit_message_id, text=text
                )
                return
            except BadRequest as exc:
                if _is_not_modified(exc):
                    return
                logger.warning("failed to edit prompt message: %s", exc)
    await context.bot.send_message(chat_id=chat_id, text=text)


async def _replace_card(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    edit_message_id: int | None,
    current_is_photo: bool,
    text: str,
    keyboard: InlineKeyboardMarkup,
    photo_file_id: str | None,
) -> None:
    """Show a card for a (possibly different) teammate, in place of the card at
    edit_message_id when there is one.

    Telegram can't convert a message between text and photo types, and
    edit_message_text errors on a photo message. When a photo is on either side
    of the transition, the old card is deleted and a fresh one sent; text→text
    still edits in place (the cheap path, no new message)."""
    if edit_message_id is not None:
        if current_is_photo or photo_file_id is not None:
            await _safe_delete(context, chat_id, edit_message_id)
        else:
            try:
                await context.bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=edit_message_id,
                    text=text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=keyboard,
                )
                return
            except BadRequest as exc:
                if _is_not_modified(exc):
                    return
                logger.warning("failed to edit prompt message: %s", exc)
    await _send_card(context, chat_id, text, keyboard, photo_file_id)


async def _send_next_prompt(
    conn: sqlite3.Connection,
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    voter_id: int,
    edit_message_id: int | None = None,
    exclude_player: int | None = None,
    current_is_photo: bool = False,
    require_other_player: bool = False,
    on_forbidden: Callable[[], Awaitable[None]] | None = None,
    use_buttons: bool = False,
) -> None:
    target = select_next_score_target(conn, voter_id, exclude_player=exclude_player)
    # ⏭ on the only player left would hand back the same card. Treat it as the
    # end of the queue instead of re-showing what the voter just skipped.
    if require_other_player and target is not None and target.player_id == exclude_player:
        target = None
    if target is None:
        await _show_no_prompts(context, chat_id, edit_message_id, current_is_photo)
        return
    player = _get_player(conn, target.player_id)
    if player is None:
        logger.warning("score target references missing player %s", target.player_id)
        # NOT vote.no_prompts: this is an error path, and that string now promises
        # "I'll ask again later as you all play together more", which reads wrong here.
        await context.bot.send_message(chat_id=chat_id, text=t("vote.target_missing"))
        return
    # A fresh prompt opens the Mini App when it is set up; the voter can still
    # pick the button card from the same message.
    if edit_message_id is None and settings.VOTE_APP_URL and not use_buttons:
        try:
            await _send_app_launcher(conn, context, chat_id, voter_id)
            return
        except BadRequest as exc:
            # A bad VOTE_APP_URL (Telegram wants https) must not leave /vote
            # with nothing: send the button card instead.
            logger.warning("Mini App button refused, using button card: %s", exc)
    # A new card starts a new pass over the queue, so it forgets earlier ⏭s.
    _passed_players(context, voter_id).clear()
    text = vote_card.card_text(player.display_name, vote_card.EMPTY_PICKS)
    keyboard = vote_card.card_keyboard(player.telegram_id, vote_card.EMPTY_PICKS)
    # A fresh card is a widget when enabled and Telegram is not refusing them;
    # an advance from a button card keeps the buttons, since a message can't
    # change into a widget.
    if edit_message_id is None and settings.VOTE_WIDGET and not widgets_off(context):
        context.application.create_task(
            _send_widget_or_card(context, chat_id, player, text, keyboard, on_forbidden)
        )
        return
    await _replace_card(
        context,
        chat_id,
        edit_message_id,
        current_is_photo,
        text,
        keyboard,
        player.photo_file_id,
    )


async def _send_app_launcher(
    conn: sqlite3.Connection, context: ContextTypes.DEFAULT_TYPE, chat_id: int, voter_id: int
) -> None:
    """One message that opens the rating Mini App, with «با دکمه‌ها» for a voter
    whose Telegram can't open it. A Mini App button works only in a private
    chat, which is the only place a rating prompt is ever sent."""
    count = len({target.player_id for target in select_score_targets(conn, voter_id, limit=-1)})
    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    t("vote.app_open"), web_app=WebAppInfo(url=settings.VOTE_APP_URL)
                )
            ],
            [
                InlineKeyboardButton(
                    t("vote.app_buttons"), callback_data=f"{CALLBACK_PREFIX}{BUTTONS_ACTION}"
                )
            ],
        ]
    )
    await context.bot.send_message(
        chat_id=chat_id, text=t("vote.app_prompt", count=count), reply_markup=keyboard
    )


def _player_photo(conn: sqlite3.Connection, telegram_id: int) -> str | None:
    row = conn.execute(
        "SELECT photo_file_id FROM players WHERE telegram_id=?", (telegram_id,)
    ).fetchone()
    return None if row is None else row["photo_file_id"]


async def _show_card_state(
    conn: sqlite3.Connection,
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    message_id: int,
    current_is_photo: bool,
    state: dict[str, object],
) -> None:
    """Turn the tapped card into what the widget flow says comes next: the next
    teammate's card, or the end of the queue."""
    if "e" in state:
        text = None
        if state["e"] == 2:
            text = f"{t('vote.widget_end_skipped_title')}\n{t('vote.widget_end_skipped_body')}"
        await _show_no_prompts(context, chat_id, message_id, current_is_photo, text)
        return
    player_id = int(str(state["p"]))
    saved = state.get("d")
    await _replace_card(
        context,
        chat_id,
        message_id,
        current_is_photo,
        vote_card.card_text(
            str(state["n"]), vote_card.EMPTY_PICKS, saved=None if saved is None else str(saved)
        ),
        vote_card.card_keyboard(player_id, vote_card.EMPTY_PICKS),
        _player_photo(conn, player_id),
    )


async def _redraw_card(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    message_id: int,
    current_is_photo: bool,
    text: str,
    keyboard: InlineKeyboardMarkup,
) -> None:
    """Show new picks on the same card. A photo card carries its text as a caption."""
    try:
        if current_is_photo:
            await context.bot.edit_message_caption(
                chat_id=chat_id,
                message_id=message_id,
                caption=text,
                parse_mode=ParseMode.HTML,
                reply_markup=keyboard,
            )
        else:
            await context.bot.edit_message_text(
                chat_id=chat_id,
                message_id=message_id,
                text=text,
                parse_mode=ParseMode.HTML,
                reply_markup=keyboard,
            )
    except BadRequest as exc:
        # A second tap on the star already shown changes nothing.
        if not _is_not_modified(exc):
            logger.warning("failed to redraw rating card: %s", exc)


async def _handle_card_tap(
    conn: sqlite3.Connection,
    context: ContextTypes.DEFAULT_TYPE,
    query: CallbackQuery,
    message: MaybeInaccessibleMessage,
    parts: list[str],
    current_is_photo: bool,
) -> None:
    """A tap on the star card (handlers/vote_card.py). Scoring goes through
    the widget's apply_query, so both cards record votes the same way."""
    action = parts[0]
    if action == vote_card.LABEL:
        await query.answer(t("vote.card_label_hint"))
        return
    try:
        player_id = int(parts[1])
    except (IndexError, ValueError):
        await query.answer()
        return
    chat_id = message.chat.id
    message_id = message.message_id
    voter_id = query.from_user.id
    cards = _card_picks(context)
    key = (chat_id, message_id)
    held = cards.get(key)
    if held is not None and held[0] != player_id:
        # The card already moved on (a second «ثبت» or ⏭ tapped before the
        # redraw arrived). Acting on it would save or skip the wrong teammate.
        await query.answer()
        return
    if action in (vote_card.PICK, vote_card.SUBMIT):
        drawn = vote_card.parse_picks(parts[2]) if len(parts) > 2 else None
        if drawn is None:
            await query.answer()
            return
        # The picks in memory win over the ones in the button: the keyboard on
        # screen may predate taps Telegram has not redrawn yet.
        picks = held[1] if held is not None and held[1] is not None else drawn
        if action == vote_card.PICK:
            pick = vote_card.parse_pick(parts[3]) if len(parts) > 3 else None
            player = _get_player(conn, player_id)
            if pick is None or player is None:
                await query.answer()
                return
            picks = vote_card.with_pick(picks, *pick)
            _hold_picks(cards, key, player_id, picks)
            await query.answer()
            await _redraw_card(
                context,
                chat_id,
                message_id,
                current_is_photo,
                vote_card.card_text(player.display_name, picks),
                vote_card.card_keyboard(player_id, picks),
            )
            return
        if not vote_card.is_complete(picks):
            await query.answer(t("vote.card_incomplete"))
            return
        request, reply = f"1r:{player_id}:{picks}", t("vote.answer_recorded")
    elif action == vote_card.DONT_KNOW:
        request, reply = f"1k:{player_id}", t("vote.answer_dk")
    else:
        request, reply = f"1n:{player_id}", t("vote.answer_skip")
    # apply_query drops a score or skip for a teammate paused or removed while
    # the card was open; the answer must not then claim it was recorded.
    if action != vote_card.NEXT and not is_rateable(conn, player_id):
        reply = ""
    state = apply_query(conn, voter_id, request, _passed_players(context, voter_id))
    if state is None:
        await query.answer()
        return
    # The card moves on: remember whom it shows now (None once the queue
    # ends), so a stale tap meant for the previous teammate is ignored.
    next_player = state.get("p")
    _hold_picks(cards, key, None if next_player is None else int(str(next_player)), None)
    await query.answer(reply or None)
    await _show_card_state(conn, context, chat_id, message_id, current_is_photo, state)


CARD_MEMORY_MAX = 1000

CardPicks = dict[tuple[int, int], tuple[int | None, str | None]]


def _card_picks(context: ContextTypes.DEFAULT_TYPE) -> CardPicks:
    """{(chat, message): (player shown, picks)} for star cards. picks is None
    until the first star tap on that teammate. In memory: a restart forgets it,
    and the next tap falls back to the picks its button carries. Updates are
    handled one at a time, so no lock is needed."""
    return context.bot_data.setdefault("card_picks", {})


def _hold_picks(
    cards: CardPicks, key: tuple[int, int], player_id: int | None, picks: str | None
) -> None:
    """Remember a card's picks, newest last. Abandoned cards are never told
    apart from live ones, so the oldest entries go once there are too many."""
    cards.pop(key, None)
    cards[key] = (player_id, picks)
    while len(cards) > CARD_MEMORY_MAX:
        del cards[next(iter(cards))]


async def _send_widget_or_card(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    player: Player,
    text: str,
    keyboard: InlineKeyboardMarkup,
    on_forbidden: Callable[[], Awaitable[None]] | None,
) -> None:
    """Send the widget card, or the button card if Telegram refuses the widget.

    Runs as a background task: sendWidget has taken up to a minute since launch,
    and PTB handles one update at a time, so awaiting it in the handler would make
    other voters' widget taps miss Telegram's 15-second answer deadline. A voter
    who never started the bot surfaces here as Forbidden, after the handler that
    asked has returned, so the caller's reaction comes in as on_forbidden."""
    try:
        if not await send_widget_card(
            context, chat_id, player.telegram_id, player.display_name, settings.BOT_LANG
        ):
            await _send_card(context, chat_id, text, keyboard, player.photo_file_id)
    except Forbidden as exc:
        logger.info("could not DM voter %s: %s", chat_id, exc)
        if on_forbidden is not None:
            await on_forbidden()
    except TelegramError as exc:
        logger.warning("could not send a rating card to %s: %s", chat_id, exc)


async def _delete_message_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Delete a previously posted transient message (scheduled via job_queue)."""
    job = context.job
    if job is None or not isinstance(job.data, tuple):
        return
    chat_id, message_id = job.data
    if not isinstance(chat_id, int) or not isinstance(message_id, int):
        raise TypeError(f"unexpected delete-message job data: {job.data!r}")
    try:
        await context.bot.delete_message(chat_id=chat_id, message_id=message_id)
    except (BadRequest, Forbidden) as exc:
        logger.debug("could not delete transient message %s in %s: %s", message_id, chat_id, exc)


async def _safe_delete(context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int) -> None:
    """Best-effort delete; the bot may lack delete permission in the group."""
    try:
        await context.bot.delete_message(chat_id=chat_id, message_id=message_id)
    except (BadRequest, Forbidden) as exc:
        logger.debug("could not delete message %s in %s: %s", message_id, chat_id, exc)


async def _try_dm_voter(
    conn: sqlite3.Connection,
    context: ContextTypes.DEFAULT_TYPE,
    user_id: int,
    on_forbidden: Callable[[], Awaitable[None]] | None = None,
) -> bool:
    """DM the voter their next prompt (or a nudge). Returns True if the DM landed.

    Fails gracefully when the user has never started the bot (``Forbidden``).
    A widget card is sent in the background, so for it a refusal arrives later,
    through on_forbidden, and this returns True.
    """
    try:
        if is_active_player(conn, user_id):
            await _send_next_prompt(
                conn, context, chat_id=user_id, voter_id=user_id, on_forbidden=on_forbidden
            )
        else:
            await context.bot.send_message(chat_id=user_id, text=t("vote.group_dm_nudge"))
        return True
    except (Forbidden, BadRequest) as exc:
        logger.info("could not DM voter %s: %s", user_id, exc)
        return False


async def _post_transient_group_nudge(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, user: User, bot_username: str | None
) -> None:
    """Post a self-deleting group nudge (no reply quote) when the DM was blocked."""
    mention = f"@{user.username}" if user.username else user.full_name
    text = f"{mention} " + t("vote.group_blocked_nudge", bot=bot_username or "me")
    try:
        sent = await context.bot.send_message(chat_id=chat_id, text=text)
    except (BadRequest, Forbidden) as exc:
        logger.warning("could not post transient group nudge: %s", exc)
        return
    if context.job_queue is not None:
        context.job_queue.run_once(
            _delete_message_job,
            when=GROUP_VOTE_NUDGE_TTL,
            data=(chat_id, sent.message_id),
            name=f"del_vote_nudge_{sent.message_id}",
        )


async def handle_vote_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if message is None or chat is None or user is None:
        return
    conn = _conn(context)
    if chat.type != ChatType.PRIVATE:
        # Never leave a standing reply in the group: it quotes the /vote and
        # orphans into "Deleted message" chatter when the player tidies up.
        # Instead push the prompt into a DM and clear the command from the group.
        async def nudge_in_group() -> None:
            await _post_transient_group_nudge(context, chat.id, user, context.bot.username)

        dm_sent = await _try_dm_voter(conn, context, user.id, on_forbidden=nudge_in_group)
        await _safe_delete(context, chat.id, message.message_id)
        if not dm_sent:
            await _post_transient_group_nudge(context, chat.id, user, context.bot.username)
        return
    if not is_active_player(conn, user.id):
        await message.reply_text(t("vote.not_on_roster"))
        return
    await _send_next_prompt(conn, context, chat_id=chat.id, voter_id=user.id)


async def handle_vote_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query is None or query.data is None or query.from_user is None or query.message is None:
        return
    chat_id = query.message.chat.id
    message_id = query.message.message_id
    voter_id = query.from_user.id
    # A photo card can't be edited into a text card (or vice versa); the advance
    # path needs to know which kind of message it's replacing. PHOTO messages
    # carry a non-empty .photo; text prompts don't.
    current_is_photo = bool(getattr(query.message, "photo", None))
    conn = _conn(context)

    payload = query.data.removeprefix(CALLBACK_PREFIX)
    parts = payload.split(":")
    action = parts[0]
    if action in vote_card.CARD_ACTIONS:
        await _handle_card_tap(conn, context, query, query.message, parts, current_is_photo)
        return
    if action == BUTTONS_ACTION:
        # The launcher turns into the first button card. callback_data comes
        # from the client, so check it came from a voter's own private chat.
        await query.answer()
        if query.message.chat.type != ChatType.PRIVATE or not is_active_player(conn, voter_id):
            return
        await _send_next_prompt(
            conn,
            context,
            chat_id=chat_id,
            voter_id=voter_id,
            edit_message_id=message_id,
            current_is_photo=current_is_photo,
            use_buttons=True,
        )
        return
    active = get_active_session(conn)
    session_id = active.id if active else None

    if action == "sk":
        if len(parts) < 2:
            await query.answer()
            return
        try:
            player_id = int(parts[1])
        except ValueError:
            await query.answer()
            return
        await query.answer(t("vote.answer_skip"))
        await _send_next_prompt(
            conn,
            context,
            chat_id=chat_id,
            voter_id=voter_id,
            edit_message_id=message_id,
            exclude_player=player_id,
            current_is_photo=current_is_photo,
            require_other_player=True,
        )
        return

    if action in ("s", "dk"):
        if (action == "s" and len(parts) < 4) or (action == "dk" and len(parts) < 3):
            await query.answer()
            return
        try:
            player_id = int(parts[1])
        except ValueError:
            await query.answer()
            return
        indicator = CODE_INDICATOR.get(parts[2])
        if (
            indicator is None
            or not is_active_player(conn, voter_id)
            or not is_rateable(conn, player_id)
        ):
            await query.answer()
            return
        if action == "dk":
            record_skip(conn, voter_id, player_id, indicator, session_id=session_id)
            await query.answer(t("vote.answer_dk"))
        else:
            try:
                score = int(parts[3])
            except ValueError:
                await query.answer()
                return
            if not 1 <= score <= 5:
                await query.answer()
                return
            record_score(conn, voter_id, player_id, indicator, score)
            await query.answer(t("vote.answer_recorded"))
        # Prefer a different player next so the prompt visibly advances instead
        # of cycling one name across all six indicators.
        await _send_next_prompt(
            conn,
            context,
            chat_id=chat_id,
            voter_id=voter_id,
            edit_message_id=message_id,
            exclude_player=player_id,
            current_is_photo=current_is_photo,
        )
        return

    await query.answer()


async def handle_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    chat = update.effective_chat
    if message is None or chat is None:
        return
    if chat.type == ChatType.PRIVATE:
        user = update.effective_user
        if user is not None:
            conn = _conn(context)
            is_new = get_contact(conn, user.id) is None
            upsert_contact(conn, user.id, username=user.username, display_name=user.full_name)
            sync_player_username(conn, user.id, user.username)
            if is_new and settings.GROUP_CHAT_ID:
                await _notify_group_new_contact(context, conn, user.full_name)
        await message.reply_text(t("vote.start_dm"))
    else:
        await message.reply_text(t("vote.start_group"))


async def _notify_group_new_contact(
    context: ContextTypes.DEFAULT_TYPE,
    conn: sqlite3.Connection,
    display_name: str,
) -> None:
    """Post a group notice when a new contact DMs /start and an attendance poll is live."""
    poll_open = conn.execute(
        "SELECT 1 FROM session_polls sp "
        "JOIN sessions s ON s.id = sp.session_id "
        "WHERE sp.kind = 'attendance' AND sp.closed = 0 "
        "AND s.status IN ('open', 'snapshotted', 'published') "
        "LIMIT 1"
    ).fetchone()
    if poll_open is None:
        return
    try:
        await context.bot.send_message(
            chat_id=settings.GROUP_CHAT_ID,
            text=t("contact.new_player_notify", name=display_name),
        )
    except Exception as exc:
        logger.warning("could not send new-contact group notice: %s", exc)


def _build_nudge_templates(conn: sqlite3.Connection, limit: int = 5) -> list[str]:
    """Return raw DM-able templates per low-completion voter.

    Sorted ascending by lifetime scores given. Counts completion only, never
    reveals what they scored.
    """
    rows = conn.execute(
        """
        SELECT p.telegram_id, p.username, p.display_name,
               (SELECT COUNT(*) FROM scores s WHERE s.voter_id = p.telegram_id)
                   AS lifetime
        FROM players p
        WHERE p.active = 1
        ORDER BY lifetime ASC, p.display_name COLLATE NOCASE
        LIMIT ?
        """,
        (limit,),
    ).fetchall()
    templates: list[str] = []
    for r in rows:
        handle = f"@{r['username']}" if r["username"] else r["display_name"]
        first_name = r["display_name"].split()[0]
        templates.append(
            t(
                "vote.nudge_template",
                name=r["display_name"],
                handle=handle,
                lifetime=r["lifetime"],
                first=first_name,
            )
        )
    return templates


@require_admin
async def handle_nudge(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    if message is None:
        return
    templates = _build_nudge_templates(_conn(context))
    if not templates:
        await message.reply_text(t("vote.nudge_none"))
        return
    body = "\n\n".join(templates)
    await message.reply_text(t("vote.nudge_header") + body)
