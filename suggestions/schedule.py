"""Cron expressions, processing windows and schedule normalization (stdlib only).

The plugin owns its schedule: a five-field cron expression, an optional daily
time window (which may cross midnight) and the rules that turn them into
triggers. Everything is evaluated in the workspace timezone from Securo.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

DEFAULT_SCHEDULE = {
    "enabled": True,
    "cron": "0 2 * * *",
    "window_enabled": False,
    "window_start": "22:00",
    "window_end": "06:00",
}
SCHEDULE_KEYS = ("enabled", "cron", "window_enabled", "window_start", "window_end")
CRON_MAX_LENGTH = 120
TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")

MONTH_NAMES = {
    "JAN": 1, "FEB": 2, "MAR": 3, "APR": 4, "MAY": 5, "JUN": 6,
    "JUL": 7, "AUG": 8, "SEP": 9, "OCT": 10, "NOV": 11, "DEC": 12,
}
WEEKDAY_NAMES = {"SUN": 0, "MON": 1, "TUE": 2, "WED": 3, "THU": 4, "FRI": 5, "SAT": 6}

#: Days searched for a cron occurrence (covers a leap day across a skipped
#: century leap year, where the gap between two 29 February dates is 8 years).
MAX_SEARCH_DAYS = 366 * 10
#: Occurrences examined while looking for one inside a window.
MAX_WINDOW_SCAN = 10000
#: Horizon for a cron + window combination; a trigger further out than this is
#: treated as never.
MAX_WINDOW_SCAN_HORIZON = timedelta(days=366 * 5)


def get_zone(name) -> timezone | ZoneInfo:
    if isinstance(name, str) and name:
        try:
            return ZoneInfo(name)
        except Exception:  # noqa: BLE001 - missing tzdata or an unknown zone: UTC is safe
            pass
    return timezone.utc


def iso_z(moment: datetime | None) -> str | None:
    if moment is None:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(value) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


# --- cron parser ---------------------------------------------------------------


def _parse_token(token: str, low: int, high: int, names: dict[str, int] | None) -> int:
    text = token.strip().upper()
    if names and text in names:
        return names[text]
    if not re.fullmatch(r"\d+", text):
        raise ValueError(f"invalid cron value: {token!r}")
    number = int(text)
    if number < low or number > high:
        raise ValueError(f"cron value out of range: {token!r}")
    return number


def _parse_field(text: str, low: int, high: int, names: dict[str, int] | None = None,
                 *, weekday: bool = False) -> tuple[int, ...]:
    if not text:
        raise ValueError("empty cron field")
    values: set[int] = set()
    max_value = 7 if weekday else high
    for part in text.split(","):
        if not part:
            raise ValueError("empty cron list item")
        if "/" in part:
            base, step_text = part.split("/", 1)
            if not re.fullmatch(r"\d+", step_text):
                raise ValueError(f"invalid cron step: {part!r}")
            step = int(step_text)
            if step < 1:
                raise ValueError(f"invalid cron step: {part!r}")
        else:
            base, step = part, 1
        if base == "*":
            start, end = low, max_value
        elif "-" in base:
            left, right = base.split("-", 1)
            start = _parse_token(left, low, max_value, names)
            end = _parse_token(right, low, max_value, names)
            if end < start:
                raise ValueError(f"invalid cron range: {part!r}")
        else:
            start = _parse_token(base, low, max_value, names)
            end = max_value if step != 1 else start
        for number in range(start, end + 1, step):
            if weekday and number == 7:
                number = 0
            if number < low or number > high:
                raise ValueError(f"cron value out of range: {part!r}")
            values.add(number)
    if not values:
        raise ValueError("empty cron field")
    return tuple(sorted(values))


@dataclass(frozen=True)
class Cron:
    minutes: tuple[int, ...]
    hours: tuple[int, ...]
    days: tuple[int, ...]
    months: tuple[int, ...]
    weekdays: tuple[int, ...]
    dom_any: bool
    dow_any: bool

    def day_matches(self, day: date) -> bool:
        if day.month not in self.months:
            return False
        dom_ok = day.day in self.days
        dow_ok = ((day.weekday() + 1) % 7) in self.weekdays
        if self.dom_any and self.dow_any:
            return True
        if self.dom_any:
            return dow_ok
        if self.dow_any:
            return dom_ok
        return dom_ok or dow_ok

    def matches(self, local_dt: datetime) -> bool:
        return (
            local_dt.minute in self.minutes
            and local_dt.hour in self.hours
            and self.day_matches(local_dt.date())
        )

    def next_after(self, after_utc: datetime, tz) -> datetime | None:
        """The first occurrence strictly after `after_utc` (UTC), or None."""
        local = after_utc.astimezone(tz)
        first_day = local.date()
        for offset in range(MAX_SEARCH_DAYS):
            day = first_day + timedelta(days=offset)
            if not self.day_matches(day):
                continue
            for hour in self.hours:
                for minute in self.minutes:
                    candidate = _cron_utc(day, hour, minute, tz)
                    if candidate is not None and candidate > after_utc:
                        return candidate
        return None

    def latest_on_or_before(self, now_utc: datetime, tz) -> datetime | None:
        """The last occurrence at or before `now_utc` (UTC), or None."""
        local = now_utc.astimezone(tz)
        first_day = local.date()
        for offset in range(MAX_SEARCH_DAYS):
            day = first_day - timedelta(days=offset)
            if not self.day_matches(day):
                continue
            for hour in reversed(self.hours):
                for minute in reversed(self.minutes):
                    candidate = _cron_utc(day, hour, minute, tz)
                    if candidate is not None and candidate <= now_utc:
                        return candidate
        return None


def _cron_utc(day: date, hour: int, minute: int, tz) -> datetime | None:
    """UTC instant of a local wall time; None when spring-forward skips it.

    Ambiguous fall-back times fire once, at their first occurrence (`fold=0`).
    """
    naive = datetime.combine(day, time(hour, minute))
    aware = naive.replace(tzinfo=tz, fold=0)
    utc = aware.astimezone(timezone.utc)
    if utc.astimezone(tz).replace(tzinfo=None) != naive:
        return None
    return utc


def parse_cron(text) -> Cron:
    if not isinstance(text, str):
        raise ValueError("a cron expression must be text")
    expression = " ".join(text.split())
    if not expression:
        raise ValueError("a cron expression is empty")
    if expression.startswith("@"):
        raise ValueError("cron macros are not supported")
    if len(expression) > CRON_MAX_LENGTH:
        raise ValueError("a cron expression holds at most 120 characters")
    parts = expression.split(" ")
    if len(parts) != 5:
        raise ValueError("a cron expression has five fields: minute hour day month weekday")
    minute, hour, dom, month, dow = parts
    return Cron(
        minutes=_parse_field(minute, 0, 59),
        hours=_parse_field(hour, 0, 23),
        days=_parse_field(dom, 1, 31),
        months=_parse_field(month, 1, 12, MONTH_NAMES),
        weekdays=_parse_field(dow, 0, 6, WEEKDAY_NAMES, weekday=True),
        dom_any=dom == "*",
        dow_any=dow == "*",
    )


# --- windows --------------------------------------------------------------------


def parse_hhmm(value) -> tuple[int, int]:
    if not isinstance(value, str) or not TIME_RE.fullmatch(value.strip()):
        raise ValueError("a time must look like HH:MM")
    hour, minute = value.strip().split(":")
    return int(hour), int(minute)


def _hhmm_minutes(value) -> int:
    hour, minute = parse_hhmm(value)
    return hour * 60 + minute


def window_contains(local_dt: datetime, start: str, end: str) -> bool:
    """Whether the local wall time is inside [start, end); overnight when end <= start."""
    start_min = _hhmm_minutes(start)
    end_min = _hhmm_minutes(end)
    if start_min == end_min:
        return False
    current = local_dt.hour * 60 + local_dt.minute
    if start_min < end_min:
        return start_min <= current < end_min
    return current >= start_min or current < end_min


def _wall_to_utc(day: date, hour: int, minute: int, tz) -> datetime:
    return datetime.combine(day, time(hour, minute)).replace(tzinfo=tz, fold=0).astimezone(timezone.utc)


def window_opening_utc(local_dt: datetime, tz, start: str, end: str) -> datetime | None:
    """The opening instant of the window open at `local_dt`, or None when closed."""
    if not window_contains(local_dt, start, end):
        return None
    start_min = _hhmm_minutes(start)
    end_min = _hhmm_minutes(end)
    current = local_dt.hour * 60 + local_dt.minute
    day = local_dt.date()
    if start_min > end_min and current < end_min:
        day = day - timedelta(days=1)  # after midnight: the window opened yesterday
    return _wall_to_utc(day, start_min // 60, start_min % 60, tz)


def next_window_open(after_utc: datetime, tz, start: str, end: str) -> datetime | None:
    """The first window opening strictly after `after_utc`."""
    start_min = _hhmm_minutes(start)
    local = after_utc.astimezone(tz)
    for offset in range(0, 9):
        day = local.date() + timedelta(days=offset)
        candidate = _wall_to_utc(day, start_min // 60, start_min % 60, tz)
        if candidate > after_utc:
            return candidate
    return None


def occurrence_in_window(moment_utc: datetime, tz, start: str, end: str) -> bool:
    return window_contains(moment_utc.astimezone(tz), start, end)


def next_cron_in_window(cron: Cron, after_utc: datetime, tz, start: str, end: str) -> datetime | None:
    cursor = after_utc
    horizon = after_utc + MAX_WINDOW_SCAN_HORIZON
    for _ in range(MAX_WINDOW_SCAN):
        nxt = cron.next_after(cursor, tz)
        if nxt is None or nxt > horizon:
            return None
        if occurrence_in_window(nxt, tz, start, end):
            return nxt
        cursor = nxt
    return None


# --- schedule document ----------------------------------------------------------


def _bool(value, default: bool) -> bool:
    return value if isinstance(value, bool) else default


def normalize_schedule(raw) -> dict:
    if not isinstance(raw, dict):
        raw = {}
    if "cron" in raw:
        cron = raw.get("cron")
        cron = " ".join(cron.split())[:CRON_MAX_LENGTH] if isinstance(cron, str) else ""
    else:
        cron = DEFAULT_SCHEDULE["cron"]
    start = raw.get("window_start")
    end = raw.get("window_end")
    return {
        "enabled": _bool(raw.get("enabled"), DEFAULT_SCHEDULE["enabled"]),
        "cron": cron,
        "window_enabled": _bool(raw.get("window_enabled"), DEFAULT_SCHEDULE["window_enabled"]),
        "window_start": start.strip() if isinstance(start, str) else (
            DEFAULT_SCHEDULE["window_start"] if "window_start" not in raw else ""
        ),
        "window_end": end.strip() if isinstance(end, str) else (
            DEFAULT_SCHEDULE["window_end"] if "window_end" not in raw else ""
        ),
    }


def validate_schedule(schedule: dict) -> str | None:
    """The first problem code, or None when the schedule can be saved/run."""
    if not schedule.get("cron") and not schedule.get("window_enabled"):
        if schedule.get("enabled", True):
            return "needs_trigger"
        return None
    if schedule.get("cron"):
        try:
            parse_cron(schedule["cron"])
        except ValueError:
            return "invalid_cron"
    if schedule.get("window_enabled"):
        try:
            start = parse_hhmm(schedule.get("window_start"))
            end = parse_hhmm(schedule.get("window_end"))
        except ValueError:
            return "invalid_window"
        if start == end:
            return "invalid_window"
    return None


def schedule_fingerprint(schedule: dict) -> str:
    normalized = normalize_schedule(schedule)
    payload = json.dumps({key: normalized[key] for key in SCHEDULE_KEYS}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


def _local_label(moment_utc: datetime, tz) -> str:
    return moment_utc.astimezone(tz).strftime("%Y-%m-%d %H:%M")


def next_runs(schedule: dict, timezone_name: str, now_utc: datetime, count: int = 3) -> list[dict]:
    """The next `count` automatic triggers for a valid, enabled schedule."""
    if not schedule.get("enabled", True) or validate_schedule(schedule):
        return []
    tz = get_zone(timezone_name)
    cron_text = schedule.get("cron") or ""
    window_enabled = bool(schedule.get("window_enabled"))
    start = schedule.get("window_start") or ""
    end = schedule.get("window_end") or ""
    runs: list[dict] = []
    if cron_text:
        cron = parse_cron(cron_text)
        cursor = now_utc
        for _ in range(count):
            if window_enabled:
                nxt = next_cron_in_window(cron, cursor, tz, start, end)
            else:
                nxt = cron.next_after(cursor, tz)
            if nxt is None:
                break
            runs.append({"at": iso_z(nxt), "kind": "cron", "local": _local_label(nxt, tz)})
            cursor = nxt
    elif window_enabled:
        cursor = now_utc
        remaining = count
        if window_contains(now_utc.astimezone(tz), start, end):
            runs.append({"at": iso_z(now_utc), "kind": "window", "local": _local_label(now_utc, tz)})
            remaining -= 1
        for _ in range(max(0, remaining)):
            nxt = next_window_open(cursor, tz, start, end)
            if nxt is None:
                break
            runs.append({"at": iso_z(nxt), "kind": "window", "local": _local_label(nxt, tz)})
            cursor = nxt
    return runs
