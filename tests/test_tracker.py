"""Run with:  python -m unittest discover -s tests -v"""
import os
import tempfile
import unittest
from datetime import date, datetime, timedelta
from unittest import mock

from tracker.config import DHAKA, load_config
from tracker.core import Tracker
from tracker.detect import find_events, render
from tracker.notify import TelegramChannel, TelegramError, seal, unseal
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
        self.audience = []
        self.broken = False

    def send(self, subject, body, silent=False, owner_only=False):
        if self.broken:
            raise RuntimeError("channel down")
        self.sent.append((subject, body, silent))
        self.audience.append("owner" if owner_only else "everyone")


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


class FakeTelegram(TelegramChannel):
    """A real TelegramChannel with the network replaced by a script."""

    def __init__(self, owner_ids=("1",)):
        super().__init__("123:TESTTOKEN", list(owner_ids), log=lambda message: None)
        self.outbox = []          # (chat_id, text)
        self.inbox = []           # updates waiting to be read
        self.gone = set()         # chat ids that blocked the bot

    def _call(self, method, payload, timeout=15):
        if method == "getUpdates":
            offset = payload.get("offset", 0)
            return [u for u in self.inbox if u["update_id"] >= offset]
        if method == "sendMessage":
            if payload["chat_id"] in self.gone:
                raise TelegramError(403, "Forbidden: bot was blocked by the user")
            self.outbox.append((payload["chat_id"], payload["text"]))
        return True

    def says(self, chat_id, text):
        self.inbox.append({"update_id": len(self.inbox) + 1,
                           "message": {"chat": {"id": int(chat_id)}, "text": text}})
        self.poll_updates()

    def to(self, chat_id):
        return [text for cid, text in self.outbox if cid == str(chat_id)]


class SubscribeTests(unittest.TestCase):
    def test_start_subscribes_and_stop_unsubscribes(self):
        bot = FakeTelegram()
        bot.status = "Site status: ComingSoon."
        bot.says(55, "/start")
        self.assertEqual(bot.subscribers, {"55"})
        self.assertIn("You're subscribed", bot.to(55)[0])
        self.assertIn("Site status: ComingSoon.", bot.to(55)[0])
        bot.says(55, "/start")                      # pressing Start twice is harmless
        self.assertEqual(bot.subscribers, {"55"})
        bot.says(55, "/stop")
        self.assertEqual(bot.subscribers, set())

    def test_each_message_is_answered_once(self):
        bot = FakeTelegram()
        bot.says(55, "/status")
        bot.poll_updates()
        bot.poll_updates()
        self.assertEqual(len(bot.to(55)), 1)

    def test_alert_reaches_owner_and_subscribers_but_housekeeping_only_owner(self):
        bot = FakeTelegram(owner_ids=("1",))
        bot.says(55, "/start")
        bot.says(66, "/start")
        bot.outbox.clear()
        bot.send("TICKETS OPEN", "body")
        self.assertEqual(sorted(cid for cid, _ in bot.outbox), ["1", "55", "66"])
        bot.outbox.clear()
        bot.send("Still watching", "body", owner_only=True)
        self.assertEqual([cid for cid, _ in bot.outbox], ["1"])

    def test_someone_who_blocked_the_bot_is_dropped_without_stopping_the_rest(self):
        bot = FakeTelegram()
        bot.says(55, "/start")
        bot.says(66, "/start")
        bot.outbox.clear()
        bot.gone.add("55")
        bot.send("TICKETS OPEN", "body")
        self.assertEqual(sorted(cid for cid, _ in bot.outbox), ["1", "66"])
        self.assertEqual(bot.subscribers, {"66"})

    def test_send_fails_only_when_nobody_was_reached(self):
        bot = FakeTelegram()
        bot.gone.add("1")
        with self.assertRaises(RuntimeError):
            bot.send("TICKETS OPEN", "body")

    def test_saved_subscriber_list_is_unreadable_without_the_token(self):
        blob = seal("123:TESTTOKEN", ["55", "66"])
        self.assertNotIn("55", blob)
        self.assertEqual(unseal("123:TESTTOKEN", blob), ["55", "66"])
        with self.assertRaises(ValueError):
            unseal("999:OTHERTOKEN", blob)

    def test_subscribers_survive_a_restart_and_get_the_alert(self):
        store, feed = MemoryStore(), FakeFeed()
        bot = FakeTelegram()
        tracker = make_tracker(feed, [bot], store)
        tracker.poll(NOW)
        bot.says(55, "/start")
        tracker._save()
        self.assertNotIn("55", str(store.data))      # never stored in the clear

        bot2 = FakeTelegram()
        tracker2 = make_tracker(feed, [bot2], store)
        self.assertEqual(bot2.subscribers, {"55"})
        feed.show_data = [show()]
        tracker2.poll(NOW + timedelta(hours=6))
        self.assertTrue(any("TICKETS OPEN" in text for text in bot2.to(55)))
        self.assertTrue(any("TICKETS OPEN" in text for text in bot2.to(1)))

    def test_running_message_goes_to_owner_only(self):
        channel = FakeChannel("telegram")
        tracker = make_tracker(FakeFeed(shows=[show()]), [channel])
        tracker.poll(NOW)
        self.assertEqual(channel.audience, ["everyone", "owner"])
        self.assertIn("TICKETS OPEN", channel.sent[0][0])
        self.assertIn("Tracker is running", channel.sent[1][0])


if __name__ == "__main__":
    unittest.main()
