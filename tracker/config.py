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
    default_slug: str          # the movie the owner is always subscribed to
    organizer_slug: str        # which cinema's catalogue to read
    api_base: str
    site_base: str
    primary_venue: str
    poll_seconds: int
    max_movies: int            # safety cap on how many movies are watched at once
    run_minutes: int
    heartbeat: bool
    telegram_token: str
    telegram_chat_ids: list[str]
    state_file: str
    state_branch: str
    github_token: str
    github_repo: str
    github_api: str
    workflow_file: str
    workflow_ref: str
    booker_enabled: bool
    booker_headless: bool
    booker_profile: str
    booker_diagnostics: str
    booking_chats: list[str]        # who may grab seats; empty means the owner only

    def movie_url(self, slug: str) -> str:
        return f"{self.site_base}/movies/{slug}#showtimes"

    def show_url(self, show_id: str) -> str:
        # The official seat-selection page for one showtime; it leads to checkout + payment.
        return f"{self.site_base}/shows/{show_id}/seats"

    @property
    def on_github(self) -> bool:
        return bool(self.github_token and self.github_repo)


def load_config() -> Config:
    load_dotenv()
    return Config(
        default_slug=_env("MOVIE_SLUG", "avengers-doomsday"),
        organizer_slug=_env("ORGANIZER_SLUG", "star-cineplex"),
        api_base=_env("API_BASE", "https://api.kichole.com").rstrip("/"),
        site_base=_env("SITE_BASE", "https://starcineplex.com").rstrip("/"),
        primary_venue=_env("PRIMARY_VENUE", "bashundhara").lower(),
        poll_seconds=max(5, int(_env("POLL_SECONDS", "15"))),
        max_movies=max(1, int(_env("MAX_MOVIES", "25"))),
        run_minutes=int(_env("RUN_MINUTES", "0")),
        heartbeat=_env("HEARTBEAT", "1") != "0",
        telegram_token=_env("TELEGRAM_BOT_TOKEN"),
        telegram_chat_ids=_list("TELEGRAM_CHAT_ID"),
        state_file=_env("STATE_FILE", "state.json"),
        state_branch=_env("STATE_BRANCH", "tracker-state"),
        github_token=_env("GITHUB_TOKEN"),
        github_repo=_env("GITHUB_REPOSITORY"),
        github_api=_env("GITHUB_API_URL", "https://api.github.com").rstrip("/"),
        workflow_file=_env("WORKFLOW_FILE", "tracker.yml"),
        workflow_ref=_env("GITHUB_REF_NAME", "main"),
        # Off by default: the site's security check refuses a bot-driven browser.
        booker_enabled=_env("BOOKER", "0") == "1",
        booker_headless=_env("BOOKER_HEADLESS", "0") == "1",
        booker_profile=_env("BOOKER_PROFILE", ".browser-profile"),
        booker_diagnostics=_env("BOOKER_DIAGNOSTICS", "diagnostics"),
        booking_chats=_list("BOOKING_CHATS"),
    )
