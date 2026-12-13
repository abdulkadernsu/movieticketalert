"""Run with:  python -m unittest discover -s tests -v"""
import os
import shutil
import tempfile
import unittest
from datetime import date, datetime, timedelta
from unittest import mock

from tracker.config import DHAKA, load_config
from tracker.core import Tracker
from tracker.detect import find_events, render, seat_map
from tracker.notify import TelegramChannel, TelegramError, seal, unseal
from tracker.state import FileStore, MemoryStore
from tracker import booking

BASHUNDHARA, SKS = "venue-bash", "venue-sks"
VENUES = {BASHUNDHARA: "Bashundhara City Shopping Mall, Panthapath", SKS: "SKS Tower, Mohakhali"}
TODAY = date(2026, 12, 13)
NOW = datetime(2026, 12, 13, 8, 0, tzinfo=DHAKA)
TOKEN = "123:TESTTOKEN"


def movie(slug="doomsday", title="Avengers: Doomsday", now_showing=False, release="2026-12-18",
          poster="https://cdn.test/poster.png"):
    return {"id": f"id-{slug}", "slug": slug, "title": {"en": title},
            "releaseDate": release, "isNowShowing": now_showing, "isUpcoming": not now_showing,
            "posterUrl": poster,
            "releaseClassification": "Released" if now_showing else "ComingSoon"}


def show(venue=BASHUNDHARA, status="Selling", day="2026-12-18", time="11:45", fmt="3D",
         available=80, total=100):
    return {"venueId": venue, "status": status, "date": day, "time": time, "format": fmt,
            "availableSeats": available, "totalSeats": total}


def keys(events):
    return [e.key for e in events]


class FakeFeed:
    def __init__(self):
        self.movies = {}
        self.shows_by_id = {}
        self.avail = {}
        self.fail = False

    def set_availability(self, show_id, seats, available, total):
        self.avail[show_id] = {"seats": seats, "availableSeats": available, "totalSeats": total}

    def availability(self, show_id):
        if self.fail:
            raise TimeoutError("feed down")
        return self.avail.get(show_id, {"seats": [], "availableSeats": None, "totalSeats": None})

    def add(self, mv, shows=None):
        self.movies[mv["slug"]] = mv
        self.shows_by_id[mv["id"]] = list(shows or [])
        return mv

    def set_shows(self, slug, shows):
        self.shows_by_id[self.movies[slug]["id"]] = list(shows)

    def listing(self, kind, force=False):
        if self.fail:
            raise TimeoutError("feed down")
        flag = "isNowShowing" if kind == "on-sale" else "isUpcoming"
        return [m for m in self.movies.values() if m.get(flag)]

    def catalog(self, force=False):
        if self.fail:
            raise TimeoutError("feed down")
        return self.listing("coming-soon") + self.listing("on-sale")

    def movie(self, slug):
        if self.fail:
            raise TimeoutError("feed down")
        return self.movies[slug]

    def shows(self, movie_id):
        if self.fail:
            raise TimeoutError("feed down")
        return self.shows_by_id.get(movie_id, [])

    def venues(self):
        return VENUES


