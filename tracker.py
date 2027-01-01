"""
Cloud Aircraft Tracker
Tracks aircraft for ALL users in a centralized cloud service
Adapted from your working KDTO tracker code
"""

import asyncio
import os
import aiohttp
import html as _html
import re
import ipaddress
import socket
from urllib.parse import urlparse
from datetime import datetime, timedelta
from math import radians, sin, cos, sqrt, asin
from typing import Dict, List, Optional
from sqlalchemy.orm import Session

from models import User, Aircraft, AirportConfig, AlertSetting, Integration, NotificationLog, Team, TeamChannel, TeamAlertSetting, TeamMember, TeamAirportConfig, AircraftClaim, EscalationConfig, AlertEscalation, TeamShift, TeamShiftMember, TeamDutyOverride, ExpectedArrival
from database import SessionLocal
import ground_state as _gs
import flight_trails
import flight_history
import coverage
import heard
import airports
import arrivals
import eta
import flights
import flight_phase
import pressure
import pressure_history
import quiet_hours
import runways
import squawk
import tracker_memory
from arrivals import rearm_at
from alert_rules import send_channels_for_tier, routed_integrations, switched_off, approach_headings, heading_allowed
from models import read_optional_column
import orgs
import phone_verify
from plans import live_license, plan_tier, sms_limit, sms_over_limit, sms_sent_this_month, tracked_aircraft_limit


# {runway} with what leads up to it: " – {runway}", " on {runway}", " ({runway})".
NO_RUNWAY = re.compile(r'[ \t]*(?:\(\{runway\}\)|(?:[–—|,:-]|\b(?:on|at|using|via|from)\b)?[ \t]*(\*\*|)\{runway\}\1)', re.I)


def _is_safe_public_url(url: str) -> bool:
    """SSRF guard for user-supplied webhook URLs. Requires http(s) and rejects
    any host that resolves to a private/loopback/link-local/reserved address
    (e.g. 169.254.169.254 cloud metadata, 10.x/192.168.x internal services)."""
    try:
        parsed = urlparse(url)
    except Exception:
        return False
    if parsed.scheme not in ('http', 'https'):
        return False
    host = parsed.hostname
    if not host:
        return False
    try:
        infos = socket.getaddrinfo(host, None)
    except Exception:
        return False
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0])
        except ValueError:
            return False
        if (ip.is_private or ip.is_loopback or ip.is_link_local or
                ip.is_reserved or ip.is_multicast or ip.is_unspecified):
            return False
    return True


# A ring that fired is not armed again within this many minutes unless the
# aircraft has left all the rings (beyond rearm_at of the largest) or taken
# off. N80896 on 28 Nov: crossed 5 nm at 11:46, was sent out to ~8.6 nm on
# an extended downwind and "crossed 5 nm" again at 11:57.
RING_REPEAT_MINUTES = 20
# Landings and takeoffs are placed at the airport they happened at (see
# UserTracker.event_field): the account's own field always alerts; another
# airport only with away_field_alerts on and that airport in away_airports,
# named after it. N20381 on 28 Nov: five "took off from KDTO" for
# touch-and-goes at KGLE, 27 nm away. A spot this close to the field's
# reference point is the field itself, whatever airport is nearer.
AT_HOME_FIELD_NM = 1.5


def bearing_to(lat1, lon1, lat2, lon2) -> float:
    """Initial bearing in degrees from point 1 to point 2."""
    p1, p2 = radians(float(lat1)), radians(float(lat2))
    dl = radians(float(lon2) - float(lon1))
    x = sin(dl) * cos(p2)
    y = cos(p1) * sin(p2) - sin(p1) * cos(p2) * cos(dl)
    from math import atan2, degrees
    return (degrees(atan2(x, y)) + 360) % 360
# ...and every ring is armed again after an aircraft has gone unseen this long.
REARM_AFTER_MINUTES = 30
# A landing or takeoff already logged within this window is not sent again.
# One minute, like the old per-alert cooldown: no pattern lap is that quick,
# so every lap still reports its landing and takeoff.
REPEAT_WINDOW_MINUTES = 1
# A ring counts as crossed this far outside it, so the alert is not a cycle
# late. Was 0.9 nm, from when the tracker ran every 30 s: "crossed 2 nm" went
# out at 2.9. At 10 s an aircraft covers about 0.3 nm a cycle.
RING_BUFFER_NM = 0.3
# A position this much older than one already used says nothing new. The two
# networks lag each other, and an old fix on final after a newer one on the
# runway read as a takeoff.
OLDER_FIX_SECONDS = 5
# On the live map, an aircraft last heard this close and this low, and then
# not heard for this long, is shown as on the ground with no position: it has
# landed below coverage. Looser than the alert rule above, which has to be
# sure within 90 seconds; this one only decides what the map shows.
LANDED_UNSEEN_NM = 3.0
LANDED_UNSEEN_AGL_FT = 1200
LANDED_UNSEEN_SECONDS = 300
# Once the alert rule above has called the landing, the map agrees this soon.
LANDED_CALLED_SECONDS = 60
# An aircraft called on the ground this far from the field's centre, still
# this fast, was called from a fix on final (see get_live_aircraft).
OFF_FIELD_NM = 1.0
ON_FINAL_KT = 40
# adsb.lol decides landings and takeoffs while its fix is at most this old.
ADSB_FRESH_SECONDS = 20
# adsb.lol allows the backend 500 requests a day without a key (since 27 Nov
# 2026: x-ratelimit-limit "500, 500;w=86400"). FlyItalyADSB is asked every
# cycle; adsb.lol is spread out to use its whole allowance, each request for
# every tracked aircraft (see CloudAircraftTracker._adsb_turn):
# - each answer says how many requests are left (x-ratelimit-remaining) and
#   when the count resets (x-ratelimit-reset); requests are spaced so those
#   left last until the reset, keeping ADSB_SPARE in hand;
# - only while a tracked aircraft is flying, so quiet hours save theirs for
#   busy ones;
# - an aircraft near its field that FlyItalyADSB has lost does not wait for
#   its turn: at most every ADSB_URGENT_SECONDS.
# Until the first answer (after a restart) the pace is ADSB_DAILY_BUDGET a day.
ADSB_DAILY_BUDGET = 480
ADSB_SPARE = 15
# With adsb.lol's feeder key (ADSBLOL_API_KEY, issued 29 Nov 2026, expires
# 27 Feb 2027). Its limits are set by adsb.lol and have changed: 7,200 a day
# when issued, 1,000 a day (and 300 an hour, 120 a minute, 20 per 30 s) since
# 4 Dec 2026, when the old 6,800 budget ran into "rate limit exceeded: 1d
# requests window". ADSBLOL_KEY_DAILY_LIMIT holds the current day limit (see
# the key's page at adsb.lol/portal), so a change there needs no code. A
# day's use is held under it, spread to the next 00:00 UTC (when adsb.lol's
# day resets), and requests are at least ADSB_KEY_MIN_SECONDS apart. At
# 1,000 a day that is one about every 90 s on average; an aircraft near its
# field that FlyItalyADSB lost still gets one within ADSB_URGENT_SECONDS.
# After a restart the day is assumed used in proportion to the hours gone,
# so a mid-day deploy cannot spend the day twice.
ADSBLOL_API_KEY = os.getenv("ADSBLOL_API_KEY", "").strip()
ADSBLOL_KEY_DAILY_LIMIT = int(os.getenv("ADSBLOL_KEY_DAILY_LIMIT", "1000") or 1000)
ADSB_KEY_DAILY_BUDGET = max(50, ADSBLOL_KEY_DAILY_LIMIT - 40)
ADSB_KEY_MIN_SECONDS = 15
# adsb.lol is a lookout too: while nothing seems to fly it is still asked this
# often, so a plane FlyItalyADSB misses (thinner around DFW) and no receiver
# hears is noticed, and its quick turns start. With the key that is every
# ADSB_KEY_MIN_SECONDS, flying or not, as far as the day's budget allows
# (at 1,000 a day, about every 90 s). Without it, every 15 min so the 500 a
# day lasts.
ADSB_LOOKOUT_SECONDS_KEYED = ADSB_KEY_MIN_SECONDS
ADSB_LOOKOUT_SECONDS = 15 * 60
ADSB_URGENT_SECONDS = 60
ADSB_MIN_SECONDS = 30
# Near its field: within BACKUP_NEAR_NM, heard in the last BACKUP_RECENT_SECONDS.
BACKUP_NEAR_NM = 15
BACKUP_RECENT_SECONDS = 10 * 60
# Flying: heard airborne in the last FLYING_RECENT_SECONDS (a cross-country
# FlyItalyADSB cannot hear, like N96299 to Broken Bow on 28 Nov), or
# FlyItalyADSB has it airborne now.
FLYING_RECENT_SECONDS = 2 * 60 * 60
# How each adsb.lol request is tried: see fetch_adsb.
ADSB_TRY_SECONDS = 9
ADSB_BUDGET_SECONDS = 24
ADSB_MAX_TRIES = 3
ADSB_RETRY_PAUSE_SECONDS = 1

# FlyItalyADSB, the second network source (2026-11-24). Commercial use is
# allowed on every plan, Free included, with credit "FlyItalyADSB
# (flyitalyadsb.com), CC BY-SA 4.0" wherever the data is shown; not for
# safety of life, ATC or navigation. Up to 50 addresses per request, and a
# multi-address request counts as one. Free: 30 requests a minute, 300,000 a
# month. No key, no requests. Never tick the feeder perk for this key: it is
# for non-commercial use only.
FLYITALY_URL = "https://api.flyitalyadsb.com/v2/icao/"
FLYITALY_API_KEY = os.getenv("FLYITALY_API_KEY", "").strip()
# The tracking cycle: FlyItalyADSB (free plan: 300,000 requests a month, 30 a
# minute, 50 aircraft a request) is asked every cycle, so the cycle is as short
# as TRACK_MIN_CYCLE_SECONDS while that stays under FLYITALY_MONTHLY_TARGET
# (the rest is left for trail and replay fetches): 10 s up to 50 aircraft,
# 20 s up to 100, 30 s up to 150. Without FlyItalyADSB, adsb.lol is the only
# source and the cycle stays at 30 s. (28 Nov 2026, from 30 s.)
TRACK_MIN_CYCLE_SECONDS = 10
TRACK_MAX_CYCLE_SECONDS_NO_FIA = 30
FLYITALY_MONTHLY_TARGET = 270_000
FLYITALY_BATCH = 50
FLYITALY_TRY_SECONDS = 8


_last_refusal_log: Dict[str, float] = {}


def _seen_pos(ac: dict) -> float:
    v = ac.get('seen_pos') if isinstance(ac, dict) else None
    return float(v) if isinstance(v, (int, float)) else float('inf')


def _merge_sources(adsb: dict, fia: dict) -> dict:
    """One record per aircraft: whichever source heard its position most
    recently. Each record is marked with where it came from, and carries the
    other source's as `_also` (squawk.py reads the codes of both)."""
    merged = {}
    for icao in set(adsb) | set(fia):
        a, f = adsb.get(icao), fia.get(icao)
        if a is not None and (f is None or _seen_pos(a) <= _seen_pos(f)):
            merged[icao] = dict(a, _src='adsb.lol', _also=f)
        else:
            merged[icao] = dict(f, _src='FlyItalyADSB', _also=a)
    return merged


def adsb_refused_for(headers) -> float:
    """After a 429, how long to leave adsb.lol alone: until its allowance
    resets (x-ratelimit-reset, seconds), at least a minute and at most a day."""
    try:
        reset = float((headers or {}).get("x-ratelimit-reset") or (headers or {}).get("Retry-After") or 300)
    except (TypeError, ValueError):
        reset = 300.0
    return min(max(reset, 60.0), 86400.0)


async def _log_refusal(response, source: str = "adsb.lol") -> None:
    """What a source says when it refuses (429, 403...), at most every 10
    minutes per source: its message and any rate-limit headers. Never raises."""
    import time as _time
    if _time.time() - _last_refusal_log.get(source, 0.0) < 600:
        return
    _last_refusal_log[source] = _time.time()
    try:
        headers = {k: v for k, v in response.headers.items()
                   if k.lower() in ("retry-after", "server", "cf-ray", "via", "date")
                   or "ratelimit" in k.lower() or "rate-limit" in k.lower()}
        body = " ".join((await response.text())[:300].split())
        print(f"{source} refused HTTP {response.status}: headers {headers} body {body!r}")
    except Exception as e:
        print(f"{source} refused HTTP {response.status} (could not read why: {type(e).__name__})")


def _observe_coverage(owner, icao24, tail, airspace, adsb, ground_fix, adsb_ok, receiver_up, now):
    """Hands this cycle's positions to the coverage-gap log. Never raises."""
    try:
        positions = []
        if adsb is not None and isinstance(adsb.get('seen_pos'), (int, float)):
            alt = adsb.get('alt_baro')
            positions.append(coverage.position(
                'adsb', adsb.get('lat'), adsb.get('lon'), now - timedelta(seconds=float(adsb['seen_pos'])),
                alt_ft=alt if isinstance(alt, (int, float)) else None, on_ground=alt == 'ground',
                kind=str(adsb.get('type') or 'adsb')[:16]))
        if ground_fix is not None:
            try:
                at = datetime.fromisoformat(str(ground_fix.get('updated_at')).replace('Z', '')) if ground_fix.get('updated_at') else now
            except ValueError:
                at = now
            positions.append(coverage.position(
                'receiver', ground_fix.get('lat'), ground_fix.get('lon'), at,
                alt_ft=ground_fix.get('altitude'), on_ground=bool(ground_fix.get('on_ground')), kind='receiver'))
        coverage.observe(owner, icao24, tail, airspace, positions, adsb_ok, receiver_up, now)
    except Exception as e:
        print(f"Coverage check skipped for {tail}: {type(e).__name__}: {e}")


