"""Run with:  python -m unittest discover -s tests -v"""
import os
import tempfile
import unittest
from datetime import date, datetime, timedelta
from unittest import mock

from tracker.config import DHAKA, load_config
from tracker.core import Tracker
from tracker.detect import find_events, render
from tracker.state import FileStore, MemoryStore

BASHUNDHARA, SKS = "venue-bash", "venue-sks"
VENUES = {BASHUNDHARA: "Bashundhara City Shopping Mall, Panthapath", SKS: "SKS Tower, Mohakhali"}
TODAY = date(2026, 12, 13)
NOW = datetime(2026, 12, 13, 8, 0, tzinfo=DHAKA)

MOVIE = {"id": "movie-1", "title": {"en": "Avengers: Doomsday"}, "releaseDate": "2026-12-18",
         "releaseClassification": "ComingSoon", "isNowShowing": False, "isUpcoming": True}


def show(venue=BASHUNDHARA, status="Selling", day="2026-12-18", time="11:45", fmt="3D"):
    return {"venueId": venue, "status": status, "date": day, "time": time, "format": fmt}


def keys(events):
    return [e.key for e in events]


class FakeFeed:
    def __init__(self, movie=None, shows=None):
        self.movie_data = dict(movie or MOVIE)
        self.show_data = list(shows or [])
        self.error = None

    def movie(self, slug):
        if self.error:
            raise self.error
        return self.movie_data

    def shows(self, movie_id):
        return self.show_data

    def venues(self):
        return VENUES


class FakeChannel:
    def __init__(self, name):
        self.name = name
        self.sent = []
        self.broken = False

    def send(self, subject, body, silent=False):
        if self.broken:
            raise RuntimeError("channel down")
        self.sent.append((subject, body, silent))


def make_tracker(feed, channels, store=None):
    with mock.patch.dict(os.environ, {"HEARTBEAT": "0"}, clear=True), \
            mock.patch("tracker.config.load_dotenv"):
        cfg = load_config()
    tracker = Tracker(cfg, feed, channels, store or MemoryStore(), log=lambda message: None)
    tracker.load_state()
    return tracker


def alerts(channel):
    """Messages other than the one-off 'tracker is running' confirmation."""
    return [m for m in channel.sent if "TICKETS OPEN" in m[0] or "Showtimes listed" in m[0]]


class DetectTests(unittest.TestCase):
    def test_coming_soon_with_only_cancelled_shows_is_silent(self):
        shows = [show(status="Cancelled", day="2026-10-16")] * 3
        self.assertEqual(find_events(MOVIE, shows, VENUES, TODAY), [])

    def test_selling_show_opens_branch_and_primary_comes_first(self):
        events = find_events(MOVIE, [show(SKS), show(BASHUNDHARA)], VENUES, TODAY)
        self.assertEqual(keys(events), [f"selling:{BASHUNDHARA}", f"selling:{SKS}"])
        self.assertTrue(events[0].primary)
        self.assertIn("Fri 18 Dec: 11:45 3D", events[0].lines)

    def test_cancelled_and_past_shows_never_count(self):
        shows = [show(status="Cancelled"), show(day="2026-12-12"), show(status="Draft")]
        self.assertEqual(find_events(MOVIE, shows, VENUES, TODAY), [])

    def test_unknown_future_status_is_listed_not_selling(self):
        events = find_events(MOVIE, [show(status="Scheduled")], VENUES, TODAY)
        self.assertEqual(keys(events), [f"listed:{BASHUNDHARA}"])

    def test_selling_hides_listed_for_the_same_branch(self):
        shows = [show(status="Scheduled"), show(status="Selling", time="14:00")]
        self.assertEqual(keys(find_events(MOVIE, shows, VENUES, TODAY)), [f"selling:{BASHUNDHARA}"])

    def test_now_showing_and_release_date_change(self):
        movie = {**MOVIE, "isNowShowing": True, "releaseDate": "2026-12-17"}
        events = find_events(movie, [], VENUES, TODAY, baseline_release_date="2026-12-18")
        self.assertEqual(keys(events), ["released", "date:2026-12-17"])

    def test_render_leads_with_tickets_open_and_booking_link(self):
        events = find_events(MOVIE, [show(SKS), show(BASHUNDHARA)], VENUES, TODAY)
        subject, body = render(events, "Avengers: Doomsday", "https://example.test/m")
        self.assertIn("TICKETS OPEN: Avengers: Doomsday at Bashundhara City Shopping Mall", subject)
        self.assertLess(body.index("Bashundhara"), body.index("SKS Tower"))
        self.assertIn("Book now: https://example.test/m", body)


