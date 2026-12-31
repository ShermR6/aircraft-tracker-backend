"""Emergency transponder codes on an account's own aircraft: 7500, 7600, 7700.

One alert when an aircraft squawks one, wherever it is, day or night. Only the
code itself counts. The networks also send an `emergency` word ("general",
"nordo"...), which is not used: it is set by the same dial, so it proves
nothing more, and many transponders leave it at "none".

No false alarms:
  - a pilot turning the dial passes these codes for a second, so the code must
    be heard twice, APART_SECONDS apart, with no other code in between. The
    second must be a new message: a source repeats its last one for a while;
  - a parked aircraft (avionics checks) says nothing. It must be flying, or
    have been in the last LANDED_SECONDS.
No repeats: once for a code, until the aircraft has been on another code for
GONE_SECONDS, was not heard on it for SILENT_SECONDS, or flies again after
GROUND_SECONDS on the ground (so a low pass is not a new flight). A change to
another emergency code is a new alert.

What is known about each aircraft is in UserTracker.squawks, plain values only:
tracker_memory saves it through a restart. Times are seconds since 1970, UTC.
"""
import re
from datetime import datetime
from math import isfinite
from typing import List, NamedTuple, Optional

import airports
import ground_state
from alert_rules import EMERGENCY as ALERT_TYPE

CODES = {"7500": "unlawful interference", "7600": "radio failure", "7700": "general emergency"}

APART_SECONDS = 8           # the tracker looks every 10 s, and message ages wobble by a second or two
RUN_GAP_SECONDS = 300       # adsb.lol alone is asked about every 90 s; further apart it starts over
MAX_AGE_SECONDS = 60        # an older message says nothing about now
GONE_SECONDS = 600
SILENT_SECONDS = 1800
GROUND_SECONDS = 120
LANDED_SECONDS = 300
SHOWN_SECONDS = 300         # the app shows a code this long after it was last heard

# In the air, when no position says so. At another airport of known elevation,
# slow and this low is parked: its altitude can be 500 ft off.
FLYING_KT, FLYING_FT = 60, 1500
PARKED_KT, PARKED_HOVER_KT, PARKED_FT, HOME_NM = 40, 5, 800, 3.0

TEMPLATE = "**{tail_number}** is squawking {code} ({meaning}).\n{where}"
EMAIL_NOTICE = "Contact ATC or your own emergency contacts; FinalPing is not a safety service."

_EPOCH = datetime(1970, 1, 1)
_POINTS = ("N", "NE", "E", "SE", "S", "SW", "W", "NW")


class Report(NamedTuple):
    code: str
    at: float           # when it was heard
    age: float          # how old the source said it was
    content: list       # what it said, to tell a repeated message from a new one
    telling: bool       # whether a new message always says something else


def _number(v) -> Optional[float]:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and isfinite(v) else None


def clean(value) -> Optional[str]:
    """A squawk as four digits ("7700"), or None. Some decoders send a number,
    which loses leading zeros."""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return None
    text = str(value).strip()
    return text.zfill(4) if re.fullmatch(r"[0-7]{1,4}", text) else None


def reports(network: Optional[dict], receiver: Optional[dict], now: datetime) -> List[Report]:
    """The squawks heard, oldest first: from the network (both sources, see
    tracker._merge_sources) and from the account's receiver if it sends them."""
    out, now_s = [], (now - _EPOCH).total_seconds()

    def add(ac, age, keys):
        code = clean(ac.get("squawk"))
        if code and age is not None and 0 <= age <= MAX_AGE_SECONDS:
            out.append(Report(code, now_s - age, age, [code] + [str(ac.get(k)) for k in keys],
                              ac.get("messages") is not None or ac.get("lat") is not None))

    for ac in (network, (network or {}).get("_also")):
        if isinstance(ac, dict):
            seen = _number(ac.get("seen"))
            add(ac, _number(ac.get("seen_pos")) if seen is None else seen,
                ("lat", "lon", "alt_baro", "gs", "track", "messages"))
    if isinstance(receiver, dict):
        add(receiver, max(0.0, (now - ground_state.fix_time(receiver, now)).total_seconds()),
            ("lat", "lon", "altitude", "speed", "heading"))
    return sorted(out, key=lambda r: r.at)