class FakeTelegram(TelegramChannel):
    """A real TelegramChannel with the network replaced by a script."""

    def __init__(self, feed=None, cfg=None, owner="1"):
        super().__init__(TOKEN, [owner], feed, cfg, log=lambda message: None)
        self.outbox = []        # (chat_id, text)
        self.inbox = []
        self.gone = set()
        self.down = False
        self.deleted = []       # (chat_id, message_id)

    def _call(self, method, payload, timeout=15):
        if self.down and method == "sendMessage":
            raise TelegramError(0, "unreachable (down)")
        if method == "getUpdates":
            offset = payload.get("offset", 0)
            return [u for u in self.inbox if u["update_id"] >= offset]
        if method == "deleteMessage":
            self.deleted.append((str(payload["chat_id"]), payload.get("message_id")))
            return True
        if method in ("sendMessage", "editMessageText", "sendPhoto", "editMessageCaption"):
            if payload["chat_id"] in self.gone:
                raise TelegramError(403, "Forbidden: bot was blocked by the user")
            labels = [b.get("text", "") + (f"({b['url']})" if b.get("url") else "") for row in
                      (payload.get("reply_markup", {}).get("inline_keyboard", [])) for b in row]
            body = payload.get("text") or payload.get("caption") or ""
            photo = f" [photo:{payload['photo']}]" if payload.get("photo") else ""
            recorded = body + photo + (" | " + " | ".join(labels) if labels else "")
            self.outbox.append((str(payload["chat_id"]), recorded))
        return True

    def says(self, chat, text):
        self.inbox.append({"update_id": len(self.inbox) + 1,
                           "message": {"chat": {"id": int(chat)}, "text": text,
                                       "message_id": 100 + len(self.inbox)}})
        self.poll_updates()

    def taps(self, chat, data):
        self.inbox.append({"update_id": len(self.inbox) + 1, "callback_query": {
            "id": "cb", "data": data, "message": {"chat": {"id": int(chat)}, "message_id": 7}}})
        self.poll_updates()

    def to(self, chat):
        return [text for cid, text in self.outbox if cid == str(chat)]


def make_tracker(feed, store=None, owner="1", default="doomsday", booker=False):
    env = {"TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_CHAT_ID": owner,
           "MOVIE_SLUG": default, "HEARTBEAT": "0"}
    if booker:
        env["BOOKER"] = "1"                 # seat grabbing is off unless asked for
    with mock.patch.dict(os.environ, env, clear=True), mock.patch("tracker.config.load_dotenv"):
        cfg = load_config()
    bot = FakeTelegram(feed, cfg, owner)
    tracker = Tracker(cfg, feed, [bot], store or MemoryStore(), log=lambda message: None)
    tracker.load_state()
    return tracker, bot


def alerts(bot, chat):
    return [t for t in bot.to(chat) if "TICKETS OPEN" in t or "Showtimes listed" in t]


class DetectTests(unittest.TestCase):
    def test_coming_soon_with_only_cancelled_shows_is_silent(self):
        shows = [show(status="Cancelled", day="2026-10-16")] * 3
        self.assertEqual(find_events(movie(), shows, VENUES, TODAY), [])

    def test_selling_show_opens_branch_primary_first(self):
        events = find_events(movie(), [show(SKS), show(BASHUNDHARA)], VENUES, TODAY)
        self.assertEqual(keys(events), [f"selling:{BASHUNDHARA}", f"selling:{SKS}"])
        self.assertTrue(events[0].primary)

    def test_cancelled_and_past_shows_never_count(self):
        shows = [show(status="Cancelled"), show(day="2026-12-12"), show(status="Draft")]
        self.assertEqual(find_events(movie(), shows, VENUES, TODAY), [])

    def test_unknown_future_status_is_listed_not_selling(self):
        events = find_events(movie(), [show(status="Scheduled")], VENUES, TODAY)
        self.assertEqual(keys(events), [f"listed:{BASHUNDHARA}"])

    def test_render_leads_with_tickets_open_and_booking_link(self):
        events = find_events(movie(), [show(BASHUNDHARA)], VENUES, TODAY)
        subject, body = render(events, "Avengers: Doomsday", "https://x.test/m")
        self.assertIn("TICKETS OPEN: Avengers: Doomsday at Bashundhara City Shopping Mall", subject)
        self.assertIn("All showtimes: https://x.test/m", body)

    def test_selling_event_carries_the_seat_link_of_the_soonest_show(self):
        shows = [dict(show(BASHUNDHARA, time="19:30"), id="late"),
                 dict(show(BASHUNDHARA, time="11:45"), id="early")]
        events = find_events(movie(), shows, VENUES, TODAY,
                             show_url=lambda sid: f"https://x.test/shows/{sid}/seats")
        selling = next(e for e in events if e.kind == "selling")
        self.assertEqual(selling.book_url, "https://x.test/shows/early/seats")

    def test_render_links_every_showtime_at_a_branch_directly(self):
        shows = [dict(show(BASHUNDHARA, time="19:30"), id="late"),
                 dict(show(BASHUNDHARA, time="11:45"), id="early")]
        events = find_events(movie(), shows, VENUES, TODAY,
                             show_url=lambda sid: f"https://x.test/shows/{sid}/seats")
        _, body = render(events, "Doomsday", "https://x.test/m")
        # Each showtime gets its own direct booking link, soonest first.
        self.assertIn("Book Fri 18 Dec 11:45 3D", body)
        self.assertIn("https://x.test/shows/early/seats", body)
        self.assertIn("Book Fri 18 Dec 19:30 3D", body)
        self.assertIn("https://x.test/shows/late/seats", body)
        self.assertLess(body.index("early/seats"), body.index("late/seats"))

    def test_render_keeps_the_single_link_when_only_one_showtime(self):
        events = find_events(movie(), [dict(show(BASHUNDHARA), id="only")], VENUES, TODAY,
                             show_url=lambda sid: f"https://x.test/shows/{sid}/seats")
        _, body = render(events, "Doomsday", "https://x.test/m")
        self.assertIn("Pick seats & pay: https://x.test/shows/only/seats", body)


