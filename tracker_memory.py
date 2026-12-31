"""What the tracker knows about each aircraft, kept through a restart.

Whether an aircraft is on the ground, where it was last heard and which ring
alerts it has had, whether it is arriving (and since when), and the emergency
codes it squawked (squawk.py) live in memory (UserTracker). A deploy used to wipe that: on
29 Dec 2026 four parked aircraft took off after one with no takeoff alert, and
one was told "2 nm" on its way out.

Saved with the flight trails (at most every 30 s, only what changed, one row
an aircraft) and at shutdown; read back before tracking starts. The alert
rules are not in here: a restored aircraft is judged like any other.
"""
import json
from dataclasses import asdict, fields
from datetime import datetime, timedelta
from typing import Dict, Optional

import arrivals
import flight_phase

STATE_KEYS = ('in_airspace', 'on_ground', 'landed', 'landed_unheard', 'landing_was_early', 'unheard_landing_at',
              'ground_pending', 'last_update', 'fix', 'fix_before', 'category', 'type_code', 'latitude', 'longitude',
              'last_distance', 'max_distance', 'altitude_agl', 'altitude_msl', 'velocity', 'heading') + arrivals.STATE_KEYS
FORGET_AFTER = timedelta(days=30)
# Heard this long before the restart on its way in, and not since: it landed
# while nothing was running. Known as landed, but too late to tell anyone.
LANDED_MEANWHILE = timedelta(minutes=10)
PRUNE_EVERY = timedelta(days=1)

_loaded: Dict[tuple, dict] = {}        # (owner, icao24) -> saved, until its tracker is built
_written: Dict[tuple, str] = {}        # what each row holds, so only changes are written
_next_prune: Optional[datetime] = None


def _plain(v):
    if isinstance(v, datetime):
        return {'time': v.isoformat()}
    if isinstance(v, flight_phase.Fix):
        return {'fix': {k: _plain(x) for k, x in asdict(v).items()}}
    return v


def _back(v):
    if isinstance(v, dict) and 'time' in v:
        return datetime.fromisoformat(v['time'])
    if isinstance(v, dict) and 'fix' in v:
        known = {f.name for f in fields(flight_phase.Fix)}
        return flight_phase.Fix(**{k: _back(x) for k, x in v['fix'].items() if k in known})
    return v


def _snapshot(ut, icao24: str) -> Optional[dict]:
    state = ut.aircraft_state.get(icao24)
    squawks = ut.squawks.get(icao24)
    if not state or state.get('on_ground') is None:
        # Never heard with a position: only its emergency codes matter.
        return {'state': {}, 'squawk': squawks} if squawks and squawks.get('told') else None
    return {
        'squawk': squawks,
        'state': {k: _plain(state[k]) for k in STATE_KEYS if state.get(k) is not None},
        'sent': sorted(ut.distance_alerts_sent.get(icao24) or ()),
        'pending': sorted(ut.pending_alerts.get(icao24) or ()),
        'notified': {k: _plain(v) for k, v in ut.last_notifications.items() if k.split('_', 1)[0] == icao24},
    }


def save(db, trackers: dict, now: datetime = None) -> int:
    """Write what changed for these {owner: UserTracker}. Once a day, drop
    aircraft nobody tracks any more. Returns how many rows were written."""
    global _next_prune
    from models import TrackerMemory
    now = now or datetime.utcnow()
    changed = {}
    for owner, ut in list(trackers.items()):
        for icao24 in list(ut.aircraft_to_track):
            try:
                snapshot = _snapshot(ut, icao24)
                text = snapshot and json.dumps(snapshot, sort_keys=True, allow_nan=False)
            except (TypeError, ValueError) as e:
                print(f"Tracker memory: {icao24} skipped ({type(e).__name__}: {e})")
                continue
            if text and _written.get((owner, icao24)) != text:
                changed[(owner, icao24)] = text
    prune = _next_prune is not None and now >= _next_prune and bool(trackers)
    if _next_prune is None:
        _next_prune = now + timedelta(hours=1)      # not while accounts are still being loaded
    if not changed and not prune:
        return 0
    try:
        for (owner, icao24), text in changed.items():
            db.merge(TrackerMemory(owner=owner, icao24=icao24, saved_at=now, memory=json.loads(text)))
        if prune:
            for row in db.query(TrackerMemory).all():
                ut = trackers.get(row.owner)
                if ut is None or row.icao24 not in ut.aircraft_to_track:
                    db.delete(row)
                    _written.pop((row.owner, row.icao24), None)
            _next_prune = now + PRUNE_EVERY
        db.commit()
    except Exception:
        db.rollback()
        raise
    _written.update(changed)
    return len(changed)


def load(db, now: datetime = None) -> int:
    """Read everything saved, at startup, before tracking starts."""
    from models import TrackerMemory
    now = now or datetime.utcnow()
    _loaded.clear()
    for row in db.query(TrackerMemory).filter(TrackerMemory.saved_at >= now - FORGET_AFTER).all():
        if isinstance(row.memory, dict):
            _loaded[(row.owner, row.icao24)] = row.memory
    return len(_loaded)


def restore(owner: str, ut, now: datetime = None) -> int:
    """Give a newly built tracker what was saved for its aircraft. Used once;
    an aircraft the tracker already knows is left alone. Never raises."""
    now = now or datetime.utcnow()
    done = 0
    for icao24 in list(ut.aircraft_to_track):
        saved = _loaded.pop((owner, icao24), None)
        if saved is None or ut.aircraft_state.get(icao24):
            continue
        if isinstance(saved.get('squawk'), dict):
            ut.squawks[icao24] = saved['squawk']
            if not saved.get('state'):
                done += 1
                continue
        try:
            state = {k: _back(v) for k, v in saved['state'].items() if k in STATE_KEYS}
            notified = {k: _back(v) for k, v in (saved.get('notified') or {}).items()}
            fix = state.get('fix')
            if (state['on_ground'] is False and fix is not None and fix.at is not None and now - fix.at > LANDED_MEANWHILE
                    and flight_phase.has_landed_unheard(fix, state.get('fix_before'), (now - fix.at).total_seconds())):
                state.update(on_ground=True, landed=True, landed_unheard=True)
        except Exception as e:
            print(f"Tracker memory: {icao24} not restored ({type(e).__name__}: {e})")
            continue
        ut.aircraft_state[icao24] = state
        ut.distance_alerts_sent[icao24] = set(saved.get('sent') or ())
        ut.pending_alerts[icao24] = set(saved.get('pending') or ())
        ut.last_notifications.update(notified)
        done += 1
    return done


def loading_done() -> None:
    """Every account is built: what is left belongs to nobody."""
    _loaded.clear()
