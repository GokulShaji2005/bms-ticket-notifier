"""
BMS Ticket Notifier for Aashirvad Cineplexx, Thodupuzha.

Runs once per invocation (designed for a scheduled GitHub Actions job).
For every date in BMS_DATES it checks one movie's shows at Aashirvad
Cineplexx and emails you through Resend when:

  * a date already has shows the first time it is checked ("Already open"),
  * a date that had no shows gets its first show ("Booking open"),
  * an open date gets a new show, or a sold-out category has seats again.

If BMS_TIME is set, only shows in those time periods count.

When no selected date is today or later, the run prints "No dates left to
watch", writes stop=true to $GITHUB_OUTPUT and exits 0; the workflow then
turns itself off.

Exit codes:
  0  run completed (with or without an email)
  1  bad configuration, BookMyShow fetch failure, or email failure.
     State is NOT saved in these cases, so the next run retries and the
     failed workflow run shows up in GitHub (which emails the repo owner).

Usage:
  uv run main.py             normal run
  uv run main.py --dry-run   fetch and print changes; no email, no state write
"""

import argparse
import hashlib
import json
import os
import re
import sys
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from html import escape
from pathlib import Path
from urllib.parse import urlparse

import requests
from requests.adapters import HTTPAdapter
from urllib3.util import Retry

# ──────────────────────────────────────────────────────────────────────
# FIXED TARGET: Thodupuzha / Aashirvad Cineplexx
# ──────────────────────────────────────────────────────────────────────
# Region code THOD comes from the theatre's BMS page URL
# (https://in.bookmyshow.com/cinemas/THOD/aashirvad-cineplexx-thodupuzha/).
# Lat/lon are the approximate town centre; the geohash is computed from them.
REGION = {
    "slug": "thodupuzha",
    "code": "THOD",
    "lat": "9.896",
    "lon": "76.718",
    "geohash": "t9y",
}
THEATRE_NAME = "Aashirvad Cineplexx, Thodupuzha"
# BMS venue code of the theatre (confirmed against the live API).
VENUE_CODE = "ASCT"

# ──────────────────────────────────────────────────────────────────────
# CONSTANTS
# ──────────────────────────────────────────────────────────────────────
IST = timezone(timedelta(hours=5, minutes=30))  # India has no DST
STATE_FILE = Path(__file__).resolve().with_name("bms_state.json")
STATE_VERSION = 3
MAX_DATES = 7                      # upper bound on watched dates
HTTP_TIMEOUT = (10, 20)            # (connect, read) seconds
DEFAULT_FROM_EMAIL = "onboarding@resend.dev"

API_URL = (
    "https://in.bookmyshow.com/api/movies-data/v4/"
    "showtimes-by-event/primary-dynamic"
)
RESEND_URL = "https://api.resend.com/emails"

DATE_RE = re.compile(r"\d{8}")
EVENT_RE = re.compile(r"ET\d{8,}", re.IGNORECASE)
EMAIL_RE = re.compile(r"[^@\s<>,]+@[^@\s<>,]+\.[^@\s<>,]+")

AVAIL_STATUS_MAP = {
    "0": ("SOLD OUT",     "🔴"),
    "1": ("ALMOST FULL",  "🟡"),
    "2": ("FILLING FAST", "🟠"),
    "3": ("AVAILABLE",    "🟢"),
}

DATE_STYLE_MAP = {
    "date-selected": "BOOKABLE",
    "date-disabled": "NOT_OPEN",
    "date-default":  "AVAILABLE",
}

# What Thodupuzha as a whole shows for a watched date (stored per date so
# the control panel can explain why a date is still waiting).
CITY_STATUS_TEXT = {
    "OPEN":       "open in Thodupuzha, no matching shows at Aashirvad yet",
    "NOT_OPEN":   "booking not open in Thodupuzha yet",
    "NOT_LISTED": "movie not listed in Thodupuzha yet",
}

# HHMM ranges, end exclusive. "night" wraps past midnight so late shows
# (e.g. 00:30) are not silently dropped.
TIME_PERIODS = {
    "morning":   ((600, 1200),),
    "afternoon": ((1200, 1600),),
    "evening":   ((1600, 1900),),
    "night":     ((1900, 2400), (0, 600)),
}

