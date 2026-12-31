"""Flights: who has which aircraft booked, when it is due back, and the alert
when it is not.

A flight is on the schedule because somebody added it in the app or because a
linked calendar has it (flight_calendars.py). The end of the booking is when
the aircraft is expected back. What happens to it is read from the tracker:

    scheduled   not begun, or nothing seen of it yet
    out         seen leaving, not seen back at the home field
    back        landed at the home field, and stayed on the ground
    overdue     out when it was due back
    not_seen    over, and never seen leaving: nobody knows whether it went

The overdue alert goes out once for each flight, at the end or as long after
it as the organization chose, and never for a flight not seen leaving. It says
what is known: where the aircraft is, or when and where it was last heard.

Once a minute `watch` runs beside the tracking loop. Its database work is done
in another thread and nothing it does can hold up or stop the tracking.
"""
import asyncio
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from typing import Iterable, List, Optional, Tuple

import pytz
from sqlalchemy import and_, func, or_

import airports
import orgs                 # orgs imports this module too: only used inside functions
import schedule
from models import Aircraft, OrgCalendar, OrgFlight, OrgFlightSettings, OrgMember, Organization, User

ALERT_TYPE = "overdue"
APP = "app"                                  # the source of a flight added in the app
AFTER_CHOICES = (0, 15, 30, 60)
MAX_DAYS_SHOWN = 62
MAX_REPEATS = 60
MAX_AHEAD_EACH = 1000                        # flights to come that were added in the app, for each organization
NOTE_LENGTH = 200

# It may leave this long before its flight begins.
EARLY = timedelta(minutes=45)
# On the ground for less than this is a touch-and-go: it is out again.
STAYED = timedelta(minutes=3)
# On the ground this long, and off again before the next flight begins: more
# likely that flight leaving early than another lap of this one.
CREW_CHANGE = timedelta(minutes=10)
# Never seen back, and this long after its end it flies in the next booking:
# it must have come back unheard, so what is seen now is the next flight.
CAME_BACK_UNHEARD = timedelta(hours=6)
# Later than this, after a restart say, the alert is no longer sent.
LATE = timedelta(minutes=30)
# After a restart positions are old for a moment. It may have landed meanwhile.
SETTLING = timedelta(seconds=90)
# After an overdue alert, how long its return is still waited for.
WAIT_FOR_RETURN = timedelta(hours=24)
# Not heard for this long: say when it was, not just where.
HEARD_NOW = timedelta(minutes=3)


# ── The rules ────────────────────────────────────────────────────────────────

@dataclass
class Seen:
    """What the tracker last heard of an aircraft."""
    up: bool
    at: datetime                             # when (UTC); on the ground, since when if that is known
    home: bool = False                       # at the home field
    nm: float = 0.0                          # from the home field...
    way: str = ""                            # ...and in which direction, "NW"
    altitude: Optional[float] = None         # feet above sea level
    airport: Optional[str] = None            # the airport it is on the ground at
    landing: bool = False                    # low, close in and just gone quiet

    @property
    def mark(self) -> Optional[Tuple[datetime, str]]:
        """This as something to follow() by. On the ground elsewhere is still out."""
        return (self.at, "up") if self.up else (self.at, "down") if self.home else None


def follow(flights: list, marks: Iterable[Tuple[datetime, str]]) -> None:
    """Move an aircraft's flights (in order of their start) along with what was
    seen of it: (when, "up") for a takeoff at the home field or the aircraft
    in the air, (when, "down") for it on the ground at the home field."""
    for at, kind in marks:
        (_up if kind == "up" else _down)(flights, at)


def _up(flights: list, at: datetime) -> None:
    out = [f for f in flights if f.departed_at is not None and f.returned_at is None]
    coming = next((f for f in flights if f.departed_at is None and f.starts_at - EARLY <= at <= f.ends_at), None)
    if out:
        last = out[-1]
        if coming is not None and at > last.ends_at + CAME_BACK_UNHEARD:
            last.returned_at = last.back_sent_at = at
            coming.departed_at = at
        return
    last = max((f for f in flights if f.returned_at is not None), key=lambda f: f.returned_at, default=None)
    if last is not None:
        if at <= last.returned_at:
            return
        stayed = at - last.returned_at
        if coming is None:
            again = at <= last.ends_at or stayed < STAYED
        else:
            again = stayed < (STAYED if at >= coming.starts_at else CREW_CHANGE)
        if again:
            last.returned_at = None
            return
    if coming is not None:
        coming.departed_at = at


