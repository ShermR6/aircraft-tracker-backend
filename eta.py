"""How long until an aircraft crossing a ring lands, and how good that was.

Distance / ground speed, plus the time it takes to slow down and line up:
LINING_UP_MINUTES in all, already partly done by an aircraft that is closer in
than FULL_FROM_MINUTES. It is counted in minutes and not in miles or knots, so
the same rule scales from a helicopter to a jet. Ground speed already has the
wind in it. Checked on 23 recorded arrivals, all light aircraft (Dec 2026);
until then it was distance / speed + 2 minutes at any distance.

Every arrival is also noted with the wind and the kind of aircraft
(arrival_etas: no tail number, no account), to see what else should count.
"""
from datetime import datetime, timedelta
from typing import List, Optional

LINING_UP_MINUTES = 1.5
NONE_UNDER_MINUTES, FULL_FROM_MINUTES = 1.5, 4.0
SPEED_IF_UNKNOWN_KT = 90.0
MIN_KT = 40.0

NOTE_MAX_AGE = timedelta(minutes=60)
KEEP_DAYS = 180
_pending: List[dict] = []
_last_prune: Optional[datetime] = None


def minutes(distance_nm: float, speed_kt: Optional[float]) -> float:
    """Minutes to landing from `distance_nm` out."""
    speed = max(float(speed_kt), MIN_KT) if speed_kt else SPEED_IF_UNKNOWN_KT
    straight = max(distance_nm, 0.0) / speed * 60
    still_to_do = (straight - NONE_UNDER_MINUTES) / (FULL_FROM_MINUTES - NONE_UNDER_MINUTES)
    return straight + LINING_UP_MINUTES * min(max(still_to_do, 0.0), 1.0)


def shown(distance_nm: float, speed_kt: Optional[float]) -> int:
    return max(1, round(minutes(distance_nm, speed_kt)))


def note(state: dict, at: datetime, field: str, ring: str, distance_nm: float, speed_kt, eta_min: float,
         category: Optional[str], wind) -> None:
    """Remember an ETA until the aircraft lands."""
    direction, kt, gust = wind or (None, None, None)
    state.setdefault('eta_notes', []).append(dict(
        at=at, field=(field or '')[:8], ring=ring[:8], nm=round(distance_nm, 2),
        speed_kt=None if speed_kt is None else round(float(speed_kt)), eta_min=round(eta_min, 1),
        category=(category or None) and str(category)[:4], wind_dir=direction, wind_kt=kt, gust_kt=gust))


def landed(state: dict, at: datetime) -> None:
    """The aircraft has landed at the account's field: its ETAs can be judged."""
    for n in state.pop('eta_notes', []):
        if timedelta(0) <= at - n['at'] <= NOTE_MAX_AGE:
            _pending.append(dict(n, actual_min=round((at - n['at']).total_seconds() / 60, 1)))
    del _pending[:-500]


def flush(db_factory) -> None:
    """Saves the judged ETAs and, once a day, drops old ones. Never raises."""
    global _last_prune
    now = datetime.utcnow()
    prune = _last_prune is None or now - _last_prune >= timedelta(days=1)
    if not _pending and not prune:
        return
    try:
        from models import ArrivalEta
        db = db_factory()
        try:
            for r in _pending:
                db.add(ArrivalEta(**r))
            if prune:
                db.query(ArrivalEta).filter(ArrivalEta.at < now - timedelta(days=KEEP_DAYS)).delete()
            db.commit()
            _pending.clear()
            _last_prune = now
        finally:
            db.close()
    except Exception as e:
        print(f"Arrival ETAs not saved: {type(e).__name__}: {e}")
        _last_prune = now
