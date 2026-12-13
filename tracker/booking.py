"""Grabs seats and hands back the payment link.

Why a real browser and not plain HTTP?
--------------------------------------
Seat holds on starcineplex.com are protected by Cloudflare Turnstile: the server
only accepts a hold that carries a token the page itself obtained from a browser
(the show's hold-policy always reports `turnstileRequired`). The same call is also
signed with a device key the site keeps in the browser. A server-side request
therefore cannot hold a seat at all -- the site answers 403/`HOLD_SIGN_IN_REQUIRED`.

So this module drives the site the way a customer would, in real Chrome:

  1. open  /shows/<id>/seats
  2. click the seats we want            -> the site locks them (2 minute hold)
  3. click "Proceed to checkout"        -> /checkout
  4. click the payment button           -> the PSP page (SSLCommerz / Bangla QR)
  5. return that PSP URL

Step 5 is the "payment link": the hold is already ours, and paying on that link is
all that is left. The hold only lasts a couple of minutes, so the link is sent the
moment it exists.

Everything here is optional: if Playwright or the browser is missing the bot still
alerts exactly as before, and simply cannot grab.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from dataclasses import dataclass, field

# --- how the site is built (selectors taken from the site's own JavaScript) -------------
SEAT = "[data-seat-id]"
GRID = '[data-testid="seat-grid"]'
HOLD_ERROR = '[data-testid="tenant-seats-hold-error"]'
COUNTDOWN = '[data-testid="booking-bar-hold-countdown"]'
PROCEED = 'button[aria-label^="Proceed to checkout"]'
TURNSTILE = '[data-testid="tenant-seats-turnstile"]'

# Only http(s) links outside the cinema's own hosts count as the payment page.
OWN_HOSTS = ("starcineplex.com", "kichole.com", "cloudflare.com", "google", "gstatic")
PAY_WORDS = re.compile(r"\b(pay|payment|checkout|complete|confirm|proceed|buy)\b", re.I)

GRAB_TIMEOUT = 120.0          # a whole grab, including the site's own seat lock
NAV_TIMEOUT = 45_000


class BookingError(RuntimeError):
    """Something stopped the grab; the message is safe to show to the user."""


class BookingUnavailable(BookingError):
    """The browser tooling is not installed on this machine."""


@dataclass
class GrabResult:
    ok: bool
    seats: list[str] = field(default_factory=list)
    price: str = ""
    payment_url: str = ""            # the link to send: pay here
    checkout_url: str = ""           # the site's own checkout page, as a fallback
    held_until: str = ""             # local time the hold expires, for the message
    error: str = ""                  # short, user-facing reason when ok is False
    detail: str = ""                 # technical detail for the log only


# ---- loading Playwright ---------------------------------------------------------------

def _load_sync_playwright():
    """Import Playwright, looking in .vendor (used when pip --target was needed)."""
    try:
        from playwright.sync_api import sync_playwright
        return sync_playwright
    except ImportError:
        pass
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for folder in (os.path.join(here, ".vendor"), ".vendor"):
        if os.path.isdir(folder) and folder not in sys.path:
            sys.path.insert(0, folder)
    try:
        from playwright.sync_api import sync_playwright
        return sync_playwright
    except ImportError as error:
        raise BookingUnavailable(
            "Seat grabbing needs Playwright. Install it once with:\n"
            "    python -m pip install playwright\n"
            "Then run the bot again. Alerts keep working without it."
        ) from error


# ---- reading the page ------------------------------------------------------------------

def money(paisa: int | None) -> str:
    if not paisa:
        return ""
    return f"৳{paisa // 100:,}" if paisa % 100 == 0 else f"৳{paisa / 100:,.2f}"


def find_payment_url(value, depth: int = 0) -> str:
    """Any http(s) link in a JSON payload that is not the cinema's own site.

    The checkout reply names the PSP field differently across builds, so instead of
    trusting one key we look for the first link that leaves starcineplex/kichole.
    """
    if depth > 8:
        return ""
    if isinstance(value, str):
        if not value.startswith(("http://", "https://")):
            return ""
        host = value.split("//", 1)[-1].split("/", 1)[0].lower()
        return "" if any(own in host for own in OWN_HOSTS) else value
    if isinstance(value, dict):
        for item in value.values():
            found = find_payment_url(item, depth + 1)
            if found:
                return found
        return ""
    if isinstance(value, (list, tuple)):
        for item in value:
            found = find_payment_url(item, depth + 1)
            if found:
                return found
    return ""


def looks_like_payment_url(url: str) -> bool:
    if not url or not url.startswith(("http://", "https://")):
        return False
    host = url.split("//", 1)[-1].split("/", 1)[0].lower()
    if any(own in host for own in OWN_HOSTS):
        return False
    return "localhost" not in host and "127.0.0.1" not in host


# ---- the browser -----------------------------------------------------------------------

class Grabber:
    """One Chrome session per person, kept on disk so signing in survives restarts."""

    def __init__(self, cfg, log=print):
        self.cfg = cfg
        self.log = log

    # -- paths --
    def profile_dir(self, who: str) -> str:
        safe = re.sub(r"[^0-9A-Za-z_-]", "_", str(who))[:60] or "default"
        return os.path.join(self.cfg.booker_profile, safe)

    # -- the whole job --
    def grab(self, who: str, show_id: str, seats: list[str],
             credentials: dict | None = None) -> GrabResult:
        seats = [str(s).upper() for s in seats if str(s).strip()]
        if not seats:
            return GrabResult(False, error="No seats were chosen.")
        if not show_id:
            return GrabResult(False, error="That showtime has no id.")
        sync_playwright = _load_sync_playwright()
        self.log(f"Grabbing {len(seats)} seat(s) for a user on show {show_id[:8]}...")
        started = time.monotonic()
        with sync_playwright() as pw:
            browser = self._launch(pw, who)
            try:
                page = browser.pages[0] if browser.pages else browser.new_page()
                page.set_default_timeout(NAV_TIMEOUT)
                return self._grab_with(page, show_id, seats, started, who, credentials or {})
            finally:
                try:
                    browser.close()
                except Exception:  # noqa: BLE001
                    pass

    def _launch(self, pw, who: str, headless: bool | None = None):
        options = {
            "user_data_dir": self.profile_dir(who),
            "headless": bool(self.cfg.booker_headless) if headless is None else headless,
            "viewport": {"width": 1280, "height": 900},
            "locale": "en-US",
            "args": ["--no-first-run", "--no-default-browser-check"],
        }
        # Prefer the Chrome that is already installed; fall back to Playwright's own.
        try:
            return pw.chromium.launch_persistent_context(channel="chrome", **options)
        except Exception as error:  # noqa: BLE001
            self.log(f"Installed Chrome unavailable ({type(error).__name__}); using Playwright's browser.")
        try:
            return pw.chromium.launch_persistent_context(**options)
        except Exception as error:  # noqa: BLE001
            raise BookingUnavailable(
                "Could not start Chrome for seat grabbing. If Playwright is newly "
                "installed, run: python -m playwright install chromium"
            ) from error

    # -- the steps --
    def _grab_with(self, page, show_id: str, seats: list[str], started: float,
                   who: str, credentials: dict) -> GrabResult:
        payment_links: list[str] = []

        def remember(response):
            try:
                if "/api/payments" not in response.url:
                    return
                link = find_payment_url(response.json())
                if looks_like_payment_url(link):
                    payment_links.append(link)
            except Exception:  # noqa: BLE001  (a non-JSON reply or a closed page)
                pass

        page.on("response", remember)

        try:
            url = self.cfg.show_url(show_id)
            page.goto(url, wait_until="domcontentloaded")
            self._wait_for_seat_map(page, who)
            if self._ensure_session(page, who, credentials):
                # Signing in leaves us on the account page; come back to the seats.
                page.goto(url, wait_until="domcontentloaded")
                self._wait_for_seat_map(page, who)

            self._click_seats(page, seats)
            selected = self._selected_labels(page, seats)
            if not selected:
                return GrabResult(False, seats=seats,
                                  error="The site did not keep the seats selected.",
                                  detail=self._diagnose(page, who, "no-selection"))

            price = self._selected_price(page)
            checkout_url = self._proceed(page)
            link = self._collect_payment_link(page, payment_links, checkout_url,
                                              started)
            if not link:
                return GrabResult(
                    False, seats=selected, price=price, checkout_url=checkout_url,
                    error="Seats are held, but the payment page did not open.",
                    detail=self._diagnose(page, who, "no-payment-link"))
            return GrabResult(True, seats=selected, price=price,
                              payment_url=link, checkout_url=checkout_url,
                              held_until=self._held_until(page))
        except BookingError as error:
            return GrabResult(False, seats=seats, error=str(error),
                              detail=self._diagnose(page, who, "booking-error"))
        except Exception as error:  # noqa: BLE001
            return GrabResult(False, seats=seats,
                              error="Seat grabbing failed partway through.",
                              detail=f"{type(error).__name__}: {error}")

    def _wait_for_seat_map(self, page, who: str) -> None:
        try:
            page.wait_for_selector(GRID, timeout=NAV_TIMEOUT)
        except Exception:  # noqa: BLE001
            if page.locator('[data-testid="tenant-seats-booking-closed"]').count():
                raise BookingError(
                    "Online booking is closed for this show — the site stops it 60 "
                    "minutes before the start.") from None
            raise BookingError("The seat map did not load — the site may be busy.") from None

    def _ensure_session(self, page, who: str, credentials: dict) -> bool:
        """Make sure the browser is signed in before we touch a seat.

        The saved profile usually already has the session. Otherwise the account
        saved with /login is used to sign in; the site may still answer with a
        one-time code, which only a human can read.

        Returns True when it had to sign in, so the caller can reload the seat map.
        """
        if self._signed_in(page):
            return False
        email = str((credentials or {}).get("email") or "").strip()
        password = str((credentials or {}).get("password") or "")
        if not email or not password:
            raise BookingError(
                "Star Cineplex needs a signed-in account to hold seats. "
                "Send /login in this chat to connect yours.")
        self._sign_in_with_password(page, email, password)
        if not self._signed_in(page):
            raise BookingError(
                "Could not sign in to Star Cineplex. Check the account with /logout "
                "then /login, or sign in once with: python -m tracker --login")
        return True

    def _sign_in_with_password(self, page, email: str, password: str) -> None:
        page.goto(f"{self.cfg.site_base}/auth/sign-in?returnTo=%2F",
                  wait_until="domcontentloaded")
        time.sleep(1.2)
        # Some builds ask for both at once, others take the address first.
        address = page.locator('input[type="email"], input[name="email"]').first
        if not address.count():
            raise BookingError("The site's sign-in form did not appear.")
        address.fill(email)
        if page.locator('input[type="password"]').first.count():
            page.locator('input[type="password"]').first.fill(password)
            self._submit(page)
        else:
            self._submit(page)
            try:
                page.wait_for_selector('input[type="password"]', timeout=15000)
                page.locator('input[type="password"]').first.fill(password)
                self._submit(page)
            except Exception:  # noqa: BLE001
                if page.locator('input[inputmode="numeric"], input[name="code"]').count():
                    raise BookingError(
                        "Star Cineplex sent a one-time code to your e-mail, which only "
                        "you can read. Sign in once in a browser with: "
                        "python -m tracker --login") from None
                raise BookingError("The password step never appeared on the sign-in page.") from None
        time.sleep(2.0)

    def _submit(self, page) -> None:
        for selector, name in (
                ('button[type="submit"]', None),
                ('button:has-text("Sign in")', None),
                ('button:has-text("Continue")', None),
                ('button:has-text("Next")', None)):
            try:
                button = page.locator(selector).first
                if button.count() and button.is_visible():
                    button.click(timeout=8000)
                    return
            except Exception:  # noqa: BLE001
                continue
        raise BookingError("Could not find the sign-in button on the page.")

    def _signed_in(self, page) -> bool:
        """Ask the site itself: its own session endpoint answers 200 only when signed in.

        The header shows a "My tickets" link either way, so it says nothing about
        whether there is a session; /api/auth/token does.
        """
        try:
            status = page.evaluate(
                "async () => { const r = await fetch('/api/auth/token',"
                " {credentials:'include', cache:'no-store'}); return r.status; }")
            return int(status) == 200
        except Exception:  # noqa: BLE001
            return False

    def _click_seats(self, page, seats: list[str]) -> None:
        for label in seats:
            seat = self._find_seat(page, label)
            if seat is None:
                raise BookingError(f"Seat {label} is not on the map for this show.")
            try:
                seat.scroll_into_view_if_needed(timeout=8000)
                seat.click(timeout=8000)
            except Exception:  # noqa: BLE001
                raise BookingError(f"Seat {label} could not be selected — it may be taken.") from None
            time.sleep(0.25)          # let the site's own lock call land
            if page.locator(HOLD_ERROR).count():
                message = _text(page, HOLD_ERROR)
                raise BookingError(message or "The site refused to hold those seats.")

    def _find_seat(self, page, label: str):
        """Find one seat, nudging the hall into view first — big halls render in sections."""
        selector = f'[data-seat-id="{label}"]'
        try:
            page.wait_for_selector(selector, timeout=5000)
            return page.locator(selector).first
        except Exception:  # noqa: BLE001
            pass
        try:
            row = label.rstrip("0123456789")
            header = page.locator(f'[data-row-label="{row}"]').first
            if row and header.count():
                header.scroll_into_view_if_needed(timeout=5000)
        except Exception:  # noqa: BLE001
            pass
        scroller = page.locator('[data-testid="seat-map-scroller"]').first
        for _ in range(6):
            if page.locator(selector).count():
                return page.locator(selector).first
            try:
                scroller.evaluate("el => el.scrollBy(0, Math.max(240, el.clientHeight * 0.8))")
            except Exception:  # noqa: BLE001
                break
            time.sleep(0.35)
        return page.locator(selector).first if page.locator(selector).count() else None

    def _selected_labels(self, page, wanted: list[str]) -> list[str]:
        """Confirm from the page that our seats really are the selection."""
        try:
            pressed = page.eval_on_selector_all(
                f'{SEAT}[aria-pressed="true"], {SEAT}[data-selected="true"]',
                "els => els.map(e => (e.getAttribute('data-seat-id') || '').toUpperCase())")
            if pressed:
                return pressed
        except Exception:  # noqa: BLE001
            pass
        try:
            chips = page.eval_on_selector_all(
                '[aria-label$="selected"] span.font-mono',
                "els => els.map(e => (e.textContent || '').trim().toUpperCase())")
            if chips:
                return [label for label in chips if label]
        except Exception:  # noqa: BLE001
            pass
        # Last resort: the checkout button states how many seats it will take.
        try:
            label = page.locator(PROCEED).first.get_attribute("aria-label") or ""
            found = re.search(r"with\s+(\d+)\s+seat", label)
            if found and int(found.group(1)) == len(wanted):
                return list(wanted)
        except Exception:  # noqa: BLE001
            pass
        return []

    def _selected_price(self, page) -> str:
        try:
            total = page.locator('[data-testid="booking-bar-hold-countdown"]')
            aria = page.locator('button[aria-label^="Proceed to checkout"]')
            if aria.count():
                label = aria.first.get_attribute("aria-label") or ""
                match = re.search(r"for\s+(৳[\d,./]+)", label)
                if match:
                    return match.group(1)
            return total.first.inner_text().strip()[:24] if total.count() else ""
        except Exception:  # noqa: BLE001
            return ""

    def _proceed(self, page) -> str:
        button = page.locator(PROCEED).first
        if not button.count():
            raise BookingError("Seats were selected but the checkout button never appeared.")
        try:
            button.click(timeout=15000)
        except Exception:  # noqa: BLE001
            raise BookingError("Could not open checkout — the site may be busy.") from None
        try:
            page.wait_for_url(re.compile(r"/checkout"), timeout=NAV_TIMEOUT)
        except Exception:  # noqa: BLE001
            pass
        return page.url

    def _collect_payment_link(self, page, links: list[str], checkout_url: str,
                              started: float) -> str:
        """Press the pay button and return the PSP link however it shows up."""
        if links:
            return links[0]
        deadline = min(started + GRAB_TIMEOUT, time.monotonic() + 60)
        clicked = self._click_pay(page)
        while time.monotonic() < deadline:
            if links:
                return links[0]
            try:
                current = page.url
                if looks_like_payment_url(current):
                    return current
                # A gateway often opens in a new tab; look at every open page.
                for other in page.context.pages:
                    if looks_like_payment_url(other.url):
                        return other.url
            except Exception:  # noqa: BLE001
                break
            if not clicked:
                clicked = self._click_pay(page)
            time.sleep(0.4)
        return ""

    def _click_pay(self, page) -> bool:
        """Click the first visible button that reads like a pay button."""
        try:
            buttons = page.locator("button:visible")
            for index in range(min(buttons.count(), 40)):
                button = buttons.nth(index)
                label = ((button.get_attribute("aria-label") or "") + " "
                         + (button.inner_text() or "")).strip()
                if label and PAY_WORDS.search(label) and "cancel" not in label.lower():
                    button.click(timeout=8000)
                    return True
        except Exception:  # noqa: BLE001
            pass
        return False

    def _held_until(self, page) -> str:
        try:
            text = _text(page, COUNTDOWN)
            return text[:40]
        except Exception:  # noqa: BLE001
            return ""

    def _diagnose(self, page, who: str, reason: str) -> str:
        """Save the page for later inspection; never contains the account password."""
        try:
            folder = self.cfg.booker_diagnostics
            os.makedirs(folder, exist_ok=True)
            stamp = time.strftime("%Y%m%d-%H%M%S")
            base = os.path.join(folder, f"grab-{reason}-{stamp}")
            page.screenshot(path=base + ".png", full_page=False)
            with open(base + ".html", "w", encoding="utf-8") as handle:
                handle.write(page.content())
            self.log(f"Saved a diagnostic snapshot for '{reason}'.")
            return base
        except Exception:  # noqa: BLE001
            return ""


def _text(page, selector: str) -> str:
    try:
        node = page.locator(selector).first
        return node.inner_text().strip() if node.count() else ""
    except Exception:  # noqa: BLE001
        return ""


# ---- signing in ------------------------------------------------------------------------

def login(cfg, log=print, timeout: float = 300.0, who: str = "") -> bool:
    """Open a real Chrome window so the owner can sign in (and solve any check) once.

    The session lives in the profile folder afterwards, so grabs do not need the
    password at all -- and the site's e-mail one-time code stays a human step.

    The profile is named after the chat that will grab with it (the owner's chat id
    by default), because a grab opens the profile of the chat that asked for it.
    """
    sync_playwright = _load_sync_playwright()
    grabber = Grabber(cfg, log)
    owners = list(getattr(cfg, "telegram_chat_ids", None) or [])
    who = str(who or (owners[0] if owners else "owner"))
    with sync_playwright() as pw:
        browser = grabber._launch(pw, who, headless=False)   # a person has to see it
        try:
            page = browser.pages[0] if browser.pages else browser.new_page()
            page.goto(f"{cfg.site_base}/auth/sign-in?returnTo=%2F",
                      wait_until="domcontentloaded")
            log("A Chrome window is open. Sign in to Star Cineplex there.")
            log("The window closes by itself once you are signed in (or after 5 minutes).")
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                if grabber._signed_in(page):
                    log("Signed in. The session is saved.")
                    return True
                try:
                    page.wait_for_timeout(1000)
                except Exception:  # noqa: BLE001  (window closed by the person)
                    return False
            return False
        finally:
            try:
                browser.close()
            except Exception:  # noqa: BLE001
                pass


def available(cfg) -> tuple[bool, str]:
    """Whether grabbing can work here, and why not when it cannot."""
    if not getattr(cfg, "booker_enabled", False):
        return False, "Seat grabbing is switched off (set BOOKER=1 to enable it)."
    try:
        _load_sync_playwright()
    except BookingUnavailable as error:
        return False, str(error)
    return True, ""


def seats_from_availability(availability: dict, want: int) -> list[str]:
    """Best-effort pick: adjacent seats, as close to the middle as possible.

    Used only by the "pick for me" button; people who choose their own seats never
    reach this. Pure function, so it is easy to test.
    """
    seats = [s for s in (availability.get("seats") or []) if isinstance(s, dict)]
    free = [s for s in seats
            if str(s.get("status") or "").lower() == "available"
            and not s.get("onlineLocked") and not s.get("onlineHold")
            and isinstance(s.get("column"), int) and s.get("row") and s.get("seatId")]
    if not free or want <= 0:
        return []
    columns = sorted({int(s["column"]) for s in free})
    middle_col = (columns[0] + columns[-1]) / 2 if columns else 0
    rows = sorted({str(s["row"]) for s in free})
    middle_row = len(rows) / 2
    by_row: dict[str, dict[int, dict]] = {}
    for seat in free:
        by_row.setdefault(str(seat["row"]), {})[int(seat["column"])] = seat

    def score(row: str, columns_used: list[int]) -> float:
        return (abs(columns_used[0] - middle_col)
                + abs(rows.index(row) - middle_row) * 0.5)

    runs: list[tuple[float, list[str]]] = []
    for row, cells in by_row.items():
        ordered = sorted(cells)
        for index in range(len(ordered) - want + 1):
            window = ordered[index:index + want]
            if window[-1] - window[0] != want - 1:      # not adjacent: an aisle gap
                continue
            runs.append((score(row, window), [str(cells[c]["seatId"]) for c in window]))
    if not runs:
        return []
    return min(runs, key=lambda item: item[0])[1]