def _down(flights: list, at: datetime) -> None:
    for f in flights:
        if f.departed_at is None or f.returned_at is not None:
            continue
        if at < f.starts_at:
            f.departed_at = None             # back before it began: that was another flight
        else:
            f.returned_at = max(at, f.departed_at)


def status(flight, after: timedelta, now: datetime) -> str:
    if flight.cancelled_at is not None:
        return "cancelled"
    if flight.returned_at is not None:
        return "back"
    if flight.departed_at is not None:
        return "overdue" if now >= flight.ends_at + after else "out"
    return "not_seen" if now > flight.ends_at else "scheduled"


def alert_due(flight, after: timedelta, now: datetime, after_changed: Optional[datetime] = None) -> bool:
    """Whether the overdue alert goes out now. Up to LATE after it could first
    have: its due time, or the change that made it due."""
    if status(flight, after, now) != "overdue" or flight.overdue_sent_at is not None:
        return False
    since = max(t for t in (flight.ends_at + after, flight.changed_at, after_changed) if t is not None)
    return now - since <= LATE


def back_due(flight, now: datetime) -> bool:
    """Whether to say it is back, after having said it was overdue."""
    return (flight.cancelled_at is None and flight.overdue_sent_at is not None and flight.back_sent_at is None
            and flight.returned_at is not None and now - flight.returned_at >= STAYED
            and flight.returned_at - flight.ends_at <= WAIT_FOR_RETURN)


def reschedule(flight, aircraft_id, starts_at: datetime, ends_at: datetime, now: datetime = None) -> None:
    """Give a flight other times or another aircraft, and forget what no longer
    fits: a later end is a new time to be overdue, and a departure outside the
    new times belongs to some other flight."""
    if (flight.aircraft_id, flight.starts_at, flight.ends_at) == (aircraft_id, starts_at, ends_at):
        return
    left = flight.departed_at
    if flight.aircraft_id != aircraft_id or (left is not None and not starts_at - EARLY <= left <= ends_at):
        flight.departed_at = flight.returned_at = flight.overdue_sent_at = flight.back_sent_at = None
    elif ends_at > flight.ends_at:
        flight.overdue_sent_at = flight.back_sent_at = None
    flight.aircraft_id, flight.starts_at, flight.ends_at = aircraft_id, starts_at, ends_at
    flight.changed_at = now or datetime.utcnow()


# ── The words ────────────────────────────────────────────────────────────────

def _moment(at: datetime, now: datetime, tz) -> str:
    clock = schedule.local_clock(at, tz)
    day = schedule.local_date(at, tz)
    return clock if day == schedule.local_date(now, tz) else f"{day:%b} {day.day} {clock}"


def where(seen: Optional[Seen], now: datetime, tz) -> str:
    """Where it is, as a sentence, claiming no more than was heard."""
    if seen is None:
        return "Its position is not known."
    old = now - seen.at > HEARD_NOW
    if seen.up:
        place = f"{seen.nm:.0f} nm {seen.way}" if seen.nm >= 0.5 else "over the field"
        if seen.altitude is not None:
            place += f" at {max(0, round(seen.altitude, -2)):,.0f} ft"
        return f"Last heard {_moment(seen.at, now, tz)}, {place}." if old else f"{place[0].upper()}{place[1:]}."
    place = f"on the ground at {seen.airport}" if seen.airport else f"on the ground {seen.nm:.0f} nm {seen.way}"
    return f"Last heard {_moment(seen.at, now, tz)}, {place}." if old else f"{place[0].upper()}{place[1:]}."


def overdue_text(tail: str, field: str, ends_at: datetime, who: str, seen: Optional[Seen], now: datetime, tz) -> str:
    due = " ".join(x for x in ("due back", field and f"at {field}", _moment(ends_at, now, tz), who and f"({who})") if x)
    return f"{tail} is overdue: {due}. {where(seen, now, tz)}"


