# movieticketalert

A Telegram bot for [Star Cineplex](https://starcineplex.com/). Browse every film, tap the
ones you care about, and the bot messages you the moment their tickets open. Anyone can use
it: they open the bot, press **Start**, and pick their films. It runs for free on GitHub
Actions, so your PC and phone can be off.

## Using the bot

Open the bot and press **Start**. You'll see a menu:

- **🔜 Coming soon** / **🎞 Now showing** — browse the full list; tap a film to open it.
- On a film: **🔔 Alert me** to track it, **🎟 Pick seats & pay** if tickets are open.
- **🔔 My alerts** — the films you track; tap one to stop tracking it.

Commands: `/start` menu · `/movies` the list · `/alerts` your films · `/stop` cancel all.

Each film's alert goes only to the people who asked for it, lists each branch (Bashundhara
City first) with dates and times, and gives each branch a **direct link to that showtime's
seat-selection page** on the official site — one tap from the alert to picking seats and
paying. You book and pay yourself on starcineplex.com; the bot never handles seats or money.
An alert is sent once per person per branch, so you never get the same one twice.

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

> This is an unofficial personal tool. It reads public data and books nothing. Tell your
> users alerts can be late or missed, and that they book through the official site themselves.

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

## Stop it

**Actions > Doomsday ticket tracker > "..." > Disable workflow**, and cancel the run in
progress.

## Good to know

- It reads public data only and does not book anything.
- If Star Cineplex changes its feed, the bot warns the owner that it cannot read it.
- GitHub Actions is free for public repositories. Scheduled runs can start late when busy.