# Email/console order of change kinds, with the subject label for each.
EVENT_KINDS = {
    "booking_open": "Booking open",
    "already_open": "Already open",
    "new_show":     "New shows",
    "seats_back":   "Seats back",
}


# ──────────────────────────────────────────────────────────────────────
# DATA
# ──────────────────────────────────────────────────────────────────────
@dataclass
class CatInfo:
    name: str
    price: str
    status: str


@dataclass
class ShowInfo:
    venue_code: str
    venue_name: str
    session_id: str
    date_code: str
    time: str
    time_code: str
    screen_attr: str
    categories: list[CatInfo] = field(default_factory=list)


@dataclass
class Config:
    event_code: str
    dates: list[str]          # watched dates, today or later, sorted
    periods: list[str]
    api_key: str
    to_email: str
    from_email: str


@dataclass
class Event:
    kind: str                 # a key of EVENT_KINDS
    date: str
    hhmm: int
    text: str


@dataclass
class Snapshot:
    """Everything one run learned from BookMyShow."""
    movie: str
    language: str
    notice: str               # BMS's own message, e.g. "no shows in region"
    city_status: dict         # date -> key of CITY_STATUS_TEXT
    shows: list               # ShowInfo on watched dates, all venues


class FetchError(Exception):
    pass


class EmailError(Exception):
    pass


# ──────────────────────────────────────────────────────────────────────
# SMALL HELPERS (the BMS API is unofficial; never trust its shape)
# ──────────────────────────────────────────────────────────────────────
def _d(x):
    return x if isinstance(x, dict) else {}


def _l(x):
    return x if isinstance(x, list) else []


def _s(x):
    return "" if x is None else str(x).strip()


def today_ist():
    return datetime.now(IST).strftime("%Y%m%d")


def now_ist_iso():
    return datetime.now(IST).isoformat(timespec="minutes")


def fmt_date(dc):
    try:
        return datetime.strptime(dc, "%Y%m%d").strftime("%a %d %b")
    except (TypeError, ValueError):
        return dc or "?"


def status_label(status):
    return AVAIL_STATUS_MAP.get(status, ("UNKNOWN", "⚪"))


def one_line(text, limit=150):
    return re.sub(r"\s+", " ", text).strip()[:limit]


def in_periods(hhmm, periods):
    """True if a show starting at HHMM falls in any period. Shows with an
    unknown start time always count, so they are never silently dropped."""
    if not periods or hhmm is None:
        return True
    return any(lo <= hhmm < hi for p in periods for lo, hi in TIME_PERIODS[p])


# ──────────────────────────────────────────────────────────────────────
# CONFIGURATION (environment variables, validated)
# ──────────────────────────────────────────────────────────────────────
def validate_bms_url(url):
    """Returns the event code of a Thodupuzha movie page URL on
    BookMyShow, or raises ValueError describing what is wrong."""
    url = (url or "").strip()
    if not url:
        raise ValueError(
            "the movie URL is empty. Use the movie's Thodupuzha page, e.g. "
            "https://in.bookmyshow.com/movies/thodupuzha/<movie>/buytickets/ET00xxxxxx"
        )
    parsed = urlparse(url)
    parts = [p for p in parsed.path.split("/") if p]
    errors = []
    if parsed.scheme != "https" or parsed.hostname != "in.bookmyshow.com":
        errors.append("the URL must start with https://in.bookmyshow.com/")
    slug = ""
    if "movies" in parts and parts.index("movies") + 1 < len(parts):
        slug = parts[parts.index("movies") + 1].lower()
    if slug != REGION["slug"]:
        errors.append(f"the URL must be a Thodupuzha page (/movies/thodupuzha/...), "
                      f"got region '{slug or 'none'}'")
    event_code = next((p.upper() for p in parts if EVENT_RE.fullmatch(p)), "")
    if not event_code:
        errors.append("the URL has no event code (ET followed by digits)")
    if errors:
        raise ValueError("; ".join(errors))
    return event_code