def back_text(tail: str, field: str, returned_at: datetime, now: datetime, tz) -> str:
    return f"{tail} is back{f' at {field}' if field else ''}, {_moment(returned_at, now, tz)}."


# ── What the tracker knows ───────────────────────────────────────────────────

_events: dict = {}          # (account, tail) -> [(when, "up" or "down")], until the next look


def note(account_id, events) -> None:
    """Landings and takeoffs at the home field as the tracker calls them:
    (tail, "landing" or "takeoff"). Only remembered here, and never raises."""
    try:
        now = datetime.utcnow()
        for tail, kind in events:
            _events.setdefault((str(account_id), tail), []).append((now, "up" if kind == "takeoff" else "down"))
    except Exception as e:
        print(f"Flights: events not noted ({type(e).__name__})")


def look(user_tracker, icao24: Optional[str], now: datetime) -> Optional[Seen]:
    """What a UserTracker knows about one of its aircraft now."""
    state = user_tracker.aircraft_state.get(icao24) or {}
    fix, lat, lon = state.get("fix"), state.get("latitude"), state.get("longitude")
    if fix is None or fix.at is None or state.get("on_ground") is None or lat is None or lon is None:
        return None
    up = not state["on_ground"]
    airspace = user_tracker.config["airspace"]
    center = float(airspace["center_lat"]), float(airspace["center_lon"])
    way = ("N", "NE", "E", "SE", "S", "SW", "W", "NW")[round(airports._bearing(*center, float(lat), float(lon)) / 45) % 8]
    nm = airports._nm(*center, float(lat), float(lon))
    at = min(fix.at, now)
    home = not up and user_tracker.event_field(lat, lon) == (True, None)
    if not up and state.get("landed_unheard"):
        at = min(state.get("unheard_landing_at") or at, now)
    return Seen(
        up=up, at=at, home=home, nm=nm, way=way,
        altitude=state.get("altitude_msl") if up and fix.agl is not None else None,
        airport=None if up or home else airports.nearest_airport(lat, lon),
        # The tracker calls a landing it could not hear within 90 seconds.
        landing=up and nm <= 3 and fix.agl is not None and fix.agl <= 800 and 20 <= (now - at).total_seconds() <= 120,
    )


# ── Once a minute ────────────────────────────────────────────────────────────

_again: set = set()         # alerts that failed once and may be tried once more


async def watch(tracker, session_factory, now: datetime = None) -> int:
    """Look at every flight that is on now or overdue, note what was seen of
    it, and send the alerts that are due. Never raises. Returns how many
    alerts were sent."""
    now = now or datetime.utcnow()
    sent = 0
    try:
        if getattr(tracker, "flights_since", None) is None:
            tracker.flights_since = now
        taken = {key: len(events) for key, events in _events.items()}
        rows = await asyncio.to_thread(_read, session_factory, now, set(tracker.user_trackers))
        changes, alerts = _decide(tracker, rows, now)
        if changes or alerts:
            alerts = await asyncio.to_thread(_save, session_factory, changes, alerts, now)
        for key, n in taken.items():
            left = _events.pop(key, [])[n:]
            if left:
                _events[key] = left
        for alert in alerts:
            sent += await _send(tracker, session_factory, alert)
    except Exception as e:
        print(f"Flights not checked: {type(e).__name__}")
    return sent


async def _send(tracker, session_factory, alert) -> bool:
    """Straight to the channels: quiet hours do not hold it back."""
    try:
        await tracker.send_notifications(alert.account, [{
            "type": ALERT_TYPE, "tail": alert.tail, "message": alert.message, "time": datetime.now()}])
        return True
    except Exception as e:
        print(f"Overdue alert failed: {type(e).__name__}")
    key = (alert.id, alert.column)
    if key not in _again:
        # Once more in a minute: better told twice than not at all.
        _again.add(key)
        await asyncio.to_thread(_unclaim, session_factory, alert)
    return False


async def finish(tracker) -> None:
    """At shutdown: let an alert on its way out go."""
    task = getattr(tracker, "flights_task", None)
    if task is not None and not task.done():
        await asyncio.wait({task}, timeout=8)


