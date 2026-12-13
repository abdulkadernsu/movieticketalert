"""One check of the feed: detect what is new, send it, remember it was sent."""
from __future__ import annotations

import time
from datetime import date, datetime, timedelta

from .config import Config
from .detect import Event, find_events, render, summary_line, text_of

FEED_DOWN_WARNING_SECONDS = 300
# Alerts every subscriber gets. Everything else (running, finished, daily check-in,
# feed warnings) is housekeeping and goes to the owner only.
PUBLIC_KINDS = ("selling", "listed", "released", "date")
STOP_DAYS_AFTER_RELEASE = 2


class Tracker:
    def __init__(self, cfg: Config, feed, channels: list, store, log=print):
        self.cfg = cfg
        self.feed = feed
        self.channels = channels
        self.store = store
        self.log = log
        # The channel that can also receive messages (people pressing Start), if any.
        self.bot = next((c for c in channels if hasattr(c, "poll_updates")), None)
        self.state: dict = {}
        self.venues: dict[str, str] = {}
        self.done = False
        self.last_summary = ""
        self._retry_at: dict[str, float] = {}
        self._failures: dict[str, int] = {}
        self._feed_down_since: datetime | None = None
        self._warned_down = False

    def load_state(self) -> None:
        try:
            self.state = self.store.load()
        except Exception as error:  # noqa: BLE001
            # Better to risk one repeated alert than to miss the release.
            self.log(f"Could not read saved state ({type(error).__name__}); starting fresh.")
            self.state = {}
        self.state.setdefault("sent", {})
        self.done = bool(self.state.get("done"))
        if self.bot:
            self.bot.load_subscribers(self.state.get("subscribers"))
            self.log(f"Subscribers: {len(self.bot.subscribers)}")

    @property
    def interval(self) -> int:
        """Check fast until booking has opened somewhere; after that the rush is over."""
        if any(key.startswith("selling:") for key in self.state.get("sent", {})):
            return max(self.cfg.poll_seconds, self.cfg.slow_poll_seconds)
        return self.cfg.poll_seconds

    def poll(self, now: datetime) -> None:
        try:
            movie = self.feed.movie(self.cfg.movie_slug)
            shows = self.feed.shows(movie["id"])
        except Exception as error:  # noqa: BLE001  (site down, timeout, bad JSON...)
            self._feed_failed(now, error)
            return
        if self._feed_down_since is not None:
            self.log("Feed is reachable again.")
        self._feed_down_since = None
        self._warned_down = False

        if not self.venues:
            try:
                self.venues = self.feed.venues()
            except Exception as error:  # noqa: BLE001
                self.log(f"Branch names unavailable for now ({type(error).__name__}).")

        today = now.date()
        release = str(movie.get("releaseDate") or "")[:10]
        if release and not self.state.get("release_date"):
            self.state["release_date"] = release
            self._save()

        events = find_events(movie, shows, self.venues, today, self.cfg.primary_venue,
                             self.state.get("release_date"))
        finished = self._is_finished(release, today)
        if finished:
            events.append(Event(key="finished", kind="finished"))
        events.append(Event(key="started", kind="started"))

        title = text_of(movie.get("title")) or self.cfg.movie_slug
        self.last_summary = summary_line(movie, shows, today)
        if self.bot:
            self.bot.title, self.bot.status, self.bot.url = title, self.last_summary, self.cfg.movie_url
        self._deliver(events, title, now)
        self._heartbeat(title, now)

        if finished:
            self.done = True
            self.state["done"] = True
            self._save()

    @staticmethod
    def _is_finished(release: str, today: date) -> bool:
        try:
            return today > date.fromisoformat(release) + timedelta(days=STOP_DAYS_AFTER_RELEASE)
        except ValueError:
            return False

    def _deliver(self, events: list[Event], title: str, now: datetime) -> None:
        sent = self.state["sent"]
        for channel in self.channels:
            if now.timestamp() < self._retry_at.get(channel.name, 0):
                continue
            pending = [e for e in events if channel.name not in sent.get(e.key, [])]
            groups = (
                (False, [e for e in pending if e.kind in PUBLIC_KINDS]),
                (True, [e for e in pending if e.kind not in PUBLIC_KINDS]),
            )
            for owner_only, group in groups:
                if not group:
                    continue
                subject, body = render(group, title, self.cfg.movie_url, self.last_summary, now)
                try:
                    channel.send(subject, body, silent=owner_only, owner_only=owner_only)
                except Exception as error:  # noqa: BLE001
                    count = self._failures.get(channel.name, 0) + 1
                    self._failures[channel.name] = count
                    wait = min(15 * 2 ** count, 600)
                    self._retry_at[channel.name] = now.timestamp() + wait
                    self.log(f"{channel.name} failed ({error}); retrying in {wait}s.")
                    break
                self._failures[channel.name] = 0
                for event in group:
                    sent.setdefault(event.key, []).append(channel.name)
                if any(e.kind == "started" for e in group):
                    self.state["heartbeat"] = now.date().isoformat()
                self.log(f"Sent via {channel.name}: {', '.join(e.key for e in group)}")
                self._save()

    def _heartbeat(self, title: str, now: datetime) -> None:
        """One quiet message a day, so silence never leaves you wondering if it died."""
        today = now.date().isoformat()
        if (not self.cfg.heartbeat or not self.channels or now.hour < 9
                or self.state.get("heartbeat") == today):
            return
        self.state["heartbeat"] = today
        self._save()
        body = (f"{self.last_summary}\nChecking every {self.interval} seconds.\n"
                f"Checked {now.strftime('%d %b %Y %H:%M:%S')} Dhaka time.")
        try:
            self.channels[0].send(f"\U0001F493 Still watching: {title}", body,
                                  silent=True, owner_only=True)
        except Exception as error:  # noqa: BLE001
            self.log(f"Daily check-in failed ({error}).")

    def _feed_failed(self, now: datetime, error: Exception) -> None:
        self.log(f"Feed check failed: {type(error).__name__}: {error}")
        if self._feed_down_since is None:
            self._feed_down_since = now
        down_for = (now - self._feed_down_since).total_seconds()
        if down_for < FEED_DOWN_WARNING_SECONDS or self._warned_down:
            return
        self._warned_down = True
        for channel in self.channels:
            try:
                channel.send(
                    "⚠️ Tracker cannot reach Star Cineplex",
                    f"The data feed has failed for {int(down_for // 60)} minutes "
                    f"({type(error).__name__}). The tracker keeps retrying, but until it "
                    f"recovers you will not be alerted. Check the site yourself:\n"
                    f"{self.cfg.movie_url}", owner_only=True)
            except Exception as send_error:  # noqa: BLE001
                self.log(f"{channel.name} failed ({send_error}).")

    def idle(self, seconds: float) -> None:
        """Wait until the next check. While waiting, answer people who message the bot."""
        end = time.monotonic() + seconds
        while True:
            remaining = end - time.monotonic()
            if remaining <= 0:
                return
            if self.bot is None:
                time.sleep(remaining)
                return
            try:
                # Long poll: returns at once when someone writes, so replies are instant.
                self.bot.poll_updates(timeout=int(min(remaining, 25)))
                self._bot_errors = 0
                if self.bot.changed:
                    self._save()
            except Exception as error:  # noqa: BLE001
                self._bot_errors = getattr(self, "_bot_errors", 0) + 1
                if self._bot_errors in (1, 20) or self._bot_errors % 200 == 0:
                    self.log(f"Could not read bot messages ({error}).")
                time.sleep(min(max(end - time.monotonic(), 0), 5))
            if remaining < 1:
                time.sleep(max(end - time.monotonic(), 0))
                return

    def _save(self) -> None:
        if self.bot and self.bot.changed:
            self.state["subscribers"] = self.bot.export_subscribers()
            self.bot.changed = False
            self.log(f"Subscribers: {len(self.bot.subscribers)}")
        try:
            self.store.save(self.state)
        except Exception as error:  # noqa: BLE001
            self.log(f"Could not save state ({type(error).__name__}: {error}).")
