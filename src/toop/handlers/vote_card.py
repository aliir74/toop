"""The rating card made of plain inline buttons: one message per teammate, a row
of five stars per skill, then «ثبت», «🤷 ندیدمش» and «⏭ رد کردن».

It stands in for the star widget (handlers/vote_widget.py). On 2026-11-13
Telegram stopped letting general bots send widgets, even in private chats
(tdlib/telegram-bot-api#947: every sendWidget returns
INPUT_MEDIA_WIDGET_NOT_ALLOWED), so this card is what voters see while widgets
stay off. It keeps the widget's shape: rate the whole teammate on one card,
submit once, and the same message turns into the next teammate.

A star button carries the one pick it makes (skill and score), and the bot
keeps each card's picks in memory (voting.py, _card_picks). A tap changes only
its own skill, so quick taps on a keyboard Telegram has not redrawn yet never
undo each other. Every button also carries the picks as drawn, which the card
falls back to after a restart wipes the memory."""

from __future__ import annotations

import re
from html import escape

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from toop.config import settings
from toop.i18n import indicator_label_short, score_word, t
from toop.rating import INDICATORS

UNSET = "0"
EMPTY_PICKS = UNSET * len(INDICATORS)
STAR_ON = "★"
STAR_OFF = "☆"
_PICKS_RE = re.compile(rf"[0-5]{{{len(INDICATORS)}}}")

# callback_data actions, after the shared "v:" prefix. Each one stays far under
# Telegram's 64-byte limit: "v:c:-12345678901234567890:555555:65" is 36 bytes.
PICK = "c"  # v:c:<player>:<picks>:<skill><score>  a star tap; <picks> as drawn
SUBMIT = "cr"  # v:cr:<player>:<picks>               saves all six; <picks> as drawn
DONT_KNOW = "ck"  # v:ck:<player>          🤷 ندیدمش
NEXT = "cn"  # v:cn:<player>           ⏭ رد کردن
LABEL = "cl"  # v:cl                    a tap on a skill's name
CARD_ACTIONS = frozenset({PICK, SUBMIT, DONT_KNOW, NEXT, LABEL})


def parse_picks(raw: str) -> str | None:
    """The six picks from callback_data, one digit per skill in INDICATORS
    order (0 = not picked yet), or None when malformed. callback_data comes
    from the client, so it is checked like any other input."""
    return raw if _PICKS_RE.fullmatch(raw) else None


_PICK_RE = re.compile(rf"([0-{len(INDICATORS) - 1}])([1-5])")


def parse_pick(raw: str) -> tuple[int, int] | None:
    """(skill index, score) from a star button's last field, or None. A regex,
    not isdigit(): isdigit() accepts '²', which int() then rejects."""
    match = _PICK_RE.fullmatch(raw)
    return None if match is None else (int(match.group(1)), int(match.group(2)))


def is_complete(picks: str) -> bool:
    return UNSET not in picks


def with_pick(picks: str, index: int, score: int) -> str:
    return f"{picks[:index]}{score}{picks[index + 1 :]}"


def card_text(name: str, picks: str, *, saved: str | None = None, lang: str | None = None) -> str:
    """The card's message text, in Telegram HTML. `saved` names the teammate
    just submitted, so the next card confirms it in one line, as the widget did.

    Every inserted value is escaped: player names are free text, and Markdown
    could not carry them (a `*` in a name broke the message, with no way to
    escape it inside bold)."""
    lines = []
    if saved is not None:
        lines += [t("vote.widget_saved", lang, name=escape(saved)), ""]
    lines += [t("vote.card_prompt", lang, name=escape(name)), escape(t("vote.card_hint", lang))]
    picked = [
        t(
            "vote.card_pick",
            lang,
            label=escape(indicator_label_short(indicator, lang)),
            word=escape(score_word(int(digit), lang)),
        )
        for indicator, digit in zip(INDICATORS, picks, strict=True)
        if digit != UNSET
    ]
    if picked:
        lines += ["", *picked]
    return "\n".join(lines)


def card_keyboard(player_id: int, picks: str, lang: str | None = None) -> InlineKeyboardMarkup:
    """Six rows of «skill ☆☆☆☆☆», then «ثبت», then «🤷 ندیدمش» and «⏭ رد کردن».

    Telegram lays inline buttons out left to right whatever the language, so a
    Persian row is reversed by hand: the skill name sits on the right and the
    stars fill from it towards the left."""
    rtl = (lang or settings.BOT_LANG) == "fa"
    rows = []
    for index, indicator in enumerate(INDICATORS):
        picked = int(picks[index])
        row = [
            InlineKeyboardButton(indicator_label_short(indicator, lang), callback_data=f"v:{LABEL}")
        ]
        row += [
            InlineKeyboardButton(
                STAR_ON if score <= picked else STAR_OFF,
                callback_data=f"v:{PICK}:{player_id}:{picks}:{index}{score}",
            )
            for score in range(1, 6)
        ]
        rows.append(row[::-1] if rtl else row)
    done = len(picks) - picks.count(UNSET)
    submit = (
        t("vote.card_submit", lang)
        if is_complete(picks)
        else t("vote.card_submit_progress", lang, done=done, total=len(picks))
    )
    rows.append([InlineKeyboardButton(submit, callback_data=f"v:{SUBMIT}:{player_id}:{picks}")])
    rows.append(
        [
            InlineKeyboardButton(
                t("vote.btn_dont_know", lang), callback_data=f"v:{DONT_KNOW}:{player_id}"
            ),
            InlineKeyboardButton(t("vote.btn_skip", lang), callback_data=f"v:{NEXT}:{player_id}"),
        ]
    )
    return InlineKeyboardMarkup(rows)
