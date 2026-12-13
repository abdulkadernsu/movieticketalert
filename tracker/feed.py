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
    def __init__(self, api_base: str, organizer_slug: str = "star-cineplex",
                 catalog_ttl: float = 300):
        self.api_base = api_base
        self.organizer_slug = organizer_slug
        self.catalog_ttl = catalog_ttl
        self._catalog: list[dict] = []
        self._catalog_at = 0.0

    def movie(self, slug: str) -> dict:
        data = get_json(f"{self.api_base}/catalog/api/movies/{urllib.parse.quote(slug)}")
        if not isinstance(data, dict) or not data.get("id"):
            raise ValueError("movie record has no id")
        return data

    def shows(self, movie_id: str) -> list[dict]:
        query = urllib.parse.urlencode({"movieId": movie_id})
        return [s for s in _as_list(get_json(f"{self.api_base}/inventory/api/shows?{query}"))
                if isinstance(s, dict)]

    def catalog(self, force: bool = False) -> list[dict]:
        """Every film at this cinema. Cached, because browsing the bot asks for it often."""
        if not force and self._catalog and (time.monotonic() - self._catalog_at) < self.catalog_ttl:
            return self._catalog
        query = urllib.parse.urlencode({"organizerSlug": self.organizer_slug})
        movies = [m for m in _as_list(get_json(f"{self.api_base}/catalog/api/movies?{query}"))
                  if isinstance(m, dict) and m.get("slug")]
        movies.sort(key=lambda m: (str(m.get("releaseDate") or "9999"), text_of(m.get("title"))))
        self._catalog, self._catalog_at = movies, time.monotonic()
        return movies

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
