# movieticketalert

A Telegram bot for [Star Cineplex](https://starcineplex.com/). Browse every film, tap the
ones you care about, and the bot messages you the moment their tickets open. Anyone can use
it: they open the bot, press **Start**, and pick their films. It runs for free on GitHub
Actions, so your PC and phone can be off.

## Using the bot

Open the bot and press **Start**. You'll see a menu:

- **🔜 Coming soon** / **🎞 Now showing** — browse the full list; tap a film to open it.
- On a film: **🔔 Alert me** to track it, **🪑 Seats** to see the hall and pick seats.
- **🔔 My alerts** — the films you track; tap one to stop tracking it.
- **🎟 My booking account** — connect your Star Cineplex login (optional, see below).

Commands: `/start` menu · `/movies` the list · `/alerts` your films · `/stop` cancel all.

Each film's alert goes only to the people who asked for it, lists each branch (Bashundhara
City first) with dates and times, and gives each branch a **direct link to that showtime's
seat-selection page** on the official site. An alert is sent once per person per branch, so
you never get the same one twice.

## Grabbing seats and getting a payment link

Tapping **🪑 Seats** opens a live map of the hall: `·` is free, `✕` is taken. Tap the seats
you want (they show as `✅` and the total price appears), then tap **🎟 Grab N seats & get
payment link**. The bot takes those exact seats, and seconds later messages you the
**payment link** — the page where you pay. Nothing else to click through.

Two things are worth knowing before you rely on this:

- **The hold lasts about two minutes.** That is the cinema's own limit, not the bot's.
  Have your card or bKash ready *before* you tap. Pay on the link as soon as it arrives.
- **The site asks a browser to prove it is human before any seat can be held.** I checked
  every live show: the hold endpoint always requires a Cloudflare Turnstile token, which
  only a real browser can produce. That is why the grabber drives Chrome instead of
  quietly calling the API — and why it can occasionally still stop at a "verify you are
  human" box. When that happens you get a message saying so, plus the link to do it
  yourself.

### One-time setup

Seat grabbing needs a browser Playwright can drive:

```
python -m pip install playwright
python -m playwright install chromium      (skip if Google Chrome is installed)
python -m tracker --login                  sign in to Star Cineplex once, in a real window
```

`--login` saves the session in `.browser-profile/`, so the password is never stored and
the site's e-mail one-time code stays a human step. Alerts keep working without any of
this — grabbing is the only part that needs it.

### Letting other people use it

By default only the owner (`TELEGRAM_CHAT_ID`) can grab seats. Add chat ids to the
`BOOKING_CHATS` repository variable to allow more people. Each person connects their own
account with **🎟 My booking account**: they send their e-mail, then their password, and
the bot deletes the password message immediately. The password is stored encrypted in the
state file with a key derived from the bot token, and is only ever used to sign in on
their behalf.

> **Think before you open this up.** A bot that accepts other people's cinema passwords
> is, to an outsider, indistinguishable from a phishing bot — and if the repository or
> state branch leaks, so do those accounts. Keep `BOOKING_CHATS` short and keep the
> repository private if you store anyone else's login.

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

> This is an unofficial personal tool, not run by Star Cineplex. Alerts can be late or
> missed, and seat holds can fail when the site is busy. It never pays for anything: you
> complete every payment yourself on the link it sends.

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
| `BOOKER` | `1` | `0` switches seat grabbing off (alerts still work) |
| `BOOKER_HEADLESS` | `0` | `1` runs Chrome invisibly (servers); `0` shows the window |
| `BOOKER_PROFILE` | `.browser-profile` | where the signed-in browser session lives |
| `BOOKING_CHATS` | *(owner only)* | comma-separated chat ids allowed to grab seats |

## Stop it

**Actions > Doomsday ticket tracker > "..." > Disable workflow**, and cancel the run in
progress.

## Good to know

- It never pays: a grab holds the seats and hands you the link; you pay.
- If Star Cineplex changes its feed, the bot warns the owner that it cannot read it.
- GitHub Actions is free for public repositories. Scheduled runs can start late when busy.
- Grabbing needs a real browser, so it works best on your own PC. GitHub Actions can run
  it headlessly, but the site's "verify you are human" check often wins there. Keep the
  workflow for alerts; run the bot at home when you want a grab.
