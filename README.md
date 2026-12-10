# توپ (Toop)

Telegram bot for managing a weekly 6v6 volleyball group: peer-rated player skills, fair attendance rotation, and balanced team generation.

## Context

- **Group**: ~20 players, weekly Monday 6pm sessions, max 14 attendees (6v6 + 1 sub per team)
- **Two teams**, no in-session rotation
- **Peer-driven ratings**: absolute 1–5 scoring across 6 indicators (حمله/attack, دریافت/receive, دفاع روی تور/block, پاسور/setting, سرویس/serve, جاگیری-تحرک/positioning)
- **Voter-linked scores**: each voter's 1–5 scores are stored with their identity so per-rater leniency/severity can be normalized out. Scores are not surfaced to the group, but (unlike the retired pairwise model) they are visible to the admin in the database.
- **Admin-in-the-loop**: admin chases low-completion folks in person, finalizes attendees, reviews suggested teams before publishing

## Core flow

1. Continuous scoring via 1:1 DM with bot: rate one teammate on one indicator at a time, 1–5 (re-tap to change a score). Scores expire: once one is older than `REVOTE_AFTER_DAYS` (default 60) it comes back around, after any teammate you have never rated
2. Admin dashboard shows voting health (last-voted, lifetime ratings, pending, coverage gaps)
3. Every Thursday 8pm Vancouver time the bot posts a بلی/خیر **attendance poll** to the group (and opens the session). As yes-votes land it announces the session is on + posts payment at quorum, then closes the poll and opens a **reservation/waitlist poll** at capacity.
4. Bot snapshots ratings + the poll's attendees, suggests balanced teams by exhaustively minimising the weighted sum of *squared* per-skill gaps (see [`docs/algorithm/`](docs/algorithm/README.md))
5. Admin reviews, optionally swaps; if attendance later drifts the bot DMs the admin to fix it with `/change_player`; admin publishes teams to group chat

## Rating Mini App (`VOTE_APP_URL`)

With `VOTE_APP_URL` set, `/vote` sends one message with «⭐ امتیاز بده», which opens a
Telegram Mini App: a deck of teammate cards, each with the teammate's photo and a 1-5
slider per skill. Swipe the card right (or tap ✅) to save all six, left (or ⏭) to skip;
🤷 hides the teammate as in the chat flow. «با دکمه‌ها» under the same message turns it
into the button card below, for a Telegram app that can't open Mini Apps.

The bot serves the page and its small API itself (`toop/vote_app.py`, port
`VOTE_APP_PORT`). Each request carries Telegram's signed `initData`, checked with the
bot token, so the voter can't be faked; actions go through the widget's `apply_query`,
so scores, skips and the end card match the chat flow. Photos are served only to
roster members, and only of roster players.

Hosting: the `tunnel` service in `docker-compose.yml` (a Cloudflare Tunnel) carries
the public hostname to the bot, so the VPS opens no port. Set `COMPOSE_PROFILES=vote-app`,
`CF_TUNNEL_TOKEN` and `VOTE_APP_URL` in `.env`. Mini App buttons work in private chats
only, which is where `/vote` always answers.

## Rating card

`/vote` sends one card per teammate: six rows of «skill ☆☆☆☆☆» made of inline
buttons, then «ثبت (n از ۶)», «🤷 ندیدمش» and «⏭ رد کردن». A star tap redraws the
same card; «ثبت» saves all six and turns the card into the next teammate. A star
button carries only its own pick, and the bot keeps each card's picks in memory, so
quick taps on a keyboard Telegram has not redrawn yet never undo each other. Each
button also carries the picks as drawn, which the card falls back to after a
restart. Code: `handlers/vote_card.py`; scoring goes through the widget's
`apply_query`, so both cards record votes the same way.

