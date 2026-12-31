"""What the air pressure was, by place and time, so that a recorded altitude
can be corrected with the pressure of the moment it was recorded and not of
the moment somebody replays it.

pressure.py asks for the current pressure at every account's field and at the
airports it chose. save() keeps each of those readings for as long as recorded
flights are kept. Where a flight has none (recorded before this existed, or
far from any field we ask about), fetch() gets the last two days from the
nearest weather station when the flight is looked at.

Nothing here corrects anything twice: recorded altitudes are always as the
transponder sent them, and only flight_replay.py applies this, once.
"""
import asyncio
import bisect
import time
from datetime import datetime, timedelta
from math import cos, radians
from typing import Dict, Iterable, List, Optional, Tuple

import aiohttp

import flight_history
import pressure

KEEP = timedelta(hours=flight_history.KEEP_HOURS + 24)
NEAR_NM = pressure.MAX_STATION_NM    # a reading this close is a good one
REACH_NM = 75.0                      # further than this says nothing about the pressure here
FRESH_S = 90 * 60                    # and one this close in time
STALE_S = pressure.MAX_AGE_SECONDS   # older or newer than this is not used
SAMPLE_S = 60                        # how closely a flight is checked for readings
FETCH_HOURS = 60
MAX_FETCH = 6                        # places asked about at a time
FETCH_TIMEOUT_S = 6.0
RETRY_S = 15 * 60

Place = Tuple[float, float]

_saved: Dict[Place, float] = {}      # the newest reading written, by place
_tried: Dict[Place, float] = {}      # when fetch() last asked about a place
_last_prune: Optional[datetime] = None
_EPOCH = datetime(1970, 1, 1)


def _epoch(at: datetime) -> float:
    return (at - _EPOCH).total_seconds()


# ── keeping them ─────────────────────────────────────────────────────────────

def _store(db, place: Place, readings: Iterable[Tuple[float, float]]) -> int:
    """Adds the readings [(unix s, hPa)] of a place that are not there yet."""
    from models import PressureReading
    readings = {_EPOCH + timedelta(seconds=round(t)): hpa for t, hpa in readings}
    if not readings:
        return 0
    have = {at for (at,) in db.query(PressureReading.at).filter(
        PressureReading.lat == place[0], PressureReading.lon == place[1], PressureReading.at >= min(readings))}
    new = [PressureReading(lat=place[0], lon=place[1], at=at, hpa=hpa) for at, hpa in readings.items() if at not in have]
    db.add_all(new)
    return len(new)


def save(db_factory, now: Optional[datetime] = None) -> None:
    """Writes readings pressure.py has got since the last time, and once an
    hour drops old ones. Never raises; tracking does not depend on it."""
    global _last_prune
    now = now or datetime.utcnow()
    try:
        new = {k: r for k, r in list(pressure._reports.items()) if _saved.get(k) != r.at}
        prune = _last_prune is None or now - _last_prune >= timedelta(hours=1)
        if not new and not prune:
            return
        db = db_factory()
        try:
            for k, r in new.items():
                _store(db, k, [(r.at, r.hpa)])
            if prune:
                from models import PressureReading
                db.query(PressureReading).filter(PressureReading.at < now - KEEP).delete()
            db.commit()
            _saved.update({k: r.at for k, r in new.items()})
            _last_prune = now
        finally:
            db.close()
    except Exception as e:
        print(f"Pressure readings not saved: {type(e).__name__}")


# ── using them ───────────────────────────────────────────────────────────────

class Air:
    """The readings around some flights: how far off an altitude was, there and then."""

    def __init__(self, readings: Iterable[Tuple[float, float, float, float]] = ()):
        """readings: (lat, lon, unix s, hPa)"""
        self.places: Dict[Place, List[Tuple[float, float]]] = {}
        for lat, lon, t, hpa in readings:
            self.places.setdefault((lat, lon), []).append((t, hpa))
        for r in self.places.values():
            r.sort()

    def _at(self, place: Place, t: float) -> Tuple[Optional[float], float]:
        """(hPa at `t`, between the readings before and after it, and how many
        seconds from the closest one)."""
        r = self.places[place]
        i = bisect.bisect_left(r, (t,))
        near = [x for x in r[max(0, i - 1):i + 1] if abs(x[0] - t) <= STALE_S]
        if not near:
            return None, STALE_S
        off = min(abs(x[0] - t) for x in near)
        if len(near) == 2:
            (t0, p0), (t1, p1) = near
            return (p0 if t1 <= t0 else p0 + (p1 - p0) * (t - t0) / (t1 - t0)), off
        return near[0][1], off

    def correction_ft(self, lat: float, lon: float, t: float) -> Optional[float]:
        """Feet to add to an altitude reported at this place and time, or None
        when the pressure is not known. Near a field it is that field's, the
        one the live map uses; between places, a mix by distance, so the
        altitude does not step on the way from one to the next."""
        total = weight = 0.0
        for place in self.places:
            if abs(place[0] - lat) * 60 >= REACH_NM:
                continue
            nm = pressure._nm(lat, lon, *place)
            if nm >= REACH_NM:
                continue
            hpa, _ = self._at(place, t)
            if hpa is None:
                continue
            w = ((REACH_NM - nm) / (REACH_NM * max(nm, 3.0))) ** 2
            total, weight = total + w * hpa, weight + w
        return (total / weight - pressure.STANDARD_HPA) * pressure.FT_PER_HPA if weight else None

    def knows(self, lat: float, lon: float, t: float) -> bool:
        """Whether a reading close by in place and time is there."""
        return any(self._at(p, t)[1] <= FRESH_S for p in self.places
                   if abs(p[0] - lat) * 60 <= NEAR_NM and pressure._nm(lat, lon, *p) <= NEAR_NM)

    def missing(self, points: List[list], home: Optional[Place] = None) -> List[Place]:
        """Where to ask, for the airborne part of a flight that has no good
        reading: the account's field when it is close enough, else the middle
        of the whole degree the aircraft was in."""
        out, last = [], None
        for p in points:
            if p[6] or p[3] is None or (last is not None and p[0] - last < SAMPLE_S):
                continue
            last = p[0]
            if self.knows(p[1], p[2], p[0]):
                continue
            place = (float(round(p[1])), float(round(p[2])))
            if home and pressure._nm(p[1], p[2], *home) <= NEAR_NM:
                place = pressure._key(*home)
            if place not in out:
                out.append(place)
        return out


