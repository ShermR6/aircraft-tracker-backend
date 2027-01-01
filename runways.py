"""Which runway an aircraft landed on or took off from.

Every runway end has a corridor: a straight strip along the runway's
centreline, running FINAL_NM out from the end and over the runway itself. Its
sides are parallel, and between two parallel runways it stops halfway, so an
aircraft is in the corridor of only one of them (18L or 18R, never both).
Runways that cross or converge do overlap; there the direction flown decides.

A position counts for a runway when it is in the corridor, flown along it
(TRACK_DEG), low enough to be landing and not climbing. The runway then holds
until the aircraft settles on another one (a sidestep) or starts a new
approach. Rolling on the runway itself settles it at once. When nothing fits,
the answer is None and the alert says nothing about the runway.

data/runways.json is {airport: [[end, lat, lon, other end, lat, lon], ...]}
for the open runways with both ends surveyed of the airports in airports.json.
From OurAirports (public domain), 31 Dec 2026.

Pure functions on the recorded flight (flight_history.py): no clock, no
database, no network.
"""
import json
import os
import re
from functools import lru_cache
from math import atan2, cos, degrees, hypot, radians
from typing import List, Optional

FINAL_NM = 5.0               # how far out from the runway end a landing is looked for
CLIMB_OUT_NM = 2.0           # ...and a takeoff, past the far end
SIDE_NM = 0.15               # centreline to the side of the corridor, with no parallel runway near
TRACK_DEG = 20.0
PARALLEL_DEG = 15.0
SAME_STRIP_NM = 0.02         # closer than this is the same runway listed twice
END_NM = 0.1                 # the strip goes on this far past the far end
MAX_AGL_FT, FT_PER_NM = 500, 450     # highest at the runway end, and per nm out
ROLL_KT, ROLL_AGL_FT = 35, 150       # on the runway: faster than taxiing, lower than this
CLIMB_FT, CLIMB_SECONDS = 120, 20
SETTLED_SECONDS = 6          # this long in a corridor settles it
ONE_FIX_SIDE = 0.6           # a single position counts only this close to the middle
LOOK_BACK_SECONDS = 180
STALE_SECONDS = 75


@lru_cache(maxsize=512)
def at_airport(ident: Optional[str]) -> tuple:
    """The runway ends of a known airport (see ends). The file is read again
    for an airport not asked before rather than held in memory."""
    if not ident:
        return ()
    try:
        with open(os.path.join(os.path.dirname(__file__), "data", "runways.json"), encoding="utf-8") as f:
            return ends(json.load(f).get(str(ident).upper()) or ())
    except (OSError, ValueError):
        return ()


def from_config(runway_info) -> tuple:
    """The runway ends saved with an account's airport (airport_configs.runway_info)."""
    return ends([[r.get(k) for k in ("leIdent", "leLat", "leLon", "heIdent", "heLat", "heLon")]
                 for r in (runway_info if isinstance(runway_info, list) else ()) if isinstance(r, dict)])


def _turn(a: float, b: float) -> float:
    return abs((a - b + 180) % 360 - 180)


def _track(dx: float, dy: float) -> float:
    return degrees(atan2(dx, dy)) % 360


def ends(rows) -> tuple:
    """One dict for each runway end: its name, where it is, which way a landing
    on it goes, and how far its corridor reaches to either side. In nautical
    miles on a flat map around the first runway."""
    good = []
    for row in rows or ():
        try:
            a, alat, alon, b, blat, blon = row
            good.append((str(a).strip().upper(), float(alat), float(alon), str(b).strip().upper(), float(blat), float(blon)))
        except (TypeError, ValueError):
            continue
    good = [r for r in good if re.fullmatch(r"\d{1,2}[A-Z]?", r[0]) and re.fullmatch(r"\d{1,2}[A-Z]?", r[3])]
    if not good:
        return ()
    lat0, lon0 = good[0][1], good[0][2]
    wide = 60 * cos(radians(lat0))
    out = []
    for a, alat, alon, b, blat, blon in good:
        p, q = ((alon - lon0) * wide, (alat - lat0) * 60), ((blon - lon0) * wide, (blat - lat0) * 60)
        length = hypot(q[0] - p[0], q[1] - p[1])
        if not 0.05 <= length <= 5:
            continue
        for name, s, e in ((a, p, q), (b, q, p)):
            ux, uy = (e[0] - s[0]) / length, (e[1] - s[1]) / length
            out.append({"ident": name, "x": s[0], "y": s[1], "ux": ux, "uy": uy, "length": length,
                        "track": _track(ux, uy), "lat0": lat0, "lon0": lon0, "wide": wide,
                        "left": SIDE_NM, "right": SIDE_NM})
    for e in out:
        for o in out:
            if o is e or _turn(e["track"], o["track"]) > PARALLEL_DEG:
                continue
            mid = (o["x"] + o["ux"] * o["length"] / 2, o["y"] + o["uy"] * o["length"] / 2)
            across = _across(e, *mid)
            side = "right" if across > 0 else "left"
            if abs(across) > SAME_STRIP_NM:
                e[side] = min(e[side], abs(across) / 2)
    return tuple(out)


