"""Which airport a position is at, for landings and takeoffs away from an
account's own field.

data/airports.json is [ident, lat, lon] for about 37,600 airports (heliports
left out), cut down from the website's lib/data/airports.json (OurAirports).
Loaded on first use and bucketed by whole degree, so a lookup only measures
the airports in the 3 x 3 degrees around the position.
"""
import json
import os
import re
from math import asin, cos, radians, sin, sqrt
from typing import Optional

AT_AIRPORT_NM = 3.0
MAX_CHOSEN = 20

_grid = None
_known = set()


def _load():
    global _grid
    if _grid is None:
        grid = {}
        try:
            with open(os.path.join(os.path.dirname(__file__), "data", "airports.json"), encoding="utf-8") as f:
                for ident, lat, lon in json.load(f):
                    grid.setdefault((int(lat // 1), int(lon // 1)), []).append((ident, lat, lon))
                    _known.add(str(ident).upper())
        except Exception:
            grid = {}
        _grid = grid
    return _grid


def _nm(lat1, lon1, lat2, lon2) -> float:
    lat1, lon1, lat2, lon2 = map(radians, (lat1, lon1, lat2, lon2))
    a = sin((lat2 - lat1) / 2) ** 2 + cos(lat1) * cos(lat2) * sin((lon2 - lon1) / 2) ** 2
    return 3440.065 * 2 * asin(sqrt(a))


def is_known(ident) -> bool:
    _load()
    return str(ident or "").strip().upper() in _known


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
