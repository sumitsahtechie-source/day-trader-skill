"""IST timezone, NSE equity session calendar, holidays, and 1-hour candle grid."""

import datetime
import re

IST_OFFSET = datetime.timedelta(hours=5, minutes=30)
IST = datetime.timezone(IST_OFFSET, name="IST")
UTC = datetime.timezone.utc

NSE_OPEN = datetime.time(9, 15)
NSE_CLOSE = datetime.time(15, 30)

# Completed 1-hour candle start times on NSE (each runs 60 minutes).
# Note: 15:15-15:30 is a 15-minute closing slice, not a full 1-hour candle.
CANDLE_START_TIMES = (
    datetime.time(9, 15),
    datetime.time(10, 15),
    datetime.time(11, 15),
    datetime.time(12, 15),
    datetime.time(13, 15),
    datetime.time(14, 15),
)

# Hourly scan times after each completed 1-hour NSE candle closes (+ grace delay):
# 09:15-10:15 -> 10:15, 10:15-11:15 -> 11:15, ..., 14:15-15:15 -> 15:15 IST.
SCAN_SCHEDULE_TIMES = (
    datetime.time(10, 15),
    datetime.time(11, 15),
    datetime.time(12, 15),
    datetime.time(13, 15),
    datetime.time(14, 15),
    datetime.time(15, 15),
)

CALENDAR_YEARS = (2026, 2027)

# Official NSE equity segment holidays (2026 confirmed; 2027 projected).
NSE_HOLIDAYS = {
    # 2026
    "2026-01-15": "Municipal Corporation Election - Maharashtra",
    "2026-01-26": "Republic Day",
    "2026-03-03": "Holi",
    "2026-03-26": "Shri Ram Navami",
    "2026-03-31": "Shri Mahavir Jayanti",
    "2026-04-03": "Good Friday",
    "2026-04-14": "Dr. Baba Saheb Ambedkar Jayanti",
    "2026-05-01": "Maharashtra Day",
    "2026-05-28": "Bakri Id",
    "2026-06-26": "Muharram",
    "2026-09-14": "Ganesh Chaturthi",
    "2026-10-02": "Mahatma Gandhi Jayanti",
    "2026-10-20": "Dussehra",
    "2026-11-10": "Diwali-Balipratipada",
    "2026-11-24": "Prakash Gurpurb Sri Guru Nanak Dev",
    "2026-12-25": "Christmas",
    # 2027
    "2027-01-26": "Republic Day",
    "2027-03-10": "Id-ul-Fitr (Ramzan Id)",
    "2027-03-23": "Holi",
    "2027-03-26": "Good Friday",
    "2027-04-14": "Dr. Baba Saheb Ambedkar Jayanti",
    "2027-04-15": "Shri Ram Navami",
    "2027-04-19": "Shri Mahavir Jayanti",
    "2027-05-17": "Bakri Id (Eid al-Adha)",
    "2027-06-15": "Muharram",
    "2027-10-29": "Diwali (Laxmi Pujan)",
    "2027-11-01": "Diwali-Balipratipada",
}

HHMM_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


class CalendarError(Exception):
    """Raised when an invalid IST timestamp or time string is supplied."""


def utc_now():
    """Current UTC time as an aware datetime (microseconds stripped)."""
    return datetime.datetime.now(UTC).replace(microsecond=0)


def ensure_utc(dt):
    """Normalize naive (assumed UTC) or aware datetime to aware UTC."""
    if dt is None:
        return utc_now()
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def to_ist(dt):
    """Convert any UTC/aware datetime (naive assumed UTC) to IST aware datetime."""
    return ensure_utc(dt).astimezone(IST)


def ist_to_utc(local_dt):
    """Convert naive or aware IST datetime to aware UTC datetime."""
    if local_dt.tzinfo is None:
        local_dt = local_dt.replace(tzinfo=IST)
    return local_dt.astimezone(UTC)


def parse_now(text=None):
    """Parse an ISO timestamp string to aware UTC. Naive strings are interpreted as IST."""
    if not text:
        return utc_now()
    cleaned = str(text).strip().replace("Z", "+00:00")
    try:
        dt = datetime.datetime.fromisoformat(cleaned)
    except ValueError:
        raise CalendarError(
            "Invalid timestamp %r; expected ISO format like '2026-12-07 10:15' (IST) or '...Z' (UTC)" % text
        )
    if dt.tzinfo is None:
        return ist_to_utc(dt)
    return dt.astimezone(UTC)


def ist_iso(dt):
    """Format a datetime as an ISO-8601 IST string (e.g. 2026-12-07T10:15:00+05:30)."""
    return to_ist(dt).replace(microsecond=0).isoformat()


def ist_date_str(dt):
    """Return YYYY-MM-DD in IST."""
    return to_ist(dt).date().isoformat()


def parse_hhmm(value, key="time"):
    """Parse HH:MM string into datetime.time."""
    if value in (None, "", False):
        return None
    m = HHMM_RE.match(str(value).strip())
    if not m:
        raise CalendarError("%s must be HH:MM in IST, got %r" % (key, value))
    return datetime.time(int(m.group(1)), int(m.group(2)))


def calendar_known(d):
    """True if NSE exchange holiday calendar covers date d's year."""
    if isinstance(d, datetime.datetime):
        d = to_ist(d).date()
    return d.year in CALENDAR_YEARS


