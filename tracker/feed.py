"""Reads the public JSON feed that starcineplex.com itself loads its pages from."""
from __future__ import annotations

import gzip
import json
import time
import urllib.parse
import urllib.request

from .detect import text_of

USER_AGENT = "movie-ticket-tracker/1.0 (personal use)"


def get_json(url: str, timeout: float = 12):
    request = urllib.request.Request(url, headers={
        "Accept": "application/json",
        "Accept-Encoding": "gzip",
        "Cache-Control": "no-cache",
        "User-Agent": USER_AGENT,
    })
    with urllib.request.urlopen(request, timeout=timeout) as response:
        raw = response.read()
        if response.headers.get("Content-Encoding", "").lower() == "gzip":
            raw = gzip.decompress(raw)
    return json.loads(raw.decode("utf-8"))


def _as_list(data) -> list:
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for key in ("items", "data", "results"):
            if isinstance(data.get(key), list):
                return data[key]
    return []


class Feed:
    # The site's two curated lists. "on-sale" = now showing, "coming-soon" = upcoming.
    LISTINGS = ("coming-soon", "on-sale")

    def __init__(self, api_base: str, organizer_slug: str = "star-cineplex",
                 catalog_ttl: float = 300):
        self.api_base = api_base
        self.organizer_slug = organizer_slug
        self.catalog_ttl = catalog_ttl
        self._cache: dict[str, tuple[list[dict], float]] = {}

    def movie(self, slug: str) -> dict:
        data = get_json(f"{self.api_base}/catalog/api/movies/{urllib.parse.quote(slug)}")
        if not isinstance(data, dict) or not data.get("id"):
            raise ValueError("movie record has no id")
        return data

    def shows(self, movie_id: str) -> list[dict]:
        query = urllib.parse.urlencode({"movieId": movie_id})
        return [s for s in _as_list(get_json(f"{self.api_base}/inventory/api/shows?{query}"))
                if isinstance(s, dict)]

    def availability(self, show_id: str) -> dict:
        """Live seat list for one show: which specific seats are free vs taken.

        Read-only — the same public data the site's seat page loads. We never
        hold or book a seat; selecting and paying happen on the official page.
        """
        data = get_json(f"{self.api_base}/inventory/api/shows/{show_id}/availability")
        return data if isinstance(data, dict) else {}

    def listing(self, kind: str, force: bool = False) -> list[dict]:
        """One of the site's curated lists: "on-sale" (now showing) or "coming-soon".

        This is what the official site itself shows, so old films that are no longer
        screening never appear. Cached, because the bot's browse asks for it often.
        """
        hit = self._cache.get(kind)
        if not force and hit and (time.monotonic() - hit[1]) < self.catalog_ttl:
            return hit[0]
        query = urllib.parse.urlencode({"organizerSlug": self.organizer_slug, "listing": kind})
        movies = [m for m in _as_list(get_json(f"{self.api_base}/catalog/api/movies?{query}"))
                  if isinstance(m, dict) and m.get("slug")]
        # Coming soon: soonest first. Now showing: newest first.
        movies.sort(key=lambda m: str(m.get("releaseDate") or "9999"),
                    reverse=(kind == "on-sale"))
        self._cache[kind] = (movies, time.monotonic())
        return movies

    def catalog(self, force: bool = False) -> list[dict]:
        """Coming-soon and now-showing films together (the only ones the bot deals with)."""
        return self.listing("coming-soon", force) + self.listing("on-sale", force)

    def venues(self) -> dict[str, str]:
        """Map of venue id -> display name."""
        names = {}
        for venue in _as_list(get_json(f"{self.api_base}/catalog/api/venues")):
            if not isinstance(venue, dict) or not venue.get("id"):
                continue
            name = venue.get("name")
            if isinstance(name, dict):
                name = name.get("en") or next(iter(name.values()), "")
            names[venue["id"]] = str(name or venue.get("slug") or venue["id"])
        return names