_COLUMNS = ("id", "org_id", "aircraft_id", "starts_at", "ends_at", "cancelled_at", "departed_at", "returned_at",
            "overdue_sent_at", "back_sent_at", "changed_at")
_SEEN = ("departed_at", "returned_at", "back_sent_at")


def _read(session_factory, now: datetime, accounts: set) -> list:
    """The flights to look at, as plain copies, in order of their start."""
    db = session_factory()
    try:
        found = (
            db.query(OrgFlight, Aircraft.tail_number, Aircraft.icao24, Organization.owner_user_id, OrgFlightSettings, User)
            .join(Aircraft, Aircraft.id == OrgFlight.aircraft_id)
            .join(Organization, Organization.id == OrgFlight.org_id)
            .outerjoin(OrgFlightSettings, OrgFlightSettings.org_id == OrgFlight.org_id)
            .outerjoin(OrgMember, OrgMember.id == OrgFlight.member_id)
            .outerjoin(User, User.id == OrgMember.user_id)
            .filter(OrgFlight.cancelled_at.is_(None), OrgFlight.starts_at <= now + EARLY,
                    OrgFlight.ends_at >= now - timedelta(days=7),
                    or_(OrgFlight.ends_at >= now - timedelta(hours=3),
                        and_(OrgFlight.departed_at.isnot(None), OrgFlight.returned_at.is_(None)),
                        and_(OrgFlight.overdue_sent_at.isnot(None), OrgFlight.back_sent_at.is_(None))))
            .order_by(OrgFlight.starts_at, OrgFlight.id).all()
        )
        zones: dict = {}
        out = []
        for f, tail, icao24, owner, settings, user in found:
            if str(owner) not in accounts:
                continue            # no plan or no airport: nothing is tracked
            if owner not in zones:
                zones[owner] = pytz.timezone(schedule.zone_name(db, owner))
            out.append(SimpleNamespace(
                **{c: getattr(f, c) for c in _COLUMNS}, account=str(owner), tail=tail, icao24=icao24, tz=zones[owner],
                who=orgs.message_name(user) if user is not None else orgs.message_text(f.title or ""),
                after=timedelta(minutes=settings.overdue_after_min if settings else 0),
                after_changed=settings.changed_at if settings else None))
        return out
    finally:
        db.close()


def _decide(tracker, rows: list, now: datetime) -> Tuple[list, list]:
    """([(flight, what changed)], [alert]) for these copies of flights."""
    changes, alerts = [], []
    by_aircraft: dict = {}
    for f in rows:
        by_aircraft.setdefault(f.aircraft_id, []).append(f)
    for flights in by_aircraft.values():
        first = flights[0]
        user_tracker = tracker.user_trackers.get(first.account)
        if user_tracker is None:
            continue
        try:
            seen = look(user_tracker, first.icao24, now)
        except Exception as e:
            print(f"Flights: position not read ({type(e).__name__})")
            seen = None
        before = [tuple(getattr(f, c) for c in _SEEN) for f in flights]
        marks = list(_events.get((first.account, first.tail), ()))
        follow(flights, marks + ([seen.mark] if seen is not None and seen.mark else []))
        for f, was in zip(flights, before):
            values = {c: getattr(f, c) for c, w in zip(_SEEN, was) if getattr(f, c) != w}
            if values:
                changes.append((f, values))
        if now - tracker.flights_since < SETTLING or (seen is not None and seen.landing):
            continue
        field = (user_tracker.config.get("airport_code") or "").strip().upper()
        for f in flights:
            if alert_due(f, f.after, now, f.after_changed):
                column, message = "overdue_sent_at", overdue_text(f.tail, field, f.ends_at, f.who, seen, now, f.tz)
            elif back_due(f, now):
                column, message = "back_sent_at", back_text(f.tail, field, f.returned_at, now, f.tz)
            else:
                continue
            alerts.append(SimpleNamespace(id=f.id, flight=f, column=column, account=f.account, tail=f.tail, message=message))
    return changes, alerts


