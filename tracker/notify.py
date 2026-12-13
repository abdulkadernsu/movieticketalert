"""Alert channels: Telegram and email. Each has a name and a send(subject, body) method."""
from __future__ import annotations

import json
import smtplib
import ssl
import urllib.error
import urllib.request
from email.message import EmailMessage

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


class EmailChannel:
    name = "email"

    def __init__(self, cfg: Config):
        self.cfg = cfg

    def send(self, subject: str, body: str, silent: bool = False) -> None:
        cfg = self.cfg
        message = EmailMessage()
        message["Subject"] = subject
        message["From"] = cfg.email_from
        message["To"] = ", ".join(cfg.email_to)
        if not silent:
            message["X-Priority"] = "1"
            message["Importance"] = "high"
        message.set_content(body)
        context = ssl.create_default_context()
        if cfg.smtp_port == 465:
            with smtplib.SMTP_SSL(cfg.smtp_host, cfg.smtp_port, context=context, timeout=30) as server:
                server.login(cfg.smtp_user, cfg.smtp_password)
                server.send_message(message)
        else:
            with smtplib.SMTP(cfg.smtp_host, cfg.smtp_port, timeout=30) as server:
                server.starttls(context=context)
                server.login(cfg.smtp_user, cfg.smtp_password)
                server.send_message(message)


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
    if cfg.smtp_user and cfg.smtp_password and cfg.email_to:
        channels.append(EmailChannel(cfg))
    return channels