class AlertTests(unittest.TestCase):
    def test_no_alert_while_coming_soon_then_one_when_selling(self):
        feed = FakeFeed(); feed.add(movie())
        tracker, bot = make_tracker(feed)
        tracker.poll(NOW)
        self.assertEqual(alerts(bot, "1"), [])
        feed.set_shows("doomsday", [show()])
        tracker.poll(NOW + timedelta(seconds=15))
        tracker.poll(NOW + timedelta(seconds=30))
        self.assertEqual(len(alerts(bot, "1")), 1)

    def test_alert_only_reaches_subscribers_of_that_film(self):
        feed = FakeFeed()
        feed.add(movie("doomsday"))
        feed.add(movie("dune", title="Dune: Part Three"))
        tracker, bot = make_tracker(feed)        # owner "1" is subscribed to doomsday only
        bot.says(55, "/start")
        bot.taps(55, "sub:dune")                 # 55 wants Dune, not Doomsday
        bot.outbox.clear()
        feed.set_shows("dune", [show()])
        feed.set_shows("doomsday", [show()])
        tracker.poll(NOW)
        self.assertEqual(len(alerts(bot, "55")), 1)
        self.assertTrue(all("Dune" in t for t in alerts(bot, "55")))
        self.assertEqual(len(alerts(bot, "1")), 1)
        self.assertTrue(all("Doomsday" in t for t in alerts(bot, "1")))

    def test_each_subscriber_alerted_once_across_restarts(self):
        store = MemoryStore()
        feed = FakeFeed(); feed.add(movie("doomsday"))
        tracker, bot = make_tracker(feed, store)
        bot.says(55, "/start"); bot.taps(55, "sub:doomsday")
        feed.set_shows("doomsday", [show()])
        tracker.poll(NOW)
        self.assertEqual(len(alerts(bot, "55")), 1)

        tracker2, bot2 = make_tracker(feed, store)
        self.assertEqual(bot2.subscribers_for("doomsday"), {"1", "55"})
        tracker2.poll(NOW + timedelta(hours=6))
        self.assertEqual(bot2.to("55"), [])

    def test_a_late_subscriber_to_an_open_film_is_alerted(self):
        feed = FakeFeed(); feed.add(movie("doomsday", now_showing=True), [show()])
        tracker, bot = make_tracker(feed)
        tracker.poll(NOW)
        bot.says(77, "/start"); bot.taps(77, "sub:doomsday")
        bot.outbox.clear()
        tracker.poll(NOW + timedelta(seconds=15))
        self.assertEqual(len(alerts(bot, "77")), 1)

    def test_blocked_subscriber_is_dropped_others_still_alerted(self):
        feed = FakeFeed(); feed.add(movie("doomsday"))
        tracker, bot = make_tracker(feed)
        bot.says(55, "/start"); bot.taps(55, "sub:doomsday")
        bot.gone.add("55")
        feed.set_shows("doomsday", [show()])
        tracker.poll(NOW)
        self.assertEqual(len(alerts(bot, "1")), 1)
        self.assertEqual(bot.subscribers_for("doomsday"), {"1"})

    def test_telegram_outage_pauses_sends_then_resumes(self):
        feed = FakeFeed(); feed.add(movie("doomsday"), [show()])
        tracker, bot = make_tracker(feed)
        bot.down = True
        tracker.poll(NOW)
        self.assertEqual(alerts(bot, "1"), [])
        bot.down = False
        tracker.poll(NOW + timedelta(seconds=61))
        self.assertEqual(len(alerts(bot, "1")), 1)

    def test_feed_outage_warns_owner_after_five_minutes(self):
        feed = FakeFeed(); feed.add(movie("doomsday"))
        tracker, bot = make_tracker(feed)
        tracker.poll(NOW)
        bot.outbox.clear()
        feed.fail = True
        tracker.poll(NOW + timedelta(minutes=2))
        self.assertEqual(bot.outbox, [])
        tracker.poll(NOW + timedelta(minutes=8))
        self.assertTrue(any("cannot reach" in t for t in bot.to("1")))

    def test_film_stops_being_watched_after_release(self):
        feed = FakeFeed(); feed.add(movie("doomsday", release="2026-12-18"))
        tracker, _ = make_tracker(feed)
        self.assertIn("doomsday", tracker._watch_slugs(date(2026, 12, 20)))
        self.assertNotIn("doomsday", tracker._watch_slugs(date(2026, 12, 21)))

    def test_release_date_change_is_reported_once(self):
        feed = FakeFeed(); feed.add(movie("doomsday"))
        tracker, bot = make_tracker(feed)
        tracker.poll(NOW)
        feed.movies["doomsday"]["releaseDate"] = "2026-12-25"
        tracker.poll(NOW + timedelta(seconds=15))
        tracker.poll(NOW + timedelta(seconds=30))
        changed = [t for t in bot.to("1") if "Release date changed" in t]
        self.assertEqual(len(changed), 1)