def _same(f):
    """The row, provided nobody has changed the booking since it was read."""
    return (OrgFlight.id == f.id, OrgFlight.aircraft_id == f.aircraft_id, OrgFlight.starts_at == f.starts_at,
            OrgFlight.ends_at == f.ends_at, OrgFlight.cancelled_at.is_(None))


def _save(session_factory, changes: list, alerts: list, now: datetime) -> list:
    """Write what was seen, and claim each alert before it is sent: of two
    servers running at once (during a deploy) only one gets it. Returns the
    alerts this one is to send."""
    db = session_factory()
    try:
        for f, values in changes:
            db.query(OrgFlight).filter(*_same(f)).update(values, synchronize_session=False)
            db.commit()
        mine = []
        for a in alerts:
            column = getattr(OrgFlight, a.column)
            back = OrgFlight.returned_at.is_(None) if a.column == "overdue_sent_at" else OrgFlight.returned_at.isnot(None)
            if db.query(OrgFlight).filter(*_same(a.flight), column.is_(None), back).update(
                    {a.column: now}, synchronize_session=False):
                mine.append(a)
            db.commit()
        return mine
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def _unclaim(session_factory, alert) -> None:
    db = session_factory()
    try:
        db.query(OrgFlight).filter(OrgFlight.id == alert.id).update({alert.column: None}, synchronize_session=False)
        db.commit()
    except Exception as e:
        print(f"Overdue alert not put back: {type(e).__name__}")
        db.rollback()
    finally:
        db.close()


# ── What people may enter ────────────────────────────────────────────────────

def read_times(body: dict, day: date, tz) -> Tuple[datetime, datetime]:
    """The start and end of a flight on this date, in UTC. An end that is not
    after the start is the next day's."""
    start, end = schedule._minutes(body.get("start")), schedule._minutes(body.get("end"))
    if end <= start:
        end += schedule.DAY_MINUTES
    a, b = schedule._utc(day, start, tz, False), schedule._utc(day, end, tz, True)
    if b <= a:
        raise ValueError(f"The clocks change on {day:%b} {day.day}: that flight would end before it starts.")
    return a, b


def read_dates(body: dict, today: date) -> List[date]:
    """The dates a new flight is on: one, or up to MAX_REPEATS of them."""
    first = schedule.in_reach(schedule.read_date(body.get("date")), today)
    repeat = body.get("repeat") or []
    if not isinstance(repeat, list) or any(isinstance(d, bool) or not isinstance(d, int) or not 0 <= d <= 6 for d in repeat):
        raise ValueError("Choose the days of the week it repeats on.")
    if not repeat:
        return [first]
    until = schedule.in_reach(schedule.read_date(body["until"]), today) if body.get("until") else None
    if until is not None and until < first:
        raise ValueError("The last date is before the first flight.")
    last = until or today + timedelta(days=schedule.MAX_DAYS_AHEAD)
    days = [first + timedelta(days=n) for n in range((last - first).days + 1)
            if (first + timedelta(days=n)).weekday() in repeat]
    if not days:
        raise ValueError("That flight isn't on any date.")
    if until is not None and len(days) > MAX_REPEATS:
        raise ValueError(f"That is {len(days)} flights, and {MAX_REPEATS} can be added at once. Choose an earlier last date.")
    return days[:MAX_REPEATS]


def read_note(value) -> Optional[str]:
    if value is not None and not isinstance(value, str):
        raise ValueError("The note has to be text.")
    text = " ".join("".join(c if c.isprintable() else " " for c in value or "").split())
    if len(text) > NOTE_LENGTH:
        raise ValueError(f"Keep the note to {NOTE_LENGTH} characters.")
    return text or None


# ── Kept in the database ─────────────────────────────────────────────────────

def overdue_after(db, org_id) -> timedelta:
    row = db.query(OrgFlightSettings.overdue_after_min).filter(OrgFlightSettings.org_id == org_id).first()
    return timedelta(minutes=row[0] if row else 0)


def set_overdue_after(db, org, minutes) -> None:
    if isinstance(minutes, bool) or minutes not in AFTER_CHOICES:
        raise orgs.OrgError(400, "Choose 0, 15, 30 or 60 minutes.")
    schedule.lock(db, org)
    row = db.get(OrgFlightSettings, org.id)
    if row is None:
        row = OrgFlightSettings(org_id=org.id, overdue_after_min=0)
        db.add(row)
    if row.overdue_after_min != minutes:
        row.overdue_after_min, row.changed_at = minutes, datetime.utcnow()
    db.commit()