def strip_url_date(url):
    """Removes a trailing /YYYYMMDD from a BMS URL. Watched dates come only
    from BMS_DATES, so a date in the URL would only be confusing."""
    parsed = urlparse((url or "").strip())
    path = re.sub(r"/\d{8}/?$", "", parsed.path)
    return parsed._replace(path=path).geturl()


def parse_watch_dates(raw, today):
    """Returns (dates, errors). Past dates are dropped silently; the result
    is de-duplicated and sorted."""
    dates, errors = set(), []
    for d in (p.strip() for p in (raw or "").split(",")):
        if not d:
            continue
        try:
            datetime.strptime(d, "%Y%m%d")
        except ValueError:
            errors.append(f"BMS_DATES: '{d}' is not a valid YYYYMMDD date")
            continue
        if DATE_RE.fullmatch(d) and d >= today:
            dates.add(d)
    if len(dates) > MAX_DATES:
        errors.append(f"BMS_DATES: at most {MAX_DATES} dates are supported")
    return sorted(dates), errors


def load_config(dry_run):
    """Returns a Config, or None when no watched date is left. Exits with
    code 1 on invalid configuration."""
    dates, errors = parse_watch_dates(os.getenv("BMS_DATES", ""), today_ist())
    if not dates and not errors:
        return None

    event_code = ""
    try:
        event_code = validate_bms_url(os.getenv("BMS_URL", ""))
    except ValueError as e:
        errors.append(f"BMS_URL: {e}")

    periods = [p.strip().lower() for p in os.getenv("BMS_TIME", "").split(",")
               if p.strip()]
    unknown = [p for p in periods if p not in TIME_PERIODS]
    if unknown:
        errors.append(f"BMS_TIME: unknown period(s) {unknown}; "
                      f"use {', '.join(TIME_PERIODS)}")

    # Email settings (secret values are never printed).
    api_key = os.getenv("RESEND_API_KEY", "").strip()
    to_email = os.getenv("RESEND_TO_EMAIL", "").strip()
    from_email = os.getenv("RESEND_FROM_EMAIL", "").strip() or DEFAULT_FROM_EMAIL
    if not dry_run:
        if not api_key:
            errors.append("RESEND_API_KEY is not set (or run with --dry-run)")
        if not to_email:
            errors.append("RESEND_TO_EMAIL is not set (or run with --dry-run)")
        elif not EMAIL_RE.fullmatch(to_email):
            errors.append("RESEND_TO_EMAIL is not a single valid email address")
        if not EMAIL_RE.search(from_email) or "\n" in from_email:
            errors.append("RESEND_FROM_EMAIL is not a valid sender address")

    if errors:
        print("  ❌ Configuration error(s):")
        for e in errors:
            print(f"     - {e}")
        sys.exit(1)

    return Config(event_code, dates, periods, api_key, to_email, from_email)


def config_fingerprint(event_code):
    """Identifies the watched movie and theatre. A change (e.g. a new movie
    URL) discards the old per-date state."""
    basis = json.dumps({"event": event_code, "venue": VENUE_CODE,
                        "region": REGION["code"]}, sort_keys=True)
    return hashlib.sha256(basis.encode()).hexdigest()[:16]


