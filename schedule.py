"""Working hours: who in an organization is working, and until when.

The schedule is a calendar of shifts, each on one date or repeating on chosen
weekdays, all in the home field's time zone. On top of it people can switch
themselves on or off by hand. In order:

    switched off, not run out   not working (lasts to the end of the shift)
    switched on, not run out    working, "manual"
    inside a shift              working, "shift"
    otherwise                   not working

A shift that ends at or before the time it starts runs past midnight, and
belongs to the date it starts on. Times are kept as minutes after midnight.
"""
import re
import uuid
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from typing import Iterator, List, NamedTuple, Optional, Tuple

import pytz
from sqlalchemy import or_

import airports
from models import AirportConfig, Organization, OrgDutyOff, OrgMember, OrgShift

DAY_MINUTES = 24 * 60
# How far ahead the next shift is looked for, and a shift can be added.
NEXT_WITHIN_DAYS = 14
MAX_DAYS_AHEAD = 366
MAX_DAYS_SHOWN = 62
MAX_SHIFTS_EACH = 1000
_TIME = re.compile(r"([01]\d|2[0-3]):([0-5]\d)")

Shift = Tuple[int, int]                      # (start, end) in minutes after midnight


class Status(NamedTuple):
    on: bool
    why: Optional[str] = None                # "manual" or "shift"
    until: Optional[datetime] = None         # UTC, like every time stored
    next: Optional[datetime] = None          # when off: the start of the next shift

    def json(self) -> dict:
        return {"on": self.on, "why": self.why,
                "until": self.until.isoformat() if self.until else None,
                "next": self.next.isoformat() if self.next else None}


# ── The rules ────────────────────────────────────────────────────────────────

def _utc(day: date, minutes: int, tz, last: bool) -> datetime:
    """A local time on `day` as UTC. When clocks go back a time comes twice:
    `last` picks the second one. A time skipped in spring is an hour later."""
    local = datetime.combine(day, datetime.min.time()) + timedelta(minutes=minutes)
    try:
        at = tz.localize(local, is_dst=None)
    except pytz.AmbiguousTimeError:
        at = tz.localize(local, is_dst=not last)
    except pytz.NonExistentTimeError:
        at = tz.localize(local, is_dst=False)
    return at.astimezone(pytz.utc).replace(tzinfo=None)


def local_date(now: datetime, tz) -> date:
    return pytz.utc.localize(now).astimezone(tz).date()


def local_clock(at: datetime, tz) -> str:
    return pytz.utc.localize(at).astimezone(tz).strftime("%H:%M")


def dates_of(shift, first: date, last: date) -> Iterator[date]:
    """The dates from first to last on which this shift starts."""
    day = max(first, shift.first)
    end = last if shift.last is None else min(last, shift.last)
    skip = set(shift.skip or ())
    while day <= end:
        if (not shift.weekdays or shift.weekdays >> day.weekday() & 1) and day.isoformat() not in skip:
            yield day
        day += timedelta(days=1)


def shifts_on(hours, member_id, day: date) -> List[Shift]:
    """Their shifts starting on this date."""
    return [(s.start_min, s.end_min) for s in hours.shifts.get(member_id, ()) if any(dates_of(s, day, day))]


def windows(hours, member_id, first: date, last: date) -> List[Tuple[datetime, datetime]]:
    """Every shift starting on these dates as (from, to) in UTC, in order, with
    shifts that touch or overlap joined into one."""
    spans = []
    day = first
    while day <= last:
        for start, end in shifts_on(hours, member_id, day):
            if end <= start:
                end += DAY_MINUTES
            a, b = _utc(day, start, hours.tz, False), _utc(day, end, hours.tz, True)
            if b > a:
                spans.append((a, b))
        day += timedelta(days=1)
    out: list = []
    for a, b in sorted(spans):
        if out and a <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


def shift_now(hours, member_id, now: datetime) -> Optional[datetime]:
    """When the shift they are in ends, or None outside one."""
    today = local_date(now, hours.tz)
    # Two days on: shifts back to back over midnight are one stretch of work.
    for a, b in windows(hours, member_id, today - timedelta(days=1), today + timedelta(days=2)):
        if a <= now < b:
            return b
    return None


def status(hours, member_id, now: datetime) -> Status:
    """Whether they are working now: see the top of this file."""
    off = hours.off.get(member_id)
    if off is None or off <= now:
        manual = hours.on.get(member_id)
        if manual is not None and manual > now:
            # Running into a shift, they work on to its end.
            return Status(True, "manual", shift_now(hours, member_id, manual) or manual)
        until = shift_now(hours, member_id, now)
        if until is not None:
            return Status(True, "shift", until)
    today = local_date(now, hours.tz)
    latest = now + timedelta(days=NEXT_WITHIN_DAYS)
    ahead = windows(hours, member_id, today, today + timedelta(days=NEXT_WITHIN_DAYS))
    return Status(False, next=next((a for a, _ in ahead if now < a <= latest), None))


