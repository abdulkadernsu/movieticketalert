"""Turns raw feed data into alert events. Pure functions: no network, no clock."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime

# A show customers can buy right now.
SELLING = {"selling"}
# Shows that will never be bookable, or are not public yet.
IGNORED = {"cancelled", "canceled", "draft", "rejected", "completed", "expired",
           "closed", "archived"}
# Any other status on a future show (for example "Scheduled") counts as "listed":
# the showtime is on the site but booking has not opened.

KIND_ORDER = {"selling": 0, "listed": 1, "released": 2, "date": 3, "finished": 4, "started": 5}


@dataclass
class Event:
    key: str                 # stable id; an alert is sent once per key per channel
    kind: str                # selling | listed | released | date | finished | started
    venue: str = ""
    primary: bool = False
    lines: list[str] = field(default_factory=list)
    book_url: str = ""       # deep link to the seat page of this branch's soonest open show
    seats_left: int | None = None    # seats free at that soonest show
    seats_total: int | None = None


def text_of(value) -> str:
    """The feed gives names as {"en": ..., "bn": ...}; older fields are plain strings."""
    if isinstance(value, dict):
        return str(value.get("en") or next(iter(value.values()), "") or "")
    return str(value or "")


def _parse_date(value) -> date | None:
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _show_lines(shows: list[dict], max_days: int = 4, max_times: int = 10) -> list[str]:
    by_day: dict[date, list[str]] = {}
    for show in sorted(shows, key=lambda s: (str(s.get("date")), str(s.get("time")))):
        day = _parse_date(show.get("date"))
        if day is None:
            continue
        label = str(show.get("time") or "?")
        if show.get("format"):
            label += f" {show['format']}"
        by_day.setdefault(day, []).append(label)
    lines = []
    for day in list(by_day)[:max_days]:
        times = by_day[day]
        extra = f" (+{len(times) - max_times} more)" if len(times) > max_times else ""
        lines.append(f"{day.strftime('%a %d %b')}: {', '.join(times[:max_times])}{extra}")
    if len(by_day) > max_days:
        lines.append(f"... and {len(by_day) - max_days} more days")
    return lines


def _int(value) -> int | None:
    return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _show_sort_key(show: dict) -> tuple[str, str]:
    return (str(show.get("date") or ""), str(show.get("time") or ""))


def earliest_open_show(shows: list[dict], today: date) -> dict | None:
    """The soonest show a customer can actually buy right now, or None."""
    future_selling = [s for s in shows
                      if str(s.get("status") or "").lower() in SELLING
                      and (_parse_date(s.get("date")) or date.min) >= today]
    return min(future_selling, key=_show_sort_key) if future_selling else None


def find_events(movie: dict, shows: list[dict], venue_names: dict[str, str], today: date,
                primary_keyword: str = "bashundhara",
                baseline_release_date: str | None = None,
                show_url=None) -> list[Event]:
    """Every alert-worthy fact that is true right now, most important first.

    show_url, if given, maps a show id to its official seat-selection link; the
    selling event for each branch then carries a button straight to booking.
    """
    selling: dict[str, list[dict]] = {}
    listed: dict[str, list[dict]] = {}
    for show in shows:
        status = str(show.get("status") or "").strip().lower()
        day = _parse_date(show.get("date"))
        if not status or status in IGNORED or day is None or day < today:
            continue
        venue_id = str(show.get("venueId") or "unknown")
        (selling if status in SELLING else listed).setdefault(venue_id, []).append(show)

    events: list[Event] = []
    for kind, groups in (("selling", selling), ("listed", listed)):
        for venue_id, venue_shows in groups.items():
            if kind == "listed" and venue_id in selling:
                continue  # the stronger "selling" alert covers this branch
            name = venue_names.get(venue_id) or f"Branch {venue_id[:8]}"
            soonest = min(venue_shows, key=_show_sort_key)
            book_url = ""
            if kind == "selling" and show_url is not None and soonest.get("id"):
                book_url = show_url(str(soonest["id"]))
            events.append(Event(
                key=f"{kind}:{venue_id}", kind=kind, venue=name,
                primary=bool(primary_keyword) and primary_keyword in name.lower(),
                lines=_show_lines(venue_shows), book_url=book_url,
                seats_left=_int(soonest.get("availableSeats")),
                seats_total=_int(soonest.get("totalSeats")),
            ))

    if movie.get("isNowShowing") is True or str(movie.get("releaseClassification")) == "Released":
        events.append(Event(key="released", kind="released"))

    release = str(movie.get("releaseDate") or "")[:10]
    if baseline_release_date and release and release != baseline_release_date:
        events.append(Event(key=f"date:{release}", kind="date",
                            lines=[f"Was {baseline_release_date}, now {release}."]))

    events.sort(key=lambda e: (KIND_ORDER.get(e.kind, 9), not e.primary, e.venue))
    return events


def summary_line(movie: dict, shows: list[dict], today: date) -> str:
    open_shows = [s for s in shows
                  if str(s.get("status") or "").lower() in SELLING
                  and (_parse_date(s.get("date")) or date.min) >= today]
    venues = {s.get("venueId") for s in open_shows}
    status = movie.get("releaseClassification") or "unknown"
    release = str(movie.get("releaseDate") or "unknown")[:10]
    if open_shows:
        booking = f"{len(open_shows)} bookable shows at {len(venues)} branches"
    else:
        booking = "no bookable shows yet"
    return f"Site status: {status}. Release date: {release}. Right now: {booking}."


def render(events: list[Event], title: str, url: str, summary: str = "",
           now: datetime | None = None) -> tuple[str, str]:
    """Build (subject, plain-text body) for one message covering all the given events."""
    kinds = {e.kind for e in events}
    primary_selling = next((e for e in events if e.kind == "selling" and e.primary), None)
    if "selling" in kinds:
        where = f" at {primary_selling.venue.split(',')[0]}" if primary_selling else ""
        subject = f"\U0001F39F TICKETS OPEN: {title}{where}"
    elif "listed" in kinds:
        subject = f"\U0001F4C5 Showtimes listed: {title} (booking not open yet)"
    elif "released" in kinds:
        subject = f"\U0001F3AC {title} is now showing"
    elif "date" in kinds:
        subject = f"\U0001F4C6 Release date changed: {title}"
    elif "finished" in kinds:
        subject = f"\U0001F3C1 Tracker finished: {title}"
    else:
        subject = f"✅ Tracker is running: {title}"

    body: list[str] = []
    for kind, heading in (("selling", "Booking is OPEN at:"),
                          ("listed", "Showtimes are listed, but booking is not open yet, at:")):
        group = [e for e in events if e.kind == kind]
        if not group:
            continue
        body.append(heading)
        for event in group:
            seats = ""
            if kind == "selling" and event.seats_left is not None and event.seats_total:
                seats = f"  —  {event.seats_left} of {event.seats_total} seats left"
            body.append(f"{'★ ' if event.primary else '• '}{event.venue}{seats}")
            body.extend(f"    {line}" for line in event.lines)
            if event.book_url:
                body.append(f"    Pick seats & pay: {event.book_url}")
        body.append("")
    if "released" in kinds:
        body += ["The site now marks the film as showing.", ""]
    for event in events:
        if event.kind == "date":
            body += ["The release date on the site changed. " + " ".join(event.lines), ""]
    if "finished" in kinds:
        body += ["The release date has passed, so the tracker has stopped itself.", ""]
    if "started" in kinds and "selling" not in kinds:
        body += ["The tracker is running and this channel works. "
                 "You will get a message here the moment booking opens.", ""]
    if "selling" in kinds:
        body.append(f"All showtimes: {url}")
    else:
        body.append(f"Film page: {url}")
    if summary:
        body += ["", summary]
    if now is not None:
        body.append(f"Checked {now.strftime('%d %b %Y %H:%M:%S')} Dhaka time.")
    return subject, "\n".join(body)