def _receiver_time(stamp) -> Optional[datetime]:
    """A receiver's timestamp as naive UTC, never later than now: a receiver
    whose clock runs fast must not make every later position look old. None
    if it cannot be read."""
    now = datetime.utcnow()
    if not stamp:
        return now
    try:
        at = datetime.fromisoformat(str(stamp).replace('Z', '+00:00'))
        if at.tzinfo is not None:
            at = at.replace(tzinfo=None) - at.utcoffset()
    except (ValueError, OverflowError):
        return None
    return at if at < now else now


def _fresh_ground_fix(fix) -> Optional[dict]:
    """A position from the account's receiver, if it is usable and under 30 s
    old. The receiver resends its whole list every few seconds, so a fix that
    has not been refreshed is an aircraft it can no longer hear."""
    if not isinstance(fix, dict) or fix.get('lat') is None or fix.get('lon') is None:
        return None
    at = _receiver_time(fix.get('updated_at'))
    if at is None or (datetime.utcnow() - at).total_seconds() > _gs.GROUND_POSITION_MAX_AGE_SECONDS:
        return None
    return fix


def save_memory(trackers: dict) -> None:
    """What is known about each aircraft, for after a restart. A failure
    here never stops tracking."""
    try:
        db = SessionLocal()
        try:
            tracker_memory.save(db, trackers)
        finally:
            db.close()
    except Exception as e:
        print(f"Tracker memory not saved: {type(e).__name__}: {e}")


def _save_flight_trails() -> None:
    """Flight paths for the Live Map go to the database each cycle, so a
    restart keeps them. A failure here never stops tracking."""
    try:
        db = SessionLocal()
        try:
            flight_trails.save(db)
        finally:
            db.close()
    except Exception as e:
        print(f"Flight trails not saved: {type(e).__name__}: {e}")
    try:
        db = SessionLocal()
        try:
            flight_history.save(db)
        finally:
            db.close()
    except Exception as e:
        print(f"Flight history not saved: {type(e).__name__}: {e}")
    pressure_history.save(SessionLocal)


# Aircraft that can fly slowly or stand still in the air: rotorcraft, balloons,
# ultralights and drones by ADS-B category, common helicopters by type when
# the category is missing.
HOVER_CATEGORIES = {'A7', 'B2', 'B4', 'B6'}
HOVER_TYPES = {'R22', 'R44', 'R66', 'B06', 'B06T', 'B47G', 'B105', 'B212', 'B222', 'B230', 'B407', 'B412', 'B427', 'B429',
               'B430', 'B505', 'A109', 'A119', 'A139', 'A169', 'A189', 'AS32', 'AS50', 'AS55', 'AS65', 'BK17', 'EC20',
               'EC30', 'EC35', 'EC45', 'EC55', 'EC75', 'EN28', 'EN48', 'EXPL', 'G2CA', 'GAZL', 'H269', 'H47', 'H500',
               'H60', 'H64', 'MD52', 'MD60', 'S61', 'S64', 'S76', 'S92', 'UH1', 'UH1Y'}


def _hovers(aircraft_data: dict) -> bool:
    category = str(aircraft_data.get('category') or '').upper()
    if category and category not in ('A0', 'B0', 'C0', 'D0'):
        return category in HOVER_CATEGORIES
    return str(aircraft_data.get('type_code') or '').upper() in HOVER_TYPES


def _place(lat, lon, airspace: dict) -> dict:
    """The field a position is judged against: the account's own, unless it is
    at one of the other airports it chose. {lat, lon, elevation, half, reach,
    ident (None for its own)}."""
    c_lat, c_lon = airspace['center_lat'], airspace['center_lon']
    home = airspace.get('airport') or {}
    here = {'lat': c_lat, 'lon': c_lon, 'elevation': _field_elevation(airspace), 'ident': None,
            'half': home.get('half_nm') or flight_phase.HALF_NM,
            'reach': home.get('reach_nm') or flight_phase.HALF_NM}
    if lat is None or lon is None:
        return here
    nearest = _nm_between(c_lat, c_lon, lat, lon)
    if nearest <= AT_HOME_FIELD_NM:
        return here
    for a in airspace.get('away') or ():
        nm = _nm_between(a['lat'], a['lon'], lat, lon)
        if nm <= flight_phase.FIELD_NM and nm < nearest and a['elevation_ft'] is not None:
            nearest = nm
            here = {'lat': a['lat'], 'lon': a['lon'], 'elevation': float(a['elevation_ft']), 'ident': a['ident'],
                    'half': a['half_nm'] or flight_phase.HALF_NM, 'reach': a['reach_nm'] or flight_phase.HALF_NM}
    return here


def _corrected(alt, lat, lon, airspace: dict):
    """(altitude corrected for the pressure where the aircraft is, whether it
    could be)."""
    place = _place(lat, lon, airspace)
    correction = pressure.correction_ft(place['lat'], place['lon'])
    if isinstance(alt, (int, float)) and correction is not None:
        alt = alt + correction
    return alt, correction is not None


def _aircraft_from_adsb(icao24: str, tail: str, ac: dict, airspace: dict) -> dict:
    """A network aircraft in the shape check_and_notify takes. `on_ground` is
    what this one position says by itself; check_and_notify decides with the
    flight so far (flight_phase.py). The altitude is corrected for the air
    pressure at the field when that is known."""
    alt = ac.get('alt_baro')
    seen_pos = ac.get('seen_pos')  # seconds since the position was heard
    says_ground = alt == 'ground'
    alt, corrected = _corrected(alt, ac.get('lat'), ac.get('lon'), airspace)
    out = {
        'icao24': icao24,
        'callsign': tail,
        'latitude': ac.get('lat'),
        'longitude': ac.get('lon'),
        'baro_altitude': alt if isinstance(alt, (int, float)) else None,
        'says_ground': says_ground,
        'altitude_corrected': corrected,
        'category': ac.get('category'),
        'type_code': ac.get('t'),
        'velocity': ac.get('gs'),
        'heading': ac.get('track'),
        'source': 'adsb',
        'fix_at': datetime.utcnow() - timedelta(seconds=float(seen_pos) if isinstance(seen_pos, (int, float)) else 0),
    }
    out['on_ground'] = says_ground
    if out['latitude'] is not None and out['longitude'] is not None:
        out['on_ground'] = flight_phase.is_on_ground(_fix(out, airspace))
    return out


def _nm_between(lat1, lon1, lat2, lon2) -> float:
    lat1, lon1, lat2, lon2 = map(radians, (float(lat1), float(lon1), float(lat2), float(lon2)))
    a = sin((lat2 - lat1) / 2) ** 2 + cos(lat1) * cos(lat2) * sin((lon2 - lon1) / 2) ** 2
    return 3440.065 * 2 * asin(sqrt(a))


def _field_elevation(airspace: dict) -> float:
    """The field's elevation, ft: the airport's own where it is a known one,
    else what was saved. With neither, that of the nearest airport or of a
    weather station on the field."""
    airport = airspace.get('airport') or {}
    known, saved = airport.get('elevation_ft'), float(airspace.get('field_elevation_ft_msl') or 0)
    if known is not None and (airport.get('named') or not saved):
        return float(known)
    return saved or pressure.elevation_ft(airspace.get('center_lat'), airspace.get('center_lon')) or 0.0


def _fix(aircraft_data: dict, airspace: dict) -> flight_phase.Fix:
    """A position as flight_phase reads it, measured from the field it is at."""
    lat, lon = aircraft_data['latitude'], aircraft_data['longitude']
    place = _place(lat, lon, airspace)
    c_lat, c_lon = place['lat'], place['lon']
    alt, track, gs = aircraft_data.get('baro_altitude'), aircraft_data.get('heading'), aircraft_data.get('velocity')
    off = None
    if isinstance(track, (int, float)):
        off = abs((float(track) - bearing_to(lat, lon, c_lat, c_lon) + 180) % 360 - 180)
    return flight_phase.Fix(
        at=aircraft_data.get('fix_at'),
        nm=_nm_between(c_lat, c_lon, lat, lon),
        says_ground=bool(aircraft_data.get('says_ground')),
        agl=float(alt) - place['elevation'] if isinstance(alt, (int, float)) else None,
        gs=float(gs) if isinstance(gs, (int, float)) else None,
        off_field_deg=off,
        trusted=bool(aircraft_data.get('altitude_corrected')),
        half_nm=place['half'],
        reach_nm=max(place['half'], place['reach']),
        headwind=pressure.headwind_kt(c_lat, c_lon, track),
        hovers=_hovers(aircraft_data),
        field=place['ident'],
    )


def _aircraft_from_ground(icao24: str, tail: str, fix: dict, airspace: dict) -> dict:
    """A receiver position in the shape check_and_notify takes. The receiver
    marks an aircraft on the ground when the decoder says so or when it is
    under 50 kt, and then sends field elevation as its altitude. A real one in
    alt_baro means it was only slow (final into a strong wind), which is left
    to flight_phase to judge."""
    alt = fix.get('alt_baro')
    alt = alt if isinstance(alt, (int, float)) else None
    flagged = bool(fix.get('on_ground'))
    says_ground = flagged and alt is None
    if alt is None and not flagged:
        alt = fix.get('altitude')
    alt, corrected = _corrected(alt, fix.get('lat'), fix.get('lon'), airspace)
    heading = fix.get('heading')
    return {
        'icao24': icao24,
        'callsign': tail,
        'latitude': fix.get('lat'),
        'longitude': fix.get('lon'),
        'baro_altitude': alt,
        'says_ground': says_ground,
        'altitude_corrected': corrected,
        'on_ground': flagged,
        'velocity': fix.get('speed'),
        # The receiver sends 0 when it has no track; that is not a heading.
        'heading': heading if heading else None,
        'source': 'ground',
        'fix_at': _receiver_time(fix.get('updated_at')) or datetime.utcnow(),
    }


