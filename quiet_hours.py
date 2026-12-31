"""Quiet hours: the stretch of each day when an account's alerts are held.

The start and end are wall-clock times in one time zone, the one they were
typed in (airport_configs.timezone). Without one they are the home airport's
local time. The stretch runs from the start up to the end, not including it:
23:00 to 06:00 lets the first alert out at 06:00:00. A start equal to the end
holds nothing: alerts are the product, so an unclear setting never stops them.
"""
import re
from datetime import datetime
from functools import lru_cache
from typing import Optional

import pytz

import airports

_TIME = re.compile(r"([01]?\d|2[0-3]):([0-5]\d)")


@lru_cache(maxsize=1024)
def _known(name: str) -> bool:
    return name in pytz.all_timezones_set


def known(name) -> Optional[str]:
    """`name` if it is a time zone like "America/Chicago", else None."""
    return name if isinstance(name, str) and _known(name) else None


def airport_zone(lat, lon) -> Optional[str]:
    """The time zone at the airport, or None when there is no telling."""
    try:
        return known(airports.timezone_at(lat, lon))
    except Exception:           # a position that is not one must not stop the tracker
        return None


def zone_of(stored, lat, lon) -> str:
    """The zone the start and end are in: as saved, else the airport's, else UTC."""
    return known(stored) or airport_zone(lat, lon) or "UTC"


def _minutes(hhmm) -> Optional[int]:
    m = _TIME.fullmatch(hhmm) if isinstance(hhmm, str) else None
    return int(m[1]) * 60 + int(m[2]) if m else None


def _utcnow() -> datetime:
    return datetime.utcnow()


def is_quiet(quiet: dict, zone, now: datetime = None) -> bool:
    """Whether alerts are held at `now` (UTC). `quiet` is the tracker's
    {'enabled', 'start', 'end'}."""
    if not quiet.get("enabled"):
        return False
    start, end = _minutes(quiet.get("start", "23:00")), _minutes(quiet.get("end", "06:00"))
    if start is None or end is None:
        return False
    local = pytz.utc.localize(now or _utcnow()).astimezone(pytz.timezone(known(zone) or "UTC"))
    at = local.hour * 60 + local.minute
    return start <= at < end if start <= end else at >= start or at < end


def clock(at: Optional[datetime], zone) -> str:
    """A time the tracker stamped (the server's own clock, no zone) as "17:05"
    in `zone`, for the wording of an alert."""
    at = at or datetime.now()
    return (at.astimezone(pytz.timezone(zone)) if known(zone) else at).strftime("%H:%M")


def keep_zone(config, stored, data: dict) -> None:
    """Set the zone to keep when `data` is saved over `config`. Call it before
    `data` is copied onto `config`: it compares the two.

    A start and end that come together bring their zone; without a real one
    they are the airport's local time. Anything else saved leaves the stretch
    where it is, so moving the home airport first writes down the zone the old
    airport gave it (not while quiet hours are off: there is nothing to keep)."""
    zone = known(stored)
    times = ("quiet_hours_start", "quiet_hours_end")
    together = all(k in data for k in times)
    if together and "quiet_hours_timezone" in data:
        zone = known(data["quiet_hours_timezone"])
    elif together and any(data[k] != getattr(config, k) for k in times):
        zone = None
    elif zone is None and config.quiet_hours_enabled:
        here = airport_zone(config.latitude, config.longitude)
        there = airport_zone(str(data.get("latitude", config.latitude)), str(data.get("longitude", config.longitude)))
        if here != there:
            zone = here
    if zone != stored:
        config.timezone = zone
