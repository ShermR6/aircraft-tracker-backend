"""Which airport a position is at, for landings and takeoffs away from an
account's own field.

data/airports.json is [ident, lat, lon, elevation ft, half the longest runway
nm, farthest runway end from the centre nm] for about 37,600 airports
(heliports left out), the last three null where not known. From OurAirports
(public domain), 29 Dec 2026.
data/timezones.json is {time zone: its airports}, worked out from the same
positions with the boundaries of timezone-boundary-builder (ODbL).
Loaded on first use and bucketed by whole degree, so a lookup only measures
the airports in the 3 x 3 degrees around the position.
"""
import json
import os
import re
from functools import lru_cache
from math import asin, atan2, cos, degrees, radians, sin, sqrt
from typing import Optional

AT_AIRPORT_NM = 3.0
MAX_CHOSEN = 20

_grid = None
_known = {}


def _load():
    global _grid
    if _grid is None:
        grid = {}
        try:
            with open(os.path.join(os.path.dirname(__file__), "data", "airports.json"), encoding="utf-8") as f:
                for ident, lat, lon, *more in json.load(f):
                    grid.setdefault((int(lat // 1), int(lon // 1)), []).append((ident, lat, lon))
                    _known[str(ident).upper()] = (lat, lon, *(more + [None] * 3)[:3])
        except Exception:
            grid = {}
        _grid = grid
    return _grid


def _nm(lat1, lon1, lat2, lon2) -> float:
    lat1, lon1, lat2, lon2 = map(radians, (lat1, lon1, lat2, lon2))
    a = sin((lat2 - lat1) / 2) ** 2 + cos(lat1) * cos(lat2) * sin((lon2 - lon1) / 2) ** 2
    return 3440.065 * 2 * asin(sqrt(a))


def _bearing(lat1, lon1, lat2, lon2) -> float:
    lat1, lon1, lat2, lon2 = map(radians, (lat1, lon1, lat2, lon2))
    return degrees(atan2(sin(lon2 - lon1) * cos(lat2),
                         cos(lat1) * sin(lat2) - sin(lat1) * cos(lat2) * cos(lon2 - lon1))) % 360


def is_known(ident) -> bool:
    _load()
    return str(ident or "").strip().upper() in _known


def details(ident) -> Optional[dict]:
    """{ident, lat, lon, elevation_ft, half_nm, reach_nm} of a known airport."""
    _load()
    name = str(ident or "").strip().upper()
    row = _known.get(name)
    return row and dict(zip(("ident", "lat", "lon", "elevation_ft", "half_nm", "reach_nm"), (name, *row)))


def at_field(lat, lon, code=None, within_nm: float = 1.5) -> Optional[dict]:
    """The airport an account's field is: the one it names, if that is where
    its position is, else the closest within `within_nm`. With `named` telling
    which of the two it was."""
    try:
        lat, lon = float(lat), float(lon)
    except (TypeError, ValueError):
        return None
    name = str(code or "").strip().upper()
    for ident in (name, "K" + name) if name else ():
        found = details(ident)
        if found and _nm(lat, lon, found["lat"], found["lon"]) <= AT_AIRPORT_NM:
            return dict(found, named=True)
    found = details(nearest_airport(lat, lon, within_nm))
    return found and dict(found, named=False)


def clean_idents(value) -> list:
    """An account's chosen airports: upper-case idents, no repeats, at most
    MAX_CHOSEN."""
    out = []
    for x in value if isinstance(value, list) else []:
        s = str(x).strip().upper()
        if re.fullmatch(r"[A-Z0-9]{2,8}", s) and s not in out:
            out.append(s)
    return out[:MAX_CHOSEN]


def nearest_airport(lat, lon, within_nm: float = AT_AIRPORT_NM) -> Optional[str]:
    """The ident of the closest airport within `within_nm`, or None."""
    try:
        lat, lon = float(lat), float(lon)
    except (TypeError, ValueError):
        return None
    grid = _load()
    best, best_nm = None, within_nm
    la, lo = int(lat // 1), int(lon // 1)
    for dy in (-1, 0, 1):
        for dx in (-1, 0, 1):
            for ident, alat, alon in grid.get((la + dy, lo + dx), ()):
                d = _nm(lat, lon, alat, alon)
                if d <= best_nm:
                    best, best_nm = ident, d
    return best


@lru_cache(maxsize=1024)
def timezone_at(lat, lon) -> Optional[str]:
    """The time zone of the closest airport within 60 nm, like
    "America/Chicago", or None. The file is read again for a position not
    asked before rather than held in memory: fields hardly ever change."""
    ident = nearest_airport(lat, lon, 60.0)
    if ident is None:
        return None
    try:
        with open(os.path.join(os.path.dirname(__file__), "data", "timezones.json"), encoding="utf-8") as f:
            return next((zone for zone, idents in json.load(f).items() if ident in idents.split(" ")), None)
    except (OSError, ValueError):
        return None


def heading_to_another(lat, lon, track, alt_ft, rate_fpm, home_lat, home_lon, code=None) -> bool:
    """Whether an aircraft is going to an airport other than the one at home:
    low beside it, or coming down on a line to it, and nearer to it than home."""
    if alt_ft is None:
        return False
    to_home = _nm(lat, lon, home_lat, home_lon)
    if to_home > 4.0:
        beside = details(nearest_airport(lat, lon))
        if (beside and beside["elevation_ft"] is not None and (beside["half_nm"] or 0) >= 0.25
                and alt_ft - beside["elevation_ft"] <= 1200
                and _nm(beside["lat"], beside["lon"], home_lat, home_lon) >= 2.5):
            return True
    if track is None or rate_fpm is None or rate_fpm > -200 or not 3.0 < to_home <= 25.0:
        return False
    home = at_field(home_lat, home_lon, code) or {}
    runway = max(0.35, 0.6 * (home.get("half_nm") or 0.5))      # one its size, not a strip on the way
    grid, la, lo = _load(), int(lat // 1), int(lon // 1)
    for dy in (-1, 0, 1):
        for dx in (-1, 0, 1):
            for ident, alat, alon in grid.get((la + dy, lo + dx), ()):
                if abs(alat - lat) > to_home / 60:
                    continue
                there = details(ident)
                if (there["half_nm"] or 0) < runway or there["elevation_ft"] is None:
                    continue
                nm = _nm(lat, lon, alat, alon)
                if not 1.0 < nm < to_home - 1 or _nm(alat, alon, home_lat, home_lon) < 3:
                    continue
                height = alt_ft - there["elevation_ft"]
                off = abs((track - _bearing(lat, lon, alat, alon) + 180) % 360 - 180)
                if off <= 12 and 150 * nm <= height <= 400 * nm + 300:
                    return True
    return False