def signal_stop():
    """Tells the workflow (via $GITHUB_OUTPUT) to turn itself off."""
    path = os.getenv("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write("stop=true\n")


# ──────────────────────────────────────────────────────────────────────
# HTTP
# ──────────────────────────────────────────────────────────────────────
def make_session():
    # Retries transient failures. Retry-After is ignored so a long value
    # cannot push the run past the workflow timeout. POST retries are safe
    # because each email carries an Idempotency-Key.
    retry = Retry(
        total=3,
        backoff_factor=2,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset({"GET", "POST"}),
        respect_retry_after_header=False,
        raise_on_status=False,
    )
    session = requests.Session()
    session.mount("https://", HTTPAdapter(max_retries=retry))
    return session


def fetch_bms(session, event_code, date_code):
    """Returns (data, notice): the API's inner `data` dict and BMS's own
    error message, if any ("There are no shows available in this region."
    when the movie is not listed). Raises FetchError on failure."""
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/145.0.0.0 Safari/537.36"
        ),
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": (
            f"https://in.bookmyshow.com/movies/"
            f"{REGION['slug']}/buytickets/{event_code}/"
        ),
        "sec-ch-ua": '"Chromium";v="145", "Not:A-Brand";v="99"',
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": '"macOS"',
        "x-app-code": "WEB",
        "x-region-code": REGION["code"],
        "x-region-slug": REGION["slug"],
        "x-geohash": REGION["geohash"],
        "x-latitude": REGION["lat"],
        "x-longitude": REGION["lon"],
        "x-location-selection": "manual",
        "x-lsid": "",
    }
    params = {
        "eventCode": event_code,
        "dateCode": date_code,
        "isDesktop": "true",
        "regionCode": REGION["code"],
        "xLocationShared": "false",
        "memberId": "", "lsId": "", "subCode": "",
        "lat": REGION["lat"], "lon": REGION["lon"],
    }
    label = date_code or "default date"
    try:
        resp = session.get(API_URL, headers=headers, params=params,
                           timeout=HTTP_TIMEOUT)
    except requests.RequestException as e:
        raise FetchError(f"{label}: request failed ({type(e).__name__})") from e

    if resp.status_code != 200:
        hint = " (BookMyShow may be blocking this IP)" \
            if resp.status_code in (403, 429) else ""
        raise FetchError(f"{label}: HTTP {resp.status_code}{hint}")
    try:
        body = resp.json()
    except ValueError as e:
        raise FetchError(f"{label}: response is not JSON "
                         f"(possibly a bot-check page)") from e
    if not isinstance(body, dict) or not isinstance(body.get("data"), dict):
        raise FetchError(f"{label}: unexpected response shape "
                         f"(the BMS API may have changed)")
    notice = _s(_d(_d(body.get("metadata")).get("error")).get("message"))
    return body["data"], one_line(notice, 200)


# ──────────────────────────────────────────────────────────────────────
# PARSERS
# ──────────────────────────────────────────────────────────────────────
def parse_movie_info(data):
    info = {"name": _s(_d(_d(data.get("header")).get("title")).get("text")),
            "language": ""}
    for w in map(_d, _l(data.get("topStickyWidgets"))):
        if w.get("type") != "horizontal-text-list":
            continue
        for item in map(_d, _l(w.get("data"))):
            for row in map(_d, _l(_d(item.get("leftText")).get("data"))):
                for c in map(_d, _l(row.get("components"))):
                    text = _s(c.get("text"))
                    if "•" in text:
                        info["language"] = text
    sheet = _d(data.get("bottomSheetData"))
    for w in map(_d, _l(_d(sheet.get("format-selector")).get("widgets"))):
        if w.get("type") != "vertical-text-list":
            continue
        for d in map(_d, _l(w.get("data"))):
            if (not info["name"] and d.get("styleId") == "bottomsheet-subtitle"
                    and _s(d.get("text"))):
                info["name"] = _s(d.get("text"))
    return info


def parse_dates(data):
    """Returns {YYYYMMDD: BOOKABLE | AVAILABLE | NOT_OPEN | UNKNOWN} for the
    whole city. BOOKABLE is the date whose shows this response contains."""
    dates = {}
    for w in map(_d, _l(data.get("topStickyWidgets"))):
        if w.get("type") != "horizontal-block-list":
            continue
        for item in map(_d, _l(w.get("data"))):
            dc = _s(item.get("id"))
            if DATE_RE.fullmatch(dc) and len(_l(item.get("data"))) >= 3:
                dates[dc] = DATE_STYLE_MAP.get(_s(item.get("styleId")), "UNKNOWN")
    return dates


def selected_date(data):
    return next((d for d, st in parse_dates(data).items() if st == "BOOKABLE"), "")


