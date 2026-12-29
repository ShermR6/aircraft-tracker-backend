"""Air pressure at each account's field, to turn a transponder's altitude into
a real height.

Aircraft report altitude against a standard 1013.25 hPa. On a high-pressure
day they read low and on a low-pressure day high, about 27 ft per hPa: at
KDTO, from 444 ft low to 405 ft high within the two weeks to 29 Dec 2026.

Source: METARs from aviationweather.gov (US government, no key), the nearest
station to the field, asked at most every REFRESH_SECONDS per field. Without a
recent report correction_ft() is None and heights are used as reported.
"""
import time
from math import asin, cos, radians, sin, sqrt
from typing import Dict, Optional, Tuple

import aiohttp

URL = "https://aviationweather.gov/api/data/metar"
REFRESH_SECONDS = 15 * 60
MAX_AGE_SECONDS = 3 * 60 * 60
MAX_STATION_NM = 45.0
STANDARD_HPA = 1013.25
FT_PER_HPA = 27.3

AT_FIELD_NM = 3.0
FT_PER_M = 3.28084

# field -> (hPa, time observed, elevation in ft of a station at the field or None)
_reports: Dict[tuple, Tuple[float, float, Optional[float]]] = {}
_asked: Dict[tuple, float] = {}


def _key(lat, lon) -> tuple:
    return round(float(lat), 1), round(float(lon), 1)


def _nm(lat1, lon1, lat2, lon2) -> float:
    lat1, lon1, lat2, lon2 = map(radians, (lat1, lon1, lat2, lon2))
    a = sin((lat2 - lat1) / 2) ** 2 + cos(lat1) * cos(lat2) * sin((lon2 - lon1) / 2) ** 2
    return 3440.065 * 2 * asin(sqrt(a))


def correction_ft(lat, lon) -> Optional[float]:
    """Feet to add to a reported altitude near this field, or None if unknown."""
    try:
        hpa, at, _ = _reports[_key(lat, lon)]
    except (KeyError, TypeError, ValueError):
        return None
    if time.time() - at > MAX_AGE_SECONDS:
        return None
    return (hpa - STANDARD_HPA) * FT_PER_HPA


def elevation_ft(lat, lon) -> Optional[float]:
    """The field's elevation according to a weather station on it, or None:
    for accounts whose elevation was never filled in."""
    try:
        return _reports[_key(lat, lon)][2]
    except (KeyError, TypeError, ValueError):
        return None


def nearest_report(rows, lat: float, lon: float, now: float) -> Optional[Tuple[float, float, Optional[float]]]:
    """(hPa, observed at, elevation) from the closest station with a recent, sane report."""
    best = None
    for r in rows if isinstance(rows, list) else []:
        try:
            hpa, at = float(r["altim"]), float(r["obsTime"])
            nm = _nm(lat, lon, float(r["lat"]), float(r["lon"]))
        except (KeyError, TypeError, ValueError):
            continue
        if 940 <= hpa <= 1060 and now - at <= MAX_AGE_SECONDS and nm <= MAX_STATION_NM:
            if best is None or nm < best[0]:
                elev = r.get("elev")
                elev = float(elev) * FT_PER_M if isinstance(elev, (int, float)) and nm <= AT_FIELD_NM else None
                best = (nm, hpa, at, elev)
    return best and best[1:]


async def refresh(fields) -> None:
    """Ask for the fields [(lat, lon)] that are due. Never raises."""
    now = time.time()
    due = {}
    for lat, lon in fields:
        try:
            k = _key(lat, lon)
        except (TypeError, ValueError):
            continue
        if now - _asked.get(k, 0.0) >= REFRESH_SECONDS:
            due[k] = (float(lat), float(lon))
    if not due:
        return
    try:
        async with aiohttp.ClientSession() as session:
            for k, (lat, lon) in due.items():
                _asked[k] = now
                try:
                    dlat, dlon = 0.75, 0.75 / max(cos(radians(lat)), 0.2)
                    box = f"{lat - dlat:.2f},{lon - dlon:.2f},{lat + dlat:.2f},{lon + dlon:.2f}"
                    async with session.get(URL, params={"bbox": box, "format": "json"},
                                           timeout=aiohttp.ClientTimeout(total=10)) as r:
                        if r.status != 200:
                            print(f"Pressure for {k}: HTTP {r.status}")
                            continue
                        found = nearest_report(await r.json(content_type=None), lat, lon, time.time())
                    if found:
                        first = k not in _reports
                        _reports[k] = found
                        if first:
                            print(f"Pressure for {k}: {found[0]} hPa, altitudes corrected by {correction_ft(lat, lon):+.0f} ft")
                except Exception as e:
                    print(f"Pressure for {k} not read: {type(e).__name__}: {e}")
    except Exception as e:
        print(f"Pressure not read: {type(e).__name__}: {e}")