class BotTests(unittest.TestCase):
    def test_start_shows_a_menu(self):
        feed = FakeFeed(); feed.add(movie())
        _, bot = make_tracker(feed)
        bot.says(55, "/start")
        self.assertTrue(any("ticket alerts" in t for t in bot.to("55")))

    def test_subscribe_and_unsubscribe_via_buttons(self):
        feed = FakeFeed(); feed.add(movie("dune", title="Dune"))
        _, bot = make_tracker(feed)
        bot.taps(55, "m:dune")
        bot.taps(55, "sub:dune")
        self.assertEqual(bot.subscribers_for("dune"), {"55"})
        bot.taps(55, "uns:dune")
        self.assertEqual(bot.subscribers_for("dune"), set())

    def test_detail_card_shows_the_poster(self):
        feed = FakeFeed(); feed.add(movie("dune", title="Dune", poster="https://cdn.test/d.png"))
        _, bot = make_tracker(feed)
        bot.taps(55, "m:dune")
        self.assertTrue(any("[photo:https://cdn.test/d.png]" in t for t in bot.to("55")))

    def test_seat_map_links_straight_to_seat_selection_when_open(self):
        feed = FakeFeed()
        feed.add(movie("dune", title="Dune", now_showing=True), [dict(show(), id="show-9")])
        _, bot = make_tracker(feed)
        bot.taps(55, "m:dune")            # detail card
        bot.taps(55, "map:dune:0")        # seat map carries the official booking link
        self.assertTrue(any("/shows/show-9/seats" in t for t in bot.to("55")))

    def test_detail_card_names_the_branches_with_a_button_each(self):
        feed = FakeFeed()
        feed.add(movie("dune", title="Dune", now_showing=True), [
            dict(show(BASHUNDHARA, available=37, total=248), id="b1"), dict(show(SKS), id="s1")])
        _, bot = make_tracker(feed)
        bot.taps(55, "m:dune")
        card = bot.to("55")[-1]
        self.assertIn("Bashundhara City Shopping Mall", card)   # branch named in the text
        self.assertIn("SKS Tower", card)
        self.assertIn("37/248 seats", card)                     # available seats shown
        self.assertIn("Seats — Bashundhara City Shopping Mall", card)  # per-branch seats button
        self.assertLess(card.index("Bashundhara"), card.index("SKS"))  # primary first

    def test_alert_shows_seats_left_per_branch(self):
        events = find_events(movie(), [show(BASHUNDHARA, available=12, total=248)], VENUES, TODAY)
        _, body = render(events, "Doomsday", "https://x.test/m")
        self.assertIn("12 of 248 seats left", body)

    def test_detail_offers_a_direct_book_link_when_only_one_showtime(self):
        feed = FakeFeed()
        feed.add(movie("dune", title="Dune", now_showing=True),
                 [dict(show(BASHUNDHARA), id="only-show")])
        _, bot = make_tracker(feed)
        bot.taps(55, "m:dune")
        card = bot.to("55")[-1]
        self.assertIn("Book — Bashundhara City Shopping Mall"
                      "(https://starcineplex.com/shows/only-show/seats)", card)
        self.assertNotIn("All showtimes", card)      # one showtime: no extra list needed

    def test_detail_offers_all_showtimes_when_a_branch_has_several(self):
        feed = FakeFeed()
        feed.add(movie("dune", title="Dune", now_showing=True), [
            dict(show(BASHUNDHARA, time="11:45"), id="early"),
            dict(show(BASHUNDHARA, time="19:30"), id="late"),
        ])
        _, bot = make_tracker(feed)
        bot.taps(55, "m:dune")
        card = bot.to("55")[-1]
        self.assertIn("All showtimes — Bashundhara City Shopping Mall", card)
        self.assertNotIn("Book — Bashundhara", card)  # several times: no single shortcut
        bot.taps(55, "times:dune:0")
        times = bot.to("55")[-1]
        self.assertIn("https://starcineplex.com/shows/early/seats", times)
        self.assertIn("https://starcineplex.com/shows/late/seats", times)
        self.assertLess(times.index("early/seats"), times.index("late/seats"))

    def test_seat_map_is_read_only_and_links_to_the_site_by_default(self):
        feed = FakeFeed()
        feed.add(movie("dune", title="Dune", now_showing=True),
                 [dict(show(BASHUNDHARA), id="show-x")])
        feed.set_availability("show-x", seats=[
            {"seatId": "A1", "row": "A", "column": 1, "status": "Available"},
            {"seatId": "A2", "row": "A", "column": 2, "status": "Booked"},
        ], available=1, total=2)
        _, bot = make_tracker(feed, owner="55")       # even the owner: grabbing is off
        bot.taps(55, "map:dune:0")
        seats = bot.to("55")[-1]
        self.assertIn("✕", seats)                      # the booked seat is drawn as taken
        self.assertIn("1 of 2 free", seats)
        self.assertIn("Book these seats(https://starcineplex.com/shows/show-x/seats)", seats)
        self.assertNotIn("Grab", seats)                # no grab button, no seat buttons
        self.assertNotIn("| A1", seats)
        bot.taps(55, "s:A1")                           # a stale seat button does nothing
        self.assertNotIn("Selected", bot.to("55")[-1])

    def test_login_is_refused_while_grabbing_is_off(self):
        feed = FakeFeed(); feed.add(movie("doomsday"))
        _, bot = make_tracker(feed, owner="55")
        bot.says("55", "/login")
        self.assertTrue(any("switched off on this bot" in t for t in bot.to("55")))
        bot.says("55", "hunter2")                      # not swallowed as a password
        self.assertNotIn("55", bot.accounts)
        self.assertEqual(bot.deleted, [])

    def test_seat_picker_draws_the_hall_and_offers_only_free_seats(self):
        feed = FakeFeed()
        feed.add(movie("dune", title="Dune", now_showing=True),
                 [dict(show(BASHUNDHARA), id="show-x")])
        feed.set_availability("show-x", seats=[
            {"seatId": "A1", "row": "A", "column": 1, "status": "Available"},
            {"seatId": "A2", "row": "A", "column": 2, "status": "Booked"},
            {"seatId": "B1", "row": "B", "column": 1, "status": "Available"},
        ], available=2, total=3)
        _, bot = make_tracker(feed, owner="55", booker=True)
        bot.taps(55, "m:dune")                        # detail card offers a Seats button
        self.assertIn("Seats — Bashundhara City Shopping Mall", bot.to("55")[-1])
        bot.taps(55, "map:dune:0")                    # open the seat picker
        picker = bot.to("55")[-1]
        self.assertIn("✕", picker)                     # the booked seat is drawn as taken
        self.assertIn("2 of 3 free", picker)
        self.assertIn("A1", picker)                    # free seats are tappable
        self.assertIn("B1", picker)
        self.assertNotIn("| A2 |", picker)             # a taken seat is not offered

    def test_tapping_a_seat_toggles_it_and_offers_to_grab(self):
        feed = FakeFeed()
        feed.add(movie("dune", title="Dune", now_showing=True),
                 [dict(show(BASHUNDHARA), id="show-x")])
        feed.set_availability("show-x", seats=[
            {"seatId": "A1", "row": "A", "column": 1, "status": "Available",
             "category": "premium"},
        ], available=1, total=1)
        _, bot = make_tracker(feed, owner="55", booker=True)
        bot.taps(55, "map:dune:0")
        bot.taps(55, "s:A1")
        selected = bot.to("55")[-1]
        self.assertIn("Selected: A1", selected)
        self.assertIn("Grab 1 seat & get payment link", selected)
        bot.taps(55, "s:A1")                           # tapping again clears it
        self.assertNotIn("Selected: A1", bot.to("55")[-1])

    def test_picker_shows_the_price_of_the_seats_chosen(self):
        feed = FakeFeed()
        feed.add(movie("dune", title="Dune", now_showing=True),
                 [dict(dict(show(BASHUNDHARA), id="show-x"),
                       pricing=[{"category": "premium", "price": 50000}])])
        feed.set_availability("show-x", seats=[
            {"seatId": "A1", "row": "A", "column": 1, "status": "Available",
             "category": "premium"},
            {"seatId": "A2", "row": "A", "column": 2, "status": "Available",
             "category": "premium"},
        ], available=2, total=2)
        _, bot = make_tracker(feed, owner="55", booker=True)
        bot.taps(55, "map:dune:0")
        bot.taps(55, "s:A1")
        bot.taps(55, "s:A2")
        self.assertIn("৳1,000", bot.to("55")[-1])      # two ৳500 seats

    def test_grab_without_a_browser_explains_itself(self):
        feed = FakeFeed()
        feed.add(movie("dune", title="Dune", now_showing=True),
                 [dict(show(BASHUNDHARA), id="show-x")])
        feed.set_availability("show-x", seats=[
            {"seatId": "A1", "row": "A", "column": 1, "status": "Available"},
        ], available=1, total=1)
        _, bot = make_tracker(feed, owner="55", booker=True)     # the owner may grab
        bot.taps(55, "map:dune:0")
        bot.taps(55, "s:A1")
        # Never let a test start a real browser, whatever is installed on this machine.
        with mock.patch("tracker.notify.booking.available",
                        return_value=(False, "Seat grabbing needs Playwright.")):
            bot.taps(55, "g")
        self.assertTrue(any("Can't grab seats here" in t for t in bot.to("55")))

    def test_pick_two_together_chooses_a_free_adjacent_pair(self):
        feed = FakeFeed()
        feed.add(movie("dune", title="Dune", now_showing=True),
                 [dict(show(BASHUNDHARA), id="show-x")])
        feed.set_availability("show-x", seats=[
            {"seatId": f"A{col}", "row": "A", "column": col, "status": "Available"}
            for col in range(1, 6)], available=5, total=5)
        _, bot = make_tracker(feed, owner="55", booker=True)
        bot.taps(55, "map:dune:0")
        bot.taps(55, "pa:2")
        self.assertIn("Grab 2 seats", bot.to("55")[-1])
        self.assertIn("Selected:", bot.to("55")[-1])

    def test_seat_map_renders_grid_from_availability(self):
        grid, free, total = seat_map({"availableSeats": 1, "totalSeats": 2, "seats": [
            {"row": "A", "column": 1, "status": "Available"},
            {"row": "A", "column": 2, "status": "Booked"}]})
        self.assertEqual((free, total), (1, 2))
        self.assertIn("A ", grid)
        self.assertIn("·", grid)
        self.assertIn("✕", grid)

    def test_detail_falls_back_to_text_without_a_poster(self):
        feed = FakeFeed(); feed.add(movie("dune", title="Dune", poster=""))
        _, bot = make_tracker(feed)
        bot.taps(55, "m:dune")
        shown = bot.to("55")
        self.assertTrue(any("Dune" in t for t in shown))
        self.assertFalse(any("[photo:" in t for t in shown))

    def test_stop_removes_all_alerts(self):
        feed = FakeFeed(); feed.add(movie("a")); feed.add(movie("b"))
        _, bot = make_tracker(feed)
        bot.taps(55, "sub:a"); bot.taps(55, "sub:b")
        bot.says(55, "/stop")
        self.assertNotIn("55", bot.subs)

    def test_browse_lists_split_coming_soon_and_now_showing(self):
        feed = FakeFeed()
        feed.add(movie("soon", title="Soon Film", now_showing=False))
        feed.add(movie("live", title="Live Film", now_showing=True))
        _, bot = make_tracker(feed)
        bot.taps(55, "list:cs")
        self.assertTrue(any("Soon Film" in t for t in bot.to("55")))
        bot.outbox.clear()
        bot.taps(55, "list:ns")
        self.assertTrue(any("Live Film" in t for t in bot.to("55")))

    def test_each_message_answered_once(self):
        feed = FakeFeed(); feed.add(movie())
        _, bot = make_tracker(feed)
        bot.says(55, "/start")
        bot.poll_updates(); bot.poll_updates()
        self.assertEqual(len([t for t in bot.to("55") if "ticket alerts" in t]), 1)