def _is_new(rec: dict, r: Report) -> bool:
    """Whether this is a message not counted before, and newer than the last.
    With no position or message count in it, a repeated one is told by its age:
    as old as before, or older."""
    if r.content == rec.get("content") and (r.telling or r.age >= rec.get("age", 0)):
        rec["age"] = r.age
        return False
    return r.at > rec.get("at", 0)


def in_the_air(state: dict, network: Optional[dict], receiver: Optional[dict], elevation_ft: float) -> Optional[bool]:
    """Whether the aircraft is flying, None when nothing says. `state` is what
    the tracker made of its positions (flight_phase.py), this one included."""
    ac = receiver or network or {}
    known = state.get("on_ground")
    fix = state.get("fix")
    gs = _number(ac.get("speed") if receiver else ac.get("gs"))
    alt = _number(ac.get("alt_baro"))
    if ac.get("lat") is not None and ac.get("lon") is not None and known is not None:
        if known:
            return False
        if (alt is not None and gs is not None and fix is not None and fix.nm > HOME_NM
                and gs < (PARKED_HOVER_KT if fix.hovers else PARKED_KT)):
            there = airports.details(airports.nearest_airport(ac["lat"], ac["lon"])) or {}
            if there.get("elevation_ft") is not None and alt - there["elevation_ft"] <= PARKED_FT:
                return False
        return True
    # Heard without a position.
    if ac.get("alt_baro") == "ground":
        return False
    seen = state.get("last_update")         # local time, like every tracker stamp
    if known is False and seen is not None and (datetime.now() - seen).total_seconds() < SILENT_SECONDS:
        return True
    if gs is not None and gs >= FLYING_KT:
        return True
    if known is None:
        return True if alt is not None and alt >= elevation_ft + FLYING_FT else None
    return False


def note_flight(rec: dict, flying: Optional[bool], at: float, landed_at: Optional[float] = None) -> None:
    """Keep when it was last flying, and forget what was told on a new flight.
    `landed_at` is a landing nobody heard (UserTracker.landed_unheard)."""
    if flying is False:
        rec.setdefault("ground_since", at)
    elif flying:
        since = rec.pop("ground_since", None)
        if since is None and landed_at is not None and landed_at > rec.get("air_at", 0):
            since = landed_at
        if since is not None and at - since >= GROUND_SECONDS:
            rec.pop("told", None)
            rec.pop("run", None)
        rec["air_at"] = at


def observe(rec: dict, code: str, at: float, may_alert: bool) -> bool:
    """Count one new message. True when it is time to alert for `code`."""
    rec["code"], rec["at"] = code, at
    told = rec.setdefault("told", {})
    for other, t in told.items():
        if other != code:
            t.setdefault("gone", at)
    if code not in CODES:
        rec.pop("run", None)
        return False
    run = rec.get("run")
    if run is None or run["code"] != code or at - run["last"] > RUN_GAP_SECONDS:
        run = rec["run"] = {"code": code, "first": at}
    run["last"] = at
    if at - run["first"] < APART_SECONDS or not may_alert:
        return False
    run["active"] = True
    before = told.get(code)
    told[code] = {"seen": at}
    return (before is None or at - before["seen"] >= SILENT_SECONDS
            or ("gone" in before and at - before["gone"] >= GONE_SECONDS))


def check(tracker, icao24: str, network: Optional[dict], receiver: Optional[dict], now: datetime) -> Optional[dict]:
    """The alert to send for this aircraft now, or None. Call it after
    check_and_notify, which works out whether the aircraft is flying. Never
    raises; what it cannot read (a damaged saved row) it forgets."""
    try:
        return _check(tracker, icao24, network, receiver, now)
    except Exception as e:
        print(f"Squawk check skipped for {icao24}: {type(e).__name__}")
        tracker.squawks.pop(icao24, None)
        return None


