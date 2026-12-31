"""A recorded flight made ready to show: what each number in a replay is.

What is recorded (flight_history.py) stays exactly as it was received:
- altitude: the transponder's pressure altitude, whichever source it came by
  (adsb.lol, FlyItalyADSB, its track, the account's receiver). None is
  corrected for the day's pressure, so all can be a few hundred feet off.
- speed: speed over the ground in knots, from the aircraft's own GPS. Not
  airspeed: the wind is in it.
- track: the way it is moving over the ground, degrees true.

prepare() turns that into what is shown: altitudes above sea level with the
pressure of that moment and place (pressure_history.py), the field's elevation
while on the ground, and without the positions, altitudes and speeds that no
aircraft could have had. A number that is left out is null, never a guess.
Where the pressure is not known altitudes stay as reported, and `uncorrected`
says when.
"""
from math import cos, hypot, radians
from typing import Callable, List, Optional, Tuple

import airports
from flight_history import PARKED_KT

CHECK_S = 120.0             # further apart than this, two points say nothing about each other
AT_FIELD_NM = 3.0
TERRAIN_NM = 10.0           # an airport this close tells roughly how high the ground is
PARKED_TAIL_S = 30.0        # how much standing still is shown before and after
SPEED_KT_S, SPEED_SLACK_KT = 12.0, 30.0
CLIMB_FT_S, ALT_SLACK_FT = 150.0, 300.0          # a spin is about 130 ft/s,
BRIEF_S, LASTING_FT_S = 10.0, 80.0               # and does not go on like that
TO_GROUND_FT_S, TO_GROUND_SLACK_FT = 50.0, 300.0
UNKNOWN_PRESSURE_FT = 500.0


def receiver_fix(fix: dict, airspace: Optional[dict]) -> tuple:
    """(altitude, speed, track, on the ground) to record from a receiver's
    position. The receiver calls anything under 50 kt on the ground and then
    sends the field's elevation as its altitude; it sends the same elevation
    when no altitude was heard, and 0 for a speed or track it does not have.
    Since 3.8 it also sends the altitude as reported, or null."""
    reported = fix.get("alt_baro")
    alt = reported if "alt_baro" in fix else fix.get("altitude")
    speed, track, grounded = fix.get("speed"), fix.get("heading") or None, bool(fix.get("on_ground"))
    if grounded and reported is not None and fix.get("decoder_ground") is False and airspace:
        # Only slow: on final into a strong wind, or really down?
        import flight_phase
        import tracker
        f = tracker._fix(tracker._aircraft_from_ground("", "", fix, airspace), airspace)
        if f.trusted and f.near:
            grounded = flight_phase.is_on_ground(f)
    if not speed and track is None and not grounded:
        speed = None
    return alt, speed, track, grounded


def _nm(a, b) -> float:
    return hypot((b[1] - a[1]) * 60, (b[2] - a[2]) * 60 * cos(radians(a[1])))


# ── impossible values ────────────────────────────────────────────────────────

def _possible_move(a, b, dt) -> bool:
    known = [s for s in (a[4], b[4]) if s is not None]
    top = max(150.0, 2.0 * max(known)) if known else 700.0
    return _nm(a, b) <= 0.3 + top * (dt + 3) / 3600


def _possible_alt(a, b, dt) -> bool:
    return abs(b[3] - a[3]) <= ALT_SLACK_FT + CLIMB_FT_S * min(dt, BRIEF_S) + LASTING_FT_S * max(0.0, dt - BRIEF_S)


def _possible_speed(a, b, dt) -> bool:
    return abs(b[4] - a[4]) <= SPEED_SLACK_KT + SPEED_KT_S * dt


def _bad(points: List[list], possible: Callable) -> List[int]:
    """Up to three points in a row that do not fit with the ones before and
    after them, while those fit each other. A change that lasts is believed."""
    def ok(i, j):
        dt = points[j][0] - points[i][0]
        return dt > CHECK_S or possible(points[i], points[j], dt)

    n, out = len(points), []
    if n >= 3 and not ok(0, 1) and ok(1, 2):
        out.append(0)
    good = 1 if out else 0
    i = good + 1
    while i < n:
        if not ok(good, i):
            back = next((j for j in range(i + 1, min(i + 4, n)) if ok(good, j)), None)
            if back is not None:
                out += range(i, back)
                i = back
            elif i + 1 >= n or not ok(i, i + 1):
                out.append(i)
                i += 1
                continue
        good = i
        i += 1
    return out


