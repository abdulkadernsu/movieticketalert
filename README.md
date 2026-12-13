# movieticketalert

A Telegram bot that messages you the moment tickets for **Avengers: Doomsday** open at
[Star Cineplex](https://starcineplex.com/). Anyone can subscribe by opening the bot and
pressing **Start**. It runs for free on GitHub Actions, so your PC and phone can be off.

## How it works

starcineplex.com fills its pages from a public data feed. The tracker reads that same feed
every 15 seconds and looks at two things:

- **the film's shows at each branch.** A show with status `Selling` on a future date means
  booking is open. That triggers the loud alert, with Bashundhara City listed first.
- **the film's own record.** You also hear about it if showtimes are listed before booking
  opens, if the film flips to "now showing", or if the release date moves.

Each alert is sent once per branch. What was already sent is saved in `state.json` on the
`tracker-state` branch, so restarts never repeat an alert. Once a day you get one silent
"still watching" message, and a warning if the feed has been unreachable for 5 minutes.
Two days after the release date the tracker switches itself off.

**How fast is it?** Normally within about 15 seconds of booking opening. Roughly every
5.5 hours one GitHub run hands over to the next, which can add up to a minute.

## Sharing the bot

Give people the bot's link (`t.me/<your bot's username>`). They press **Start** and are
subscribed; the bot replies straight away with the current status.

| Command | What it does |
|---|---|
| `/start` | subscribe to the ticket alert |
| `/status` | show whether booking is open right now |
| `/stop` | unsubscribe |

- Subscribers get the real alerts: booking open, showtimes listed, now showing, release
  date changed. The daily check-in and technical warnings go to the owner only.
- However many people subscribe, the site is still checked once every 15 seconds.
- The subscriber list is saved **encrypted** (the key comes from the bot token), because
  this repository is public. Chat ids are never written to the logs. If you ever replace
  the bot token, the list can no longer be read and people must press Start again.
- People who block the bot are removed automatically.

## Set up (once, about 5 minutes)

### 1. Telegram

1. In Telegram, open **@BotFather**, send `/newbot`, follow the prompts, and copy the
   **bot token** it gives you.
2. Open your new bot and press **Start** (a bot cannot message you until you do).
3. Open **@userinfobot**, press Start, and copy your numeric **Id**. That is your chat id.

### 2. Give the secrets to GitHub

On GitHub open the repo, then **Settings > Secrets and variables > Actions > New repository
secret**, and add:

| Secret | Value |
|---|---|
| `TELEGRAM_BOT_TOKEN` | the token from BotFather |
| `TELEGRAM_CHAT_ID` | the owner's numeric id (several can be separated by commas) |

Secrets are encrypted: they never appear in the code or in the logs.

### 3. Test it, then let it run

1. **Actions > Doomsday ticket tracker > Run workflow**, tick **Send a test alert**, and
   run. You should get a test message in Telegram within a minute.
2. That's all. The tracker starts by itself within 10 minutes of the secrets being added
   and sends a one-off "Tracker is running" message. To start it immediately, press
   **Run workflow** again with nothing ticked.

## Run it on your own PC instead (optional)

Needs Python 3.10 or newer and nothing else.

```
copy .env.example .env        (then fill in .env)
python -m tracker --dry-run --once     see what it sees, sends nothing
python -m tracker --test-alert         send a test message
python -m tracker                      watch until you stop it (Ctrl+C)
```

Tests: `python -m unittest discover -s tests -v`

## Settings

Optional repository **variables** (same Settings page, "Variables" tab):

| Variable | Default | Meaning |
|---|---|---|
| `MOVIE_SLUG` | `avengers-doomsday` | the last part of the film's page address |
| `POLL_SECONDS` | `15` | seconds between checks (minimum 5) |
| `PRIMARY_VENUE` | `bashundhara` | branch to list first |

## Stop it

**Actions > Doomsday ticket tracker > "..." > Disable workflow**, and cancel the run in
progress. It also stops by itself two days after the release date.

## Good to know

- This is an unofficial personal tool. It reads public data only and does not book anything.
- If Star Cineplex changes its feed, the tracker warns you that it cannot read it.
- GitHub Actions is free for public repositories. Scheduled runs can start late when
  GitHub is busy.