def of_field(ident: Optional[str], runway_info=None) -> tuple:
    """The runway ends of an account's own field: the known airport's, else the
    ones saved with it."""
    return at_airport(ident) or from_config(runway_info)


def outlines(e_all) -> list:
    """The corridors as the map draws them, one for each runway with both of
    its ends: [{"runway": "18L/36R", "outline": four [lon, lat] corners}]."""
    out = []
    for e, far in zip(e_all[::2], e_all[1::2]):
        corners = []
        for along, across in ((-FINAL_NM, -e["left"]), (-FINAL_NM, e["right"]),
                              (e["length"] + FINAL_NM, e["right"]), (e["length"] + FINAL_NM, -e["left"])):
            x = e["x"] + along * e["ux"] + across * e["uy"]
            y = e["y"] + along * e["uy"] - across * e["ux"]
            corners.append([round(e["lon0"] + x / e["wide"], 6), round(e["lat0"] + y / 60, 6)])
        out.append({"runway": f"{e['ident']}/{far['ident']}", "outline": corners})
    return out


def _across(e: dict, x: float, y: float) -> float:
    """How far right of the centreline, flying the way this end is landed on."""
    return (x - e["x"]) * e["uy"] - (y - e["y"]) * e["ux"]


def _along(e: dict, x: float, y: float) -> float:
    """How far past the runway end; negative on final."""
    return (x - e["x"]) * e["ux"] + (y - e["y"]) * e["uy"]


def _match(e_all, lat, lon, track, first: float, beyond: float):
    """The runway end whose corridor this position is in and flown along, as
    (end, distance past it, how far off the middle 0..1), or None. `first` and
    `beyond`: where the strip starts, and how far past the far end it goes."""
    best = None
    for e in e_all:
        off = _turn(track, e["track"])
        if off > TRACK_DEG:
            continue
        x, y = (lon - e["lon0"]) * e["wide"], (lat - e["lat0"]) * 60
        along, across = _along(e, x, y), _across(e, x, y)
        side = abs(across) / (e["right"] if across > 0 else e["left"])
        if side > 1 or not first <= along <= e["length"] + beyond:
            continue
        # In two at once: of parallel runways (never quite parallel, so their
        # strips touch far out) the nearer centreline, else the better fit.
        if best is None or (abs(across) < best[4] if _turn(e["track"], best[0]["track"]) <= PARALLEL_DEG
                            else side + off / TRACK_DEG < best[3]):
            best = (e, along, side, side + off / TRACK_DEG, abs(across))
    return best and best[:3]


def used(points: List[list], e_all, taking_off: bool, elevation_ft: float = 0.0,
         correction_ft: float = 0.0, until: Optional[float] = None) -> Optional[str]:
    """The runway of the landing or takeoff these recorded points end with
    ([t, lat, lon, alt, gs, track, ground, ...], oldest first), or None."""
    if not e_all or not points:
        return None
    if until is not None:
        points = [p for p in points if p[0] <= until]
        if not points:
            return None
    last_t = points[-1][0]
    points = [p for p in points if p[0] >= last_t - LOOK_BACK_SECONDS]

    now = now_at = first_at = None      # the runway it is taken to be on, last and first seen there
    sure = False                 # settled, not just one position
    rolled = False               # seen on the runway itself
    middle = False
    new, new_from = None, 0.0    # one it may be moving to
    for i, (t, lat, lon, alt, gs, track, ground, *_) in enumerate(points):
        if track is None:
            continue
        agl = None if alt is None or ground else alt + correction_ft - elevation_ft
        slow = gs is not None and gs < ROLL_KT
        if slow:
            continue             # taxiing, or a track too slow to trust
        found = _match(e_all, lat, lon, track, 0.0 if taking_off else -FINAL_NM,
                       CLIMB_OUT_NM if taking_off else END_NM)
        if found is None:
            new = None
            continue
        end, along, side = found
        on_it = 0 <= along <= end["length"] and (bool(ground) or (agl is not None and agl <= ROLL_AGL_FT))
        if not taking_off and not on_it:
            if agl is not None and agl > MAX_AGL_FT + FT_PER_NM * max(0.0, -along):
                new = None
                continue
            if alt is not None and any(
                    q[3] is not None and t - CLIMB_SECONDS <= q[0] < t and alt - q[3] > CLIMB_FT
                    for q in points[max(0, i - 25):i]):
                new = None
                continue
            if along < 0 and rolled:
                now, sure, rolled, new = None, False, False, None      # the next approach
        name = end["ident"]
        if now == name:
            sure = sure or on_it or t - first_at >= SETTLED_SECONDS
            now_at, rolled, new = t, rolled or on_it, None
            middle = middle or side <= ONE_FIX_SIDE
        elif on_it or not sure:
            if on_it and rolled and new != name:
                new, new_from = name, t          # a stray position never moves it off the runway it rolls on
                continue
            now, now_at, first_at = name, t, t
            sure = rolled = on_it
            middle, new = side <= ONE_FIX_SIDE, None
        elif rolled:
            continue
        elif new != name:
            new, new_from = name, t
        elif t - new_from >= SETTLED_SECONDS:
            now, now_at, first_at, sure, middle, new = name, t, new_from, True, True, None
    if now is None or last_t - now_at > STALE_SECONDS or not (sure or middle):
        return None
    return now
