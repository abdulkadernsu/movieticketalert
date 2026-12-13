"""Alert channels. Each has a name and a send(subject, body) method."""
from __future__ import annotations

import json
import urllib.error
import urllib.request

from .config import Config


class TelegramChannel:
    name = "telegram"

    def __init__(self, token: str, chat_ids: list[str]):
        self.token = token
        self.chat_ids = chat_ids

    def send(self, subject: str, body: str, silent: bool = False) -> None:
        text = f"{subject}\n\n{body}"[:3900]
        for chat_id in self.chat_ids:
            payload = json.dumps({
                "chat_id": chat_id,
                "text": text,
                "disable_web_page_preview": True,
                "disable_notification": silent,
            }).encode("utf-8")
            request = urllib.request.Request(
                f"https://api.telegram.org/bot{self.token}/sendMessage",
                data=payload, headers={"Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(request, timeout=15) as response:
                    response.read()
            except urllib.error.HTTPError as error:
                # Never echo the request URL: it contains the bot token.
                detail = ""
                try:
                    detail = json.loads(error.read().decode("utf-8")).get("description", "")
                except Exception:  # noqa: BLE001
                    pass
                raise RuntimeError(f"Telegram refused the message (HTTP {error.code}) {detail}") from None
            except urllib.error.URLError as error:
                raise RuntimeError(f"Telegram unreachable: {error.reason}") from None


class PrintChannel:
    """Used by --dry-run: shows what would be sent instead of sending it."""
    name = "print"

    def send(self, subject: str, body: str, silent: bool = False) -> None:
        print("-" * 60)
        print(subject)
        print()
        print(body)
        print("-" * 60, flush=True)


def build_channels(cfg: Config) -> list:
    channels = []
    if cfg.telegram_token and cfg.telegram_chat_ids:
        channels.append(TelegramChannel(cfg.telegram_token, cfg.telegram_chat_ids))
    return channels