def _aircraft(db, account, aircraft_id) -> Aircraft:
    found = orgs._aircraft(db, account, aircraft_id)
    if found is None:
        raise orgs.OrgError(404, "That aircraft isn't tracked any more.")
    return found


def _member(db, org, ws, member_id, kept=None):
    """Who is flying: anyone, for an admin; otherwise the person themselves.
    `kept`: the flight being changed, which may be nobody's."""
    if member_id is None and kept is not None and kept.member_id is None and ws.role != "member":
        return None
    if member_id is None:
        raise orgs.OrgError(400, "Choose who is flying.")
    row = next(((m, u) for m, u in orgs.members_of(db, org) if str(m.id) == str(member_id)), None)
    if row is None:
        raise orgs.OrgError(404, "They are no longer in your organization.")
    if ws.role == "member" and row[1].id != ws.person.id:
        raise orgs.OrgError(403, "Only an admin can book a flight for someone else.")
    return row


def _check_free(db, org, aircraft, times: list, tz, but=None) -> None:
    """Refuse a second booking of an aircraft. Flights from a calendar don't
    count: the app they come from decides about those."""
    q = db.query(OrgFlight).filter(
        OrgFlight.org_id == org.id, OrgFlight.aircraft_id == aircraft.id, OrgFlight.source == APP,
        OrgFlight.cancelled_at.is_(None), OrgFlight.ends_at > times[0][0], OrgFlight.starts_at < times[-1][1])
    if but is not None:
        q = q.filter(OrgFlight.id != but.id)
    taken = q.order_by(OrgFlight.starts_at).all()
    for a, b in times:
        for f in taken:
            if f.starts_at < b and a < f.ends_at:
                who = _who(f, _names(db, org))
                day = schedule.local_date(f.starts_at, tz)
                on = f" on {day:%a, %b} {day.day}" if len(times) > 1 else ""
                raise orgs.OrgError(400, f"{aircraft.tail_number} is already booked {schedule.local_clock(f.starts_at, tz)} to "
                                         f"{schedule.local_clock(f.ends_at, tz)}{on}{f' ({who})' if who else ''}.")


def _names(db, org) -> dict:
    return {m.id: orgs.person_name(u) for m, u in orgs.members_of(db, org)}


def _who(flight, names: dict) -> Optional[str]:
    return names.get(flight.member_id) or flight.title


def _zone(db, ws):
    return pytz.timezone(schedule.zone_name(db, ws.account.id))


def add(db, ws, org, body: dict, now: datetime = None) -> Tuple[Aircraft, Optional[str]]:
    """Book an aircraft, on one date or several. Returns it and for whom.
    ValueError or OrgError with what to say. The caller commits."""
    now = now or datetime.utcnow()
    schedule.lock(db, org)
    aircraft = _aircraft(db, ws.account, body.get("aircraft_id"))
    member, user = _member(db, org, ws, body.get("member_id"))
    tz = _zone(db, ws)
    note_ = read_note(body.get("note"))
    times = [read_times(body, day, tz) for day in read_dates(body, schedule.local_date(now, tz))]
    ahead = db.query(func.count(OrgFlight.id)).filter(
        OrgFlight.org_id == org.id, OrgFlight.source == APP, OrgFlight.cancelled_at.is_(None), OrgFlight.ends_at > now).scalar()
    if ahead + len(times) > MAX_AHEAD_EACH:
        raise orgs.OrgError(400, f"There can be {MAX_AHEAD_EACH} flights to come. Delete some first.")
    if any(a < before for (_, before), (a, _) in zip(times, times[1:])):
        raise ValueError("Those flights overlap each other.")
    _check_free(db, org, aircraft, times, tz)
    for a, b in times:
        db.add(OrgFlight(id=uuid.uuid4(), org_id=org.id, aircraft_id=aircraft.id, member_id=member.id, starts_at=a, ends_at=b,
                         note=note_, source=APP, created_by=ws.person.id, created_at=now, changed_at=now))
    db.flush()
    return aircraft, orgs.person_name(user)