def parse_shows(data, fallback_date):
    shows = []
    for w in map(_d, _l(data.get("showtimeWidgets"))):
        if w.get("type") != "groupList":
            continue
        for group in map(_d, _l(w.get("data"))):
            if group.get("type") != "venueGroup":
                continue
            for card in map(_d, _l(group.get("data"))):
                if card.get("type") != "venue-card":
                    continue
                addl = _d(card.get("additionalData"))
                vcode = _s(addl.get("venueCode")).upper()
                vname = _s(addl.get("venueName")) or "Unknown venue"

                for st in map(_d, _l(card.get("showtimes"))):
                    sa = _d(st.get("additionalData"))
                    date_code = _s(sa.get("showDateCode")) or _s(sa.get("dateCode"))
                    if not DATE_RE.fullmatch(date_code):
                        cutoff = _s(sa.get("cutOffDateTime"))
                        date_code = (cutoff[:8] if DATE_RE.match(cutoff)
                                     else fallback_date)

                    show = ShowInfo(
                        venue_code=vcode,
                        venue_name=vname,
                        session_id=_s(sa.get("sessionId")),
                        date_code=date_code,
                        time=_s(st.get("title")),
                        time_code=_s(sa.get("showTimeCode")),
                        screen_attr=(_s(st.get("screenAttr"))
                                     or _s(sa.get("attributes"))),
                    )
                    for cat in map(_d, _l(sa.get("categories"))):
                        show.categories.append(CatInfo(
                            name=_s(cat.get("priceDesc")) or "Seats",
                            price=_s(cat.get("curPrice")) or "?",
                            status=_s(cat.get("availStatus")),
                        ))
                    if not show.categories:
                        # Keep category-less shows so they still count.
                        show.categories.append(CatInfo("Seats", "?", ""))
                    shows.append(show)
    return shows


def show_hhmm(show):
    """Show start as an HHMM int, or None if it cannot be determined."""
    if re.fullmatch(r"\d{3,4}", show.time_code):
        v = int(show.time_code)
        if 0 <= v < 2400 and v % 100 < 60:
            return v
    try:
        t = datetime.strptime(show.time.upper(), "%I:%M %p")
        return t.hour * 100 + t.minute
    except ValueError:
        return None


# ──────────────────────────────────────────────────────────────────────
# FETCH PLAN
# ──────────────────────────────────────────────────────────────────────
def collect(session, cfg):
    """Fetches what is needed for the watched dates and returns a Snapshot.

    The default response already lists every date in the city and whether
    it is open, so only open watched dates are fetched separately. Asking
    the API for a date that is not open returns a different date's shows,
    which is why shows are always kept by their own date code.
    Any fetch failure aborts the run (FetchError)."""
    first, notice = fetch_bms(session, cfg.event_code, "")
    city = parse_dates(first)
    first_date = selected_date(first)

    responses = [first]
    for d in cfg.dates:
        if d != first_date and city.get(d) in ("BOOKABLE", "AVAILABLE"):
            responses.append(fetch_bms(session, cfg.event_code, d)[0])

    watched = set(cfg.dates)
    shows, keys = [], set()
    for data in responses:
        for s in parse_shows(data, selected_date(data)):
            key = (s.venue_code, s.date_code, s.session_id, s.time_code, s.time)
            if s.date_code in watched and key not in keys:
                keys.add(key)
                shows.append(s)

    city_status = {}
    for d in cfg.dates:
        if not city:
            city_status[d] = "NOT_LISTED"
        elif city.get(d) in ("BOOKABLE", "AVAILABLE"):
            city_status[d] = "OPEN"
        else:
            city_status[d] = "NOT_OPEN"

    info = parse_movie_info(first)
    return Snapshot(movie=one_line(info["name"]) or cfg.event_code,
                    language=info["language"], notice=notice,
                    city_status=city_status, shows=shows)


# ──────────────────────────────────────────────────────────────────────
# STATE + CHANGE DETECTION
# ──────────────────────────────────────────────────────────────────────
def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            state = json.load(f)
    except FileNotFoundError:
        return {}
    except (json.JSONDecodeError, UnicodeDecodeError, OSError) as e:
        print(f"  ⚠️  Could not read {STATE_FILE.name} ({type(e).__name__}); "
              f"starting fresh")
        return {}
    return state if isinstance(state, dict) else {}