class TrackerTests(unittest.TestCase):
    def test_no_alert_while_coming_soon_then_exactly_one_when_selling(self):
        feed, telegram = FakeFeed(), FakeChannel("telegram")
        tracker = make_tracker(feed, [telegram])
        tracker.poll(NOW)
        self.assertEqual(alerts(telegram), [])
        self.assertEqual(len(telegram.sent), 1)          # only the "running" confirmation
        self.assertTrue(telegram.sent[0][2])             # ...which is silent

        feed.show_data = [show()]
        tracker.poll(NOW + timedelta(seconds=15))
        tracker.poll(NOW + timedelta(seconds=30))
        self.assertEqual(len(alerts(telegram)), 1)
        self.assertFalse(alerts(telegram)[0][2])         # the real alert makes noise

    def test_second_branch_opening_later_alerts_again(self):
        feed, telegram = FakeFeed(shows=[show(BASHUNDHARA)]), FakeChannel("telegram")
        tracker = make_tracker(feed, [telegram])
        tracker.poll(NOW)
        feed.show_data.append(show(SKS))
        tracker.poll(NOW + timedelta(seconds=15))
        self.assertEqual(len(alerts(telegram)), 2)
        self.assertNotIn("Bashundhara", alerts(telegram)[1][1].split("Site status")[0])

    def test_alert_survives_a_restart_without_repeating(self):
        store, feed = MemoryStore(), FakeFeed(shows=[show()])
        first = FakeChannel("telegram")
        make_tracker(feed, [first], store).poll(NOW)
        second = FakeChannel("telegram")
        make_tracker(feed, [second], store).poll(NOW + timedelta(hours=6))
        self.assertEqual(len(alerts(first)), 1)
        self.assertEqual(second.sent, [])

    def test_failed_channel_is_retried_and_working_one_is_not_repeated(self):
        feed = FakeFeed(shows=[show()])
        telegram, backup = FakeChannel("telegram"), FakeChannel("backup")
        backup.broken = True
        tracker = make_tracker(feed, [telegram, backup])
        tracker.poll(NOW)
        self.assertEqual(len(alerts(telegram)), 1)
        self.assertEqual(backup.sent, [])

        backup.broken = False
        tracker.poll(NOW + timedelta(seconds=10))        # still inside the retry delay
        self.assertEqual(backup.sent, [])
        tracker.poll(NOW + timedelta(minutes=11))
        self.assertEqual(len(alerts(backup)), 1)
        self.assertEqual(len(alerts(telegram)), 1)

    def test_feed_outage_sends_nothing_until_five_minutes_then_one_warning(self):
        feed, telegram = FakeFeed(), FakeChannel("telegram")
        tracker = make_tracker(feed, [telegram])
        feed.error = TimeoutError("timed out")
        tracker.poll(NOW)
        tracker.poll(NOW + timedelta(minutes=2))
        self.assertEqual(telegram.sent, [])
        tracker.poll(NOW + timedelta(minutes=6))
        tracker.poll(NOW + timedelta(minutes=7))
        self.assertEqual(len(telegram.sent), 1)
        self.assertIn("cannot reach", telegram.sent[0][0])

    def test_checks_slow_down_once_booking_has_opened(self):
        feed = FakeFeed()
        tracker = make_tracker(feed, [FakeChannel("telegram")])
        tracker.poll(NOW)
        self.assertEqual(tracker.interval, 15)
        feed.show_data = [show()]
        tracker.poll(NOW + timedelta(seconds=15))
        self.assertEqual(tracker.interval, 60)

    def test_release_date_moving_is_reported_once(self):
        feed, telegram = FakeFeed(), FakeChannel("telegram")
        tracker = make_tracker(feed, [telegram])
        tracker.poll(NOW)
        feed.movie_data["releaseDate"] = "2026-12-25"
        tracker.poll(NOW + timedelta(seconds=15))
        tracker.poll(NOW + timedelta(seconds=30))
        changed = [m for m in telegram.sent if "Release date changed" in m[0]]
        self.assertEqual(len(changed), 1)
        self.assertIn("Was 2026-12-18, now 2026-12-25", changed[0][1])

    def test_tracker_finishes_after_the_release_window(self):
        tracker = make_tracker(FakeFeed(), [FakeChannel("telegram")])
        tracker.poll(datetime(2026, 12, 20, 10, 0, tzinfo=DHAKA))
        self.assertFalse(tracker.done)
        tracker.poll(datetime(2026, 12, 21, 10, 0, tzinfo=DHAKA))
        self.assertTrue(tracker.done)

    def test_file_store_round_trip(self):
        with tempfile.TemporaryDirectory() as folder:
            store = FileStore(os.path.join(folder, "state.json"))
            self.assertEqual(store.load(), {})
            store.save({"sent": {"selling:x": ["telegram"]}})
            self.assertEqual(store.load(), {"sent": {"selling:x": ["telegram"]}})


if __name__ == "__main__":
    unittest.main()