def _may_change(flight, ws, me, after: timedelta, now: datetime) -> bool:
    """In the app, by an admin or the person flying, until a day after it ended
    (or for as long as it is out)."""
    return (flight.source == APP and (ws.role != "member" or (me is not None and flight.member_id == me))
            and (flight.ends_at > now - timedelta(days=1) or status(flight, after, now) == "overdue"))


def to_change(db, ws, org, flight_id: str, now: datetime = None) -> OrgFlight:
    """The flight, if this person may change it."""
    schedule.lock(db, org)
    try:
        key = uuid.UUID(str(flight_id))
    except ValueError:
        key = None
    flight = db.query(OrgFlight).filter(
        OrgFlight.id == key, OrgFlight.org_id == org.id, OrgFlight.cancelled_at.is_(None),
    ).populate_existing().first() if key else None
    if flight is None:
        raise orgs.OrgError(404, "That flight has already been changed or deleted. Reload the page.")
    if flight.source != APP:
        name = _calendars(db, org).get(flight.source)
        raise orgs.OrgError(400, f"Change it in {name or 'the calendar'}, where it came from.")
    me = my_id(db, org, ws.person)
    if ws.role == "member" and flight.member_id != me:
        raise orgs.OrgError(403, "Only an admin can change someone else's flight.")
    if not _may_change(flight, ws, me, overdue_after(db, org.id), now or datetime.utcnow()):
        raise orgs.OrgError(400, "That flight is over.")
    return flight


def change(db, ws, org, flight: OrgFlight, body: dict, now: datetime = None) -> Tuple[Aircraft, Optional[str]]:
    """Give a flight from to_change other details. The caller commits."""
    now = now or datetime.utcnow()
    aircraft = _aircraft(db, ws.account, body.get("aircraft_id"))
    who = _member(db, org, ws, body.get("member_id"), kept=flight)
    tz = _zone(db, ws)
    day = schedule.read_date(body.get("date"))
    if day != schedule.local_date(flight.starts_at, tz):
        schedule.in_reach(day, schedule.local_date(now, tz))
    a, b = read_times(body, day, tz)
    note_ = read_note(body.get("note"))
    _check_free(db, org, aircraft, [(a, b)], tz, but=flight)
    reschedule(flight, aircraft.id, a, b, now)
    flight.note = note_
    if who is not None:
        flight.member_id, flight.title = who[0].id, None
    db.flush()
    return aircraft, orgs.person_name(who[1]) if who else flight.title


def cancel(db, flight: OrgFlight, now: datetime = None) -> None:
    flight.cancelled_at = now or datetime.utcnow()
    db.flush()


def mark_back(db, ws, org, flight_id: str, now: datetime = None) -> OrgFlight:
    """Somebody says it is back: a landing can go unheard. Also for a flight
    from a calendar, as this changes nothing in the booking. No alert follows."""
    now = now or datetime.utcnow()
    schedule.lock(db, org)
    try:
        key = uuid.UUID(str(flight_id))
    except ValueError:
        key = None
    flight = db.query(OrgFlight).filter(
        OrgFlight.id == key, OrgFlight.org_id == org.id, OrgFlight.cancelled_at.is_(None),
    ).populate_existing().first() if key else None
    if flight is None:
        raise orgs.OrgError(404, "That flight has already been changed or deleted. Reload the page.")
    if ws.role == "member" and flight.member_id != my_id(db, org, ws.person):
        raise orgs.OrgError(403, "Only an admin or the person flying can say it is back.")
    if flight.departed_at is None or flight.returned_at is not None:
        raise orgs.OrgError(400, "That flight isn't out any more. Reload the page.")
    flight.returned_at = flight.back_sent_at = now
    db.flush()
    return flight


def described(db, org, flight: OrgFlight) -> Tuple[str, Optional[str]]:
    """(its aircraft, who is flying), for the activity list."""
    return db.query(Aircraft.tail_number).filter(Aircraft.id == flight.aircraft_id).scalar(), _who(flight, _names(db, org))


