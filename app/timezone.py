"""Application timezone helpers for consistent date and timestamp handling."""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from flask import current_app, has_app_context

_FIXED_TZ_MAP: dict[str, timezone] = {
    "UTC": timezone.utc,
    "ASIA/KATHMANDU": timezone(timedelta(hours=5, minutes=45)),
    "ASIA/KOLKATA": timezone(timedelta(hours=5, minutes=30)),
    "ASIA/CALCUTTA": timezone(timedelta(hours=5, minutes=30)),
}
_OFFSET_RE = re.compile(r"^([+-])(\d{2}):?(\d{2})$")


def get_app_timezone() -> tzinfo:
    """Resolve the configured application timezone safely across OS environments."""
    tz_name = "Asia/Kathmandu"
    if has_app_context():
        tz_name = str(current_app.config.get("APP_TIMEZONE") or "Asia/Kathmandu").strip()

    if not tz_name:
        return datetime.now().astimezone().tzinfo or timezone.utc

    try:
        return ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError):
        upper = tz_name.upper()
        if upper in _FIXED_TZ_MAP:
            return _FIXED_TZ_MAP[upper]
        match = _OFFSET_RE.match(tz_name)
        if match:
            sign = 1 if match.group(1) == "+" else -1
            hrs = int(match.group(2))
            mins = int(match.group(3))
            if hrs <= 23 and mins <= 59:
                return timezone(sign * timedelta(hours=hrs, minutes=mins))
        return datetime.now().astimezone().tzinfo or timezone.utc


def get_app_now() -> datetime:
    """Return timezone-naive current datetime in the application's configured timezone."""
    return datetime.now(get_app_timezone()).replace(tzinfo=None)


def get_app_today() -> date:
    """Return current calendar date in the application's configured timezone."""
    return get_app_now().date()