class UserTracker:
    """Tracks aircraft for a single user"""

    def __init__(self, user_id: str, config: dict, aircraft_list: List[dict]):
        self.user_id = user_id
        self.config = config
        self.aircraft_to_track = {a['icao24']: a['tail_number'] for a in aircraft_list if a.get('icao24')}
        self.aircraft_alert_distances = {a['icao24']: a.get('alert_distances') for a in aircraft_list if a.get('icao24')}

        # The airports themselves: elevation and runways, from airports.json.
        airspace = config.get('airspace') or {}
        airspace['airport'] = airports.at_field(airspace.get('center_lat'), airspace.get('center_lon'),
                                                config.get('airport_code'))
        chosen = config.get('away_airports') if config.get('away_field_alerts') else None
        airspace['away'] = [a for a in map(airports.details, sorted(chosen or ())) if a]
        airspace['runways'] = (runways.at_airport((airspace['airport'] or {}).get('ident'))
                               or runways.from_config(airspace.get('runway_info')))

        # State tracking
        self.aircraft_state = {}
        self.distance_alerts_sent = {}
        # Rings crossed while the approach filter said "not lined up yet". They
        # fire later, once the aircraft lines up while still inside the ring.
        self.pending_alerts = {}
        self.last_notifications = {}
        self.squawks = {}       # icao24 -> what squawk.py keeps about its codes
        # Track last date SMS/WhatsApp opt-out was appended (once per day)
        self.sms_stop_last_sent_date = None
        self.whatsapp_stop_last_sent_date = None

    def adopt_state(self, old: "UserTracker"):
        """Carry alert state over from the tracker this one replaces.

        The tracker is rebuilt whenever an aircraft or the airport settings are
        saved. Starting from nothing lost the previous distance of every
        aircraft in flight, so a ring crossed in that cycle never fired, and
        forgot which rings had fired, so they could fire twice.
        """
        keep = set(self.aircraft_to_track)
        for name in ("aircraft_state", "distance_alerts_sent", "pending_alerts", "last_notifications", "squawks"):
            old_map = getattr(old, name, {}) or {}
            if name == "last_notifications":
                setattr(self, name, {k: v for k, v in old_map.items() if k.split("_", 1)[0] in keep})
            else:
                setattr(self, name, {k: v for k, v in old_map.items() if k in keep})
        self.sms_stop_last_sent_date = old.sms_stop_last_sent_date
        self.whatsapp_stop_last_sent_date = old.whatsapp_stop_last_sent_date

    def haversine_distance(self, lat1, lon1, lat2, lon2):
        """Calculate distance between two points in nautical miles"""
        lat1, lon1, lat2, lon2 = map(radians, [float(lat1), float(lon1), float(lat2), float(lon2)])
        dlat = lat2 - lat1
        dlon = lon2 - lon1
        a = sin(dlat/2)**2 + cos(lat1) * cos(lat2) * sin(dlon/2)**2
        c = 2 * asin(sqrt(a))
        nm = 3440.065 * c
        return nm

    def in_quiet_hours(self) -> bool:
        return quiet_hours.is_quiet(self.config.get('quiet_hours') or {}, self.config.get('timezone'))

    def event_field(self, lat, lon):
        """Where a landing or takeoff at (lat, lon) happened, as
        (send an alert, airport to name). The account's own field gives
        (True, None), so the alert names it as usual; one of its chosen other
        airports, with away_field_alerts on, gives (True, its ident); anywhere
        else (False, None)."""
        from airports import AT_AIRPORT_NM, is_known, nearest_airport
        if lat is None or lon is None:
            return False, None
        airspace = self.config['airspace']
        home = (self.config.get('airport_code') or '').strip().upper()
        from_home = self.haversine_distance(airspace['center_lat'], airspace['center_lon'], lat, lon)
        ident = nearest_airport(lat, lon)
        if from_home <= AT_HOME_FIELD_NM or (ident and ident.upper() == home):
            return True, None
        # No airport on the list here, or the account's field is not on it
        # (a private strip, a custom code): the field's own point decides.
        if (not ident or not is_known(home)) and from_home <= AT_AIRPORT_NM:
            return True, None
        if ident and self.config.get('away_field_alerts') and ident.upper() in self.config.get('away_airports', ()):
            return True, ident
        return False, None

    def runway_used(self, aircraft_id: str, field: Optional[str], taking_off: bool) -> Optional[str]:
        """The runway of the landing or takeoff just seen at `field` (None: the
        account's own), like "18L", or None when the flight does not show it
        (runways.py). Never stops an alert."""
        try:
            airspace = self.config['airspace']
            away = next((a for a in airspace.get('away') or () if a['ident'] == field), None) if field else None
            at = away or {'lat': airspace['center_lat'], 'lon': airspace['center_lon']}
            return runways.used(
                flight_history.recent(self.user_id, aircraft_id, runways.LOOK_BACK_SECONDS),
                runways.at_airport(field) if field else airspace.get('runways'), taking_off,
                float(away['elevation_ft'] or 0) if away else _field_elevation(airspace),
                pressure.correction_ft(at['lat'], at['lon']) or 0.0)
        except Exception as e:
            print(f"Runway not worked out ({type(e).__name__}: {e})")
            return None

    def should_notify(self, event_type: str, aircraft_id: str) -> bool:
        """Check if enough time has passed since last notification (cooldown)"""
        cooldown_minutes = self.config.get('notification_cooldown_minutes', 1)
        key = f"{aircraft_id}_{event_type}"

        if key in self.last_notifications:
            time_since_last = datetime.now() - self.last_notifications[key]
            if time_since_last < timedelta(minutes=cooldown_minutes):
                return False

        self.last_notifications[key] = datetime.now()
        return True

    async def check_and_notify(self, aircraft_data: dict) -> List[dict]:
        """
        Check aircraft state and determine which notifications to send
        Returns list of notifications to send
        """
        notifications = []

        aircraft_id = aircraft_data['icao24']
        callsign = aircraft_data['callsign']

        # Calculate distance
        if aircraft_data['latitude'] is None or aircraft_data['longitude'] is None:
            return notifications

        airspace = self.config['airspace']
        known = self.aircraft_state.get(aircraft_id, {})
        # What kind of aircraft it is does not come with every position.
        for k in ('category', 'type_code'):
            aircraft_data[k] = aircraft_data.get(k) or known.get(k)
        fix = _fix(aircraft_data, airspace)
        last_fix = known.get('fix')
        if (last_fix is not None and fix.at is not None and last_fix.at is not None
                and last_fix.at <= datetime.utcnow()      # never held back by a time yet to come
                and (last_fix.at - fix.at).total_seconds() > OLDER_FIX_SECONDS):
            return notifications
        # The same position read again (a source repeats its last one for up
        # to a minute) is no news either. Its age keeps counting.
        if (last_fix is not None and not fix.says_ground and known.get('on_ground') is not None
                and (known.get('latitude'), known.get('longitude')) == (aircraft_data['latitude'], aircraft_data['longitude'])
                and fix.at is not None and last_fix.at is not None
                and (fix.at - last_fix.at).total_seconds() <= OLDER_FIX_SECONDS):
            known['last_update'] = datetime.now()
            return notifications
        on_ground = flight_phase.is_on_ground(fix, known.get('on_ground'), last_fix, known.get('ground_pending'))
        # A ground report not believed yet: the next position settles it.
        ground_pending = (known.get('ground_pending') or fix.at) if fix.says_ground and not on_ground else None

        distance_nm = self.haversine_distance(
            airspace['center_lat'], airspace['center_lon'],
            aircraft_data['latitude'], aircraft_data['longitude']
        )

        in_horizontal = distance_nm <= float(airspace['radius_nm'])

        # Check altitude, in feet
        altitude_msl_ft_raw = aircraft_data['baro_altitude']
        field_elev = _field_elevation(airspace)
        if on_ground or altitude_msl_ft_raw is None:
            altitude_agl_ft = 0
            altitude_msl_ft = field_elev
            in_vertical = on_ground
        else:
            altitude_msl_ft = float(altitude_msl_ft_raw)
            altitude_agl_ft = max(0, altitude_msl_ft - field_elev)
            in_vertical = airspace['floor_ft_agl'] <= altitude_agl_ft <= airspace['ceiling_ft_agl']

        in_airspace = in_horizontal and in_vertical

        # Not seen for a long time (out of coverage, parked, switched off): this
        # is a new flight as far as alerts go, so every ring is armed again.
        last_update = self.aircraft_state.get(aircraft_id, {}).get('last_update')
        if last_update is not None and datetime.now() - last_update > timedelta(minutes=REARM_AFTER_MINUTES):
            self.distance_alerts_sent[aircraft_id] = set()
            self.pending_alerts[aircraft_id] = set()

        # Get previous state
        was_in_airspace = self.aircraft_state.get(aircraft_id, {}).get('in_airspace', False)
        was_on_ground = self.aircraft_state.get(aircraft_id, {}).get('on_ground', None)

        # A landing was called while it was unheard, and here it is still on
        # its way in: not a takeoff, it had just not landed yet.
        called_at = known.get('unheard_landing_at')
        if (was_on_ground and not on_ground and called_at is not None and fix.at is not None
                and flight_phase.still_on_final(fix, last_fix, (fix.at - called_at).total_seconds())):
            was_on_ground = False
            known['landing_was_early'] = True
            known['landed'] = False

        # Distance alerts (approaching only) - SEQUENTIAL ZONE CROSSING
        if not on_ground:
            per_aircraft = self.aircraft_alert_distances.get(aircraft_id)
            alert_distances = sorted(
                per_aircraft if per_aircraft else self.config['airspace'].get('alert_distances_nm', [10.0, 5.0, 2.0]),
                reverse=True
            )

            if aircraft_id not in self.distance_alerts_sent:
                self.distance_alerts_sent[aircraft_id] = set()
            pending = self.pending_alerts.setdefault(aircraft_id, set())

            prev_distance = self.aircraft_state.get(aircraft_id, {}).get('last_distance', None)
            max_distance = self.aircraft_state.get(aircraft_id, {}).get('max_distance', None)

            # Track the maximum (farthest) distance
            if max_distance is None or distance_nm > max_distance:
                max_distance = distance_nm

            # Normalize distance float to consistent key e.g. 10.0 -> "10nm", 2.5 -> "2.5nm"
            def dist_key(d):
                return f"{int(d) if d == int(d) else d}nm"

            # Smallest configured distance triggers landing detection
            min_distance = min(alert_distances) if alert_distances else 2.0

            # Arriving, departing or neither (arrivals.py): the ring alerts
            # are for arrivals only.
            state = self.aircraft_state.setdefault(aircraft_id, {})
            sent = self.distance_alerts_sent[aircraft_id]
            heard = ((fix.at or datetime.utcnow()) - datetime(1970, 1, 1)).total_seconds()
            since_last = ((fix.at - last_fix.at).total_seconds()
                          if last_fix is not None and last_fix.at is not None and fix.at is not None else None)
            gap = since_last is not None and since_last > arrivals.GAP_SECONDS
            agl_ft = None if altitude_msl_ft_raw is None else float(altitude_msl_ft_raw) - field_elev
            trend = arrivals.note_height(state, heard, agl_ft)
            track = aircraft_data.get('heading')
            off_field = None
            if track is not None:
                to_field = bearing_to(aircraft_data['latitude'], aircraft_data['longitude'],
                                      airspace['center_lat'], airspace['center_lon'])
                off_field = abs((float(track) - to_field + 180) % 360 - 180)
            if was_on_ground:
                arrivals.on_ground(state)
            may_alert = arrivals.update(
                state, heard, distance_nm, prev_distance, off_field, agl_ft, fix.trusted,
                aircraft_data.get('velocity'), trend, new=gap,
                took_off=was_on_ground is True and distance_nm <= arrivals.NEAR_NM,
                older=since_last is not None and since_last <= 0,
                elsewhere=airports.heading_to_another(
                    aircraft_data['latitude'], aircraft_data['longitude'], None if track is None else float(track),
                    None if altitude_msl_ft_raw is None else float(altitude_msl_ft_raw), arrivals.rate_fpm(trend),
                    float(airspace['center_lat']), float(airspace['center_lon']), self.config.get('airport_code')),
                largest_nm=max(alert_distances, default=10.0))

            quiet = arrivals.quiet_rings([d + RING_BUFFER_NM for d in alert_distances], distance_nm, prev_distance,
                                         gap, fix.reach_nm + 0.5)
            sent.update(dist_key(d) for d in alert_distances if d + RING_BUFFER_NM in quiet)

            # Since when it has been outside each ring it is outside of.
            outside = {} if gap else state.get('outside') or {}
            state['outside'] = outside = {
                dist_key(d): outside.get(dist_key(d), heard)
                for d in alert_distances if distance_nm > d + RING_BUFFER_NM}

            if prev_distance is not None:
                for alert_distance in alert_distances:
                    alert_key = dist_key(alert_distance)

                    # Fire when crossing INTO this alert's zone (threshold extended by buffer).
                    # Each alert only fires for its own crossing — inner alerts don't fire for outer zones.
                    crossed_with_buffer = (
                        prev_distance > (alert_distance + RING_BUFFER_NM) and
                        distance_nm <= (alert_distance + RING_BUFFER_NM)
                    )
                    # A ring crossed earlier but held back (not arriving, or
                    # not lined up yet), and the aircraft is still inside it.
                    if alert_key in outside:
                        pending.discard(alert_key)
                    still_waiting = alert_key in pending

                    if (crossed_with_buffer or still_waiting) and alert_key not in sent:
                        # Held rather than dropped: it goes out if the
                        # aircraft turns in while still inside the ring.
                        if not may_alert:
                            pending.add(alert_key)
                            continue

                        # Approach corridor filter: not lined up with a runway
                        # yet. Hold the alert rather than drop it, so it fires
                        # if the aircraft lines up while still inside the ring.
                        rwy_headings = approach_headings(airspace) if airspace.get('approach_corridor_enabled') else []
                        if rwy_headings:
                            track = aircraft_data.get('track') or aircraft_data.get('heading')
                            if track is not None and not heading_allowed(track, rwy_headings):
                                pending.add(alert_key)
                                continue
                        pending.discard(alert_key)

                        # Send the distance alert
                        if self.should_notify(f'distance_{alert_distance}', aircraft_id):
                            speed_kts = aircraft_data.get('velocity')
                            eta_minutes = eta.shown(distance_nm, speed_kts)
                            eta.note(self.aircraft_state.setdefault(aircraft_id, {}), datetime.utcnow(),
                                     self.config.get('airport_code'), alert_key, distance_nm, speed_kts,
                                     eta.minutes(distance_nm, speed_kts), aircraft_data.get('category'),
                                     pressure.wind(airspace['center_lat'], airspace['center_lon']))
                            notifications.append({
                                'type': alert_key,
                                'tail': callsign,
                                'distance': distance_nm,
                                'altitude': altitude_msl_ft,
                                'eta': eta_minutes,
                                'speed': speed_kts or 0,
                                'time': datetime.now()
                            })
                            self.distance_alerts_sent[aircraft_id].add(alert_key)

                        # Mark as ready for landing detection once smallest distance is crossed sequentially
                        if alert_distance == min_distance:
                            larger_distances = [d for d in alert_distances if d > min_distance]
                            all_crossed = all(dist_key(d) in self.distance_alerts_sent[aircraft_id] for d in larger_distances)
                            if larger_distances and all_crossed:
                                self.aircraft_state.setdefault(aircraft_id, {})['landing_ready'] = True

            # Each ring is armed again once the aircraft has been away from it
            # (arrivals.been_away: well outside, or a little outside for a while).
            # Only re-arming them all beyond the largest ring missed every
            # alert on the next arrival after a local flight that stayed
            # inside it (out to 12 nm and back, with a 15 nm ring).
            # A ring that fired in the last RING_REPEAT_MINUTES waits until
            # the aircraft has left every ring: an extended downwind or a
            # vector out and back is the same arrival.
            reset_distance = rearm_at(max(alert_distances)) if alert_distances else 12.0
            for d in alert_distances:
                if arrivals.been_away(d, distance_nm, heard - outside.get(dist_key(d), heard)):
                    fired_at = self.last_notifications.get(f"{aircraft_id}_distance_{d}")
                    if (fired_at is not None and distance_nm <= reset_distance
                            and datetime.now() - fired_at < timedelta(minutes=RING_REPEAT_MINUTES)):
                        continue
                    self.distance_alerts_sent[aircraft_id].discard(dist_key(d))
                    pending.discard(dist_key(d))

            if distance_nm > reset_distance:
                if aircraft_id in self.aircraft_state:
                    self.aircraft_state[aircraft_id]['max_distance'] = distance_nm
                    self.aircraft_state[aircraft_id]['landed'] = False

            if aircraft_id not in self.aircraft_state:
                self.aircraft_state[aircraft_id] = {}
            self.aircraft_state[aircraft_id]['last_distance'] = distance_nm
            self.aircraft_state[aircraft_id]['max_distance'] = max_distance


        if on_ground:
            arrivals.on_ground(self.aircraft_state.setdefault(aircraft_id, {}))

        # Takeoff: was on ground, now airborne.
        # First heard again well above the field, it took off some time ago.
        height_ft = fix.agl if fix.near and fix.agl is not None else altitude_agl_ft
        if was_on_ground is True and on_ground is False and height_ft <= 1500:
            # A departure is not an arrival: the rings it took off inside stay
            # quiet until it has been well outside them again. Without this, a
            # pattern or a turn back after take-off "crossed 2 nm".
            rings = self.aircraft_alert_distances.get(aircraft_id) or airspace.get('alert_distances_nm', [10.0, 5.0, 2.0])
            sent = self.distance_alerts_sent.setdefault(aircraft_id, set())
            for d in rings:
                d = float(d)
                if distance_nm <= d + RING_BUFFER_NM:
                    sent.add(f"{int(d) if d == int(d) else d}nm")
                    self.pending_alerts.get(aircraft_id, set()).discard(f"{int(d) if d == int(d) else d}nm")
            # A new flight: rings that fired on the way in no longer wait out
            # RING_REPEAT_MINUTES, only the usual distance.
            for k in [k for k in self.last_notifications if k.startswith(f"{aircraft_id}_distance_")]:
                del self.last_notifications[k]
            # Where it lifted off: its last position on the ground.
            prev = self.aircraft_state.get(aircraft_id, {})
            report, field = self.event_field(prev.get('latitude', aircraft_data['latitude']),
                                             prev.get('longitude', aircraft_data['longitude']))
            if report and self.should_notify('takeoff', aircraft_id):
                notifications.append({
                    **({'airport': field} if field else {}),
                    'type': 'takeoff',
                    'tail': callsign,
                    'distance': distance_nm,
                    'altitude': altitude_msl_ft,
                    'speed': aircraft_data.get('velocity') or 0,
                    'runway': self.runway_used(aircraft_id, field, True),
                    'time': datetime.now(),
                })
            self.aircraft_state[aircraft_id]['landed'] = False

        # Landing: was airborne, now on ground, at the account's field or one
        # of its chosen other airports (event_field).
        report, field = (self.event_field(aircraft_data['latitude'], aircraft_data['longitude'])
                         if was_on_ground is False and on_ground else (False, None))
        if (report and known.get('landing_was_early') and called_at is not None and fix.at is not None
                and (fix.at - called_at).total_seconds() <= flight_phase.SAME_LANDING_SECONDS):
            report = False      # the landing already called, a little early
        if was_on_ground is False and on_ground:
            known['landing_was_early'] = False
            if report and not field:
                eta.landed(known, datetime.utcnow())
            known.pop('eta_notes', None)
        if report:
            if self.should_notify('landing', aircraft_id):
                notifications.append({
                    **({'airport': field} if field else {}),
                    'type': 'landing',
                    'tail': callsign,
                    'distance': distance_nm,
                    'altitude': altitude_msl_ft,
                    'runway': self.runway_used(aircraft_id, field, False),
                    'time': datetime.now(),
                })
                if aircraft_id not in self.aircraft_state:
                    self.aircraft_state[aircraft_id] = {}
                self.aircraft_state[aircraft_id]['landed'] = True

        # Update state
        if aircraft_id not in self.aircraft_state:
            self.aircraft_state[aircraft_id] = {}

        self.aircraft_state[aircraft_id].update({
            'in_airspace': in_airspace,
            'on_ground': on_ground,
            'ground_pending': ground_pending,
            'landed_unheard': False,
            'last_update': datetime.now(),
            'fix': fix,
            'category': aircraft_data.get('category'),
            'type_code': aircraft_data.get('type_code'),
            # The position before this one (the same one read again is not it).
            'fix_before': (last_fix if last_fix is None or last_fix.at != fix.at
                           and abs((fix.at - last_fix.at).total_seconds()) >= 2 else known.get('fix_before')),
            'latitude': aircraft_data['latitude'],
            'longitude': aircraft_data['longitude'],
            'altitude_agl': altitude_agl_ft,
            'altitude_msl': altitude_msl_ft,
            'velocity': aircraft_data.get('velocity'),
            'heading': aircraft_data.get('heading'),
        })

        return notifications

    def landed_unheard(self, aircraft_id: str, network_down_at: Optional[datetime] = None) -> List[dict]:
        """A landing for an aircraft last heard on its way in and not since
        (flight_phase.has_landed_unheard), once. It is then on the ground as
        far as the next takeoff is concerned. Time with no network answering
        does not count: every aircraft would look lost."""
        state = self.aircraft_state.get(aircraft_id) or {}
        fix = state.get('fix')
        if fix is None or fix.at is None or state.get('on_ground') is not False:
            return []
        now = datetime.utcnow()
        since = max(fix.at, network_down_at) if network_down_at is not None else fix.at
        if not flight_phase.has_landed_unheard(fix, state.get('fix_before'), (now - since).total_seconds()):
            return []
        report, field = self.event_field(state.get('latitude'), state.get('longitude'))
        same = (state.get('landing_was_early') and state.get('unheard_landing_at') is not None
                and (now - state['unheard_landing_at']).total_seconds() <= flight_phase.SAME_LANDING_SECONDS)
        state.update(on_ground=True, landed=True, landed_unheard=True, landing_was_early=False)
        if not same:
            state['unheard_landing_at'] = now
            if report and not field:
                eta.landed(state, now)
        state.pop('eta_notes', None)
        if not report or same or not self.should_notify('landing', aircraft_id):
            return []
        return [{
            **({'airport': field} if field else {}),
            'type': 'landing',
            'tail': self.aircraft_to_track.get(aircraft_id),
            'distance': fix.nm,
            'altitude': state.get('altitude_msl', 0),
            'runway': self.runway_used(aircraft_id, field, False),
            'time': datetime.now(),
        }]


