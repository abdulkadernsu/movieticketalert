"""The Telegram bot: browse films, subscribe per film, and receive the alerts.

Each person keeps their own list of films. Alerts for a film go only to the people who
subscribed to it; housekeeping (daily check-in, feed warnings) goes to the owner only.
This file never prints a chat id: the logs of a public repository are public.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import os
import time
import urllib.error
import urllib.request
from datetime import datetime

from . import booking
from .config import DHAKA
from .detect import find_events, seat_map, text_of

SEND_GAP_SECONDS = 0.05      # Telegram allows roughly 30 messages a second
GONE_HINTS = ("blocked", "deactivated", "chat not found", "kicked", "not a member")
MAX_BUTTONS = 30             # most films shown in one browse list
SEATS_PER_PAGE = 24          # seat buttons in one picker page (Telegram caps a keyboard at 100)
SEATS_PER_ROW = 8


class TelegramError(RuntimeError):
    def __init__(self, code: int, description: str, retry_after: int = 0):
        super().__init__(f"Telegram error {code}: {description}".strip())
        self.code = code
        self.description = description
        self.retry_after = retry_after

    @property
    def recipient_gone(self) -> bool:
        """True when this person can no longer be messaged (blocked the bot, etc.)."""
        text = self.description.lower()
        return self.code == 403 or (self.code == 400 and any(h in text for h in GONE_HINTS))

    @property
    def transient(self) -> bool:
        return self.code in (0, 429) or self.code >= 500


# ---- keeping the subscriber list private -------------------------------------------
# The list is saved in a public repository, so it is encrypted with a key derived from
# the bot token (which only GitHub's secret store holds). Stream cipher built from
# HMAC-SHA256 in counter mode, authenticated with a second HMAC (encrypt-then-MAC).

def _keys(secret: str) -> tuple[bytes, bytes]:
    root = secret.encode("utf-8")
    return (hmac.new(root, b"state-encrypt", hashlib.sha256).digest(),
            hmac.new(root, b"state-mac", hashlib.sha256).digest())


def _keystream(key: bytes, nonce: bytes, length: int) -> bytes:
    out = bytearray()
    counter = 0
    while len(out) < length:
        out += hmac.new(key, nonce + counter.to_bytes(8, "big"), hashlib.sha256).digest()
        counter += 1
    return bytes(out[:length])


def seal(secret: str, value) -> str:
    enc_key, mac_key = _keys(secret)
    plain = json.dumps(value, sort_keys=True).encode("utf-8")
    nonce = os.urandom(16)
    cipher = bytes(a ^ b for a, b in zip(plain, _keystream(enc_key, nonce, len(plain))))
    tag = hmac.new(mac_key, nonce + cipher, hashlib.sha256).digest()
    return base64.b64encode(nonce + cipher + tag).decode("ascii")


def unseal(secret: str, blob: str):
    enc_key, mac_key = _keys(secret)
    raw = base64.b64decode(blob)
    nonce, cipher, tag = raw[:16], raw[16:-32], raw[-32:]
    if not hmac.compare_digest(tag, hmac.new(mac_key, nonce + cipher, hashlib.sha256).digest()):
        raise ValueError("saved state does not match this bot token")
    plain = bytes(a ^ b for a, b in zip(cipher, _keystream(enc_key, nonce, len(cipher))))
    return json.loads(plain.decode("utf-8"))


# ---- helpers for reading the catalogue ----------------------------------------------

def movie_status(movie: dict) -> str:
    if movie.get("isNowShowing") is True or str(movie.get("releaseClassification")) == "Released":
        return "Now showing"
    release = str(movie.get("releaseDate") or "")[:10]
    return f"Coming {release}" if release else "Coming soon"


def is_now_showing(movie: dict) -> bool:
    return movie.get("isNowShowing") is True or str(movie.get("releaseClassification")) == "Released"


FOOTER = "Unofficial alert bot, not run by Star Cineplex. Alerts can be late or missed."


class TelegramChannel:
    name = "telegram"

    def __init__(self, token: str, owner_ids: list[str], feed=None, cfg=None, log=print):
        self.token = token
        self.owner_ids = [str(i) for i in owner_ids]
        self.feed = feed
        self.cfg = cfg
        self.log = log
        self.subs: dict[str, set[str]] = {}     # chat id -> set of movie slugs
        self.changed = False
        self._offset: int | None = None
        self._venue_cache: dict[str, str] | None = None
        # Seat grabbing. `accounts` is {chat id: {"email", "password"}} and is stored
        # sealed by the tracker; `picks` is one in-progress seat selection per chat.
        self.accounts: dict[str, dict] = {}
        self.picks: dict[str, dict] = {}
        self._waiting_for: dict[str, str] = {}   # chat id -> "email" | "password"

    # -- subscriptions --
    def set_subs(self, plain: dict) -> None:
        self.subs = {str(chat): set(slugs) for chat, slugs in (plain or {}).items() if slugs}

    def subs_plain(self) -> dict:
        return {chat: sorted(slugs) for chat, slugs in self.subs.items() if slugs}

    def subscribers_for(self, slug: str) -> set[str]:
        return {chat for chat, slugs in self.subs.items() if slug in slugs}

    def all_slugs(self) -> set[str]:
        out: set[str] = set()
        for slugs in self.subs.values():
            out |= slugs
        return out

    def _subscribe(self, chat: str, slug: str) -> None:
        if slug not in self.subs.get(chat, set()):
            self.subs.setdefault(chat, set()).add(slug)
            self.changed = True

    def _unsubscribe(self, chat: str, slug: str) -> None:
        if slug in self.subs.get(chat, set()):
            self.subs[chat].discard(slug)
            if not self.subs[chat]:
                del self.subs[chat]
            self.changed = True

    def drop(self, chat: str) -> None:
        if chat in self.subs:
            del self.subs[chat]
            self.changed = True

    # -- low level --
    def _call(self, method: str, payload: dict, timeout: float = 15):
        request = urllib.request.Request(
            f"https://api.telegram.org/bot{self.token}/{method}",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return json.loads(response.read().decode("utf-8")).get("result")
        except urllib.error.HTTPError as error:
            try:
                info = json.loads(error.read().decode("utf-8"))
            except Exception:  # noqa: BLE001
                info = {}
            raise TelegramError(error.code, str(info.get("description", "")),
                                int((info.get("parameters") or {}).get("retry_after", 0))) from None
        except urllib.error.URLError as error:
            raise TelegramError(0, f"unreachable ({error.reason})") from None
        except OSError as error:
            raise TelegramError(0, f"unreachable ({type(error).__name__})") from None

    def _send_one(self, chat_id: str, text: str, silent: bool, keyboard=None,
                  message_id=None, html: bool = False) -> None:
        payload = {"chat_id": chat_id, "text": text[:3900],
                   "disable_web_page_preview": True, "disable_notification": silent}
        if html:
            payload["parse_mode"] = "HTML"
        if keyboard is not None:
            payload["reply_markup"] = {"inline_keyboard": keyboard}
        method = "sendMessage"
        if message_id is not None:
            payload["message_id"] = message_id
            method = "editMessageText"
        try:
            self._call(method, payload)
        except TelegramError as error:
            if method == "editMessageText" and error.code == 400:
                payload.pop("message_id", None)
                self._call("sendMessage", payload)       # message too old to edit: send fresh
            elif error.code == 429:
                time.sleep(min(error.retry_after or 1, 30))
                self._call(method, payload)
            else:
                raise

    # -- delivering alerts (recipients chosen by the tracker) --
    def send_to(self, chat_ids: list[str], subject: str, body: str, silent: bool) -> list[str]:
        """Return the chat ids that received the message. Drops people who blocked the bot.

        Raises TelegramError only on a transport failure before anyone was reached, so the
        caller can back off; a mid-way transport failure just leaves the rest for next time.
        """
        text = f"{subject}\n\n{body}"
        delivered: list[str] = []
        for index, chat_id in enumerate(chat_ids):
            if index:
                time.sleep(SEND_GAP_SECONDS)
            try:
                self._send_one(chat_id, text, silent)
                delivered.append(chat_id)
            except TelegramError as error:
                if error.recipient_gone:
                    self.drop(chat_id)
                    continue
                if not delivered:
                    raise
                break
        return delivered

    def send(self, subject: str, body: str, silent: bool = False, owner_only: bool = False):
        """Convenience used by the owner-only paths and the test alert."""
        return self.send_to(list(self.owner_ids), subject, body, silent)

    # -- the conversation (browse and subscribe) --
    def setup(self) -> None:
        commands = [
            {"command": "start", "description": "Browse films and set alerts"},
            {"command": "movies", "description": "See all films"},
            {"command": "alerts", "description": "Films you're tracking"},
        ]
        if self.cfg and self.cfg.booker_enabled:
            commands.append({"command": "login", "description": "Connect your booking account"})
        commands.append({"command": "stop", "description": "Stop all alerts"})
        try:
            self._call("setMyCommands", {"commands": commands})
        except TelegramError:
            pass

    def poll_updates(self, timeout: int = 0) -> None:
        payload = {"timeout": int(timeout), "allowed_updates": ["message", "callback_query"]}
        if self._offset is not None:
            payload["offset"] = self._offset
        for update in self._call("getUpdates", payload, timeout=int(timeout) + 15) or []:
            self._offset = int(update["update_id"]) + 1
            try:
                if "callback_query" in update:
                    self._on_callback(update["callback_query"])
                elif "message" in update:
                    self._on_message(update["message"])
            except TelegramError:
                pass

    def _catalog(self) -> list[dict]:
        try:
            return self.feed.catalog() if self.feed else []
        except Exception as error:  # noqa: BLE001
            self.log(f"Could not load the film list for the bot ({type(error).__name__}).")
            return []

    def _listing(self, kind: str) -> list[dict]:
        try:
            return self.feed.listing(kind) if self.feed else []
        except Exception as error:  # noqa: BLE001
            self.log(f"Could not load the {kind} list ({type(error).__name__}).")
            return []

    def _venues(self) -> dict[str, str]:
        if self._venue_cache is None:
            try:
                self._venue_cache = self.feed.venues() if self.feed else {}
            except Exception:  # noqa: BLE001
                self._venue_cache = {}
        return self._venue_cache

    def _find(self, slug: str) -> dict | None:
        return next((m for m in self._catalog() if m.get("slug") == slug), None)

    def _on_message(self, message: dict) -> None:
        chat = str((message.get("chat") or {}).get("id") or "")
        text = str(message.get("text") or "").strip()
        words = text.split()
        if not chat or not words:
            return
        # A sign-in step is in progress: this message is a credential, not a command.
        if chat in self._waiting_for:
            self._take_credential(chat, text, message.get("message_id"))
            return
        command = words[0].split("@")[0].lower()
        if command in ("/start", "/help"):
            self._send_menu(chat)
        elif command == "/movies":
            self._send_list(chat, "cs")
        elif command in ("/alerts", "/mine"):
            self._send_mine(chat)
        elif command == "/login":
            self._start_login(chat)
        elif command == "/logout":
            self._logout(chat)
        elif command == "/stop":
            had = chat in self.subs
            self.drop(chat)
            self._send_one(chat, "Stopped. You won't get any alerts.\n\nSend /start to set "
                           "them up again." if had else "You had no alerts set.", silent=False)
        else:
            self._send_menu(chat)

    # -- linking a Star Cineplex account (needed before seats can be held) --
    def can_book(self, chat: str) -> bool:
        """Seat grabbing is off unless BOOKER=1, and then only for an explicit list
        of chats (or the owner)."""
        if not (self.cfg and self.cfg.booker_enabled):
            return False
        allowed = (self.cfg.booking_chats if self.cfg else []) or self.owner_ids
        return str(chat) in {str(item) for item in allowed}

    def set_accounts(self, plain: dict) -> None:
        self.accounts = {str(chat): dict(value) for chat, value in (plain or {}).items()
                         if isinstance(value, dict)}

    def accounts_plain(self) -> dict:
        return {chat: value for chat, value in self.accounts.items() if value}

    def _delete(self, chat: str, message_id) -> None:
        """Remove a message that may hold a password."""
        if message_id is None:
            return
        try:
            self._call("deleteMessage", {"chat_id": chat, "message_id": message_id})
        except TelegramError:
            pass

    def _start_login(self, chat: str) -> None:
        if not (self.cfg and self.cfg.booker_enabled):
            self._send_one(chat, "🎟 Seat grabbing is switched off on this bot. "
                           "Use the Book button on a showtime to pick seats and pay on "
                           "the official page.", silent=False)
            return
        if not self.can_book(chat):
            self._send_one(chat, "🎟 Seat grabbing isn't switched on for this chat.\n\n"
                           "The owner can add you with the BOOKING_CHATS setting.",
                           silent=False)
            return
        ready, why = booking.available(self.cfg) if self.cfg else (True, "")
        note = "" if ready else f"\n\n⚠️ Not ready on this machine yet: {why}"
        self._waiting_for[chat] = "email"
        self._send_one(chat, "🎟 *Connect your Star Cineplex account*\n\n"
                       "Send the e-mail address of your starcineplex.com account.\n\n"
                       "Then send its password. I delete that message the moment I read it, "
                       "and I only ever use it to sign in and hold your seats.\n\n"
                       "Send /cancel to stop. You never need an account just to get alerts."
                       .replace("*", "") + note, silent=False)

    def _take_credential(self, chat: str, text: str, message_id) -> None:
        step = self._waiting_for.get(chat)
        if text.strip().lower() in ("/cancel", "cancel", "/stop"):
            self._waiting_for.pop(chat, None)
            self._send_one(chat, "Cancelled. Nothing was saved.", silent=False)
            return
        if step == "email":
            address = text.strip()
            if "@" not in address or " " in address or len(address) > 120:
                self._send_one(chat, "That doesn't look like an e-mail address. "
                               "Send it again, or /cancel.", silent=False)
                return
            self._delete(chat, message_id)      # the address itself is not sensitive, but tidy
            self.accounts.setdefault(chat, {})["email"] = address
            self._waiting_for[chat] = "password"
            self._send_one(chat, "Now send your Star Cineplex password.\n\n"
                           "I delete the message straight away. Send /cancel to stop.",
                           silent=False)
            return
        # The password itself: delete it first, then remember it.
        self._delete(chat, message_id)
        self._waiting_for.pop(chat, None)
        self.accounts.setdefault(chat, {})["password"] = text
        self.changed = True
        email = self.accounts[chat].get("email", "")
        self._send_one(chat, f"✅ Saved for {email}.\n\n"
                       "I'll sign in and hold seats for you when you tap "
                       "\"Grab seats & get payment link\" on a showtime. "
                       "Send /logout to remove it.", silent=False)

    def _logout(self, chat: str) -> None:
        had = bool(self.accounts.pop(chat, None))
        self._waiting_for.pop(chat, None)
        self.picks.pop(chat, None)
        if had:
            self.changed = True
        self._send_one(chat, "🔒 Account removed from the bot." if had
                       else "No account was saved in this chat.", silent=False)

    def _on_callback(self, query: dict) -> None:
        data = str(query.get("data") or "")
        message = query.get("message") or {}
        chat = str((message.get("chat") or {}).get("id") or "")
        message_id = message.get("message_id")
        toast = ""
        if not chat:
            return
        if data in ("home", "menu"):
            self._send_menu(chat, message_id)
        elif data == "login":
            toast = ""
            self._start_login(chat)
        elif data in ("list:cs", "list:ns"):
            self._send_list(chat, data.split(":")[1], message_id)
        elif data == "mine":
            self._send_mine(chat, message_id)
        elif data.startswith("map:"):
            parts = data.split(":")
            if len(parts) == 3 and parts[2].isdigit():
                toast = self._open_picker(chat, parts[1], int(parts[2]), message_id)
        elif data.startswith("times:"):
            parts = data.split(":")
            if len(parts) == 3 and parts[2].isdigit():
                toast = self._send_times(chat, parts[1], int(parts[2]), message_id)
        elif data.startswith("s:"):
            toast = self._toggle_seat(chat, data[2:], message_id)
        elif data.startswith("sp:"):
            toast = self._page_seats(chat, data[3:], message_id)
        elif data.startswith("pa:"):
            toast = self._auto_pick(chat, data[3:], message_id)
        elif data == "g":
            toast = self._grab(chat, message_id)
        elif data.startswith("m:"):
            self._send_detail(chat, data[2:], message_id, edit=False)
        elif data.startswith("sub:"):
            self._subscribe(chat, data[4:])
            toast = "🔔 Alert set"
            self._send_detail(chat, data[4:], message_id, edit=True)
        elif data.startswith("uns:"):
            self._unsubscribe(chat, data[4:])
            toast = "🔕 Alert removed"
            self._send_detail(chat, data[4:], message_id, edit=True)
        try:
            self._call("answerCallbackQuery", {"callback_query_id": query.get("id"), "text": toast})
        except TelegramError:
            pass

    # -- views --
    def _send_menu(self, chat: str, message_id=None) -> None:
        mine = len(self.subs.get(chat, set()))
        text = ("🎬 *Star Cineplex ticket alerts*\n\n"
                "Pick a film and I'll message you the moment its tickets open.\n\n"
                f"{FOOTER}").replace("*", "")
        keyboard = [
            [{"text": "🔜 Coming soon", "callback_data": "list:cs"}],
            [{"text": "🎞 Now showing", "callback_data": "list:ns"}],
            [{"text": f"🔔 My alerts ({mine})" if mine else "🔔 My alerts", "callback_data": "mine"}],
        ]
        if self.can_book(chat):
            connected = "✅" if self.accounts.get(chat) else "🎟"
            keyboard.append([{"text": f"{connected} My booking account",
                              "callback_data": "login"}])
        self._send_one(chat, text, silent=False, keyboard=keyboard, message_id=message_id)

    def _send_list(self, chat: str, which: str, message_id=None) -> None:
        now_showing = which == "ns"
        films = self._listing("on-sale" if now_showing else "coming-soon")
        heading = "🎞 Now showing" if now_showing else "🔜 Coming soon"
        if not films:
            text = f"{heading}\n\nNothing here right now."
        else:
            text = f"{heading}\n\nTap a film to set an alert."
        rows = []
        for movie in films[:MAX_BUTTONS]:
            mark = "🔔 " if movie["slug"] in self.subs.get(chat, set()) else ""
            label = f"{mark}{text_of(movie.get('title'))}"[:60]
            rows.append([{"text": label, "callback_data": f"m:{movie['slug']}"[:64]}])
        if len(films) > MAX_BUTTONS:
            text += f"\n\n(Showing the first {MAX_BUTTONS} of {len(films)}.)"
        rows.append([{"text": "⬅ Menu", "callback_data": "home"}])
        self._send_one(chat, text, silent=False, keyboard=rows, message_id=message_id)

    def _send_detail(self, chat: str, slug: str, message_id=None, edit: bool = False) -> None:
        """Show a film as a poster card. `edit` updates the card the button sits on;
        otherwise a fresh card is sent (the browse list it was tapped from stays put)."""
        movie = self._find(slug)
        if not movie:
            self._send_one(chat, "That film is no longer listed.", silent=False,
                           keyboard=[[{"text": "⬅ Menu", "callback_data": "home"}]],
                           message_id=message_id if edit else None)
            return
        title = text_of(movie.get("title")) or slug
        subscribed = slug in self.subs.get(chat, set())
        lines = [f"🎬 {title}", movie_status(movie), ""]
        selling_events: list = []
        listed_events: list = []
        try:
            today = datetime.now(DHAKA).date()
            shows = self.feed.shows(movie["id"]) if self.feed else []
            events = find_events(movie, shows, self._venues(), today,
                                 self.cfg.primary_venue if self.cfg else "bashundhara",
                                 show_url=self.cfg.show_url if self.cfg else None)
            selling_events = [e for e in events if e.kind == "selling"]
            listed_events = [e for e in events if e.kind == "listed"]
        except Exception:  # noqa: BLE001
            pass

        if selling_events:
            lines.append("🎟 Showing now — booking open at:")
            for event in selling_events:
                when = event.lines[0].split(": ", 1)[-1].split(",")[0] if event.lines else ""
                bits = []
                if when:
                    bits.append(f"next {when}")
                if event.seats_left is not None and event.seats_total:
                    bits.append(f"{event.seats_left}/{event.seats_total} seats")
                suffix = f"  ({' · '.join(bits)})" if bits else ""
                lines.append(f"{'★ ' if event.primary else '• '}{event.venue}{suffix}")
        elif listed_events:
            lines.append("📅 Showtimes listed (booking not open yet) at:")
            for event in listed_events:
                lines.append(f"{'★ ' if event.primary else '• '}{event.venue}")
        else:
            lines.append("No branches have showtimes for this yet.")
        lines.append("")
        lines.append("🔔 You'll be alerted when tickets open." if subscribed
                     else "Not tracking this yet — tap below to get alerted.")

        keyboard = []
        if subscribed:
            keyboard.append([{"text": "🔕 Stop this alert", "callback_data": f"uns:{slug}"[:64]}])
        else:
            keyboard.append([{"text": "🔔 Alert me", "callback_data": f"sub:{slug}"[:64]}])
        for index, event in enumerate(selling_events[:8]):   # one "see seats" button per branch
            branch = event.venue.split(",")[0]
            keyboard.append([{"text": f"🪑 Seats — {branch}"[:64],
                              "callback_data": f"map:{slug}:{index}"[:64]}])
            if len(event.showtimes) > 1:
                keyboard.append([{"text": f"📅 All showtimes — {branch}"[:64],
                                  "callback_data": f"times:{slug}:{index}"[:64]}])
            elif event.book_url:
                # Only one showtime here: skip the list, link straight to booking it.
                keyboard.append([{"text": f"🎟 Book — {branch}"[:64], "url": event.book_url}])
        keyboard.append([{"text": "⬅ Back",
                          "callback_data": "list:ns" if is_now_showing(movie) else "list:cs"}])
        caption = "\n".join(lines)[:1024]
        poster = str(movie.get("posterUrl") or movie.get("bannerUrl") or "")
        markup = {"inline_keyboard": keyboard}

        if edit and message_id is not None:
            try:
                method = "editMessageCaption" if poster else "editMessageText"
                payload = {"chat_id": chat, "message_id": message_id, "reply_markup": markup}
                payload["caption" if poster else "text"] = caption
                if not poster:
                    payload["disable_web_page_preview"] = True
                self._call(method, payload)
                return
            except TelegramError:
                pass   # the card could not be edited in place; fall through to a fresh one
        if poster:
            try:
                self._call("sendPhoto", {"chat_id": chat, "photo": poster,
                                         "caption": caption, "reply_markup": markup})
                return
            except TelegramError:
                pass   # Telegram could not fetch the image; show text instead
        self._send_one(chat, caption, silent=False, keyboard=keyboard)

    # -- seat picker -----------------------------------------------------------------
    def _selling(self, slug: str) -> tuple[dict | None, list[dict], list]:
        """The film, its raw shows, and its open showtimes (one per branch)."""
        movie = self._find(slug)
        if not movie or not self.feed:
            return None, [], []
        try:
            shows = self.feed.shows(movie["id"])
            events = find_events(movie, shows, self._venues(),
                                 datetime.now(DHAKA).date(),
                                 self.cfg.primary_venue if self.cfg else "bashundhara",
                                 show_url=self.cfg.show_url if self.cfg else None)
        except Exception:  # noqa: BLE001
            return movie, [], []
        return movie, shows, [e for e in events if e.kind == "selling"]

    def _pricing(self, shows: list[dict], show_id: str) -> dict[str, int]:
        show = next((s for s in shows if str(s.get("id")) == show_id), {})
        return {str(item.get("category")): int(item.get("price") or 0)
                for item in (show.get("pricing") or []) if isinstance(item, dict)}

    def _send_times(self, chat: str, slug: str, index: int, message_id=None) -> str:
        """List every bookable date and time at one branch, each its own direct link.

        Every button opens that exact showtime's official seat page in the person's
        own browser — one tap from here straight to picking seats and paying.
        """
        movie, _shows, selling = self._selling(slug)
        if not movie:
            return "That film isn't listed anymore."
        if index >= len(selling):
            self._send_detail(chat, slug, edit=False)
            return "Those showtimes aren't open now."
        event = selling[index]
        title = text_of(movie.get("title")) or slug
        text = (f"🎬 {title} — {event.venue}\n\n"
                "📅 Tap a time to open its seat page and book:")
        keyboard = []
        for showtime in event.showtimes[:20]:
            bit = (f"  ({showtime.seats_left}/{showtime.seats_total})"
                   if showtime.seats_left is not None and showtime.seats_total else "")
            label = f"{showtime.label}{bit}"[:64]
            if showtime.book_url:
                keyboard.append([{"text": label, "url": showtime.book_url}])
        if len(event.showtimes) > 20:
            text += f"\n\n(Showing the first 20 of {len(event.showtimes)}.)"
        keyboard.append([{"text": "⬅ Back", "callback_data": f"m:{slug}"[:64]}])
        self._send_one(chat, text, silent=False, keyboard=keyboard, message_id=message_id)
        return ""

    def _open_picker(self, chat: str, slug: str, index: int, message_id=None) -> str:
        """Open the seat picker for one branch's soonest open show."""
        movie, shows, selling = self._selling(slug)
        if not movie:
            return "That film isn't listed anymore."
        if index >= len(selling):
            self._send_detail(chat, slug, edit=False)
            return "Those seats aren't open now."
        event = selling[index]
        try:
            availability = self.feed.availability(event.show_id) if self.feed else {}
        except Exception:  # noqa: BLE001
            availability = {}
        self.picks[chat] = {
            "slug": slug, "show_id": event.show_id, "venue": event.venue,
            "when": event.lines[0].split(": ", 1)[-1] if event.lines else "",
            "seats": set(), "page": 0, "availability": availability,
            "pricing": self._pricing(shows, event.show_id), "book_url": event.book_url,
            "message_id": None,
        }
        return self._render_picker(chat, edit_from=message_id, fresh=True)

    def _render_picker(self, chat: str, edit_from=None, fresh: bool = False) -> str:
        pick = self.picks.get(chat)
        if not pick:
            return "Open a showtime's seats first."
        text, keyboard = self._picker_view(chat, pick)
        try:
            if not fresh and pick.get("message_id") is not None:
                self._call("editMessageText", {
                    "chat_id": chat, "message_id": pick["message_id"], "text": text,
                    "parse_mode": "HTML", "disable_web_page_preview": True,
                    "reply_markup": {"inline_keyboard": keyboard}})
                return ""
        except TelegramError:
            pass   # the message is too old to edit: fall through and send a new one
        result = self._call("sendMessage", {
            "chat_id": chat, "text": text, "parse_mode": "HTML",
            "disable_web_page_preview": True, "disable_notification": False,
            "reply_markup": {"inline_keyboard": keyboard}})
        if isinstance(result, dict):
            pick["message_id"] = result.get("message_id")
        return ""

    def _picker_view(self, chat: str, pick: dict) -> tuple[str, list]:
        availability = pick.get("availability") or {}
        grid, free, total = seat_map(availability)
        seats = [s for s in (availability.get("seats") or []) if isinstance(s, dict)]
        chosen: set[str] = pick.get("seats") or set()
        pricing = pick.get("pricing") or {}

        def price_of(seat: dict) -> int:
            return pricing.get(str(seat.get("category")), 0)

        selectable = [s for s in seats
                      if str(s.get("status") or "").lower() == "available"
                      and not s.get("onlineLocked") and not s.get("onlineHold")
                      and s.get("seatId")]
        selectable.sort(key=lambda s: (str(s.get("row")), int(s.get("column") or 0)))

        movie = self._find(pick["slug"]) or {}
        head = (f"🎬 {html.escape(text_of(movie.get('title')) or pick['slug'])}"
                f" — {html.escape(pick['venue'])}\n"
                f"🕒 {html.escape(pick['when'])}")
        if free is not None and total:
            head += f"  ·  {free} of {total} free"
        if not self.can_book(chat):
            # The usual case: a live map of the hall and a link to book on the site.
            if grid:
                body = (f"\n\n<pre>{html.escape(grid)}</pre>\n· free   ✕ taken\n\n"
                        "Tap Book to pick your seats and pay on the official page.")
            else:
                body = "\n\nSeat details aren't available for this show right now."
            keyboard = []
            if pick.get("book_url"):
                keyboard.append([{"text": "🎟 Book these seats", "url": pick["book_url"]}])
            keyboard.append([{"text": "⬅ Back", "callback_data": f"m:{pick['slug']}"[:64]}])
            return head + body, keyboard
        body = f"\n\n<pre>{html.escape(grid)}</pre>\n· free   ✕ taken   ✅ yours\n" if grid else "\n\n"

        selected = sorted(chosen, key=lambda label: (label.rstrip("0123456789"), len(label), label))
        total_price = sum(price_of(s) for s in seats if s.get("seatId") in chosen)
        if selected:
            money = f"  ·  {booking.money(total_price)}" if total_price else ""
            body += f"\n✅ Selected: {', '.join(selected)}{money}"
        else:
            body += "\nTap seats below to choose them."

        keyboard: list[list[dict]] = []
        pages = max(1, (len(selectable) + SEATS_PER_PAGE - 1) // SEATS_PER_PAGE)
        page = max(0, min(int(pick.get("page") or 0), pages - 1))
        pick["page"] = page
        window = selectable[page * SEATS_PER_PAGE:(page + 1) * SEATS_PER_PAGE]
        for start in range(0, len(window), SEATS_PER_ROW):
            row = []
            for seat in window[start:start + SEATS_PER_ROW]:
                label = str(seat["seatId"])
                mark = "✅ " if label in chosen else ""
                row.append({"text": f"{mark}{label}", "callback_data": f"s:{label}"[:64]})
            keyboard.append(row)
        if pages > 1:
            keyboard.append([
                {"text": "◀", "callback_data": f"sp:-1"},
                {"text": f"{page + 1}/{pages}", "callback_data": "sp:0"},
                {"text": "▶", "callback_data": "sp:1"},
            ])
        if len(chosen) < 10:
            keyboard.append([{"text": "✨ Pick 2 together", "callback_data": "pa:2"},
                             {"text": "✨ Pick 3", "callback_data": "pa:3"}])
        if chosen:
            keyboard.append([{"text": f"🎟 Grab {len(chosen)} seat"
                                      f"{'s' if len(chosen) > 1 else ''} & get payment link",
                              "callback_data": "g"}])
        elif pick.get("book_url"):
            keyboard.append([{"text": "🌐 Open the site", "url": pick["book_url"]}])
        keyboard.append([{"text": "⬅ Back", "callback_data": f"m:{pick['slug']}"[:64]}])
        return head + body, keyboard

    def _toggle_seat(self, chat: str, label: str, message_id=None) -> str:
        pick = self.picks.get(chat)
        if not pick:
            return "Open a showtime's seats first."
        if not self.can_book(chat):
            return "Use the Book button to pick seats on the official page."
        label = label.strip().upper()
        chosen: set[str] = pick["seats"]
        if label in chosen:
            chosen.discard(label)
            toast = f"Seat {label} removed"
        else:
            if len(chosen) >= 10:
                return "That's the most seats one order can hold."
            chosen.add(label)
            toast = f"Seat {label} selected"
        try:
            self._render_picker(chat)
        except TelegramError:
            pass
        return toast

    def _page_seats(self, chat: str, delta: str, message_id=None) -> str:
        pick = self.picks.get(chat)
        if not pick:
            return "Open a showtime's seats first."
        try:
            step = int(delta)
        except ValueError:
            step = 0
        pick["page"] = max(0, int(pick.get("page") or 0) + step)
        try:
            self._render_picker(chat)
        except TelegramError:
            pass
        return ""

    def _auto_pick(self, chat: str, count: str, message_id=None) -> str:
        """Add the best adjacent seats near the middle, for people who don't mind."""
        pick = self.picks.get(chat)
        if not pick:
            return "Open a showtime's seats first."
        if not self.can_book(chat):
            return "Use the Book button to pick seats on the official page."
        try:
            want = max(1, min(int(count), 10))
        except ValueError:
            want = 2
        found = booking.seats_from_availability(pick.get("availability") or {}, want)
        if not found:
            return f"No {want} seats together are free."
        pick["seats"].update(found)
        try:
            self._render_picker(chat)
        except TelegramError:
            pass
        return f"{' + '.join(found)} selected"

    # -- grabbing the seats ----------------------------------------------------------
    def _grab(self, chat: str, message_id=None) -> str:
        pick = self.picks.get(chat)
        if not pick or not pick.get("seats"):
            return "Choose at least one seat first."
        if not self.can_book(chat):
            self._send_one(chat, "🎟 Seat grabbing is switched off for this chat.",
                           silent=False)
            return "Not available"
        ready, why = booking.available(self.cfg) if self.cfg else (False, "")
        if not ready:
            self._send_one(chat, f"🎟 Can't grab seats here.\n\n{why}", silent=False)
            return "Unavailable"

        seats = sorted(pick["seats"])
        account = self.accounts.get(chat) or {}
        title = text_of((self._find(pick["slug"]) or {}).get("title")) or pick["slug"]
        self._send_one(chat, f"⏳ Holding {', '.join(seats)} — this takes a few seconds. "
                       "Don't close anything.", silent=False)
        grabber = booking.Grabber(self.cfg, self.log)
        try:
            result = grabber.grab(chat, pick["show_id"], seats, credentials=account)
        except Exception as error:  # noqa: BLE001  (Playwright missing, browser closed...)
            result = booking.GrabResult(False, seats=seats, error=str(error))

        if result.ok:
            lines = [f"✅ Held {len(result.seats)} seat{'s' if len(result.seats) > 1 else ''}: "
                     f"{', '.join(result.seats)}",
                     f"🎬 {title} — {pick['venue']}",
                     f"🕒 {pick['when']}"]
            if result.price:
                lines.append(f"💵 {result.price}")
            lines += ["", "⏱ The hold expires in about 2 minutes. Pay now to keep the seats."]
            keyboard = [[{"text": "💳 Pay now", "url": result.payment_url}]]
            self._send_one(chat, "\n".join(lines), silent=False, keyboard=keyboard)
            self.picks.pop(chat, None)
            return "Held!"

        lines = [f"⚠️ Couldn't hold those seats: {result.error or 'unknown reason'}"]
        if result.checkout_url:
            lines.append(f"\nThe site's checkout page is open here: {result.checkout_url}")
        if pick.get("book_url"):
            lines.append(f"\nTry booking yourself: {pick['book_url']}")
        keyboard: list[list[dict]] = []
        if pick.get("book_url"):
            keyboard = [[{"text": "🌐 Open the site", "url": pick["book_url"]}]]
        self._send_one(chat, "\n".join(lines), silent=False, keyboard=keyboard)
        return "Failed"

    def _send_mine(self, chat: str, message_id=None) -> None:
        slugs = sorted(self.subs.get(chat, set()))
        if not slugs:
            self._send_one(chat, "You're not tracking any films yet.", silent=False,
                           keyboard=[[{"text": "🔜 Browse films", "callback_data": "list:cs"}],
                                     [{"text": "⬅ Menu", "callback_data": "home"}]],
                           message_id=message_id)
            return
        catalog = {m["slug"]: m for m in self._catalog()}
        rows = []
        for slug in slugs:
            movie = catalog.get(slug)
            title = text_of(movie.get("title")) if movie else slug
            rows.append([{"text": f"🔔 {title}"[:60], "callback_data": f"m:{slug}"[:64]}])
        rows.append([{"text": "🔜 Add more", "callback_data": "list:cs"},
                     {"text": "⬅ Menu", "callback_data": "home"}])
        self._send_one(chat, "🔔 Films you're tracking (tap to manage):", silent=False,
                       keyboard=rows, message_id=message_id)


class DryRunBot(TelegramChannel):
    """Used by --dry-run: prints messages instead of sending them, and never fetches updates.

    It is a real bot, so the whole subscribe/alert path runs; only the network is replaced.
    """

    def __init__(self, feed=None, cfg=None, log=print):
        owners = (cfg.telegram_chat_ids if cfg and cfg.telegram_chat_ids else ["you"])
        token = (cfg.telegram_token if cfg and cfg.telegram_token else "dry:run")
        super().__init__(token, owners, feed, cfg, log)

    def _call(self, method, payload, timeout=15):
        if method == "getUpdates":
            return []
        if method in ("sendMessage", "editMessageText"):
            print("-" * 60)
            print(payload.get("text", ""))
            print("-" * 60, flush=True)
        return True


def build_channels(cfg, feed=None, log=print) -> list:
    if cfg.telegram_token and cfg.telegram_chat_ids:
        return [TelegramChannel(cfg.telegram_token, cfg.telegram_chat_ids, feed, cfg, log)]
    return []