def save_state(state):
    tmp = STATE_FILE.with_suffix(".json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, ensure_ascii=False, sort_keys=True)
        f.write("\n")
    os.replace(tmp, STATE_FILE)  # atomic: never leaves a half-written file


def build_show_state(shows):
    """One entry per seat category of every show at the theatre. Time
    periods are NOT applied here, so changing them never makes old shows
    look new."""
    state = {}
    for s in shows:
        if s.venue_code != VENUE_CODE:
            continue
        for c in s.categories:
            key = "|".join((s.venue_code, s.date_code, s.session_id,
                            s.time_code, c.name))
            state[key] = {
                "date": s.date_code,
                "time": s.time,
                "hhmm": show_hhmm(s),
                "screen": s.screen_attr,
                "cat": c.name,
                "price": c.price,
                "status": c.status,
            }
    return state


def group_shows(show_state, dates=None):
    """{date: [show]} sorted by start time, where each show is
    {"hhmm", "time", "screen", "cats": [entry, ...]}."""
    grouped = {}
    for s in show_state.values():
        s = _d(s)
        if dates is not None and s.get("date") not in dates:
            continue
        day = grouped.setdefault(s.get("date"), {})
        show = day.setdefault((s.get("hhmm"), s.get("time"), s.get("screen")), {
            "hhmm": s.get("hhmm"), "time": _s(s.get("time")),
            "screen": _s(s.get("screen")), "cats": [],
        })
        show["cats"].append(s)
    return {
        d: sorted(day.values(), key=lambda x: (x["hhmm"] is None, x["hhmm"] or 0))
        for d, day in sorted(grouped.items(), key=lambda kv: _s(kv[0]))
    }


def _show_label(show):
    return show["time"] + (f" [{show['screen']}]" if show["screen"] else "")


def _cats_label(cats, rupee="₹"):
    return ", ".join(f"{c.get('cat')} {rupee}{c.get('price')} "
                     f"({status_label(c.get('status'))[0]})" for c in cats)


def evaluate(old, fingerprint, cfg, new_shows, city_status, now):
    """Compares this run with the previous one.

    Returns (dates_state, seen, events). Per watched date:
      * first check, matching shows   -> open,    "already_open" event
      * first check, no matching show -> waiting
      * waiting, matching shows now   -> open,    "booking_open" event
      * open (before this run)        -> open,    "new_show" / "seats_back"
    """
    same = (old.get("version") == STATE_VERSION
            and old.get("fingerprint") == fingerprint)
    old_dates = _d(old.get("dates")) if same else {}
    old_shows = _d(old.get("shows")) if same else {}
    old_seen = _d(old.get("seen")) if same else {}

    matching = {d: {} for d in cfg.dates}
    for key, s in new_shows.items():
        if s["date"] in matching and in_periods(s["hhmm"], cfg.periods):
            matching[s["date"]][key] = s

    dates_state, events = {}, []
    for d in cfg.dates:
        prev = _d(old_dates.get(d))
        entry = {"status": "waiting", "opened_at": None,
                 "city": city_status.get(d, "NOT_OPEN")}

        if prev.get("status") == "open":
            entry.update(status="open", opened_at=prev.get("opened_at"))
            fresh = {k: s for k, s in matching[d].items() if k not in old_seen}
            for show in group_shows(fresh).get(d, []):
                events.append(Event(
                    "new_show", d, show["hhmm"] or 0,
                    f"🆕 NEW SHOW: {fmt_date(d)} {_show_label(show)} — "
                    f"{_cats_label(show['cats'])}"))
            for key, s in matching[d].items():
                if (key in old_seen and s["status"] != "0"
                        and _d(old_shows.get(key)).get("status") == "0"):
                    label, icon = status_label(s["status"])
                    screen = f" [{s['screen']}]" if s["screen"] else ""
                    events.append(Event(
                        "seats_back", d, s["hhmm"] or 0,
                        f"{icon} SEATS BACK: {fmt_date(d)} {s['time']}{screen}"
                        f" — {s['cat']} is now {label}"))

        elif matching[d]:
            entry.update(status="open", opened_at=now)
            kind = "booking_open" if prev.get("status") == "waiting" \
                else "already_open"
            shows = group_shows(matching[d]).get(d, [])
            title = "🎟️ BOOKING OPEN" if kind == "booking_open" \
                else "✅ ALREADY OPEN"
            events.append(Event(
                kind, d, -1,
                f"{title}: {fmt_date(d)} — {len(shows)} show(s): "
                + ", ".join(_show_label(s) for s in shows)))

        dates_state[d] = entry

    watched = set(cfg.dates)
    seen = {k: v for k, v in old_seen.items() if v in watched}
    seen.update({k: s["date"] for k, s in new_shows.items()})

    order = list(EVENT_KINDS)
    events.sort(key=lambda e: (order.index(e.kind), e.date, e.hhmm, e.text))
    return dates_state, seen, events


def make_subject(movie, events):
    for kind, label in EVENT_KINDS.items():
        days = sorted({e.date for e in events if e.kind == kind})
        if days:
            others = len({e.kind for e in events}) > 1
            return one_line(
                f"{label}: {', '.join(fmt_date(d) for d in days)}"
                f"{' (+ more)' if others else ''} — {movie} at "
                f"Aashirvad Thodupuzha", 200)
    return one_line(f"{movie} at Aashirvad Thodupuzha", 200)


# ──────────────────────────────────────────────────────────────────────
# EMAIL (Resend)
# ──────────────────────────────────────────────────────────────────────
def render_email(movie, events, by_date):
    """by_date: {date: [show]} from group_shows, already period-filtered."""
    now_str = datetime.now(IST).strftime("%d %b %Y, %I:%M %p IST")

    # Plain text
    lines = [f"{movie} at {THEATRE_NAME}", f"Checked at: {now_str}", "",
             "Changes:"]
    lines += [f"  - {e.text}" for e in events]
    lines += ["", "Current shows on open dates:"]
    for dc, day in by_date.items():
        lines.append(f"\n{fmt_date(dc)}")
        for s in day:
            lines.append(f"  {_show_label(s)} - {_cats_label(s['cats'], 'Rs.')}")
    if not by_date:
        lines.append("  (none)")
    lines += ["", "Automated alert from BMS Ticket Notifier."]
    text = "\n".join(lines)

    # HTML (every API-derived value is escaped)
    td = 'style="padding:5px 8px;border-bottom:1px solid #ddd;vertical-align:top;"'
    days_html = ""
    for dc, day in by_date.items():
        rows = "".join(
            f"<tr><td {td}>{escape(_show_label(s))}</td>"
            f"<td {td}>{escape(_cats_label(s['cats'], 'Rs.'))}</td></tr>"
            for s in day
        )
        days_html += (
            f'<p style="margin:14px 0 4px;font-weight:bold;">'
            f'{escape(fmt_date(dc))}</p>'
            f'<table style="width:100%;border-collapse:collapse;font-size:13px;">'
            f"{rows}</table>"
        )
    changes_html = "".join(f'<li style="padding:3px 0;">{escape(e.text)}</li>'
                           for e in events)
    html = f"""<!doctype html>
<html><head><meta charset="utf-8"></head>
<body style="margin:0;padding:24px;font-family:Arial,Helvetica,sans-serif;font-size:14px;color:#333;">
  <h2 style="margin:0 0 4px;font-size:18px;">{escape(movie)}</h2>
  <p style="margin:0 0 4px;">{escape(THEATRE_NAME)}</p>
  <p style="margin:0 0 20px;font-size:13px;color:#666;">{escape(now_str)}</p>
  <h3 style="margin:0 0 8px;font-size:15px;">Changes</h3>
  <ul style="margin:0 0 20px;padding-left:20px;line-height:1.6;">{changes_html}</ul>
  <h3 style="margin:0 0 8px;font-size:15px;">Current shows on open dates</h3>
  {days_html or "<p>(none)</p>"}
  <p style="margin:24px 0 0;font-size:12px;color:#999;">Automated alert from BMS Ticket Notifier.</p>
</body></html>"""
    return text, html


def send_email(session, cfg, subject, text, html):
    try:
        resp = session.post(
            RESEND_URL,
            headers={
                "Authorization": f"Bearer {cfg.api_key}",
                "Content-Type": "application/json",
                # Makes retried POSTs safe: Resend sends at most one email.
                "Idempotency-Key": str(uuid.uuid4()),
            },
            json={"from": cfg.from_email, "to": [cfg.to_email],
                  "subject": subject, "text": text, "html": html},
            timeout=HTTP_TIMEOUT,
        )
    except requests.RequestException as e:
        raise EmailError(f"request failed ({type(e).__name__})") from e
    if resp.status_code not in (200, 201):
        # Only the error type is logged; the body can echo addresses.
        try:
            name = _s(_d(resp.json()).get("name"))
        except ValueError:
            name = ""
        raise EmailError(f"Resend HTTP {resp.status_code}"
                         + (f" ({name})" if name else ""))


# ──────────────────────────────────────────────────────────────────────
# MAIN
# ──────────────────────────────────────────────────────────────────────
def main(argv=None):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--dry-run", action="store_true",
                    help="print changes only; do not email or save state")
    args = ap.parse_args(argv)

    print(f"[{datetime.now(IST):%Y-%m-%d %H:%M:%S} IST] BMS Ticket Checker"
          f" — {THEATRE_NAME}{' (dry run)' if args.dry_run else ''}")
    cfg = load_config(args.dry_run)
    if cfg is None:
        print("  ⏹️  No dates left to watch (BMS_DATES is empty or every date "
              "has passed). Signalling the workflow to stop.")
        signal_stop()
        return 0
    print(f"  Event: {cfg.event_code}  Region: {REGION['code']}  "
          f"Venue: {VENUE_CODE}  Dates: {', '.join(cfg.dates)}  "
          f"Times: {', '.join(cfg.periods) or 'all'}")

    session = make_session()
    try:
        snap = collect(session, cfg)
    except FetchError as e:
        print(f"  ❌ BookMyShow fetch failed: {e}. State not updated.")
        return 1

    print(f"  🎬 {snap.movie}  {snap.language}")
    if snap.notice:
        print(f"  ℹ️  BookMyShow says: {snap.notice}")
    if snap.shows and not any(s.venue_code == VENUE_CODE for s in snap.shows):
        venues = sorted({(s.venue_code, s.venue_name) for s in snap.shows})
        print(f"  ℹ️  No shows at venue {VENUE_CODE} on the watched dates. "
              f"Venues with shows in Thodupuzha:")
        for code, name in venues:
            print(f"       {code}: {name}")

    fingerprint = config_fingerprint(cfg.event_code)
    new_shows = build_show_state(snap.shows)
    dates_state, seen, events = evaluate(load_state(), fingerprint, cfg,
                                         new_shows, snap.city_status,
                                         now_ist_iso())

    if events:
        print(f"\n  ⚡ {len(events)} change(s):")
        for e in events:
            print(f"     {e.text}")
        if args.dry_run:
            print("  (dry run: email not sent)")
        else:
            open_dates = {d for d, st in dates_state.items()
                          if st["status"] == "open"}
            matching = {k: s for k, s in new_shows.items()
                        if in_periods(s["hhmm"], cfg.periods)}
            text, html = render_email(snap.movie, events,
                                      group_shows(matching, open_dates))
            try:
                send_email(session, cfg, make_subject(snap.movie, events),
                           text, html)
            except EmailError as e:
                print(f"  ❌ Email failed: {e}. State not updated, "
                      f"next run will retry.")
                return 1
            print("  ✅ Email sent")
    else:
        print("  ✅ No changes since last check.")

    if args.dry_run:
        print("  (dry run: state not saved)")
    else:
        save_state({
            "version": STATE_VERSION, "fingerprint": fingerprint,
            "event_code": cfg.event_code, "movie": snap.movie,
            "notice": snap.notice, "dates": dates_state,
            "shows": new_shows, "seen": seen,
        })

    print("\n  Watched dates:")
    by_date = group_shows(new_shows)
    for d, st in dates_state.items():
        if st["status"] == "open":
            print(f"    {fmt_date(d)}: open since {st['opened_at']}")
        else:
            print(f"    {fmt_date(d)}: waiting ({CITY_STATUS_TEXT[st['city']]})")
        for s in by_date.get(d, []):
            mark = "" if in_periods(s["hhmm"], cfg.periods) else "  (outside your times)"
            print(f"      {_show_label(s)} — {_cats_label(s['cats'])}{mark}")
    print("\n  Done.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