def is_trading_day(d, extra_holidays=None):
    """Return (bool, reason) for whether date d is an NSE equity trading day."""
    if isinstance(d, datetime.datetime):
        d = to_ist(d).date()
    if d.weekday() >= 5:
        return False, "weekend (%s)" % d.strftime("%A")
    key = d.isoformat()
    holidays = dict(NSE_HOLIDAYS)
    if extra_holidays:
        for k, v in extra_holidays.items():
            holidays[str(k)] = str(v)
    if key in holidays:
        return False, "NSE holiday: %s" % holidays[key]
    return True, "NSE trading day"


def is_market_open(now_utc=None, extra_holidays=None):
    """Return (bool, reason) for whether NSE cash equity market is open at now_utc."""
    ist_dt = to_ist(ensure_utc(now_utc))
    ok, why = is_trading_day(ist_dt.date(), extra_holidays=extra_holidays)
    if not ok:
        return False, "NSE closed (%s)" % why
    t = ist_dt.time().replace(second=0, microsecond=0)
    if t < NSE_OPEN:
        return False, "NSE pre-open (%s IST; opens at 09:15 IST)" % ist_dt.strftime("%H:%M")
    if ist_dt.time() >= NSE_CLOSE:
        return False, "NSE post-close (%s IST; closed at 15:30 IST)" % ist_dt.strftime("%H:%M")
    return True, "NSE open (%s IST)" % ist_dt.strftime("%H:%M")


def session_bounds_utc(d):
    """Return (open_utc, close_utc) for date d in NSE IST hours."""
    open_ist = datetime.datetime.combine(d, NSE_OPEN).replace(tzinfo=IST)
    close_ist = datetime.datetime.combine(d, NSE_CLOSE).replace(tzinfo=IST)
    return open_ist.astimezone(UTC), close_ist.astimezone(UTC)


def is_valid_1h_candle_start(candle_start_utc, extra_holidays=None):
    """True only if timestamp starts a valid full 1-hour NSE equity candle."""
    ist_dt = to_ist(ensure_utc(candle_start_utc))
    ok, _ = is_trading_day(ist_dt.date(), extra_holidays=extra_holidays)
    if not ok:
        return False
    t = ist_dt.time().replace(microsecond=0)
    return t in CANDLE_START_TIMES


def is_candle_completed(candle_start_utc, now_utc=None, interval_seconds=3600):
    """True only if the 1-hour candle starting at candle_start_utc has fully closed."""
    start = ensure_utc(candle_start_utc)
    now = ensure_utc(now_utc)
    return (start + datetime.timedelta(seconds=interval_seconds)) <= now


def _slot_trigger_dt(d, t, grace_seconds=0):
    """Scheduled scan timestamp in IST after a completed 1-hour candle closes plus grace_seconds."""
    base = datetime.datetime.combine(d, t).replace(tzinfo=IST)
    if grace_seconds and float(grace_seconds) > 0:
        return base + datetime.timedelta(seconds=float(grace_seconds))
    return base


def current_due_scan_slot(now_utc=None, extra_holidays=None, grace_seconds=0):
    """Return the latest scheduled scan slot (IST datetime) <= now_ist if market is open, else None."""
    ist_dt = to_ist(ensure_utc(now_utc))
    open_now, _ = is_market_open(ensure_utc(now_utc), extra_holidays=extra_holidays)
    if not open_now:
        return None
    due = None
    for t in SCAN_SCHEDULE_TIMES:
        trigger = _slot_trigger_dt(ist_dt.date(), t, grace_seconds=grace_seconds)
        if trigger <= ist_dt:
            due = datetime.datetime.combine(ist_dt.date(), t).replace(tzinfo=IST)
    return due


def next_scan_time_ist(now_utc=None, extra_holidays=None, grace_seconds=0):
    """Return the next scheduled completed-candle scan datetime in IST (10:15..15:15 IST + grace)."""
    ist_dt = to_ist(ensure_utc(now_utc))
    d = ist_dt.date()
    ok, _ = is_trading_day(d, extra_holidays=extra_holidays)
    if ok:
        for t in SCAN_SCHEDULE_TIMES:
            candidate = _slot_trigger_dt(d, t, grace_seconds=grace_seconds)
            if candidate > ist_dt:
                return candidate
    for offset in range(1, 30):
        nd = d + datetime.timedelta(days=offset)
        ok, _ = is_trading_day(nd, extra_holidays=extra_holidays)
        if ok:
            return _slot_trigger_dt(nd, SCAN_SCHEDULE_TIMES[0], grace_seconds=grace_seconds)
    return _slot_trigger_dt(d + datetime.timedelta(days=1), SCAN_SCHEDULE_TIMES[0], grace_seconds=grace_seconds)


def next_market_open_ist(now_utc=None, extra_holidays=None):
    """Return the next NSE 09:15 IST open datetime (or current session open if before 09:15 today)."""
    ist_dt = to_ist(ensure_utc(now_utc))
    d = ist_dt.date()
    ok, _ = is_trading_day(d, extra_holidays=extra_holidays)
    if ok and ist_dt.time() < NSE_OPEN:
        return datetime.datetime.combine(d, NSE_OPEN).replace(tzinfo=IST)
    for offset in range(1, 30):
        nd = d + datetime.timedelta(days=offset)
        ok, _ = is_trading_day(nd, extra_holidays=extra_holidays)
        if ok:
            return datetime.datetime.combine(nd, NSE_OPEN).replace(tzinfo=IST)
    return datetime.datetime.combine(d + datetime.timedelta(days=1), NSE_OPEN).replace(tzinfo=IST)