# ── What people may enter ────────────────────────────────────────────────────

def _minutes(value) -> int:
    m = _TIME.fullmatch(value) if isinstance(value, str) else None
    if not m:
        raise ValueError("Enter times like 08:00 and 17:00.")
    return int(m[1]) * 60 + int(m[2])


def clock(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def read_date(value) -> date:
    try:
        day = datetime.strptime(str(value), "%Y-%m-%d").date()
    except ValueError:
        raise ValueError("Send the date as YYYY-MM-DD.")
    if not 2020 <= day.year <= 2100:
        raise ValueError("That date is out of range.")
    return day


def read_shift(body, today: date) -> SimpleNamespace:
    """The first, last, weekdays, start and end of a shift from a request, or
    ValueError with what to say."""
    if not isinstance(body, dict):
        raise ValueError("Send a shift.")
    start, end = _minutes(body.get("start")), _minutes(body.get("end"))
    if start == end:
        raise ValueError("A shift can't start and end at the same time.")
    first = in_reach(read_date(body.get("date")), today)
    repeat = body.get("repeat") or []
    if not isinstance(repeat, list) or any(isinstance(d, bool) or not isinstance(d, int) or not 0 <= d <= 6 for d in repeat):
        raise ValueError("Choose the days of the week it repeats on.")
    if not repeat:
        return SimpleNamespace(first=first, last=first, weekdays=0, start=start, end=end)
    weekdays = sum(1 << d for d in set(repeat))
    while not weekdays >> first.weekday() & 1:
        first += timedelta(days=1)
    last = read_date(body["until"]) if body.get("until") else None
    if last is not None and last < first:
        raise ValueError("The last date is before the first shift.")
    return SimpleNamespace(first=first, last=last, weekdays=weekdays, start=start, end=end)


def in_reach(day: date, today: date) -> date:
    """`day`, if shifts on it may still be changed. Yesterday's may be running."""
    if not today - timedelta(days=1) <= day <= today + timedelta(days=MAX_DAYS_AHEAD):
        raise ValueError("Choose a date from yesterday to a year ahead.")
    return day


# ── Kept in the database ─────────────────────────────────────────────────────

def zone_name(db, account_id) -> str:
    """The time zone of the account's home airport, or UTC without one."""
    row = db.query(AirportConfig.latitude, AirportConfig.longitude).filter(AirportConfig.user_id == account_id).first()
    name = airports.timezone_at(row[0], row[1]) if row else None
    return name if name in pytz.all_timezones_set else "UTC"


def today(db, account_id) -> date:
    """The date at the home airport."""
    return local_date(datetime.utcnow(), pytz.timezone(zone_name(db, account_id)))


def load(db, org, now: datetime = None, first: date = None, last: date = None) -> SimpleNamespace:
    """Everybody's hours in one go, for these dates (by default those that
    decide who is working now and next). Always the same few queries."""
    now = now or datetime.utcnow()
    zone = zone_name(db, org.owner_user_id)
    tz = pytz.timezone(zone)
    today_there = local_date(now, tz)
    first = first or today_there - timedelta(days=1)
    last = last or today_there + timedelta(days=NEXT_WITHIN_DAYS)
    shifts: dict = {}
    for s in db.query(OrgShift).filter(
            OrgShift.org_id == org.id, OrgShift.first <= last, or_(OrgShift.last.is_(None), OrgShift.last >= first),
    ).order_by(OrgShift.start_min, OrgShift.first).all():
        shifts.setdefault(s.member_id, []).append(s)
    off = dict(db.query(OrgDutyOff.member_id, OrgDutyOff.until).filter(OrgDutyOff.org_id == org.id).all())
    on = {i: t for i, t in db.query(OrgMember.id, OrgMember.on_duty_until).filter(OrgMember.org_id == org.id).all() if t}
    return SimpleNamespace(zone=zone, tz=tz, today=today_there, shifts=shifts, off=off, on=on)


def has_any(db, org, hours) -> bool:
    """Whether anybody has a shift from today on."""
    return db.query(OrgShift.id).filter(
        OrgShift.org_id == org.id, or_(OrgShift.last.is_(None), OrgShift.last >= hours.today)).first() is not None


def lock(db, org) -> None:
    """One change to an organization's schedule at a time, so two can't mix."""
    db.query(Organization.id).filter(Organization.id == org.id).with_for_update().first()


def find(db, org, shift_id: str, on: date) -> Optional[OrgShift]:
    """The shift, if it is still there on that date."""
    try:
        key = uuid.UUID(str(shift_id))
    except ValueError:
        return None
    shift = db.query(OrgShift).filter(OrgShift.id == key, OrgShift.org_id == org.id).populate_existing().first()
    return shift if shift is not None and any(dates_of(shift, on, on)) else None


def _check(db, shift) -> None:
    """ValueError if it is on no date at all, or over another of their shifts."""
    until = shift.first + timedelta(days=MAX_DAYS_AHEAD)
    taken: dict = {}
    others = db.query(OrgShift).filter(
        OrgShift.member_id == shift.member_id, OrgShift.id != shift.id,
        or_(OrgShift.last.is_(None), OrgShift.last >= shift.first - timedelta(days=1))).all()
    if len(others) >= MAX_SHIFTS_EACH:
        raise ValueError("That is too many shifts for one person. Use a repeating shift instead.")
    for other in others:
        for day in dates_of(other, shift.first - timedelta(days=1), until + timedelta(days=1)):
            taken.setdefault(day, []).append((other.start_min, other.end_min))
    length = (shift.end_min - shift.start_min) % DAY_MINUTES
    anywhere = False
    for day in dates_of(shift, shift.first, until):
        anywhere = True
        for n in (-1, 0, 1):
            for start, end in taken.get(day + timedelta(days=n), ()):
                begins = start + n * DAY_MINUTES
                if begins < shift.start_min + length and shift.start_min < begins + (end - start) % DAY_MINUTES:
                    there = day + timedelta(days=n)
                    raise ValueError(f"already works {clock(start)} to {clock(end)} on {there:%a, %b} {there.day}")
    if not anywhere:
        raise ValueError("That shift isn't on any date.")


def add(db, member, new, skip=(), changed_from=None) -> OrgShift:
    """Put a shift from read_shift on their calendar."""
    shift = OrgShift(id=uuid.uuid4(), org_id=member.org_id, member_id=member.id, first=new.first, last=new.last,
                     weekdays=new.weekdays, start_min=new.start, end_min=new.end, skip=list(skip), changed_from=changed_from)
    db.add(shift)
    db.flush()
    _check(db, shift)
    return shift


def _cut(db, shift, on: date, later: bool) -> None:
    """Take a shift off one date, or off that date and every later one."""
    if later:
        shift.last = on - timedelta(days=1)
    else:
        shift.skip = sorted({*(shift.skip or ()), on.isoformat()})
    end = shift.last or on + timedelta(days=14 + len(shift.skip or ()) * 7)
    if not any(dates_of(shift, shift.first, end)):
        db.delete(shift)
    db.flush()


def _changed_dates(db, shift, on: date):
    """Dates from `on` that were changed out of this repeating shift."""
    return db.query(OrgShift).filter(OrgShift.org_id == shift.org_id, OrgShift.changed_from == shift.id, OrgShift.first >= on)


def remove(db, shift, on: date, later: bool) -> None:
    if later:
        _changed_dates(db, shift, on).delete(synchronize_session=False)
    _cut(db, shift, on, later)


def change(db, shift, on: date, later: bool, member, new) -> None:
    """Replace a shift on one date, or from that date on, with `new`."""
    same = member.id == shift.member_id
    origin, was = shift.id if shift.weekdays else shift.changed_from, shift
    if later and same and shift.weekdays:
        # Days already taken off, or given other hours, stay that way.
        skip = [d for d in shift.skip or () if d >= on.isoformat()]
        changed = _changed_dates(db, was, on).all()
        _cut(db, shift, on, True)
        after = add(db, member, new, skip=skip if new.weekdays else ())
        for c in changed:
            c.changed_from = after.id
        return
    if later:
        remove(db, shift, on, True)
    else:
        _cut(db, shift, on, False)
    add(db, member, new, changed_from=origin if same and not later and not new.weekdays else None)


def clear(db, member) -> None:
    """Take everything off their calendar."""
    db.query(OrgShift).filter(OrgShift.member_id == member.id).delete(synchronize_session=False)


def _own(db, member) -> None:
    """One change to somebody's switch at a time, so two saves can't mix."""
    db.query(OrgMember.id).filter(OrgMember.id == member.id).with_for_update().first()


def switch_off_until(db, member, until: Optional[datetime]) -> None:
    """Off by hand until then, or not at all (None)."""
    _own(db, member)
    db.query(OrgDutyOff).filter(OrgDutyOff.member_id == member.id).delete(synchronize_session=False)
    if until is not None:
        db.add(OrgDutyOff(member_id=member.id, org_id=member.org_id, until=until))


def forget(db, org_id, member_id=None) -> None:
    """Drop the hours of one member, or of a whole organization."""
    for table in (OrgShift, OrgDutyOff):
        q = db.query(table).filter(table.org_id == org_id)
        if member_id is not None:
            q = q.filter(table.member_id == member_id)
        q.delete(synchronize_session=False)


def calendar_json(hours, first: date, last: date) -> list:
    """Every shift starting on these dates, one entry for each date."""
    out = [
        {"id": str(s.id), "member_id": str(member_id), "date": day.isoformat(),
         "start": clock(s.start_min), "end": clock(s.end_min),
         "repeat": [d for d in range(7) if s.weekdays >> d & 1],
         "until": s.last.isoformat() if s.weekdays and s.last else None}
        for member_id, shifts in hours.shifts.items() for s in shifts for day in dates_of(s, first, last)
    ]
    return sorted(out, key=lambda s: (s["date"], s["start"], s["member_id"]))