class StateTests(unittest.TestCase):
    def test_subscriptions_saved_encrypted_and_restored(self):
        store = MemoryStore()
        feed = FakeFeed(); feed.add(movie("doomsday"))
        tracker, bot = make_tracker(feed, store)
        bot.says(9988776655, "/start"); bot.taps(9988776655, "sub:doomsday")
        tracker._save()
        self.assertNotIn("9988776655", str(store.data))      # chat id not stored in the clear
        self.assertNotIn("doomsday", str(store.data))        # nor which film they chose
        _, bot2 = make_tracker(feed, store)
        self.assertEqual(bot2.subscribers_for("doomsday"), {"1", "9988776655"})

    def test_sealed_state_needs_the_bot_token(self):
        blob = seal(TOKEN, {"subscriptions": {"9988776655": ["doomsday"]}})
        self.assertNotIn("9988776655", blob)
        self.assertEqual(unseal(TOKEN, blob)["subscriptions"], {"9988776655": ["doomsday"]})
        with self.assertRaises(ValueError):
            unseal("999:OTHER", blob)

    def test_file_store_round_trip(self):
        # A plain folder rather than mkdtemp: on Windows a temporary directory can be
        # locked or permission-restricted, and this test only needs somewhere to write.
        folder = os.path.join(tempfile.gettempdir(), f"tracker-state-test-{os.getpid()}")
        shutil.rmtree(folder, ignore_errors=True)
        os.makedirs(folder, exist_ok=True)
        try:
            store = FileStore(os.path.join(folder, "state.json"))
            self.assertEqual(store.load(), {})
            store.save({"release_dates": {"doomsday": "2026-12-18"}})
            self.assertEqual(store.load(), {"release_dates": {"doomsday": "2026-12-18"}})
        finally:
            shutil.rmtree(folder, ignore_errors=True)


