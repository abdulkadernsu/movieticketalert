"""Command line entry point:  python -m tracker [--once] [--dry-run] [--test-alert]"""
from __future__ import annotations

import argparse
import sys
import time
from datetime import datetime

from .config import DHAKA, load_config
from .booking import login as booking_login
from .core import Tracker
from .feed import Feed
from .notify import DryRunBot, build_channels
from .state import FileStore, GitHub, GitHubStore, MemoryStore

HANDOVER_SECONDS = 120   # queue the next GitHub run this long before the current one ends
STATUS_LOG_SECONDS = 600


def log(message: str) -> None:
    print(f"[{datetime.now(DHAKA).strftime('%d %b %H:%M:%S')}] {message}", flush=True)


def send_test_alert(channels: list) -> int:
    if not channels:
        log("Telegram is not configured. Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID first.")
        return 1
    failed = 0
    for channel in channels:
        try:
            channel.send("\U0001F514 Test alert from your ticket tracker",
                         "If you can read this, this channel works.", owner_only=True)
            log(f"Test alert sent via {channel.name}.")
        except Exception as error:  # noqa: BLE001
            failed += 1
            log(f"Test alert via {channel.name} FAILED: {error}")
    return 1 if failed else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tracker", description=__doc__)
    parser.add_argument("--once", action="store_true", help="check a single time and exit")
    parser.add_argument("--dry-run", action="store_true",
                        help="print alerts instead of sending them; saves nothing")
    parser.add_argument("--test-alert", action="store_true",
                        help="send a test message to Telegram and exit")
    parser.add_argument("--login", action="store_true",
                        help="open a browser once to sign in to Star Cineplex "
                             "(saves the session that seat grabbing uses)")
    args = parser.parse_args(argv)

    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    cfg = load_config()
    feed = Feed(cfg.api_base, cfg.organizer_slug)
    channels = build_channels(cfg, feed, log)

    if args.test_alert:
        return send_test_alert(channels)

    if args.login:
        try:
            return 0 if booking_login(cfg, log) else 1
        except Exception as error:  # noqa: BLE001  (Playwright or Chrome missing)
            log(f"Could not open the sign-in window: {error}")
            return 1

    github = GitHub(cfg) if cfg.on_github else None
    if args.dry_run:
        channels, store = [DryRunBot(feed, cfg, log)], MemoryStore()
    elif not channels:
        # Exit cleanly: the scheduled watchdog starts the tracker once the secrets exist.
        print("::warning::Telegram is not configured yet. Add the TELEGRAM_BOT_TOKEN and "
              "TELEGRAM_CHAT_ID secrets (see README). The tracker is NOT watching until then.",
              flush=True)
        return 0
    else:
        store = GitHubStore(github) if github else FileStore(cfg.state_file)

    tracker = Tracker(cfg, feed, channels, store, log)
    tracker.load_state()

    if tracker.bot:
        tracker.bot.setup()
    log(f"Watching every {tracker.interval}s via {', '.join(c.name for c in channels)}.")
    deadline = time.monotonic() + cfg.run_minutes * 60 if cfg.run_minutes > 0 else None
    handed_over = False
    next_status = 0.0

    while True:
        tracker.poll(datetime.now(DHAKA))
        if time.monotonic() >= next_status and tracker.last_summary:
            log(tracker.last_summary)
            next_status = time.monotonic() + STATUS_LOG_SECONDS
        if args.once:
            return 0

        wait = float(tracker.interval)
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if github and not handed_over and remaining <= HANDOVER_SECONDS:
                handed_over = True
                try:
                    github.start_next_run()
                    log("Queued the next run to take over.")
                except Exception as error:  # noqa: BLE001
                    log(f"Could not queue the next run ({type(error).__name__}); "
                        "the scheduled watchdog will restart the tracker.")
            if remaining <= 0:
                log("Run time is up; handing over.")
                return 0
            wait = min(wait, remaining)
        tracker.idle(max(wait, 1))


if __name__ == "__main__":
    sys.exit(main())