def my_id(db, org, person):
    row = db.query(OrgMember.id).filter(OrgMember.org_id == org.id, OrgMember.user_id == person.id).first()
    return row[0] if row else None


def _calendars(db, org) -> dict:
    return {str(i): name for i, name in db.query(OrgCalendar.id, OrgCalendar.name).filter(OrgCalendar.org_id == org.id).all()}


def page(db, ws, org, first: date, last: date, now: datetime = None) -> dict:
    """GET /api/org/flights: the flights starting on these dates at the home airport."""
    now = now or datetime.utcnow()
    zone = schedule.zone_name(db, ws.account.id)
    tz = pytz.timezone(zone)
    after = overdue_after(db, org.id)
    people = orgs.members_of(db, org)
    names = {m.id: orgs.person_name(u) for m, u in people}
    me = next((m.id for m, u in people if u.id == ws.person.id), None)
    calendars = _calendars(db, org)
    fleet = db.query(Aircraft.id, Aircraft.tail_number).filter(
        Aircraft.user_id == ws.account.id, Aircraft.active == True).order_by(Aircraft.created_at, Aircraft.id).all()  # noqa: E712
    rows = (
        db.query(OrgFlight, Aircraft.tail_number).join(Aircraft, Aircraft.id == OrgFlight.aircraft_id)
        .filter(OrgFlight.org_id == org.id, OrgFlight.cancelled_at.is_(None),
                OrgFlight.starts_at >= schedule._utc(first, 0, tz, False),
                OrgFlight.starts_at < schedule._utc(last, schedule.DAY_MINUTES, tz, False))
        .order_by(OrgFlight.starts_at, Aircraft.tail_number, OrgFlight.id).all()
    )
    return {
        "timezone": zone,
        "today": schedule.local_date(now, tz).isoformat(),
        "can_edit_all": ws.role != "member",
        "you": str(me) if me else None,
        "overdue_after": int(after.total_seconds() // 60),
        "members": [{"id": str(m.id), "name": names[m.id], "you": u.id == ws.person.id} for m, u in people],
        "aircraft": [{"id": str(i), "tail_number": tail} for i, tail in fleet],
        "flights": [_json(f, tail, ws, me, names, calendars, after, now, tz) for f, tail in rows],
    }


def _iso(at: Optional[datetime]) -> Optional[str]:
    return at.isoformat() if at else None


def _json(f, tail: str, ws, me, names: dict, calendars: dict, after: timedelta, now: datetime, tz) -> dict:
    day = schedule.local_date(f.starts_at, tz)
    return {
        "id": str(f.id), "aircraft_id": str(f.aircraft_id), "tail": tail,
        "member_id": str(f.member_id) if f.member_id else None, "who": _who(f, names),
        "date": day.isoformat(), "start": schedule.local_clock(f.starts_at, tz), "end": schedule.local_clock(f.ends_at, tz),
        "ends_next_day": schedule.local_date(f.ends_at, tz) > day, "note": f.note,
        "source": APP if f.source == APP else "calendar", "calendar": calendars.get(f.source),
        "status": status(f, after, now), "can_change": _may_change(f, ws, me, after, now),
        "can_mark_back": status(f, after, now) == "overdue" and (ws.role != "member" or (me is not None and f.member_id == me)),
        "due_at": _iso(f.ends_at + after), "departed_at": _iso(f.departed_at), "returned_at": _iso(f.returned_at),
    }


# ── Leaving ──────────────────────────────────────────────────────────────────

def forget_member(db, member, name: str) -> None:
    """Someone leaves: their flights stay booked, under this name."""
    db.query(OrgFlight).filter(OrgFlight.member_id == member.id).update(
        {"member_id": None, "title": name[:120]}, synchronize_session=False)


def forget_aircraft(db, aircraft_id) -> None:
    db.query(OrgFlight).filter(OrgFlight.aircraft_id == aircraft_id).delete(synchronize_session=False)
    db.query(OrgCalendar).filter(OrgCalendar.aircraft_id == aircraft_id).delete(synchronize_session=False)


def forget_org(db, org_id) -> None:
    for table in (OrgFlight, OrgCalendar, OrgFlightSettings):
        db.query(table).filter(table.org_id == org_id).delete(synchronize_session=False)