class AccountTests(unittest.TestCase):
    def test_owner_connects_an_account_and_the_password_message_is_deleted(self):
        feed = FakeFeed(); feed.add(movie("doomsday"))
        _, bot = make_tracker(feed, owner="55", booker=True)
        bot.says("55", "/login")
        self.assertTrue(any("Connect your Star Cineplex account" in t for t in bot.to("55")))
        bot.says("55", "me@example.com")
        bot.says("55", "correct horse battery")
        self.assertEqual(bot.accounts["55"]["email"], "me@example.com")
        self.assertEqual(bot.accounts["55"]["password"], "correct horse battery")
        # both the address and the password messages are removed on the way in
        self.assertEqual([chat for chat, _ in bot.deleted], ["55", "55"])

    def test_a_chat_that_is_not_allowed_cannot_connect_an_account(self):
        feed = FakeFeed(); feed.add(movie("doomsday"))
        _, bot = make_tracker(feed, owner="1", booker=True)
        bot.says("55", "/login")
        self.assertNotIn("55", bot.accounts)
        self.assertTrue(any("isn't switched on for this chat" in t for t in bot.to("55")))

    def test_logout_forgets_the_account(self):
        feed = FakeFeed(); feed.add(movie("doomsday"))
        _, bot = make_tracker(feed, owner="55", booker=True)
        bot.says("55", "/login")
        bot.says("55", "me@example.com")
        bot.says("55", "secret")
        bot.says("55", "/logout")
        self.assertNotIn("55", bot.accounts)

    def test_cancel_stops_the_sign_in_and_stores_nothing(self):
        feed = FakeFeed(); feed.add(movie("doomsday"))
        _, bot = make_tracker(feed, owner="55", booker=True)
        bot.says("55", "/login")
        bot.says("55", "/cancel")
        self.assertNotIn("55", bot.accounts)


