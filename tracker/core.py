"""Each cycle: for every watched film, detect what's new and alert its subscribers."""
from __future__ import annotations

import time
from datetime import date, datetime, timedelta

from .config import Config
from .detect import find_events, render, summary_line, text_of
from .notify import seal, unseal

FEED_DOWN_WARNING_SECONDS = 300
# The alert kinds a subscriber gets. Everything else is owner-only housekeeping.
PUBLIC_KINDS = ("selling", "listed", "released", "date")
# Stop watching a film this many days after its release date.
DROP_DAYS_AFTER_RELEASE = 2


class Tracker:
    def __init__(self, cfg: Config, feed, channels: list, store, log=print):
        self.cfg = cfg
        self.feed = feed
        self.channels = channels
        self.store = store
        self.log = log
        self.bot = next((c for c in channels if hasattr(c, "poll_updates")), None)
        self.state: dict = {}
        self.notified: dict[str, dict[str, list[str]]] = {}   # slug -> event key -> chat ids
        self.venues: dict[str, str] = {}
        self.done = False                                     # kept for the entry point
        self.last_summary = ""
        self._announced = False
        self._send_blocked_until: datetime | None = None
        self._feed_down_since: datetime | None = None
        self._warned_down = False
        self._bot_errors = 0

    # ---- state ----
    @property
    def _key(self) -> str:
        return self.cfg.telegram_token

    def load_state(self) -> None:
        try:
            self.state = self.store.load()
        except Exception as error:  # noqa: BLE001
            self.log(f"Could not read saved state ({type(error).__name__}); starting fresh.")
            self.state = {}
        self.state.setdefault("release_dates", {})
        private = self._read_private()
        self.notified = private.get("notified", {})
        if self.bot is not None:
            self.bot.set_subs(private.get("subscriptions", {}))
            self.bot.set_accounts(private.get("accounts", {}))
            for owner in self.bot.owner_ids:
                self.bot._subscribe(str(owner), self.cfg.default_slug)
            self.log(f"Watching {len(self.bot.all_slugs())} films for "
                     f"{len(self.bot.subs)} people.")

    def _read_private(self) -> dict:
        blob = self.state.get("private")
        if not blob:
            return {}
        if self._key:
            try:
                return unseal(self._key, blob)
            except Exception as error:  # noqa: BLE001  (e.g. the bot token was replaced)
                self.log(f"Saved subscriptions could not be read ({type(error).__name__}); "
                         "people will need to subscribe again.")
                return {}
        try:
            return __import__("json").loads(blob)
        except Exception:  # noqa: BLE001
            return {}

    def _save(self) -> None:
        if self.bot is not None:
            private = {"subscriptions": self.bot.subs_plain(), "notified": self.notified,
                       "accounts": self.bot.accounts_plain()}
            self.state["private"] = seal(self._key, private) if self._key \
                else __import__("json").dumps(private, sort_keys=True)
            self.bot.changed = False
        try:
            self.store.save(self.state)
        except Exception as error:  # noqa: BLE001
            self.log(f"Could not save state ({type(error).__name__}: {error}).")

    # ---- which films to watch ----
    @property
    def interval(self) -> int:
        return self.cfg.poll_seconds

    def _watch_slugs(self, today: date) -> list[str]:
        wanted = set(self.bot.all_slugs()) if self.bot else set()
        wanted.add(self.cfg.default_slug)
        releases = dict(self.state.get("release_dates", {}))
        try:
            for mv in self.feed.catalog():
                if mv.get("slug") and mv.get("releaseDate"):
                    releases.setdefault(mv["slug"], str(mv["releaseDate"])[:10])
        except Exception:  # noqa: BLE001
            pass

        def expired(slug: str) -> bool:
            try:
                return today > date.fromisoformat(releases[slug]) + timedelta(days=DROP_DAYS_AFTER_RELEASE)
            except (KeyError, ValueError):
                return False

        live = [s for s in wanted if not expired(s)]
        # Nearest release first, so the cap keeps the most imminent films.
        live.sort(key=lambda s: releases.get(s, "9999-99-99"))
        return live[: self.cfg.max_movies]

    # ---- one cycle ----
    def poll(self, now: datetime) -> None:
        today = now.date()
        # Refresh the catalogue so the bot's browse lists stay current (cached in Feed).
        try:
            self.feed.catalog()
        except Exception:  # noqa: BLE001
            pass
        if not self.venues:
            try:
                self.venues = self.feed.venues()
            except Exception:  # noqa: BLE001
                pass

        slugs = self._watch_slugs(today)
        fetched = 0
        watching_open = 0
        for slug in slugs:
            try:
                movie = self.feed.movie(slug)
                shows = self.feed.shows(movie["id"])
            except Exception as error:  # noqa: BLE001
                self.log(f"{slug}: could not read the feed ({type(error).__name__}).")
                continue
            fetched += 1
            if any(str(s.get("status") or "").lower() == "selling" for s in shows):
                watching_open += 1
            self._process(slug, movie, shows, today, now)

        if slugs and fetched == 0:
            self._feed_failed(now)
        else:
            if self._feed_down_since is not None:
                self.log("Feed is reachable again.")
            self._feed_down_since, self._warned_down = None, False

        self.last_summary = (f"Watching {len(slugs)} films for "
                             f"{len(self.bot.subs) if self.bot else 0} people; "
                             f"{watching_open} have tickets open.")
        self._announce(now)
        self._heartbeat(now)

    def _process(self, slug, movie, shows, today, now) -> None:
        release = str(movie.get("releaseDate") or "")[:10]
        releases = self.state.get("release_dates", {})
        baseline = releases.get(slug)
        if release and not baseline:
            releases[slug] = release
            self._save()

        events = [e for e in find_events(movie, shows, self.venues, today,
                                         self.cfg.primary_venue, baseline,
                                         show_url=self.cfg.show_url)
                  if e.kind in PUBLIC_KINDS]
        if not events or self.bot is None:
            return
        if self._send_blocked_until is not None and now < self._send_blocked_until:
            return

        title = text_of(movie.get("title")) or slug
        url = self.cfg.movie_url(slug)
        summary = summary_line(movie, shows, today)
        slug_log = self.notified.setdefault(slug, {})
        # Everyone who asked for this film (the owner is auto-subscribed to the default one).
        recipients = set(self.bot.subscribers_for(slug))

        changed = False
        for chat in sorted(recipients):
            pending = [e for e in events if chat not in slug_log.get(e.key, [])]
            if not pending:
                continue
            subject, body = render(pending, title, url, summary, now)
            try:
                delivered = self.bot.send_to([chat], subject, body, silent=False)
            except Exception as error:  # noqa: BLE001  (Telegram unreachable)
                self._send_blocked_until = now + timedelta(seconds=60)
                self.log(f"Telegram unavailable ({error}); pausing sends for 60s.")
                break
            if delivered:
                for event in pending:
                    slug_log.setdefault(event.key, []).append(chat)
                changed = True
                self.log(f"Alerted {slug}: {', '.join(e.key for e in pending)}")
        if changed:
            self._save()

    # ---- owner-only messages ----
    def _owner_send(self, subject: str, body: str) -> None:
        if self.bot is None:
            return
        try:
            self.bot.send_to(list(self.bot.owner_ids), subject, body, silent=True)
        except Exception as error:  # noqa: BLE001
            self.log(f"Owner message failed ({error}).")

    def _announce(self, now: datetime) -> None:
        if self._announced:
            return
        self._announced = True
        self._owner_send("✅ Tracker is running",
                         f"{self.last_summary}\nBrowse and manage alerts with /start.\n"
                         f"Checked {now.strftime('%d %b %Y %H:%M:%S')} Dhaka time.")

    def _heartbeat(self, now: datetime) -> None:
        today = now.date().isoformat()
        if not self.cfg.heartbeat or now.hour < 9 or self.state.get("heartbeat") == today:
            return
        self.state["heartbeat"] = today
        self._save()
        self._owner_send("💓 Still watching",
                         f"{self.last_summary}\nChecking every {self.interval} seconds.\n"
                         f"Checked {now.strftime('%d %b %Y %H:%M:%S')} Dhaka time.")

    def _feed_failed(self, now: datetime) -> None:
        if self._feed_down_since is None:
            self._feed_down_since = now
        down_for = (now - self._feed_down_since).total_seconds()
        self.log(f"Feed unreachable for {int(down_for)}s.")
        if down_for < FEED_DOWN_WARNING_SECONDS or self._warned_down:
            return
        self._warned_down = True
        self._owner_send("⚠️ Tracker cannot reach Star Cineplex",
                         f"The data feed has failed for {int(down_for // 60)} minutes. "
                         "The tracker keeps retrying, but until it recovers nobody is alerted.")

    # ---- idle loop: answer the bot while waiting ----
    def idle(self, seconds: float) -> None:
        end = time.monotonic() + seconds
        while True:
            remaining = end - time.monotonic()
            if remaining <= 0:
                return
            if self.bot is None:
                time.sleep(remaining)
                return
            try:
                self.bot.poll_updates(timeout=int(min(remaining, 25)))
                self._bot_errors = 0
                if self.bot.changed:
                    self._save()
            except Exception as error:  # noqa: BLE001
                self._bot_errors += 1
                if self._bot_errors in (1, 20) or self._bot_errors % 200 == 0:
                    self.log(f"Could not read bot messages ({error}).")
                time.sleep(min(max(end - time.monotonic(), 0), 5))
            if remaining < 1:
                time.sleep(max(end - time.monotonic(), 0))
                return
