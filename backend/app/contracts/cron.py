"""Zero-dependency 5-field cron parser and timezone-aware matcher."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_MONTH_NAMES = {
    "JAN": 1, "FEB": 2, "MAR": 3, "APR": 4, "MAY": 5, "JUN": 6,
    "JUL": 7, "AUG": 8, "SEP": 9, "OCT": 10, "NOV": 11, "DEC": 12,
}
_DOW_NAMES = {
    "SUN": 0, "MON": 1, "TUE": 2, "WED": 3, "THU": 4, "FRI": 5, "SAT": 6,
}


@dataclass(frozen=True)
class CronSchedule:
    minutes: frozenset[int]
    hours: frozenset[int]
    days_of_month: frozenset[int]
    months: frozenset[int]
    days_of_week: frozenset[int]
    dom_wildcard: bool
    dow_wildcard: bool


def validate_timezone(tz_name: str) -> ZoneInfo:
    if not isinstance(tz_name, str) or not tz_name.strip():
        raise ValueError("timezone must be a non-empty IANA timezone name")
    try:
        return ZoneInfo(tz_name.strip())
    except (ZoneInfoNotFoundError, KeyError, ValueError) as exc:
        raise ValueError(f"unknown timezone '{tz_name}'") from exc


def _parse_atom(token: str, min_val: int, max_val: int, names: dict[str, int] | None, wrap_seven: bool) -> int:
    upper = token.strip().upper()
    if names and upper in names:
        value = names[upper]
    else:
        if not upper.isdigit():
            raise ValueError(f"invalid cron token '{token}'")
        value = int(upper)
    if value < min_val or value > max_val:
        raise ValueError(f"cron value {value} out of range {min_val}..{max_val}")
    if wrap_seven and value == 7:
        return 0
    return value


def _parse_field(
    field_expr: str,
    min_val: int,
    max_val: int,
    names: dict[str, int] | None = None,
    *,
    wrap_seven: bool = False,
) -> tuple[frozenset[int], bool]:
    expr = field_expr.strip()
    if expr == "*":
        end = 6 if wrap_seven else max_val
        return frozenset(range(min_val, end + 1)), True

    values: set[int] = set()
    for part in expr.split(","):
        part = part.strip()
        if not part:
            raise ValueError(f"empty element in cron field '{field_expr}'")
        if "/" in part:
            pieces = part.split("/")
            if len(pieces) != 2 or not pieces[1].isdigit():
                raise ValueError(f"invalid step in cron field '{part}'")
            step = int(pieces[1])
            if step <= 0:
                raise ValueError(f"cron step must be positive in '{part}'")
            base = pieces[0].strip()
        else:
            step = 1
            base = part

        if base == "*":
            end = 6 if wrap_seven else max_val
            values.update(range(min_val, end + 1, step))
        elif "-" in base:
            bounds = base.split("-")
            if len(bounds) != 2:
                raise ValueError(f"invalid range in cron field '{part}'")
            start = _parse_atom(bounds[0], min_val, max_val, names, wrap_seven=False)
            stop = _parse_atom(bounds[1], min_val, max_val, names, wrap_seven=False)
            if start > stop:
                raise ValueError(f"range start > end in cron field '{part}'")
            for v in range(start, stop + 1, step):
                values.add(0 if (wrap_seven and v == 7) else v)
        else:
            if "/" in part:
                start = _parse_atom(base, min_val, max_val, names, wrap_seven=False)
                end = 6 if wrap_seven else max_val
                for v in range(start, end + 1, step):
                    values.add(0 if (wrap_seven and v == 7) else v)
            else:
                values.add(_parse_atom(base, min_val, max_val, names, wrap_seven=wrap_seven))

    if not values:
        raise ValueError(f"cron field '{field_expr}' matched no values")
    return frozenset(values), False


def parse_cron(expr: str) -> CronSchedule:
    if not isinstance(expr, str):
        raise ValueError("cron expression must be a string")
    parts = expr.strip().split()
    if len(parts) != 5:
        raise ValueError("cron expression must have exactly 5 fields: minute hour day month weekday")
    minutes, _ = _parse_field(parts[0], 0, 59)
    hours, _ = _parse_field(parts[1], 0, 23)
    dom, dom_wild = _parse_field(parts[2], 1, 31)
    months, _ = _parse_field(parts[3], 1, 12, _MONTH_NAMES)
    dow, dow_wild = _parse_field(parts[4], 0, 7, _DOW_NAMES, wrap_seven=True)
    return CronSchedule(
        minutes=minutes,
        hours=hours,
        days_of_month=dom,
        months=months,
        days_of_week=dow,
        dom_wildcard=dom_wild,
        dow_wildcard=dow_wild,
    )


def cron_matches(expr: str, dt: datetime) -> bool:
    schedule = parse_cron(expr)
    if dt.minute not in schedule.minutes:
        return False
    if dt.hour not in schedule.hours:
        return False
    if dt.month not in schedule.months:
        return False
    # Python weekday(): Monday=0..Sunday=6; cron: Sunday=0, Monday=1..Saturday=6
    cron_dow = (dt.weekday() + 1) % 7
    dom_match = dt.day in schedule.days_of_month
    dow_match = cron_dow in schedule.days_of_week
    if not schedule.dom_wildcard and not schedule.dow_wildcard:
        return dom_match or dow_match
    return dom_match and dow_match


def due_slot(expr: str, tz_name: str, now: datetime | None = None) -> datetime | None:
    """Return the UTC minute-slot timestamp if `expr` matches `now` in `tz_name`, else None."""
    tz = validate_timezone(tz_name)
    utc_now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    utc_slot = utc_now.replace(second=0, microsecond=0)
    local_slot = utc_slot.astimezone(tz)
    if not cron_matches(expr, local_slot):
        return None
    return utc_slot
