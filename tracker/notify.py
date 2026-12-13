"""The Telegram bot: sends alerts, and lets anyone subscribe by pressing Start.

Recipients are the owner (the TELEGRAM_CHAT_ID secret) plus everyone who sent /start.
This file never prints a chat id: the workflow logs of a public repo are public.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time
import urllib.error
import urllib.request

SEND_GAP_SECONDS = 0.05      # Telegram allows roughly 30 messages a second
GONE_HINTS = ("blocked", "deactivated", "chat not found", "kicked", "not a member")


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


# ---- keeping the subscriber list private -------------------------------------------
# The list is saved in a public repository, so it is encrypted with a key derived from
# the bot token (which only GitHub's secret store holds). Stream cipher built from
# HMAC-SHA256 in counter mode, authenticated with a second HMAC (encrypt-then-MAC).

def _keys(secret: str) -> tuple[bytes, bytes]:
    root = secret.encode("utf-8")
    return (hmac.new(root, b"subscribers-encrypt", hashlib.sha256).digest(),
            hmac.new(root, b"subscribers-mac", hashlib.sha256).digest())


def _keystream(key: bytes, nonce: bytes, length: int) -> bytes:
    out = bytearray()
    counter = 0
    while len(out) < length:
        out += hmac.new(key, nonce + counter.to_bytes(8, "big"), hashlib.sha256).digest()
        counter += 1
    return bytes(out[:length])


def seal(secret: str, values: list[str]) -> str:
    enc_key, mac_key = _keys(secret)
    plain = json.dumps(sorted(values)).encode("utf-8")
    nonce = os.urandom(16)
    cipher = bytes(a ^ b for a, b in zip(plain, _keystream(enc_key, nonce, len(plain))))
    tag = hmac.new(mac_key, nonce + cipher, hashlib.sha256).digest()
    return base64.b64encode(nonce + cipher + tag).decode("ascii")


def unseal(secret: str, blob: str) -> list[str]:
    enc_key, mac_key = _keys(secret)
    raw = base64.b64decode(blob)
    nonce, cipher, tag = raw[:16], raw[16:-32], raw[-32:]
    if not hmac.compare_digest(tag, hmac.new(mac_key, nonce + cipher, hashlib.sha256).digest()):
        raise ValueError("subscriber list does not match this bot token")
    plain = bytes(a ^ b for a, b in zip(cipher, _keystream(enc_key, nonce, len(cipher))))
    return [str(v) for v in json.loads(plain.decode("utf-8"))]


# ---- the bot -------------------------------------------------------------------------

class TelegramChannel:
    name = "telegram"

    def __init__(self, token: str, owner_ids: list[str], log=print):
        self.token = token
        self.owner_ids = [str(i) for i in owner_ids]
        self.subscribers: set[str] = set()
        self.changed = False          # subscriber list differs from what was last saved
        self.title = "the film"
        self.status = ""              # latest one-line status, set by the tracker
        self.url = ""
        self.log = log
        self._offset: int | None = None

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
            # Never echo the request URL: it contains the bot token.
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

    def _send_one(self, chat_id: str, text: str, silent: bool) -> None:
        payload = {"chat_id": chat_id, "text": text[:3900],
                   "disable_web_page_preview": True, "disable_notification": silent}
        try:
            self._call("sendMessage", payload)
        except TelegramError as error:
            if error.code != 429:
                raise
            time.sleep(min(error.retry_after or 1, 30))
            self._call("sendMessage", payload)

    # -- sending --
    def send(self, subject: str, body: str, silent: bool = False,
             owner_only: bool = False) -> None:
        """Send to the owner, and to every subscriber unless owner_only.

        Raises only if nobody could be reached, so one bad recipient never blocks the rest
        and a retry never re-sends to people who already got the message.
        """
        recipients = list(self.owner_ids)
        if not owner_only:
            recipients += sorted(self.subscribers - set(self.owner_ids))
        text = f"{subject}\n\n{body}"
        delivered, last_error = 0, None
        for index, chat_id in enumerate(recipients):
            if index:
                time.sleep(SEND_GAP_SECONDS)
            try:
                self._send_one(chat_id, text, silent)
                delivered += 1
            except TelegramError as error:
                last_error = error
                if error.recipient_gone and chat_id in self.subscribers:
                    self.subscribers.discard(chat_id)
                    self.changed = True
        if recipients and not delivered:
            raise RuntimeError(str(last_error))
        if len(recipients) > 1:
            self.log(f"Delivered to {delivered} of {len(recipients)} recipients.")

    # -- subscribing --
    def setup(self) -> None:
        """Show /start, /status and /stop in the bot's menu. Cosmetic, so failures are ignored."""
        try:
            self._call("setMyCommands", {"commands": [
                {"command": "start", "description": "Get the ticket alert"},
                {"command": "status", "description": "Is booking open yet?"},
                {"command": "stop", "description": "Stop the alerts"},
            ]})
        except TelegramError:
            pass

    def load_subscribers(self, blob: str | None) -> None:
        if not blob:
            return
        try:
            self.subscribers = set(unseal(self.token, blob))
        except Exception as error:  # noqa: BLE001  (for example the bot token was replaced)
            self.log(f"Saved subscriber list could not be read ({type(error).__name__}); "
                     "people will need to press Start again.")

    def export_subscribers(self) -> str:
        return seal(self.token, list(self.subscribers))

    def poll_updates(self, timeout: int = 0) -> None:
        """Handle messages people sent the bot. Waits up to `timeout` seconds for one."""
        payload = {"timeout": int(timeout), "allowed_updates": ["message"]}
        if self._offset is not None:
            payload["offset"] = self._offset
        for update in self._call("getUpdates", payload, timeout=int(timeout) + 15) or []:
            self._offset = int(update["update_id"]) + 1
            try:
                self._handle(update.get("message") or {})
            except TelegramError:
                pass  # could not reply to this person; nothing else to do

    def _handle(self, message: dict) -> None:
        chat_id = str((message.get("chat") or {}).get("id") or "")
        words = str(message.get("text") or "").strip().split()
        if not chat_id or not words:
            return
        command = words[0].split("@")[0].lower()
        footer = "\n\nUnofficial bot, not run by Star Cineplex. Alerts can be late or missed."
        status = f"\n\n{self.status}" if self.status else ""
        link = f"\n{self.url}" if self.url else ""

        if command == "/start":
            if chat_id not in self.subscribers and chat_id not in self.owner_ids:
                self.subscribers.add(chat_id)
                self.changed = True
            reply = (f"✅ You're subscribed. I'll message you the moment booking opens "
                     f"for {self.title} at Star Cineplex.{status}{link}\n\n"
                     f"/status to check now, /stop to unsubscribe.{footer}")
        elif command == "/stop":
            if chat_id in self.subscribers:
                self.subscribers.discard(chat_id)
                self.changed = True
            reply = "You're unsubscribed. Send /start any time to subscribe again."
        elif command == "/status":
            reply = f"{self.title}{status or ' - no status yet, try again in a minute.'}{link}"
        else:
            reply = ("Send /start to get the ticket alert, /status to check now, "
                     "or /stop to unsubscribe.")
        self._send_one(chat_id, reply, silent=False)


class PrintChannel:
    """Used by --dry-run: shows what would be sent instead of sending it."""
    name = "print"

    def send(self, subject: str, body: str, silent: bool = False,
             owner_only: bool = False) -> None:
        print("-" * 60)
        print(subject + ("   [owner only]" if owner_only else ""))
        print()
        print(body)
        print("-" * 60, flush=True)


def build_channels(cfg, log=print) -> list:
    if cfg.telegram_token and cfg.telegram_chat_ids:
        return [TelegramChannel(cfg.telegram_token, cfg.telegram_chat_ids, log)]
    return []
