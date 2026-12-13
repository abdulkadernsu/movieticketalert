"""Settings, read from environment variables (and a local .env file if present)."""
from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import timedelta, timezone

# Bangladesh has no daylight saving time, so a fixed offset is exact.
DHAKA = timezone(timedelta(hours=6), "Asia/Dhaka")


def load_dotenv(path: str = ".env") -> None:
    """Read KEY=VALUE lines from a local .env file. Real environment variables win."""
    try:
        with open(path, encoding="utf-8") as handle:
            lines = handle.read().splitlines()
    except OSError:
        return
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        os.environ.setdefault(key.strip(), value)


def _env(name: str, default: str = "") -> str:
    # GitHub passes an unset secret as an empty string, so empty means "use the default".
    return os.environ.get(name, "").strip() or default


def _list(name: str) -> list[str]:
    return [item.strip() for item in _env(name).split(",") if item.strip()]


@dataclass(frozen=True)
class Config:
    movie_slug: str
    api_base: str
    site_base: str
    primary_venue: str
    poll_seconds: int
    slow_poll_seconds: int
    run_minutes: int
    heartbeat: bool
    telegram_token: str
    telegram_chat_ids: list[str]
    smtp_host: str
    smtp_port: int
    smtp_user: str
    smtp_password: str
    email_from: str
    email_to: list[str]
    state_file: str
    state_branch: str
    github_token: str
    github_repo: str
    github_api: str
    workflow_file: str
    workflow_ref: str

    @property
    def movie_url(self) -> str:
        return f"{self.site_base}/movies/{self.movie_slug}#showtimes"

    @property
    def on_github(self) -> bool:
        return bool(self.github_token and self.github_repo)


def load_config() -> Config:
    load_dotenv()
    smtp_user = _env("SMTP_USER")
    return Config(
        movie_slug=_env("MOVIE_SLUG", "avengers-doomsday"),
        api_base=_env("API_BASE", "https://api.kichole.com").rstrip("/"),
        site_base=_env("SITE_BASE", "https://starcineplex.com").rstrip("/"),
        primary_venue=_env("PRIMARY_VENUE", "bashundhara").lower(),
        poll_seconds=max(5, int(_env("POLL_SECONDS", "15"))),
        slow_poll_seconds=max(5, int(_env("SLOW_POLL_SECONDS", "60"))),
        run_minutes=int(_env("RUN_MINUTES", "0")),
        heartbeat=_env("HEARTBEAT", "1") != "0",
        telegram_token=_env("TELEGRAM_BOT_TOKEN"),
        telegram_chat_ids=_list("TELEGRAM_CHAT_ID"),
        smtp_host=_env("SMTP_HOST", "smtp.gmail.com"),
        smtp_port=int(_env("SMTP_PORT", "587")),
        smtp_user=smtp_user,
        smtp_password=_env("SMTP_PASSWORD"),
        email_from=_env("EMAIL_FROM", smtp_user),
        email_to=_list("EMAIL_TO") or ([smtp_user] if smtp_user else []),
        state_file=_env("STATE_FILE", "state.json"),
        state_branch=_env("STATE_BRANCH", "tracker-state"),
        github_token=_env("GITHUB_TOKEN"),
        github_repo=_env("GITHUB_REPOSITORY"),
        github_api=_env("GITHUB_API_URL", "https://api.github.com").rstrip("/"),
        workflow_file=_env("WORKFLOW_FILE", "tracker.yml"),
        workflow_ref=_env("GITHUB_REF_NAME", "main"),
    )