This card is what voters see while Telegram refuses widgets. Since 2026-11-13 every
`sendWidget` from a general bot fails with `INPUT_MEDIA_WIDGET_NOT_ALLOWED`
([tdlib/telegram-bot-api#947](https://github.com/tdlib/telegram-bot-api/issues/947)).
After that refusal the bot skips widgets for six hours, then tries one again, so the
widget below comes back by itself once Telegram allows it.

`deploy.sh` copies the local `.env` over the VPS one, so keep `VOTE_WIDGET=true` in
the local `.env` too.

## Rating widget (`VOTE_WIDGET`)

With `VOTE_WIDGET=true`, `/vote` sends one star card per teammate instead of one
button card per skill: six rows of stars, «ثبت», «🤷 ندیدمش» and «⏭ رد کردن». After
a submit the card shows what was saved, and «نفر بعدی» turns the same card into the
next teammate, so a voter works through the queue without new messages piling up.

- It uses Bot API 10.4 HTML widgets, which work only in the bot's private chat in
  production. A Telegram app too old for widgets shows only the caption, which tells
  the voter to update.
- python-telegram-bot does not know widgets yet, so `handlers/vote_widget.py` calls
  them through `do_api_request`, and `bot.py` asks Telegram for `widget_query`
  updates by name.
- Telegram's widget calls were slow at launch (sends and edits sometimes took most of
  a minute). The bot therefore answers each tap with the next card at once and saves
  it to the message in the background.
- Widgets cannot show `/set_photo` photos. Button cards still do.
- Cards already sent keep using buttons when they advance; turning the flag off goes
  back to buttons for new cards.

## Why votes expire

A voter who has scored every teammate on all six indicators used to be finished
forever, so a judgement formed in week one — when half the group were strangers —
stayed in the ratings indefinitely. People rate each other far better once they
have actually played together, so a score older than `REVOTE_AFTER_DAYS` is
offered again, oldest first, and only after every teammate the voter has never
rated at all.

The newest score fully replaces the old one (the maths in `rating.py` is
unchanged); the replaced value is kept in `score_history` so a surprising swing
can be traced. Nobody is ever asked to re-rate everything at once: the bot DMs
people on the Tuesday after a session, and `/revote_ping` changes who is DMed,
never what they are asked.

## Stack

- Python 3.12+
- `python-telegram-bot` (async, Bot API)
- SQLite for storage
- `pydantic-settings` for config
- Rater-normalized 1–5 ratings (per-rater z-score + shrinkage), equal default composite weights (1/6 per indicator, env-tunable)

---

## Algorithm history

Every change to how players are scored or teams are split is logged in
[`docs/algorithm/README.md`](docs/algorithm/README.md), along with its measured effect and
the open issues that are known but not yet fixed. Read it before changing `balance.py` or
`rating.py`, and add an entry when you do.

---

## Language (Persian / English)

All user-facing text (DM prompts, buttons, admin replies, group polls and the published teams message) is bilingual, resolved through the `toop.i18n` catalog. Set `BOT_LANG` in `.env`:

- `BOT_LANG=fa` — Persian (default; the group is Iranian)
- `BOT_LANG=en` — English

Command **names** stay latin in both (Telegram requires ascii `/commands`); only their descriptions translate. One deliberate exception: the `/health` diagnostic keeps an LTR English monospace table, because fixed-width column alignment breaks under RTL Persian and it is an admin-only technical view.

---

## Setup (first run)

1. **Clone & install:**
   ```bash
   cd ~/Downloads/Coding/personal/toop
   uv sync --extra dev
   ```

2. **Create a bot** via [@BotFather](https://t.me/BotFather), grab the token.

3. **Find your numeric IDs:**
   - Your `ADMIN_TELEGRAM_ID`: DM [@userinfobot](https://t.me/userinfobot).
   - `GROUP_CHAT_ID`: add the bot to your group, then in any browser hit `https://api.telegram.org/bot<TOKEN>/getUpdates` after someone sends a message — `chat.id` is what you want (negative for groups, starts with `-100` for supergroups).

4. **Copy `.env`:**
   ```bash
   cp .env.example .env
   # fill BOT_TOKEN, ADMIN_TELEGRAM_ID, GROUP_CHAT_ID
   chmod 600 .env
   ```

5. **Test locally:**
   ```bash
   uv run python -m toop
   ```
   You should see `توپ starting (admin=…, group=…)` and the bot replies to `/start` in DM.

6. **Deploy to your VPS:** see `deploy/README.md`. TL;DR: add `VPS_SSH=user@host` to `.env`, run `make deploy`.

---

## Admin command cheat sheet

| Command | What it does |
| --- | --- |
| `/start` | Friendly intro (DM vs group has different text) |
| `/add_player @username "Display Name"` | Add to roster by @handle. Triggers calibration bootstrap. User must have DM'd the bot at least once. |
| `/add_player <telegram_id> "Display Name"` | Add to roster by numeric id — the only way to add a player who has **no** Telegram username. The id must already be a known contact (they've DM'd `/start`); grab the ready-to-copy line from `/contacts`. |
| `/contacts` | Everyone who's DM'd the bot, flagging who's 🆕 not yet on the roster and emitting a copy-paste `/add_player <id> "Name"` line for each |
| `/add_ghost "Display Name"` | Add an accountless "ghost" player others can vote on **before** they join Telegram. Seeds calibration prompts. Link them to a real account later with `/link_player`. |
| `/link_player <ghost_id> <@username\|real_id>` | Merge a ghost into a real account once that person joins. Migrates all their votes, ratings, RSVPs, and attendance. The real account must have DM'd the bot first. |
| `/remove_player <@username\|id>` | Soft-delete from roster |
| `/pause_voting <@username\|id> <2w\|10d>` | Temporarily pull a player from the rating pool — others stop being asked to rate them (they can still vote). Auto-expires. |
| `/disable_voting <@username\|id>` | Pull a player from the rating pool indefinitely (until `/enable_voting`). |
| `/enable_voting <@username\|id>` | Restore a player to the rating pool, clearing any pause or disable. |
| `/dk_report` | Per-player "don't know" rate, highest first — who the group can least confidently rate (pause candidates). |
| `/list_players` | Numbered roster with each player's telegram id, calibration markers, plus 👻 ghost / ⏸ paused / 🚫 disabled flags. Every command that takes `@username` also takes this id, so players with no username (and ghosts, whose ids are negative) work too. |
| `/rename` | Tap a player from inline buttons, then type the new display name (DM-only). Updates `display_name` only. |
| `/rename <@username\|telegram_id> "New Name"` | One-shot rename, skips the buttons |
| `/set_photo` | Tap a player (ghosts included), then send a photo. Shown on that player's rating card so voters can tell similarly-named players apart. Re-send to replace. DM-only. |
| `/unset_photo` | Tap a player to clear their photo — the rating card falls back to text. DM-only. |
| `/open_session [YYYY-MM-DD]` | Manual override: auto-closes any prior session, opens a new one, and posts the attendance poll. Normally the Thursday job does this automatically. |
| `/sessions` | Recent sessions + status |
| `/snapshot` | Pick attendees from the poll, refit ratings, generate teams, and show them inline. Status → snapshotted. |
| `/swap <@a\|id> <@b\|id>` | Swap two players across teams, live metrics |
| `/change_player +<@username\|id>` | Add an attendee (locked-in) and rebalance. DM-only. |
| `/change_player -<@username\|id>` | Remove an attendee and rebalance. DM-only. |
| `/change_player` | No args: buttons to remove a current attendee or promote a waitlister, then rebalance. DM-only. |
| `/publish` | Post teams + attendance to group, write attendance rows, status → published |
| `/health` | Per-player voting health (completion-only — no vote contents) |
| `/coverage` | 10 least-sampled pairs (where more votes would help most) |
| `/nudge` | Returns DM-able templates per low-completion voter — admin sends them manually |
| `/revote_ping` | **Actually sends** the reminder DMs, to everyone currently holding ratings they owe. Honours the once-a-week per-person limit; `/revote_ping force` ignores it. Never widens the re-vote window — it only decides who gets a DM |
| `/version` | Commit SHA + uptime |
| `/backup_db` | Online SQLite backup → `data/backups/` |

## Voter commands (DM only)

| Command | What it does |
| --- | --- |
| `/start` | Intro message |
| `/vote` | Show the next prompt; cycles to next on each tap |

Group `/vote` keeps the group clean: the bot DMs the sender their next prompt (or, if it can't DM them, posts a short self-deleting nudge) and removes the `/vote` command from the group when it has permission. It never leaves a standing reply quoting the command.

---

## Group-chat voter intro (paste this when you announce the bot)

```
🏐 New: توپ helps us balance teams.

DM @<your_bot_username> and tap /vote — it'll ask you to rate one
teammate at a time on one skill, from خیلی ضعیف to عالی. You can
re-tap any time to change a score.

The more you rate, the more accurate our teams get. Takes 30 seconds.
```

---

## Troubleshooting

- **"Couldn't find @username" when adding a player** — they need to DM the bot `/start` first so Telegram lets us resolve their numeric ID. Run `/contacts` to see who has already DM'd and is therefore addable. If they have **no** Telegram username at all (so there's no `@handle` to resolve), add them by id instead: `/contacts` prints a ready-to-copy `/add_player <id> "Name"` line for every non-roster contact.
- **Attendance poll doesn't show** — make sure the bot is a member of `GROUP_CHAT_ID` and has permission to send polls. The poll only fires when the bot process is alive at `SESSION_POLL_WEEKDAY` `SESSION_POLL_HOUR` (`SESSION_POLL_TZ`); trigger manually with `/open_session`.
- **Attendance votes aren't counted** — the bot only receives `poll_answer` updates for the poll it sent itself, and only while it's running. Votes cast while the bot is down are not replayed; reconcile by re-opening with `/open_session` or adjusting via `/change_player`.
- **Vote callbacks silently fail** — most often `BOT_TOKEN` is wrong or the bot isn't running. Check `logs/toop.log`.
- **Scheduled snapshot didn't fire Monday noon** — JobQueue requires the bot process to be alive at the scheduled time. Verify with `make logs` (look for `auto_snapshot scheduled`) or trigger manually with `/snapshot`. Note `SNAPSHOT_HOUR` is interpreted as UTC inside the container.
- **"weights sum to 0.95"** warning at startup — composite weights in `.env` don't add to 1.0. Bot still runs; ratings just scale slightly differently. Adjust to taste.
- **All-new roster shows "low confidence"** — expected during calibration. As players accumulate scores, confidence rises. Front-loading ratings in week 1 is the recommended pattern.

---

## Privacy

The rating model is **voter-linked by design** (the `scores` table carries `voter_id` plus the raw 1–5 score). This is a deliberate trade vs the retired pairwise model: storing each rater's scores is what lets the refit normalize out per-rater leniency/severity (a generous or harsh rater no longer skews a player's standing). Scores are never surfaced to the group, but the admin can see them in the database. Only the admin has DB access.

"🤷 ندیدمش" (don't know) taps are recorded in `score_skips` with no score. The tap means "I haven't seen this person play", so it retires that **whole player** for that voter (all six indicators, not just the one on screen) for `SKIP_COOLDOWN_DAYS` (default 7). They come back into the voter's queue once the skip ages out, or immediately if the voter scores them on any indicator. A daily job DMs the admin a `/pause_voting` suggestion for players whom voters most often can't rate (skip rate crossing `DK_ALERT_MIN_PROMPTS` + `DK_ALERT_RATE`); it reports only counts.

**Profile photos** (`/set_photo`) store a player's face in the bot DB (`players.photo_file_id`) and show it to every voter on that player's rating card. For a friend group that's fine, but be aware it's PII visible to all raters. This does **not** affect the voter-linking trade above: a photo is only a display asset on the prompt, never joined to scores.

## Profile photos & the bot-token caveat

`/set_photo` stores Telegram's reusable `file_id` (so the bot can re-send the same image without re-uploading) **and** backs up the original bytes to `data/photos/<telegram_id>.jpg` (gitignored). The backup exists because **`file_id`s are bound to the bot**:

- Rotating the **same** bot's token via BotFather `/revoke` keeps every `file_id` valid — nothing to do.
- Creating a **brand-new** bot (new BotFather token from scratch) invalidates all stored `file_id`s. The rating card detects a dead `file_id` (a `BadRequest` on `send_photo`) and falls back to the text prompt, so voting never blocks. Recovery is a loop over `data/photos/`: re-send each image and call `set_player_photo` with the new `file_id`.

### Backfilling photos from Telegram avatars

`/set_photo` is one player at a time, from an image the admin collected by hand,
so a roster of twenty means twenty DMs. Most people already have a profile
picture, and where their privacy setting allows it the bot can read it directly:

```bash
# report only: who has a pullable avatar, who still needs a DM
docker exec -w /app toop-bot-1 uv run python scripts/pull_profile_photos.py

# write them (largest PhotoSize -> photo_file_id, plus the data/photos/ backup)
docker exec -w /app toop-bot-1 uv run python scripts/pull_profile_photos.py --apply
```

**An avatar is not necessarily a face.** People use monuments, calligraphy, logos
and group shots, and a rating card needs one recognisable person. The script
cannot tell the difference, so look before you write:

```bash
# save every pullable avatar so you can actually look at them
docker exec -w /app toop-bot-1 uv run python scripts/pull_profile_photos.py --dump-avatars /tmp/av
docker cp toop-bot-1:/tmp/av ./av

# then write only the ones that are usable
docker exec -w /app toop-bot-1 uv run python scripts/pull_profile_photos.py --apply --only 8022429014
```

It stores photos exactly the way the `/set_photo` handler does, never messages
anyone, and reports each skip with a reason, so the leftover list *is* the DM
list. Three reasons show up:

- **`no avatar`** — none set, or their profile photo is hidden from bots. Needs a DM.
- **`unreachable`** — the bot cannot see this user at all (blocked, deleted, or
  never `/start`ed). They also cannot receive vote prompts, so this is worth
  chasing on its own.
- **`ghost`** — a `/add_ghost` player has no Telegram account, so only
  `/set_photo` can cover them.

### Storing a photo someone sent you

`/set_photo` is an interactive inline-button flow in the admin's DM, which is
fine for one or two and tedious for twenty. `scripts/ingest_photo.py` is the same
operation over a local file, so a photo that arrives in Telegram can be filed in
one command. It works for ghosts too, which the avatar pull cannot help with.

```bash
# who still needs one
docker exec -w /app toop-bot-1 uv run python scripts/ingest_photo.py --list

# store it (upload lands in the admin's own chat, which is how the Bot API
# hands back a reusable file_id; the player is never messaged)
docker cp ghasem.jpg toop-bot-1:/tmp/
docker exec -w /app toop-bot-1 uv run python scripts/ingest_photo.py 137207815 /tmp/ghasem.jpg
```

## Plan

See `docs/plans/done/2026-05-14-toop-volleyball-team-balancing-bot.md` for the implementation history.