def _clean(points: List[list]) -> List[list]:
    """Copies of the points without impossible positions, and with impossible
    speeds and altitudes left out."""
    drop = set(_bad(points, _possible_move))
    pts = [list(p) for i, p in enumerate(points) if i not in drop]
    for p in pts:
        # A receiver sends 0 when it has not heard a speed.
        if p[7] == "r" and p[4] == 0 and p[5] is None and not p[6]:
            p[4] = None
    for col, possible in ((3, _possible_alt), (4, _possible_speed)):
        have = [p for p in pts if p[col] is not None]
        for i in _bad(have, possible):
            have[i][col] = None
    return pts


# ── the ground ───────────────────────────────────────────────────────────────

def ground_ft(lat: float, lon: float, home: Optional[dict], within_nm: float = AT_FIELD_NM) -> Optional[float]:
    """Elevation of the account's field {lat, lon, elevation_ft}, or of the
    closest known airport, when the position is at one."""
    if home and home.get("elevation_ft") is not None and _nm((0, lat, lon), (0, home["lat"], home["lon"])) <= AT_FIELD_NM:
        return float(home["elevation_ft"])
    found = airports.details(airports.nearest_airport(round(lat, 2), round(lon, 2), within_nm))
    return None if found is None or found["elevation_ft"] is None else float(found["elevation_ft"])


def _settle_ground(points: List[list], home: Optional[dict], corrected: List[bool]) -> None:
    """Some transponders say "on the ground" in slow flight at altitude.
    Where the points either side leave no time to have come down or gone up,
    it was flying, at an altitude nobody reported. Real ground points get the
    elevation of the field they are at."""
    n, i = len(points), 0
    while i < n:
        if not points[i][6]:
            i += 1
            continue
        j = i
        while j + 1 < n and points[j + 1][6]:
            j += 1
        false = False
        for at, beside in ((i, i - 1), (j, j + 1)):
            if not 0 <= beside < n or points[beside][3] is None:
                continue
            dt = abs(points[at][0] - points[beside][0])
            if dt > CHECK_S:
                continue
            floor = ground_ft(points[at][1], points[at][2], home, TERRAIN_NM)
            slack = TO_GROUND_SLACK_FT + (0 if corrected[beside] else UNKNOWN_PRESSURE_FT)
            if floor is not None and points[beside][3] - floor > slack + TO_GROUND_FT_S * dt:
                false = True
        for k in range(i, j + 1):
            if false:
                points[k][6] = 0
            else:
                floor = ground_ft(points[k][1], points[k][2], home)
                points[k][3] = None if floor is None else int(round(floor))
        i = j + 1


def _parked(p) -> bool:
    return bool(p[6]) and (p[4] is None or p[4] < PARKED_KT)


def _trim(points: List[list]) -> List[list]:
    """Without the long stand before and after: a flight is recorded until it
    has been on the ground for ten minutes."""
    first, last = 0, len(points) - 1
    while first < last and _parked(points[first]) and _parked(points[first + 1]):
        first += 1
    if first == last:
        return points
    while last > first and _parked(points[last]) and _parked(points[last - 1]):
        last -= 1
    t0, t1 = points[first][0] - PARKED_TAIL_S, points[last][0] + PARKED_TAIL_S
    return [p for p in points if t0 <= p[0] <= t1]


# ── the whole of it ──────────────────────────────────────────────────────────

def prepare(points: List[list], air, home: Optional[dict] = None) -> Tuple[List[list], List[list]]:
    """(points as they are shown, stretches [[from, to]] in unix seconds whose
    altitudes could not be corrected). The points given are not changed."""
    pts = _clean(points)
    corrected = [True] * len(pts)
    for i, p in enumerate(pts):
        if p[6] or p[3] is None:
            continue
        add = air.correction_ft(p[1], p[2], p[0])
        if add is None:
            corrected[i] = False
        else:
            p[3] = int(round(p[3] + add))
    _settle_ground(pts, home, corrected)
    uncorrected: List[list] = []
    was = True
    for ok, p in zip(corrected, pts):
        if p[6] or p[3] is None:
            continue
        if not ok:
            if was:
                uncorrected.append([p[0], p[0]])
            uncorrected[-1][1] = p[0]
        was = ok
    return _trim(pts), uncorrected


def highest_ft(points: List[list]) -> Optional[int]:
    return max((p[3] for p in points if p[3] is not None and not p[6]), default=None)