def load(db, flights: List[List[list]]) -> Air:
    """The readings that matter to these flights (lists of points)."""
    from models import PressureReading
    ends = [(f[0], f[-1]) for f in flights if f]
    if not ends:
        return Air()
    lats = [p[1] for f in flights for p in f[::5]]
    lons = [p[2] for f in flights for p in f[::5]]
    dlat = REACH_NM / 60
    dlon = dlat / max(0.2, cos(radians(max(abs(min(lats)), abs(max(lats))))))
    R = PressureReading
    rows = db.query(R.lat, R.lon, R.at, R.hpa).filter(
        R.at >= _EPOCH + timedelta(seconds=min(a[0] for a, _ in ends) - STALE_S),
        R.at <= _EPOCH + timedelta(seconds=max(b[0] for _, b in ends) + STALE_S),
        R.lat >= min(lats) - dlat, R.lat <= max(lats) + dlat,
        R.lon >= min(lons) - dlon, R.lon <= max(lons) + dlon).all()
    return Air((lat, lon, _epoch(at), hpa) for lat, lon, at, hpa in rows)


# ── getting what is missing ──────────────────────────────────────────────────

async def _json(session, params: dict):
    async with session.get(pressure.URL, params=dict(params, format="json")) as r:
        return await r.json(content_type=None) if r.status == 200 else None


async def _history(session, place: Place) -> List[Tuple[float, float]]:
    """The last days' readings [(unix s, hPa)] of the station nearest to a place."""
    lat, lon = place
    dlat, dlon = 0.75, 0.75 / max(cos(radians(lat)), 0.2)
    rows = await _json(session, {"bbox": f"{lat - dlat:.2f},{lon - dlon:.2f},{lat + dlat:.2f},{lon + dlon:.2f}"})
    now, best = time.time(), None
    for r in rows if isinstance(rows, list) else []:
        if pressure.nearest_report([r], lat, lon, now) and r.get("icaoId"):
            nm = pressure._nm(lat, lon, float(r["lat"]), float(r["lon"]))
            if best is None or nm < best[0]:
                best = (nm, str(r["icaoId"]))
    if best is None:
        return []
    rows = await _json(session, {"ids": best[1], "hours": str(FETCH_HOURS)})
    out = []
    for r in rows if isinstance(rows, list) else []:
        try:
            t, hpa = float(r["obsTime"]), float(r["altim"])
        except (KeyError, TypeError, ValueError):
            continue
        if 940 <= hpa <= 1060:
            out.append((t, hpa))
    return out


async def fetch(db, places: List[Place]) -> bool:
    """Gets and keeps the last days' readings for places that have none.
    Whether any came. Each place is asked about at most every 15 minutes, and
    the whole thing takes at most FETCH_TIMEOUT_S (two requests each). Never raises."""
    now = time.time()
    for p in [p for p, t in _tried.items() if now - t >= RETRY_S]:
        del _tried[p]
    places = [p for p in places if p not in _tried][:MAX_FETCH]
    if not places:
        return False
    _tried.update({p: now for p in places})
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=FETCH_TIMEOUT_S / 2)) as session:
            got = await asyncio.gather(*(_history(session, p) for p in places), return_exceptions=True)
    except Exception as e:
        print(f"Past pressure not read: {type(e).__name__}")
        return False
    failed = [type(g).__name__ for g in got if isinstance(g, BaseException)]
    if failed:
        print(f"Past pressure not read for {len(failed)} of {len(places)} places: {failed[0]}")
    try:
        n = sum(_store(db, p, g) for p, g in zip(places, got) if not isinstance(g, BaseException))
        # The caller still holds flights read with this session: without this
        # every one would be read again, points and all.
        expire, db.expire_on_commit = db.expire_on_commit, False
        try:
            db.commit()
        finally:
            db.expire_on_commit = expire
        return n > 0
    except Exception as e:
        print(f"Past pressure not kept: {type(e).__name__}")
        db.rollback()
        return False


async def around(db, flights: List[List[list]], home: Optional[Place] = None) -> Air:
    """The readings for these flights, asking for what is missing. Never raises."""
    try:
        air = load(db, flights)
        places = []
        for f in flights:
            places += [p for p in air.missing(f, home) if p not in places]
        if places and await fetch(db, places):
            air = load(db, flights)
        return air
    except Exception as e:
        print(f"Pressure readings not loaded: {type(e).__name__}")
        try:
            db.rollback()
        except Exception:
            pass
        return Air()