def _check(tracker, icao24, network, receiver, now) -> Optional[dict]:
    rec = tracker.squawks.setdefault(icao24, {})
    state = tracker.aircraft_state.get(icao24) or {}
    now_s = (now - _EPOCH).total_seconds()
    airspace = tracker.config["airspace"]
    flying = in_the_air(state, network, receiver, float(airspace.get("field_elevation_ft_msl") or 0))
    landed = state.get("unheard_landing_at")
    note_flight(rec, flying, now_s, (landed - _EPOCH).total_seconds() if landed else None)
    may_alert = bool(flying) or now_s - rec.get("air_at", 0) <= LANDED_SECONDS
    due = None
    for r in reports(network, receiver, now):
        if _is_new(rec, r):
            rec["content"], rec["age"] = r.content, r.age
            if observe(rec, r.code, r.at, may_alert):
                due = r.code
    if due is None:
        return None
    if due != rec["code"]:          # another source has a newer code: over already
        rec["told"].pop(due, None)
        return None
    return {"type": ALERT_TYPE, "tail": tracker.aircraft_to_track.get(icao24), "icao24": icao24, "code": due,
            "time": datetime.now(), **_position(state, airspace, now)}


def _position(state: dict, airspace: dict, now: datetime) -> dict:
    """Where it was last heard, if that is recent enough to mean anything."""
    from tracker import _nm_between, bearing_to
    fix, lat, lon = state.get("fix"), state.get("latitude"), state.get("longitude")
    if fix is None or fix.at is None or lat is None or lon is None:
        return {}
    age = (now - fix.at).total_seconds()
    if age > SILENT_SECONDS:
        return {}
    home = float(airspace["center_lat"]), float(airspace["center_lon"])
    ground = bool(state.get("on_ground"))
    return {"distance": _nm_between(*home, lat, lon), "bearing": bearing_to(*home, lat, lon), "on_ground": ground,
            "altitude": state.get("altitude_msl") if fix.agl is not None and not ground else None,
            "speed": state.get("velocity"), "old": age > MAX_AGE_SECONDS}


def where(note: dict) -> str:
    """"12 nm NW of KDTO at 3,400 ft.", saying only what is known."""
    nm = note.get("distance")
    if nm is None or note.get("bearing") is None:
        return "Its position is not known."
    field = note.get("airport") or "your airport"
    text = (f"less than 1 nm from {field}" if nm < 1 else
            f"{nm:.0f} nm {_POINTS[round(note['bearing'] / 45) % 8]} of {field}")
    if note.get("on_ground"):
        text = f"on the ground {text}"
    elif note.get("altitude") is not None:
        text += f" at {round(note['altitude'], -2) + 0.0:,.0f} ft"
    if note.get("old"):
        text = f"last heard {text}"
    return text[0].upper() + text[1:] + "."


def format_message(template: str, note: dict) -> str:
    """The alert text. A template that cannot be filled in sends the standard one."""
    def whole(v):
        return "unknown" if v is None else f"{v:.0f}"
    fields = {
        "tail": note["tail"], "tail_number": note["tail"], "code": note["code"], "meaning": CODES[note["code"]],
        "where": where(note), "airport": note.get("airport") or "", "altitude": whole(note.get("altitude")),
        "speed": whole(note.get("speed")), "time": note["time"].strftime("%H:%M"), "eta": "N/A", "runway": "",
        "distance": "unknown" if note.get("distance") is None else f"{note['distance']:.1f}",
    }
    try:
        return template.format(**fields)
    except Exception:
        return TEMPLATE.format(**fields)


def text_for(channel: str, alert_type: str, message: str) -> str:
    """The message as it goes to this kind of channel: an email has room to
    say what FinalPing is not."""
    return f"{message}\n\n{EMAIL_NOTICE}" if alert_type == ALERT_TYPE and channel == "email" else message


def live(tracker, icao24: str) -> dict:
    """For the live map: the code last heard, and the emergency code while one
    is active (it passed the rules above). Never raises."""
    out = {"squawk": None, "emergency": None}
    try:
        rec = tracker.squawks.get(icao24) or {}
        if (datetime.utcnow() - _EPOCH).total_seconds() - rec.get("at", 0) <= SHOWN_SECONDS:
            run = rec.get("run") or {}
            out = {"squawk": rec.get("code"), "emergency": run["code"] if run.get("active") else None}
    except Exception as e:
        print(f"Squawk not shown: {type(e).__name__}")
    return out