class CloudAircraftTracker:
    """
    Global aircraft tracker that tracks for ALL users
    Runs 24/7 in the cloud
    """

    def __init__(self):
        self.user_trackers: Dict[str, UserTracker] = {}
        self.running = False
        self.task = None
        self.flights_task = None
        self.sms_stop_last_sent_date = None
        self.whatsapp_stop_last_sent_date = None
        self._discord_last_sent: Dict[str, float] = {}  # webhook_url → last send timestamp

    async def start(self):
        """Start the global tracker"""
        # Nothing was listening until now, so an aircraft remembered from
        # before the restart has not been silent for that time.
        self._network_down_at = datetime.utcnow()
        self.running = True
        self.task = asyncio.create_task(self.tracking_loop())

    async def stop(self):
        """Stop the global tracker"""
        self.running = False
        if self.task:
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass

    def remove_user(self, user_id: str):
        """Remove a user from active tracking (e.g. after subscription cancellation)."""
        self.user_trackers.pop(user_id, None)

    async def update_user_aircraft(self, user_id: str, db: Session):
        """Update tracked aircraft for a user"""
        # Get user configuration
        user = db.query(User).filter(User.id == user_id).first()
        if not user:
            return

        # No live plan, no tracking: a free or lapsed account is not polled for
        # and gets no alerts until it starts a trial or subscribes.
        if live_license(db, user) is None:
            self.user_trackers.pop(user_id, None)
            return

        airport_config = db.query(AirportConfig).filter(AirportConfig.user_id == user_id).first()
        if not airport_config:
            # No config yet, skip
            return

        # Read before anything else is loaded: on an un-migrated database this
        # rolls the session back.
        runway_headings = read_optional_column(db, airport_config, "approach_runway_headings")
        away_field_alerts = bool(read_optional_column(db, airport_config, "away_field_alerts"))
        quiet_zone = read_optional_column(db, airport_config, "timezone")
        from airports import clean_idents
        away_airports = set(clean_idents(read_optional_column(db, airport_config, "away_airports")))

        aircraft = db.query(Aircraft).filter(
            Aircraft.user_id == user_id,
            Aircraft.active == True
        ).order_by(Aircraft.created_at, Aircraft.id).all()
        # The free feeder plan follows its first 5; the rest are paused.
        cap = tracked_aircraft_limit(plan_tier(db, user))
        if cap is not None:
            aircraft = aircraft[:cap]

        if not aircraft:
            # No aircraft to track, remove tracker
            if user_id in self.user_trackers:
                del self.user_trackers[user_id]
            return

        # Build config dict
        config = {
            'airspace': {
                'center_lat': airport_config.latitude,
                'center_lon': airport_config.longitude,
                'field_elevation_ft_msl': airport_config.elevation_ft_msl,
                'radius_nm': airport_config.radius_nm,
                'floor_ft_agl': airport_config.floor_ft_agl,
                'ceiling_ft_agl': airport_config.ceiling_ft_agl,
                'query_radius_nm': airport_config.query_radius_nm,
                'alert_distances_nm': [float(d) for d in airport_config.alert_distances_nm],
                'approach_corridor_enabled': airport_config.approach_corridor_enabled or False,
                'approach_runway_heading': airport_config.approach_runway_heading,
                'approach_runway_headings': runway_headings,
                'runway_info': airport_config.runway_info,
            },
            'airport_code': airport_config.airport_code or '',
            'away_field_alerts': away_field_alerts,
            'away_airports': away_airports,
            'notification_cooldown_minutes': 1,
            'quiet_hours': {
                'enabled': airport_config.quiet_hours_enabled,
                'start': airport_config.quiet_hours_start,
                'end': airport_config.quiet_hours_end
            },
            'timezone': quiet_hours.zone_of(quiet_zone, airport_config.latitude, airport_config.longitude),
            'airport_timezone': quiet_hours.airport_zone(airport_config.latitude, airport_config.longitude),
        }

        aircraft_list = [
            {
                'tail_number': a.tail_number,
                'icao24': a.icao24,
                'friendly_name': a.friendly_name,
                'alert_distances': [float(d) for d in a.alert_distances] if a.alert_distances else None
            }
            for a in aircraft
        ]

        # Create or update tracker, keeping what the old one knew about flights
        # in progress.
        fresh = UserTracker(user_id, config, aircraft_list)
        old = self.user_trackers.get(user_id)
        if old is not None:
            fresh.adopt_state(old)
        else:
            tracker_memory.restore(user_id, fresh)
        self.user_trackers[user_id] = fresh

    async def update_team_aircraft(self, team_id: str, db: Session):
        """Update tracked aircraft for a team (reads TeamAirportConfig + TeamAircraft)."""
        from models import Team, TeamAirportConfig, TeamAircraft
        import uuid as _uuid
        try:
            team_uuid = _uuid.UUID(team_id)
        except ValueError:
            return

        config_row = db.query(TeamAirportConfig).filter(
            TeamAirportConfig.team_id == team_uuid, TeamAirportConfig.is_active == True
        ).first()
        if not config_row:
            config_row = db.query(TeamAirportConfig).filter(TeamAirportConfig.team_id == team_uuid).first()
        if not config_row:
            return

        aircraft_rows = db.query(TeamAircraft).filter(
            TeamAircraft.team_id == team_uuid,
            TeamAircraft.active == True
        ).all()

        tracker_key = f"team:{team_id}"

        if not aircraft_rows:
            self.user_trackers.pop(tracker_key, None)
            return

        config = {
            'airspace': {
                'center_lat': config_row.latitude,
                'center_lon': config_row.longitude,
                'field_elevation_ft_msl': config_row.elevation_ft_msl,
                'radius_nm': config_row.radius_nm,
                'floor_ft_agl': config_row.floor_ft_agl,
                'ceiling_ft_agl': config_row.ceiling_ft_agl,
                'query_radius_nm': config_row.query_radius_nm,
                'alert_distances_nm': [float(d) for d in config_row.alert_distances_nm],
                'approach_corridor_enabled': config_row.approach_corridor_enabled or False,
                'approach_runway_heading': config_row.approach_runway_heading,
            },
            'airport_code': config_row.airport_code or '',
            'notification_cooldown_minutes': 1,
            'quiet_hours': {
                'enabled': config_row.quiet_hours_enabled,
                'start': config_row.quiet_hours_start,
                'end': config_row.quiet_hours_end,
            },
            'timezone': quiet_hours.zone_of(None, config_row.latitude, config_row.longitude),
        }

        aircraft_list = [
            {
                'tail_number': a.tail_number,
                'icao24': a.icao24,
                'friendly_name': a.friendly_name,
                'alert_distances': [float(d) for d in a.alert_distances] if a.alert_distances else None,
            }
            for a in aircraft_rows
        ]

        fresh = UserTracker(tracker_key, config, aircraft_list)
        if tracker_key not in self.user_trackers:
            tracker_memory.restore(tracker_key, fresh)
        self.user_trackers[tracker_key] = fresh

    def cycle_seconds(self) -> int:
        """How often the tracker runs: as often as TRACK_MIN_CYCLE_SECONDS
        while FlyItalyADSB's monthly allowance covers it for this many
        aircraft, slower as aircraft are added."""
        import math
        if not FLYITALY_API_KEY:
            return TRACK_MAX_CYCLE_SECONDS_NO_FIA
        icaos = {i for t in list(self.user_trackers.values()) for i in t.aircraft_to_track}
        batches = max(1, math.ceil(len(icaos) / FLYITALY_BATCH))
        return max(TRACK_MIN_CYCLE_SECONDS, math.ceil(batches * 31 * 86400 / FLYITALY_MONTHLY_TARGET))

    async def tracking_loop(self):
        """Main tracking loop: every cycle_seconds() (10 s with up to 50
        aircraft). Saves run at most every 30 s and the escalation check every
        60 s, whatever the cycle."""
        import time as _time
        last_save = last_escalation = 0.0
        flights_minute = None
        pressure_task = None
        while self.running:
            started = _time.monotonic()
            try:
                await self.track_all_users()
                if started - last_save >= 30:
                    last_save = started
                    _save_flight_trails()
                    save_memory(self.user_trackers)
                    coverage.flush(SessionLocal)
                heard.flush(SessionLocal)
                eta.flush(SessionLocal)
                if pressure_task is None or pressure_task.done():
                    # On the side: tracking never waits for the weather.
                    pressure_task = asyncio.create_task(pressure.refresh([
                        spot for t in list(self.user_trackers.values())
                        for spot in [(t.config['airspace']['center_lat'], t.config['airspace']['center_lon'])]
                        + [(a['lat'], a['lon']) for a in t.config['airspace'].get('away') or ()]]))
                # Overdue flights, once each minute as it begins. On the side
                # too, and never two at once: see flights.watch.
                if flights_minute != int(_time.time() // 60) and (self.flights_task is None or self.flights_task.done()):
                    flights_minute = int(_time.time() // 60)
                    self.flights_task = asyncio.create_task(flights.watch(self, SessionLocal))
                if started - last_escalation >= 60:
                    last_escalation = started
                    await self.run_escalation_check()
                    await self._auto_link_expected_arrivals()
            except Exception as e:
                print(f"Error in tracking loop: {type(e).__name__}: {e}")
            cycle = self.cycle_seconds()
            if cycle != getattr(self, "_logged_cycle", None):
                self._logged_cycle = cycle
                print(f"Tracking every {cycle} s")
            await asyncio.sleep(max(1.0, cycle - (_time.monotonic() - started)))

    async def fetch_adsb(self, icaos: List[str]):
        """adsb.lol's latest for these aircraft: ({icao24: aircraft}, ok).

        Each try gets ADSB_TRY_SECONDS and a failed one is tried again, all
        inside ADSB_BUDGET_SECONDS. One 30 s try used to be the only one, and
        about 1 request in 11 timed out: a whole cycle with no network data
        for anybody. HTTP 4xx is not retried (asking again will not help, and
        hammering after a 403 or 429 is how a host gets blocked)."""
        url = f"https://api.adsb.lol/v2/icao/{','.join(icaos)}"
        key_header = {"x-api-key": ADSBLOL_API_KEY} if ADSBLOL_API_KEY else None
        clock = asyncio.get_running_loop().time
        # After a refusal, not asked again until its allowance resets.
        if clock() < getattr(self, "_adsb_next_ok", 0.0):
            return {}, False
        started = clock()
        attempts, error = 0, None
        async with aiohttp.ClientSession() as session:
            while attempts < ADSB_MAX_TRIES:
                left = ADSB_BUDGET_SECONDS - (clock() - started)
                if left < 3:
                    break
                attempts += 1
                try:
                    timeout = aiohttp.ClientTimeout(total=min(ADSB_TRY_SECONDS, left), sock_connect=5)
                    async with session.get(url, timeout=timeout, headers=key_header) as response:
                        headers = getattr(response, "headers", None) or {}
                        self._note_adsb_allowance(headers)
                        if response.status == 429:
                            self._adsb_next_ok = clock() + adsb_refused_for(headers)
                        if response.status == 200:
                            data = await response.json()
                            lookup = {}
                            for ac in data.get('ac') or []:
                                icao = (ac.get('hex') or '').lower()
                                if icao:
                                    lookup[icao] = ac
                            coverage.record_fetch(True, attempts, clock() - started, error, len(icaos))
                            if attempts > 1:
                                print(f"adsb.lol answered on try {attempts} after {error}")
                            return lookup, True
                        error = f"HTTP {response.status}"
                        if 400 <= response.status < 500:
                            await _log_refusal(response)
                            break
                except asyncio.TimeoutError:
                    error = "timeout"
                except Exception as e:
                    error = type(e).__name__
                if attempts < ADSB_MAX_TRIES:
                    await asyncio.sleep(ADSB_RETRY_PAUSE_SECONDS)
        coverage.record_fetch(False, attempts, clock() - started, error, len(icaos))
        print(f"adsb.lol failed ({error}, {attempts} tries) for {len(icaos)} aircraft; using ground stations only this cycle")
        return {}, False

    async def fetch_flyitaly(self, icaos: List[str]):
        """FlyItalyADSB's latest for these aircraft: ({icao24: aircraft}, ok).
        Same readsb format as adsb.lol. One try per batch of 50; after a 429
        it waits as long as Retry-After says before asking again."""
        if not FLYITALY_API_KEY or not icaos:
            return {}, False
        clock = asyncio.get_running_loop().time
        if clock() < getattr(self, "_flyitaly_pause_until", 0.0):
            return {}, False
        started = clock()
        lookup, error, ok = {}, None, True
        async with aiohttp.ClientSession(headers={"X-Api-Key": FLYITALY_API_KEY}) as session:
            for i in range(0, len(icaos), FLYITALY_BATCH):
                url = FLYITALY_URL + ",".join(icaos[i:i + FLYITALY_BATCH])
                try:
                    timeout = aiohttp.ClientTimeout(total=FLYITALY_TRY_SECONDS, sock_connect=5)
                    async with session.get(url, timeout=timeout) as response:
                        if response.status == 200:
                            data = await response.json()
                            for ac in data.get('ac') or []:
                                icao = (ac.get('hex') or '').lower()
                                if icao:
                                    lookup[icao] = ac
                            continue
                        error, ok = f"HTTP {response.status}", False
                        if response.status == 429:
                            # Pause first, so a header that cannot be read still pauses.
                            self._flyitaly_pause_until = clock() + 60.0
                            try:
                                wait = float(response.headers.get("Retry-After", "60"))
                                self._flyitaly_pause_until = clock() + min(max(wait, 30.0), 3600.0)
                            except (AttributeError, TypeError, ValueError):
                                pass
                        if 400 <= response.status < 500:
                            await _log_refusal(response, "FlyItalyADSB")
                            break
                except asyncio.TimeoutError:
                    error, ok = "timeout", False
                except Exception as e:
                    error, ok = type(e).__name__, False
        coverage.record_fetch(ok, 1, clock() - started, error, len(icaos), source="FlyItalyADSB")
        if not ok:
            print(f"FlyItalyADSB failed ({error}) for {len(icaos)} aircraft")
        return lookup, ok

    async def fetch_network(self, icaos: List[str]):
        """The network's positions, merged per aircraft by the fresher one.
        Returns (lookup, any source answered).

        FlyItalyADSB is asked every cycle (cycle_seconds). adsb.lol, which allows us 500
        requests a day, is asked for every aircraft whenever its turn comes
        (_adsb_turn): spread so the whole allowance is used while something
        is flying, and at once (at most a minute apart) for an aircraft near
        its field that FlyItalyADSB has lost. Without a FlyItalyADSB key,
        adsb.lol is the only source and is asked every cycle as before."""
        if not FLYITALY_API_KEY:
            return await self.fetch_adsb(icaos)
        fia, fia_ok = await self.fetch_flyitaly(icaos)
        known = fia if fia_ok else {}
        urgent = any(self._lost_near_field(i, known.get(i)) for i in icaos)
        flying = urgent or any(self._flying(i, known.get(i)) for i in icaos)
        # FlyItalyADSB down: nothing tells us what is flying, so adsb.lol
        # keeps its turns even when nothing was. And while nothing flies it
        # is still the second lookout (ADSB_LOOKOUT_SECONDS*).
        import time as _time
        last = (getattr(self, "_adsb_sent", None) or [None])[-1]
        lookout_s = ADSB_LOOKOUT_SECONDS_KEYED if ADSBLOL_API_KEY else ADSB_LOOKOUT_SECONDS
        lookout = last is None or _time.monotonic() - last >= lookout_s
        adsb, adsb_ok = {}, False
        if (flying or not fia_ok or lookout) and self._adsb_turn(urgent):
            adsb, adsb_ok = await self.fetch_adsb(list(icaos))
        return _merge_sources(adsb, fia), adsb_ok or fia_ok

    def _states(self, icao24: str):
        for t in list(self.user_trackers.values()):
            st = t.aircraft_state.get(icao24)
            if st and not st.get('on_ground') and not st.get('landed') \
                    and isinstance(st.get('last_update'), datetime):
                yield st, (datetime.now() - st['last_update']).total_seconds()

    def _lost_near_field(self, icao24: str, fia_ac: Optional[dict]) -> bool:
        """Heard airborne near its field in the last few minutes, and
        FlyItalyADSB has no fresh position for it: an approach or landing
        alert depends on it."""
        seen = (fia_ac or {}).get('seen_pos')
        if isinstance(seen, (int, float)) and seen <= ADSB_FRESH_SECONDS:
            return False
        for st, quiet in self._states(icao24):
            near = (st.get('last_distance') if st.get('last_distance') is not None else 999) <= BACKUP_NEAR_NM
            if near and quiet <= BACKUP_RECENT_SECONDS:
                return True
        return False

    def _flying(self, icao24: str, fia_ac: Optional[dict]) -> bool:
        ac = fia_ac or {}
        seen = ac.get('seen_pos')
        if isinstance(seen, (int, float)) and seen <= 60 and ac.get('alt_baro') not in (None, 'ground'):
            return True
        return any(quiet <= FLYING_RECENT_SECONDS for _, quiet in self._states(icao24))

    def _note_adsb_allowance(self, headers) -> None:
        """What adsb.lol says is left of its allowance, from any answer."""
        import time as _time
        try:
            left = int(headers.get('x-ratelimit-remaining'))
            reset = float(headers.get('x-ratelimit-reset'))
        except (TypeError, ValueError, AttributeError):
            return
        self._adsb_left = left
        self._adsb_reset_at = _time.monotonic() + reset
        if _time.monotonic() - getattr(self, "_adsb_logged_at", -1e9) >= 1800:
            self._adsb_logged_at = _time.monotonic()
            print(f"adsb.lol allowance: {left} requests left, resets in {reset / 3600:.1f} h")

    def _adsb_turn(self, urgent: bool = False) -> bool:
        """Whether adsb.lol may be asked now. Spaced so what is left of its
        allowance lasts until it resets (at most every ADSB_MIN_SECONDS); an
        urgent request waits at most ADSB_URGENT_SECONDS. Counts the request
        it allows."""
        import time as _time
        now = _time.monotonic()
        sent = getattr(self, "_adsb_sent", None)
        if sent is None:
            sent = self._adsb_sent = []
        while sent and now - sent[0] > 86400:
            sent.pop(0)
        left = getattr(self, "_adsb_left", None)
        reset_at = getattr(self, "_adsb_reset_at", 0.0)
        if left is not None and reset_at <= now:
            # Its count has reset since the last answer: a fresh allowance.
            self._adsb_left = left = None
            sent.clear()
        if ADSBLOL_API_KEY:
            # Keyed: our own share of the day, to the next 00:00 UTC, and never
            # faster than adsb.lol's own count (headers) allows either.
            from datetime import timezone as _tz
            utc = datetime.now(_tz.utc)
            gone = utc.hour * 3600 + utc.minute * 60 + utc.second
            if not hasattr(self, "_adsb_key_day"):
                # Just started: what was spent before the restart is unknown.
                self._adsb_key_day = utc.date()
                self._adsb_key_used = int(ADSB_KEY_DAILY_BUDGET * gone / 86400)
            elif self._adsb_key_day != utc.date():
                self._adsb_key_day, self._adsb_key_used = utc.date(), 0
            spend = ADSB_KEY_DAILY_BUDGET - ADSB_SPARE - self._adsb_key_used
            if spend <= 0:
                return False
            to_midnight = 86400 - gone
            pace = max(ADSB_KEY_MIN_SECONDS, to_midnight / spend)
            if left is not None:
                if left - ADSB_SPARE <= 0:
                    return False
                pace = max(pace, (reset_at - now) / (left - ADSB_SPARE))
        elif left is not None:
            spend = left - ADSB_SPARE
            if spend <= 0:
                return False
            pace = max(ADSB_MIN_SECONDS, (reset_at - now) / spend)
        else:
            if len(sent) >= ADSB_DAILY_BUDGET:
                return False
            pace = 86400 / ADSB_DAILY_BUDGET
        wait = min(pace, ADSB_URGENT_SECONDS) if urgent else pace
        if sent and now - sent[-1] < wait:
            return False
        sent.append(now)
        if ADSBLOL_API_KEY:
            self._adsb_key_used += 1
        return True

    async def track_all_users(self):
        """Track aircraft for all active users using a single ICAO-based API call"""
        if not self.user_trackers:
            return

        # Collect all unique ICAOs across every user
        all_icaos: set = set()
        for tracker in self.user_trackers.values():
            all_icaos.update(tracker.aircraft_to_track.keys())

        if not all_icaos:
            return

        # adsb.lol and FlyItalyADSB together, merged by freshness. A failure
        # of both no longer ends the cycle: ground stations can still cover
        # their own aircraft without them.
        icao_lookup, adsb_ok = await self.fetch_network(sorted(all_icaos))
        cycle_at = datetime.utcnow()
        if not adsb_ok:
            self._network_down_at = cycle_at

        # Iterate a snapshot — request handlers mutate user_trackers across the
        # awaits below, which would otherwise raise "dictionary changed size
        # during iteration" and drop the whole polling cycle.
        for user_id, tracker in list(self.user_trackers.items()):
            try:
                # The account's own receiver, when it has heard an aircraft in
                # the last 30 seconds, is preferred: it hears the aircraft down
                # to the runway, where public coverage often drops out. Out of
                # its range, adsb.lol covers the aircraft.
                gs_positions, gs_at = _gs.fresh_ground_positions(str(user_id))

                for icao24 in list(tracker.aircraft_to_track):
                    tail = tracker.aircraft_to_track[icao24]
                    ground_fix = _fresh_ground_fix(gs_positions.get(icao24))
                    adsb = icao_lookup.get(icao24)
                    _observe_coverage(str(user_id), icao24, tail, tracker.config['airspace'],
                                      adsb, ground_fix, adsb_ok, gs_at is not None, cycle_at)
                    if adsb is not None:
                        heard.note_network(icao24, adsb)
                    if ground_fix is None and adsb is None:
                        continue
                    from_adsb = _aircraft_from_adsb(icao24, tail, adsb, tracker.config['airspace']) if adsb is not None else None
                    # The flight so far, for the Live Map's trail. The
                    # receiver's own fixes are added as they arrive.
                    if from_adsb is not None and isinstance(adsb.get('seen_pos'), (int, float)) and adsb['seen_pos'] <= 60:
                        heard_at = datetime.utcnow() - timedelta(seconds=float(adsb['seen_pos']))
                        flight_trails.record(
                            str(user_id), icao24, from_adsb['latitude'], from_adsb['longitude'], from_adsb['on_ground'],
                            heard_at,
                        )
                        alt = adsb.get('alt_baro')
                        flight_history.record(
                            str(user_id), icao24, tail, heard_at, from_adsb['latitude'], from_adsb['longitude'],
                            alt if isinstance(alt, (int, float)) else None, adsb.get('gs'), adsb.get('track'),
                            from_adsb['on_ground'], adsb.get('_src', 'adsb.lol'))
                    if ground_fix is None:
                        aircraft_dict = from_adsb
                    else:
                        aircraft_dict = _aircraft_from_ground(icao24, tail, ground_fix, tracker.config['airspace'])
                        # Landings and takeoffs follow the network while its fix
                        # is recent and about as new as the receiver's: that is
                        # what reports each lap of pattern work. The receiver
                        # decides when the network has lost the aircraft (low,
                        # close to the field) or is behind.
                        seen_pos = adsb.get('seen_pos') if adsb is not None else None
                        if (from_adsb is not None and seen_pos is not None and seen_pos <= ADSB_FRESH_SECONDS
                                and (aircraft_dict['fix_at'] - from_adsb['fix_at']).total_seconds() <= OLDER_FIX_SECONDS):
                            for k in ('says_ground', 'baro_altitude', 'altitude_corrected', 'velocity'):
                                aircraft_dict[k] = from_adsb[k]

                    notifications = await tracker.check_and_notify(aircraft_dict)
                    await self._emergency_alert(user_id, tracker, icao24, adsb, ground_fix)
                    self._claims_follow_flight(user_id, notifications)
                    notifications = self._drop_recent_repeats(user_id, notifications)
                    if notifications and not tracker.in_quiet_hours():
                        await self.send_notifications(user_id, notifications)

                # Lost from sight on the way in: landed below coverage. Judged
                # by when it was last heard, whether or not a source still
                # repeats that old position. Skipped when the network could
                # not be asked: every aircraft would look lost.
                if adsb_ok:
                    for icao24 in list(tracker.aircraft_to_track):
                        notifications = tracker.landed_unheard(icao24, getattr(self, '_network_down_at', None))
                        self._claims_follow_flight(user_id, notifications)
                        notifications = self._drop_recent_repeats(user_id, notifications)
                        if notifications and not tracker.in_quiet_hours():
                            await self.send_notifications(user_id, notifications)

            except Exception as e:
                import traceback
                print(f"Error tracking for user {user_id}: {e}")
                traceback.print_exc()

    async def _emergency_alert(self, user_id: str, tracker: UserTracker, icao24: str, adsb, ground_fix) -> None:
        """An emergency squawk (squawk.py) goes out at once and on its own, so
        quiet hours still hold everything else. Never raises."""
        notification = squawk.check(tracker, icao24, adsb, ground_fix, datetime.utcnow())
        if notification is None:
            return
        try:
            await self.send_notifications(user_id, [notification])
        except Exception as e:
            print(f"Emergency alert not sent for {notification['tail']}: {type(e).__name__}")

    def _claims_follow_flight(self, user_id: str, notifications: List[dict]) -> None:
        """A claim ends soon after its aircraft lands at the home field and
        gets its time back when it takes off (orgs.py). From the events
        themselves, whether or not anybody is told about them; one query for
        each landing or takeoff, none otherwise. Never holds up an alert."""
        if str(user_id).startswith('team:'):
            return
        # 'airport' is only there for events at another airport.
        events = [(n.get('tail'), n['type']) for n in notifications
                  if n.get('type') in ('landing', 'takeoff') and not n.get('airport')]
        if not events:
            return
        flights.note(user_id, events)
        db = None
        try:
            db = SessionLocal()
            orgs.claims_follow_flight(db, user_id, events)
        except Exception as e:
            print(f"Claims not moved with the flight: {type(e).__name__}: {e}")
            if db is not None:
                db.rollback()
        finally:
            if db is not None:
                db.close()

    def _drop_recent_repeats(self, user_id: str, notifications: List[dict]) -> List[dict]:
        """Landings and takeoffs already logged for this aircraft in the last few
        minutes, by any path (a restart, the signal-loss fallback, an older
        receiver that reported them itself), are not sent again."""
        events = [n for n in notifications if n.get('type') in ('landing', 'takeoff')]
        if not events:
            return notifications
        _db = SessionLocal()
        try:
            since = datetime.utcnow() - timedelta(minutes=REPEAT_WINDOW_MINUTES)
            drop = set()
            for n in events:
                hit = _db.query(NotificationLog).filter(
                    NotificationLog.user_id == user_id,
                    NotificationLog.aircraft_tail == n.get('tail'),
                    NotificationLog.alert_type == n['type'],
                    NotificationLog.sent_at >= since,
                ).first()
                if hit:
                    drop.add(id(n))
        except Exception as e:
            print(f"Repeat check failed, sending anyway: {type(e).__name__}: {e}")
            return notifications
        finally:
            _db.close()
        return [n for n in notifications if id(n) not in drop]

    def quiet_now(self, user_id: str) -> bool:
        """Whether quiet hours hold this account's alerts back right now."""
        try:
            tracker = self.user_trackers.get(user_id)
            return bool(tracker and tracker.in_quiet_hours())
        except Exception as e:
            print(f"Quiet hours not read: {type(e).__name__}")
            return False

    async def send_notifications(self, user_id: str, notifications: List[dict]):
        """Send notifications via configured integrations"""
        db = SessionLocal()
        try:
            # Team tracker keys are prefixed with "team:" — route directly to team notification path
            if user_id.startswith("team:"):
                team_id = user_id[5:]
                await self._send_team_notifications_by_id(team_id, notifications, db)
                db.commit()
                return

            user = db.query(User).filter(User.id == user_id).first()
            # Per-event routing: integrations the user switched off per alert type.
            routing = read_optional_column(db, user, "routing")
            # "free" (no live licence) has no channels, so a plan that lapsed
            # since this account was loaded stops alerting here.
            tier = plan_tier(db, user)

            alert_settings = {
                s.alert_type: s.message_template
                for s in db.query(AlertSetting).filter(AlertSetting.user_id == user_id).all()
            }

            if tier.startswith("team-"):
                await self._send_team_notifications(user_id, user, notifications, alert_settings, db)
            else:
                allowed_channels = send_channels_for_tier(tier)
                integrations = [
                    i for i in db.query(Integration).filter(
                        Integration.user_id == user_id,
                        Integration.enabled == True
                    ).all()
                    if i.type in allowed_channels
                ]
                # Members' own phones and addresses, on top of the shared channels.
                people = orgs.load_people(db, user.id, tier) if user else None
                proved = phone_verify.shared_numbers(db, user.id) if any(i.type in phone_verify.TEXT_CHANNELS for i in integrations) else set()
                # Say who has claimed an aircraft. Never a reason not to send.
                try:
                    claimed = orgs.claimed_by_tail(db, user.id) if user else {}
                except Exception as e:
                    print(f"Claims not read: {type(e).__name__}: {e}")
                    db.rollback()
                    claimed = {}
                for notification in notifications:
                    tracker = self.user_trackers.get(user_id)
                    if tracker:
                        notification['airport'] = notification.get('airport') or tracker.config.get('airport_code', '')
                        notification['zone'] = tracker.config.get('airport_timezone')
                    alert_type = notification['type']
                    template = alert_settings.get(alert_type, self.get_default_template(alert_type))
                    message = self.format_message(template, notification)
                    if notification['tail'] in claimed and not notification.get('message'):
                        message += f" (claimed by {claimed[notification['tail']]})"
                    shared = routed_integrations(integrations, routing, alert_type)
                    for integration in shared:
                        # Texts cost money per message: each account has a monthly allowance.
                        # An emergency is sent (and counted) beyond it.
                        capped = (integration.type == 'sms' and alert_type != squawk.ALERT_TYPE
                                  and sms_over_limit(db, user.id, tier=tier))
                        # Nothing is texted to a number nobody proved is theirs.
                        unverified = phone_verify.blocks(integration, proved)
                        success = False if capped or unverified else await self.send_via_integration(
                            integration, squawk.text_for(integration.type, alert_type, message))
                        db.add(NotificationLog(
                            user_id=user_id,
                            aircraft_tail=notification['tail'],
                            alert_type=alert_type,
                            message=message,
                            integration_type=integration.type,
                            status='unverified' if unverified else 'limit' if capped else ('sent' if success else 'failed'),
                            sent_at=datetime.utcnow()
                        ))
                    # Off in every channel on the Alerts page is off for everyone.
                    if people and people.everyone and not switched_off(integrations, routing, alert_type):
                        shared = [i for i in shared if not phone_verify.blocks(i, proved)]
                        await self.send_to_members(db, user.id, tier, people, notification['tail'], alert_type, message, shared)

            db.commit()
        finally:
            db.close()

    async def send_to_members(self, db, account_id, tier: str, people, tail: str, alert_type: str, message: str, shared) -> int:
        """Send one alert to the members who want it on their own phone or
        email, and log each. Returns how many went out. All the emails are one
        call to Resend and the texts go at once: the tracker waits for this,
        and an organization can have any number of people."""
        wanted = orgs.targets(people, tail, alert_type, shared)
        if not wanted:
            return 0
        texts = [t for t in wanted if t.type == "sms" and t.verified]
        emails = [t for t in wanted if t.type == "email"]
        left = 0
        if texts:
            db.flush()     # count the texts this batch has already sent
            left = (len(texts) if alert_type == squawk.ALERT_TYPE
                    else max(0, sms_limit(tier) - sms_sent_this_month(db, account_id)))
        now_texts = texts[:left]
        results = await asyncio.gather(
            self.send_email_to_each([t.config["to_email"] for t in emails], squawk.text_for("email", alert_type, message)),
            *(self.send_via_integration(t, message) for t in now_texts),
            return_exceptions=True,
        )
        status = {id(t): "unverified" for t in wanted if not t.verified}
        status.update({id(t): "limit" for t in texts[left:]})
        status.update({id(t): "sent" if results[0] is True else "failed" for t in emails})
        status.update({id(t): "sent" if r is True else "failed" for t, r in zip(now_texts, results[1:])})
        for t in wanted:
            db.add(NotificationLog(
                user_id=account_id, aircraft_tail=tail, alert_type=alert_type, message=message,
                integration_type=t.type, status=status[id(t)], recipient=t.name[:120], sent_at=datetime.utcnow(),
            ))
        return sum(1 for s in status.values() if s == "sent")

    async def _send_team_notifications_by_id(self, team_id: str, notifications: List[dict], db):
        """Fan out team tracker alerts to on-duty member channels, with on-duty filtering and escalation."""
        import uuid as _uuid
        from models import Team, TeamChannel, TeamAlertSetting, TeamMember, AircraftClaim, EscalationConfig, AlertEscalation
        try:
            team_uuid = _uuid.UUID(team_id)
        except ValueError:
            return
        team = db.query(Team).filter(Team.id == team_uuid).first()
        if not team:
            return
        await self._dispatch_team_alerts(team, f"team:{team_id}", notifications, db)

    async def _dispatch_team_alerts(self, team, tracker_key: str, notifications: List[dict], db):
        """Core team alert dispatch: on-duty filtering, claim status, escalation trigger."""
        from models import TeamChannel, TeamAlertSetting, TeamMember, User as UserM, AircraftClaim, EscalationConfig, AlertEscalation, License
        from datetime import datetime, timedelta

        all_channels = db.query(TeamChannel).filter(TeamChannel.team_id == team.id, TeamChannel.enabled == True).all()
        routing = team.routing or {}

        alert_settings = {
            s.alert_type: s.message_template
            for s in db.query(TeamAlertSetting).filter(TeamAlertSetting.team_id == team.id).all()
        }

        # Determine on-duty channels: channels owned by on-duty members
        on_duty_user_ids = set()
        for m in team.members:
            if self._check_on_duty(str(team.id), str(m.user_id), db):
                on_duty_user_ids.add(str(m.user_id))

        tracker = self.user_trackers.get(tracker_key)
        now = datetime.utcnow()

        for notification in notifications:
            if tracker:
                notification['airport'] = notification.get('airport') or tracker.config.get('airport_code', '')

            alert_type = notification['type']
            icao24 = notification.get('icao24', '').lower()
            tail = notification.get('tail', '')

            # Append claim status to message
            claim_suffix = ""
            if icao24:
                active_claim = db.query(AircraftClaim).filter(
                    AircraftClaim.team_id == team.id,
                    AircraftClaim.icao24 == icao24,
                    AircraftClaim.released_at.is_(None),
                    AircraftClaim.expires_at > now,
                ).first()
                if active_claim:
                    claimer = db.query(UserM).filter(UserM.id == active_claim.claimed_by_user_id).first()
                    name = claimer.email.split("@")[0] if claimer else "a team member"
                    claim_suffix = f"\n✋ Claimed by {name}"

            template = alert_settings.get(alert_type, self.get_default_template(alert_type))
            message = self.format_message(template, notification) + claim_suffix

            disabled_ids = set(routing.get(alert_type, []))
            eligible_channels = [c for c in all_channels if str(c.id) not in disabled_ids]

            # Filter to on-duty channels; fallback to all if nobody on duty
            if on_duty_user_ids:
                # On-duty members only — we match channels by team (all channels broadcast to all members)
                # Since team channels are shared, we always send to all eligible channels when someone is on duty
                channels_to_notify = eligible_channels
            else:
                channels_to_notify = eligible_channels  # fallback: everyone

            for channel in channels_to_notify:
                class _W:
                    def __init__(self, c):
                        self.type = c.integration_type
                        self.config = c.config
                        self.id = c.id
                success = await self.send_via_integration(_W(channel), message)
                log_entry = NotificationLog(
                    user_id=str(team.id),
                    aircraft_tail=tail,
                    alert_type=alert_type,
                    message=message,
                    integration_type=channel.integration_type,
                    status='sent' if success else 'failed',
                    sent_at=now,
                )
                db.add(log_entry)

            # Trigger escalation if enabled
            esc_config = db.query(EscalationConfig).filter(EscalationConfig.team_id == team.id, EscalationConfig.enabled == True).first()
            if esc_config:
                db.add(AlertEscalation(
                    team_id=team.id,
                    aircraft_tail=tail,
                    alert_type=alert_type,
                    original_fired_at=now,
                    escalation_level=0,
                    escalated_at=now,
                ))

    def _check_on_duty(self, team_id: str, user_id: str, db) -> bool:
        """Check if a user is currently on duty (shift schedule + overrides)."""
        from models import TeamDutyOverride, TeamShift, TeamShiftMember
        import uuid as _uuid
        now = datetime.utcnow()
        try:
            team_uuid = _uuid.UUID(team_id)
            user_uuid = _uuid.UUID(user_id)
        except ValueError:
            return False
        override = db.query(TeamDutyOverride).filter(
            TeamDutyOverride.team_id == team_uuid,
            TeamDutyOverride.user_id == user_uuid,
        ).order_by(TeamDutyOverride.created_at.desc()).first()
        if override:
            if override.override_until is None or override.override_until > now:
                return override.on_duty
        # Check shift schedule
        weekday = now.weekday()
        shifts = db.query(TeamShift).filter(TeamShift.team_id == team_uuid).all()
        for shift in shifts:
            if weekday not in (shift.days_of_week or []):
                continue
            try:
                import pytz
                tz = pytz.timezone(shift.timezone or "UTC")
                local_now = now.replace(tzinfo=pytz.utc).astimezone(tz)
                local_time = local_now.strftime("%H:%M")
                if shift.start_time <= local_time <= shift.end_time:
                    assigned = db.query(TeamShiftMember).filter(
                        TeamShiftMember.shift_id == shift.id,
                        TeamShiftMember.user_id == user_uuid,
                    ).first()
                    if assigned:
                        return True
            except Exception:
                pass
        return False

    async def _auto_link_expected_arrivals(self):
        """Auto-link expected arrivals to ADS-B when tail matches within 2hr of expected_at."""
        from models import ExpectedArrival, TeamAirportConfig
        import uuid as _uuid
        db = SessionLocal()
        try:
            now = datetime.utcnow()
            window_start = now - timedelta(hours=1)
            window_end = now + timedelta(hours=2)
            pending = db.query(ExpectedArrival).filter(
                ExpectedArrival.status == "pending",
                ExpectedArrival.expected_at >= window_start,
                ExpectedArrival.expected_at <= window_end,
                ExpectedArrival.linked_icao24.is_(None),
            ).all()
            for arrival in pending:
                tracker_key = f"team:{arrival.team_id}"
                ut = self.user_trackers.get(tracker_key)
                if not ut:
                    continue
                # Look for a tracked aircraft whose tail matches the expected arrival
                for icao24, tail in ut.aircraft_to_track.items():
                    if tail.upper() == (arrival.tail_number or "").upper():
                        state = ut.aircraft_state.get(icao24, {})
                        if state:
                            arrival.linked_icao24 = icao24
                            if state.get('on_ground'):
                                arrival.status = "arrived"
                            break
            db.commit()
        except Exception as e:
            print(f"Expected arrival auto-link error: {e}")
        finally:
            db.close()

    async def run_escalation_check(self):
        """Check for unacked team alerts and fire escalation notifications."""
        from models import EscalationConfig, AlertEscalation, Team, TeamChannel, TeamMember, User as UserM, NotificationLog, License
        import uuid as _uuid
        db = SessionLocal()
        try:
            now = datetime.utcnow()
            configs = db.query(EscalationConfig).filter(EscalationConfig.enabled == True).all()
            for cfg in configs:
                team = db.query(Team).filter(Team.id == cfg.team_id).first()
                if not team:
                    continue
                # Find pending escalations for this team (level=0 means just fired, not yet escalated)
                pending = db.query(AlertEscalation).filter(
                    AlertEscalation.team_id == cfg.team_id,
                    AlertEscalation.acked_at.is_(None),
                ).all()
                for esc in pending:
                    age_minutes = (now - esc.original_fired_at).total_seconds() / 60
                    if esc.escalation_level == 0 and age_minutes >= cfg.first_escalation_minutes:
                        # Fire level 1 escalation
                        await self._fire_escalation(team, esc, 1, cfg.first_escalation_target, db)
                        esc.escalation_level = 1
                        esc.escalated_at = now
                    elif esc.escalation_level == 1 and age_minutes >= cfg.second_escalation_minutes:
                        # Fire level 2 escalation
                        await self._fire_escalation(team, esc, 2, cfg.second_escalation_target, db)
                        esc.escalation_level = 2
                        esc.escalated_at = now
            db.commit()
        except Exception as e:
            print(f"Escalation check error: {e}")
        finally:
            db.close()

    async def _fire_escalation(self, team, esc, level: int, target: str, db):
        """Send escalation notification to target."""
        from models import TeamChannel, TeamMember, User as UserM
        msg = (
            f"🚨 ESCALATION L{level}: {esc.aircraft_tail} — {esc.alert_type} alert unacknowledged "
            f"for {int((datetime.utcnow() - esc.original_fired_at).total_seconds() / 60)} minutes."
        )
        channels = db.query(TeamChannel).filter(TeamChannel.team_id == team.id, TeamChannel.enabled == True).all()
        if target == "owner":
            owner_member = db.query(TeamMember).filter(TeamMember.team_id == team.id, TeamMember.role == "owner").first()
            if owner_member:
                # Only send to SMS channel of owner if they have one
                pass  # For now, send to all channels (owner doesn't have a separate channel)
        # Send to all channels (simplest correct behavior for now)
        for ch in channels:
            class _W:
                def __init__(self, c):
                    self.type = c.integration_type
                    self.config = c.config
                    self.id = c.id
            await self.send_via_integration(_W(ch), msg)

    async def _send_team_notifications(self, user_id, user, notifications, alert_settings, db):
        """Fan out alerts to all team channels, filtered by per-distance routing rules."""
        from models import Team, TeamChannel

        if not user or not user.license_id:
            return
        team = db.query(Team).filter(Team.license_id == user.license_id).first()
        if not team:
            return

        await self._dispatch_team_alerts(team, user_id, notifications, db)

    def get_default_template(self, alert_type: str) -> str:
        """Get default message template"""
        if alert_type == squawk.ALERT_TYPE:
            return squawk.TEMPLATE
        # Normalize alert_type — strip .0 from floats like "10.0nm" -> "10nm"
        normalized = alert_type
        if 'nm' in alert_type:
            num = alert_type.replace('nm', '')
            try:
                f = float(num)
                normalized = f'{int(f)}nm' if f == int(f) else f'{f}nm'
            except ValueError:
                pass

        templates = {
            'landing': '✅ **{tail_number}** has landed at **{airport}** – {runway}',
            'takeoff': '🛫 **{tail_number}** – takeoff from **{airport}** – {runway}\nAlt {altitude}ft MSL, {speed}kts',
        }
        if normalized in templates:
            return templates[normalized]
        # Distance alerts
        if 'nm' in normalized:
            return f'**{{tail_number}}** – **{normalized}** from **{{airport}}**\nETA ~{{eta}}min, Alt {{altitude}}ft MSL, {{speed}}kts'
        return f'**{{tail_number}}** – **{normalized}** from **{{airport}}**\nAlt {{altitude}}ft MSL'

    def format_message(self, template: str, notification: dict) -> str:
        """Format message from template"""
        if notification.get('type') == squawk.ALERT_TYPE:
            return squawk.format_message(template, notification)
        if notification.get('message'):
            return notification['message']      # already worded: flights.py
        tail = notification.get('tail', 'N/A')
        # Use the alert threshold distance (e.g. "2nm" -> "2") instead of actual distance
        alert_type = notification.get('type', '')
        if 'nm' in alert_type:
            threshold = alert_type.replace('nm', '')
        else:
            threshold = f"{notification.get('distance', 0):.1f}"
        runway = f"Runway {notification['runway']}" if notification.get('runway') else ""
        if not runway:
            # Not known: nothing is said about it, and no dash or "on" is left over.
            template = NO_RUNWAY.sub('', template)

        try:
            return template.format(
                tail=tail,
                tail_number=tail,
                distance=threshold,
                altitude=f"{notification.get('altitude', 0):.0f}",
                eta=notification.get('eta', 'N/A'),
                speed=f"{notification.get('speed', 0):.0f}",
                time=quiet_hours.clock(notification.get('time'), notification.get('zone')),
                airport=notification.get('airport', ''),
                runway=runway,
            )
        except (KeyError, ValueError):
            return self.format_message(self.get_default_template(alert_type), notification)

    async def send_via_integration(self, integration: Integration, message: str) -> bool:
        """Send notification via specific integration"""
        try:
            if integration.type == 'discord':
                return await self.send_discord(integration.config, message)
            elif integration.type == 'slack':
                return await self.send_slack(integration.config, message)
            elif integration.type == 'teams':
                return await self.send_teams(integration.config, message)
            elif integration.type == 'email':
                return await self.send_email(integration.config, message)
            elif integration.type == 'sms':
                return await self.send_sms(integration.config, message)
            elif integration.type == 'whatsapp':
                return await self.send_whatsapp(integration.config, message)
            elif integration.type == 'google_chat':
                return await self.send_google_chat(integration.config, message)
            elif integration.type == 'telegram':
                return await self.send_telegram(integration.config, message)
            elif integration.type == 'webhook':
                return await self.send_webhook(integration.config, message)
            else:
                return False
        except Exception as e:
            print(f"Error sending via {integration.type}: {type(e).__name__}")
            return False

    async def send_discord(self, config: dict, message: str) -> bool:
        """Send Discord webhook"""
        webhook_url = config.get('webhook_url')
        if not webhook_url or not _is_safe_public_url(webhook_url):
            return False

        # Enforce 5-second cooldown per webhook so Discord sends a push for each alert
        now = asyncio.get_event_loop().time()
        last = self._discord_last_sent.get(webhook_url, 0)
        wait = 5.0 - (now - last)
        if wait > 0:
            await asyncio.sleep(wait)
        self._discord_last_sent[webhook_url] = asyncio.get_event_loop().time()

        async with aiohttp.ClientSession() as session:
            async with session.post(
                webhook_url,
                json={'content': message},
                timeout=aiohttp.ClientTimeout(total=10)
            ) as response:
                if response.status != 204:
                    body = await response.text()
                    print(f"Discord webhook failed: HTTP {response.status} — {body[:200]}")
                return response.status == 204

    async def send_slack(self, config: dict, message: str) -> bool:
        """Send Slack webhook"""
        webhook_url = config.get('webhook_url')
        if not webhook_url or not _is_safe_public_url(webhook_url):
            return False

        async with aiohttp.ClientSession() as session:
            async with session.post(
                webhook_url,
                json={'text': message},
                timeout=aiohttp.ClientTimeout(total=10)
            ) as response:
                return response.status == 200

    async def send_teams(self, config: dict, message: str) -> bool:
        """Send Microsoft Teams webhook"""
        webhook_url = config.get('webhook_url')
        if not webhook_url or not _is_safe_public_url(webhook_url):
            return False

        async with aiohttp.ClientSession() as session:
            async with session.post(
                webhook_url,
                json={'text': message},
                timeout=aiohttp.ClientTimeout(total=10)
            ) as response:
                return response.status == 200

    @staticmethod
    def email_html_body(message: str) -> str:
        """The alert text as email HTML. The text is the user's own wording, so
        it is escaped first: a template can't put links or markup into an
        email sent from FinalPing's address. **bold** stays bold."""
        safe = _html.escape(message)
        safe = re.sub(r'\*\*(.+?)\*\*', r'<strong>\1</strong>', safe).replace('**', '')
        return safe.replace('\n', '<br>')

    async def send_email(self, config: dict, message: str) -> bool:
        """Send email notification via Resend"""
        to_email = config.get('to_email')
        return await self.send_email_to_each([to_email], message) if to_email else False

    async def send_email_to_each(self, addresses: List[str], message: str) -> bool:
        """The same alert to each address, as separate emails."""
        import os
        if not addresses:
            return True

        resend_api_key = os.environ.get('RESEND_API_KEY')
        if not resend_api_key:
            print("RESEND_API_KEY not set")
            return False

        html_body = self.email_html_body(message)
        html = f"""
        <div style="font-family: Arial, sans-serif; max-width: 500px; margin: 0 auto;">
            <div style="background: #0f1117; padding: 20px; border-radius: 8px;">
                <h2 style="color: #38bdf8; margin: 0 0 16px 0;">✈️ FinalPing Alert</h2>
                <div style="color: #f9fafb; font-size: 15px; line-height: 1.6;">
                    {html_body}
                </div>
                <hr style="border-color: #2d3748; margin: 16px 0;">
                <p style="color: #6b7280; font-size: 12px; margin: 0;">
                    Sent by <a href="https://finalpingapp.com" style="color: #38bdf8;">FinalPing</a> &mdash;
                    <a href="https://finalpingapp.com/account" style="color: #38bdf8;">Manage notifications</a>
                </p>
            </div>
        </div>
        """

        email = {
            'from': 'FinalPing <noreply@finalpingapp.com>',
            'subject': f'✈️ FinalPing: {message.split(chr(10))[0].replace("**", "")[:60].strip()}',
            'html': html,
        }
        ok = True
        async with aiohttp.ClientSession() as session:
            # Resend takes 100 emails in one batch call, and few calls a second.
            for start in range(0, len(addresses), 100):
                chunk = [{**email, 'to': [to]} for to in addresses[start:start + 100]]
                single = len(chunk) == 1
                async with session.post(
                    'https://api.resend.com/emails' if single else 'https://api.resend.com/emails/batch',
                    headers={
                        'Authorization': f'Bearer {resend_api_key}',
                        'Content-Type': 'application/json',
                    },
                    json=chunk[0] if single else chunk,
                    timeout=aiohttp.ClientTimeout(total=10)
                ) as response:
                    if response.status != 200:
                        error = await response.text()
                        print(f"Resend error: {error}")
                        ok = False
        return ok

    async def send_sms(self, config: dict, message: str) -> bool:
        """Send SMS via Twilio"""
        import os
        to_phone = config.get('to_phone')
        if not to_phone:
            return False

        account_sid = os.environ.get('TWILIO_ACCOUNT_SID')
        auth_token = os.environ.get('TWILIO_AUTH_TOKEN')
        from_phone = os.environ.get('TWILIO_PHONE_NUMBER')

        if not account_sid or not auth_token or not from_phone:
            print("Twilio credentials not set")
            return False

        # Strip markdown bold formatting for SMS
        plain_message = message.replace('**', '')

        # Append opt-out text only on the first SMS of each day
        today = datetime.now().date()
        if self.sms_stop_last_sent_date != today:
            plain_message = f"{plain_message}\n\nReply STOP to unsubscribe."
            self.sms_stop_last_sent_date = today

        async with aiohttp.ClientSession() as session:
            async with session.post(
                f'https://api.twilio.com/2010-04-01/Accounts/{account_sid}/Messages.json',
                auth=aiohttp.BasicAuth(account_sid, auth_token),
                data={
                    'From': from_phone,
                    'To': to_phone,
                    'Body': plain_message,
                }
            ) as response:
                if response.status == 201:
                    return True
                else:
                    error = await response.text()
                    print(f"Twilio SMS error: {response.status}, {phone_verify.twilio_error(error)}")
                    return False

    async def send_whatsapp(self, config: dict, message: str) -> bool:
        """Send WhatsApp message via Twilio"""
        import os
        to_phone = config.get('to_phone')
        if not to_phone:
            return False

        account_sid = os.environ.get('TWILIO_ACCOUNT_SID')
        auth_token = os.environ.get('TWILIO_AUTH_TOKEN')
        from_phone = os.environ.get('TWILIO_WHATSAPP_NUMBER')

        if not account_sid or not auth_token or not from_phone:
            print("Twilio WhatsApp credentials not set")
            return False

        plain_message = message.replace('**', '')

        # Append opt-out text only on the first WhatsApp message of each day
        today = datetime.now().date()
        if self.whatsapp_stop_last_sent_date != today:
            plain_message = f"{plain_message}\n\nReply STOP to unsubscribe."
            self.whatsapp_stop_last_sent_date = today

        async with aiohttp.ClientSession() as session:
            async with session.post(
                f'https://api.twilio.com/2010-04-01/Accounts/{account_sid}/Messages.json',
                auth=aiohttp.BasicAuth(account_sid, auth_token),
                data={
                    'From': f'whatsapp:{from_phone}',
                    'To': f'whatsapp:{to_phone}',
                    'Body': plain_message,
                }
            ) as response:
                if response.status == 201:
                    return True
                else:
                    error = await response.text()
                    print(f"Twilio WhatsApp error: {response.status}, {phone_verify.twilio_error(error)}")
                    return False

    async def send_google_chat(self, config: dict, message: str) -> bool:
        """Send Google Chat webhook"""
        webhook_url = config.get('webhook_url')
        if not webhook_url or not _is_safe_public_url(webhook_url):
            return False
        plain = message.replace('**', '*')
        async with aiohttp.ClientSession() as session:
            async with session.post(
                webhook_url,
                json={'text': plain},
                timeout=aiohttp.ClientTimeout(total=10)
            ) as response:
                return response.status == 200

    async def send_telegram(self, config: dict, message: str) -> bool:
        """Send Telegram message via Bot API"""
        bot_token = config.get('bot_token')
        chat_id = config.get('chat_id')
        if not bot_token or not chat_id:
            return False
        plain = message.replace('**', '')
        async with aiohttp.ClientSession() as session:
            async with session.post(
                f'https://api.telegram.org/bot{bot_token}/sendMessage',
                json={'chat_id': chat_id, 'text': plain},
                timeout=aiohttp.ClientTimeout(total=10)
            ) as response:
                return response.status == 200

    async def send_webhook(self, config: dict, message: str) -> bool:
        """Send generic webhook POST"""
        url = config.get('webhook_url') or config.get('url')
        if not url or not _is_safe_public_url(url):
            return False
        headers = {'Content-Type': 'application/json'}
        secret = config.get('secret')
        if secret:
            headers['X-FinalPing-Secret'] = secret
        async with aiohttp.ClientSession() as session:
            async with session.post(
                url,
                json={'message': message, 'source': 'finalpingapp'},
                headers=headers,
                allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=10)
            ) as response:
                return 200 <= response.status < 300

    async def send_test_notification(self, integration: Integration) -> bool:
        """Send test notification"""
        if integration.type == 'email':
            test_message = f"Test Notification\nYour email integration is working!"
        elif integration.type in ('sms', 'whatsapp'):
            test_message = f"FinalPing Test: Your {integration.type.upper()} integration is working!"
        else:
            test_message = f"🧪 **Test Notification**\nYour {integration.type} integration is working! ✅"
        return await self.send_via_integration(integration, test_message)

    async def get_live_aircraft(self, user_id: str) -> List[dict]:
        """Get current aircraft data for a user, preferring GS positions when online."""
        tracker = self.user_trackers.get(user_id)
        if not tracker:
            return []

        field_elev = _field_elevation(tracker.config['airspace'])
        center_lat = float(tracker.config['airspace']['center_lat'])
        center_lon = float(tracker.config['airspace']['center_lon'])

        result = []
        result_by_icao = {}
        for icao24, tail in tracker.aircraft_to_track.items():
            state = tracker.aircraft_state.get(icao24, {})
            if state:
                last_update = state.get('last_update')
                # last_update is local time (datetime.now()), like every tracker stamp.
                if last_update and (datetime.now() - last_update).total_seconds() > 1800:
                    continue  # stale — not seen in 30+ min, show as Not Detected
                entry = {
                    'tail_number': tail,
                    'icao24': icao24,
                    'status': 'in_airspace' if state.get('in_airspace') else 'outside',
                    'on_ground': state.get('on_ground', False),
                    'distance_nm': state.get('last_distance', 0),
                    'altitude_ft_agl': state.get('altitude_agl', 0),
                    'altitude_ft_msl': state.get('altitude_msl', 0),
                    'velocity_kts': state.get('velocity', 0),
                    'heading': state.get('heading', 0),
                    # What the ring alerts go by (arrivals.py), so the app says the same.
                    'flight_status': (state['status'] if state.get('status') in ('arriving', 'departing') else 'away'),
                    'is_approaching': state.get('status') == 'arriving' and not state.get('on_ground'),
                    'last_seen': state.get('last_update', datetime.utcnow()),
                    'latitude': state.get('latitude'),
                    'longitude': state.get('longitude'),
                    'source': 'cloud',
                }
                result.append(entry)
                result_by_icao[icao24] = entry

        # The receiver's positions: for each aircraft, its last fix from the
        # account's own receiver is used whenever it is newer than the network
        # position. Keeping the last fix (not just the latest batch) holds an
        # aircraft where it was last heard through a gap on the runway or a
        # taxiway, instead of jumping back to an older network position out
        # on final.
        now = datetime.utcnow()
        for icao24, (gp, gp_at) in list(_gs.ground_last_fix.get(user_id, {}).items()):
            if icao24 not in tracker.aircraft_to_track:
                continue
            lat, lon = gp.get('lat'), gp.get('lon')
            if lat is None or lon is None or (now - gp_at).total_seconds() > _gs.LAST_FIX_MAX_AGE_SECONDS:
                continue
            existing = result_by_icao.get(icao24)
            cloud_at = existing.get('last_seen') if existing else None
            # The tracker stamps network fixes with local time (datetime.now());
            # receiver fixes are UTC. Compare both in UTC.
            if isinstance(cloud_at, datetime) and cloud_at + (datetime.utcnow() - datetime.now()) > gp_at:
                continue   # the network has heard it more recently
            tail = tracker.aircraft_to_track[icao24]
            on_ground = gp.get('on_ground', False)
            alt_msl = float(gp.get('altitude') or field_elev)
            if not on_ground and gp.get('altitude') and gp.get('alt_baro', 0) is not None:
                # Off by the day's pressure, like every altitude a transponder sends.
                alt_msl, _ = _corrected(alt_msl, lat, lon, tracker.config['airspace'])
            alt_agl = max(0, alt_msl - field_elev)
            distance = tracker.haversine_distance(center_lat, center_lon, lat, lon)
            fields = {
                'latitude': lat,
                'longitude': lon,
                'on_ground': on_ground,
                'altitude_ft_agl': alt_agl,
                'altitude_ft_msl': alt_msl,
                'distance_nm': distance,
                'last_seen': gp_at,
                'source': 'ground_station',
            }
            if existing:
                existing.update(fields)
                existing['velocity_kts'] = gp.get('speed', existing['velocity_kts'])
                existing['heading'] = gp.get('heading', existing['heading'])
            else:
                # Only the receiver has it (on the ground, below the network)
                result.append({
                    'tail_number': tail,
                    'icao24': icao24,
                    'status': 'on_ground' if on_ground else 'outside',
                    'velocity_kts': gp.get('speed', 0),
                    'heading': gp.get('heading', 0),
                    'is_approaching': False,
                    **fields,
                })

        # Lost from sight low and close to the airport: it has landed below
        # coverage. Without this the map keeps it hanging on final, where it
        # was last heard, for half an hour.
        for entry in result:
            seen = entry.get('last_seen')
            if not isinstance(seen, datetime):
                continue
            # Receiver fixes are stamped in UTC, the tracker's in local time.
            unheard = ((now if entry.get('source') == 'ground_station' else datetime.now()) - seen).total_seconds()
            agl = entry.get('altitude_ft_agl')
            distance = entry.get('distance_nm')
            if entry.get('on_ground'):
                # Called on the ground from a fix out on final (low, stale and
                # still at approach speed), then not heard again: it landed
                # below coverage, not where that fix put it. N584SF on 25 Nov
                # sat 1.4 nm south of the field at 71 kt for 18 minutes.
                speed = entry.get('velocity_kts')
                # From the fix itself: the stored distance stops updating once
                # an aircraft is called on the ground.
                lat, lon = entry.get('latitude'), entry.get('longitude')
                fix_nm = tracker.haversine_distance(center_lat, center_lon, lat, lon)                     if isinstance(lat, (int, float)) and isinstance(lon, (int, float)) else None
                on_final = (
                    fix_nm is not None and OFF_FIELD_NM < fix_nm <= LANDED_UNSEEN_NM
                    and isinstance(speed, (int, float)) and speed >= ON_FINAL_KT
                )
                # Or the landing was called while it was unheard: same thing,
                # however close in it was.
                unseen = (entry.get('source') == 'cloud'
                          and bool(tracker.aircraft_state.get(entry['icao24'], {}).get('landed_unheard')))
                if not ((on_final or unseen) and unheard >= LANDED_CALLED_SECONDS):
                    continue
                entry.update({
                    'status': 'on_ground', 'is_approaching': False, 'velocity_kts': 0,
                    'altitude_ft_agl': 0, 'altitude_ft_msl': field_elev,
                    'latitude': None, 'longitude': None,
                })
                continue
            low_and_close = (
                isinstance(agl, (int, float)) and agl <= LANDED_UNSEEN_AGL_FT
                and isinstance(distance, (int, float)) and distance <= LANDED_UNSEEN_NM
            )
            called = bool(tracker.aircraft_state.get(entry['icao24'], {}).get('landed'))
            if (low_and_close and unheard >= LANDED_UNSEEN_SECONDS) or (called and unheard >= LANDED_CALLED_SECONDS):
                entry.update({
                    'status': 'on_ground',
                    'on_ground': True,
                    'is_approaching': False,
                    'velocity_kts': 0,
                    'altitude_ft_agl': 0,
                    'altitude_ft_msl': field_elev,
                    # Where on the airport it is now is not known.
                    'latitude': None,
                    'longitude': None,
                })

        for entry in result:
            entry.update(squawk.live(tracker, entry['icao24']))
        return result
