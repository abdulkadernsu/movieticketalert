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

from .config import DHAKA
from .detect import find_events, seat_map, text_of

SEND_GAP_SECONDS = 0.05      # Telegram allows roughly 30 messages a second
GONE_HINTS = ("blocked", "deactivated", "chat not found", "kicked", "not a member")
MAX_BUTTONS = 30             # most films shown in one browse list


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
        try:
            self._call("setMyCommands", {"commands": [
                {"command": "start", "description": "Browse films and set alerts"},
                {"command": "movies", "description": "See all films"},
                {"command": "alerts", "description": "Films you're tracking"},
                {"command": "stop", "description": "Stop all alerts"},
            ]})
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
        words = str(message.get("text") or "").strip().split()
        if not chat or not words:
            return
        command = words[0].split("@")[0].lower()
        if command in ("/start", "/help"):
            self._send_menu(chat)
        elif command == "/movies":
            self._send_list(chat, "cs")
        elif command in ("/alerts", "/mine"):
            self._send_mine(chat)
        elif command == "/stop":
            had = chat in self.subs
            self.drop(chat)
            self._send_one(chat, "Stopped. You won't get any alerts.\n\nSend /start to set "
                           "them up again." if had else "You had no alerts set.", silent=False)
        else:
            self._send_menu(chat)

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
        elif data in ("list:cs", "list:ns"):
            self._send_list(chat, data.split(":")[1], message_id)
        elif data == "mine":
            self._send_mine(chat, message_id)
        elif data.startswith("map:"):
            parts = data.split(":")
            if len(parts) == 3 and parts[2].isdigit():
                toast = self._send_seat_map(chat, parts[1], int(parts[2]))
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

    def _send_seat_map(self, chat: str, slug: str, index: int) -> str:
        """Show a read-only seat map for one branch's soonest open show.

        It only displays which seats are free; picking seats and paying happen on
        the official page the Book button links to. Returns a short toast string.
        """
        movie = self._find(slug)
        if not movie:
            return "That film isn't listed anymore."
        try:
            shows = self.feed.shows(movie["id"]) if self.feed else []
            events = find_events(movie, shows, self._venues(),
                                 datetime.now(DHAKA).date(),
                                 self.cfg.primary_venue if self.cfg else "bashundhara",
                                 show_url=self.cfg.show_url if self.cfg else None)
            selling = [e for e in events if e.kind == "selling"]
        except Exception:  # noqa: BLE001
            return "Couldn't load seats just now — try again."
        if index >= len(selling):
            self._send_detail(chat, slug, edit=False)
            return "Those seats aren't open now."
        event = selling[index]
        try:
            grid, free, total = seat_map(self.feed.availability(event.show_id))
        except Exception:  # noqa: BLE001
            grid, free, total = "", event.seats_left, event.seats_total

        title = text_of(movie.get("title")) or slug
        when = event.lines[0].split(": ", 1)[-1] if event.lines else ""
        seats_note = f"{free} of {total} free" if free is not None and total else "see below"
        head = (f"🎬 {html.escape(title)} — {html.escape(event.venue)}\n"
                f"🕒 {html.escape(when)}  ·  {seats_note}\n\n")
        if grid:
            text = (head + f"<pre>{html.escape(grid)}</pre>\n"
                    "· = free   ✕ = taken\n\n"
                    "Tap Book to pick your seats and pay on the official page.")
        else:
            text = head + "Seat details aren't available for this show right now."

        keyboard = []
        if event.book_url:
            keyboard.append([{"text": "🎟 Book these seats", "url": event.book_url}])
        keyboard.append([{"text": "⬅ Back", "callback_data": f"m:{slug}"[:64]}])
        self._send_one(chat, text, silent=False, keyboard=keyboard, html=True)
        return ""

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
