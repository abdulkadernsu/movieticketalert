# movieticketalert

A Telegram bot for [Star Cineplex](https://starcineplex.com/). Browse every film, tap the
ones you care about, and the bot messages you the moment their tickets open. Anyone can use
it: they open the bot, press **Start**, and pick their films. It runs for free on GitHub
Actions, so your PC and phone can be off.

## Using the bot

Open the bot and press **Start**. You'll see a menu:

- **🔜 Coming soon** / **🎞 Now showing** — browse the full list; tap a film to open it.
- On a film: **🔔 Alert me** to track it, **🪑 Seats** to see which seats are free.
- **🔔 My alerts** — the films you track; tap one to stop tracking it.

Commands: `/start` menu · `/movies` the list · `/alerts` your films · `/stop` cancel all.

Each film's alert goes only to the people who asked for it, lists each branch (Bashundhara
City first) with dates and times, and gives **one direct link per showtime straight to its
seat-selection page** on the official site — a different link for every date and time, not
just the soonest one. An alert is sent once per person per branch, so you never get the
same one twice.

## Seats and booking

On a film's card:

- **🪑 Seats** opens a live map of the hall for the soonest open show: `·` is free, `✕` is
  taken, with a **🎟 Book** button straight to that showtime's seat page.
- **📅 All showtimes** (shown when a branch has more than one date or time) lists every
  one of them, each its own button that opens that exact showtime's seat page — pick the
  time you actually want, not just whichever is soonest.

Either way, you pick the seats and pay on the official site yourself; the bot never
handles seats or money.

### Why the bot does not grab seats for you

It was built and tested (13 Dec 2026), and the site does not allow it. Star Cineplex puts
a Cloudflare security check on its sign-in form and in front of every seat hold, and that
check refuses a browser that a program is driving, even with a person clicking the box.
In the live test the bot signed in, loaded the seat map and selected the seat, and the
site then answered "Please complete the security check" and held nothing. The bot does
not try to disguise itself or solve that check.

The code is still there, switched off, in `tracker/booking.py`. Setting `BOOKER=1` turns
on a seat picker, a grab button and `/login` for the owner (and for chat ids listed in
`BOOKING_CHATS`); it needs `python -m pip install playwright` and
`python -m tracker --login`, which opens ordinary Chrome so you can sign in yourself.
Expect a grab to stop at the security check unless the site changes.

> If you ever do turn it on for other people: a bot that accepts other people's cinema
> passwords looks exactly like a phishing bot, and if the repository or state branch
> leaks, so do those accounts. Keep `BOOKING_CHATS` short and the repository private.

## How it works

starcineplex.com fills its pages from a public data feed. The bot reads that same feed
every 15 seconds for the films people are tracking, and detects three things per film:

- a show with status `Selling` on a future date → **tickets are open** (the loud alert);
- showtimes listed before booking opens, or the film flipping to "now showing";
- the release date moving.

The owner also gets one quiet daily check-in and a warning if the feed is unreachable for
5 minutes. A film stops being watched two days after its release date. However many people
subscribe, the site is still checked just once every 15 seconds.

**How fast is it?** Normally within about 15 seconds of booking opening. Roughly every
5.5 hours one GitHub run hands over to the next, which can add up to a minute.

## Sharing it

Just give people the bot's link, `t.me/<your bot's username>`. There's nothing else to set
up per person. The subscriber list is stored **encrypted** (the key comes from the bot
token) because this repository is public, and chat ids are never written to the logs. If
you ever replace the bot token, the saved list can no longer be read and people re-subscribe.

> This is an unofficial personal tool, not run by Star Cineplex. It reads public data and
> books nothing. Tell your users alerts can be late or missed, and that they book through
> the official site themselves.

## Set up (once, about 5 minutes)

### 1. Telegram

1. In Telegram, open **@BotFather**, send `/newbot`, follow the prompts, and copy the
   **bot token** it gives you.
2. Open your new bot and press **Start**.
3. Open **@userinfobot**, press Start, and copy your numeric **Id** — that's the owner id.

### 2. Give the secrets to GitHub

On GitHub open the repo, then **Settings > Secrets and variables > Actions > New repository
secret**, and add:

| Secret | Value |
|---|---|
| `TELEGRAM_BOT_TOKEN` | the token from BotFather |
| `TELEGRAM_CHAT_ID` | the owner's numeric id (several can be separated by commas) |

Secrets are encrypted: they never appear in the code or the logs.

### 3. Test it, then let it run

1. **Actions > Doomsday ticket tracker > Run workflow**, tick **Send a test alert**, run.
   You should get a test message in Telegram within a minute.
2. That's all. The tracker starts by itself within 10 minutes of the secrets being added.
   To start it immediately, press **Run workflow** again with nothing ticked.

## Run it on your own PC instead (optional)

Needs Python 3.10 or newer and nothing else.

```
copy .env.example .env        (then fill in .env)
python -m tracker --dry-run --once     see what it sees, sends nothing
python -m tracker --test-alert         send a test message
python -m tracker                      run the bot until you stop it (Ctrl+C)
```

Tests: `python -m unittest discover -s tests -v`

## Settings

Optional repository **variables** (same Settings page, "Variables" tab):

| Variable | Default | Meaning |
|---|---|---|
| `MOVIE_SLUG` | `avengers-doomsday` | the film the owner is always subscribed to |
| `POLL_SECONDS` | `15` | seconds between checks (minimum 5) |
| `PRIMARY_VENUE` | `bashundhara` | branch listed first |
| `MAX_MOVIES` | `25` | most films watched at once |
| `ORGANIZER_SLUG` | `star-cineplex` | which cinema's catalogue to read |
| `BOOKER` | `0` | `1` turns on the experimental seat grabber (see above; blocked by the site) |
| `BOOKER_HEADLESS` | `0` | `1` runs Chrome invisibly (servers); `0` shows the window |
| `BOOKER_PROFILE` | `.browser-profile` | where the signed-in browser session lives |
| `BOOKING_CHATS` | *(owner only)* | comma-separated chat ids allowed to grab seats |

## Stop it

**Actions > Doomsday ticket tracker > "..." > Disable workflow**, and cancel the run in
progress.

## Good to know

- It reads public data only and does not book anything.
- If Star Cineplex changes its feed, the bot warns the owner that it cannot read it.
- GitHub Actions is free for public repositories. Scheduled runs can start late when busy.
- Don't run the bot on your PC while the GitHub workflow is running: two copies fight over
  the same Telegram messages. Stop one before starting the other.