class BookingTests(unittest.TestCase):
    def test_money_formats_taka(self):
        self.assertEqual(booking.money(50000), "৳500")
        self.assertEqual(booking.money(12345), "৳123.45")
        self.assertEqual(booking.money(0), "")

    def test_find_payment_url_finds_the_gateway_link(self):
        payload = {"intentId": "abc", "gatewayUrl":
                   "https://sandbox.sslcommerz.com/EasyCheckOut/testcde"}
        self.assertEqual(booking.find_payment_url(payload),
                         "https://sandbox.sslcommerz.com/EasyCheckOut/testcde")

    def test_find_payment_url_ignores_the_cinemas_own_links(self):
        payload = {"href": "https://starcineplex.com/checkout?x=1",
                   "api": "https://api.kichole.com/ticketing/api/payments"}
        self.assertEqual(booking.find_payment_url(payload), "")

    def test_payment_url_must_leave_the_cinema(self):
        self.assertFalse(booking.looks_like_payment_url("https://starcineplex.com/checkout"))
        self.assertTrue(booking.looks_like_payment_url("https://securepay.sslcommerz.com/x"))

    def test_seats_from_availability_picks_an_adjacent_pair_near_the_middle(self):
        seats = [{"seatId": f"{row}{col}", "row": row, "column": col,
                  "status": "Available"} for row in "ABCDE" for col in range(1, 11)]
        chosen = booking.seats_from_availability({"seats": seats}, 2)
        self.assertEqual(len(chosen), 2)
        self.assertEqual(chosen[0][0], chosen[1][0])                     # same row
        self.assertEqual(int(chosen[1][1:]) - int(chosen[0][1:]), 1)     # side by side
        self.assertEqual(chosen[0][0], "C")                              # middle row

    def test_seats_from_availability_never_splits_across_a_gap(self):
        seats = [{"seatId": "A1", "row": "A", "column": 1, "status": "Available"},
                 {"seatId": "A2", "row": "A", "column": 2, "status": "Booked"},
                 {"seatId": "A3", "row": "A", "column": 3, "status": "Available"}]
        self.assertEqual(booking.seats_from_availability({"seats": seats}, 2), [])

    def test_grab_with_no_seats_never_opens_a_browser(self):
        result = booking.Grabber(None).grab("1", "show", [])
        self.assertFalse(result.ok)
        self.assertIn("No seats", result.error)

    def test_login_url_points_at_the_sites_login_page(self):
        cfg, _ = make_tracker(FakeFeed())[0].cfg, None
        self.assertEqual(booking.login_url(cfg), "https://starcineplex.com/login?returnTo=%2F")
        self.assertEqual(booking.login_url(cfg, "/shows/x/seats"),
                         "https://starcineplex.com/login?returnTo=%2Fshows%2Fx%2Fseats")


if __name__ == "__main__":
    unittest.main()
