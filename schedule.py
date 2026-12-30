"""Working hours: who in an organization is working, and until when.

Each member can have weekly hours, and hours of their own for one date (a day
off, or a different shift), all in the home field's time zone. On top of
those they can switch themselves on or off by hand. In order:

    switched off, not run out   not working (lasts to the end of the shift)
    switched on, not run out    working, "manual"
    inside a shift              working, "shift"
    otherwise                   not working

A shift that ends at or before the time it starts runs past midnight, and
belongs to the date it starts on. Times are kept as minutes after midnight.
"""
import re
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from typing import List, NamedTuple, Optional, Tuple

import pytz

import airports
from models import AirportConfig, OrgDutyOff, OrgMember, OrgScheduleDay, OrgShift

DAY_MINUTES = 24 * 60
MAX_SHIFTS_A_DAY = 4
# How far ahead the next shift is looked for, and a date can be given hours.
NEXT_WITHIN_DAYS = 14
MAX_DAYS_AHEAD = 366
_TIME = re.compile(r"([01]\d|2[0-3]):([0-5]\d)")
DAY_NAMES = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")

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


def shifts_on(hours, member_id, day: date) -> List[Shift]:
    """Their shifts starting on this date: its own if it has any, else the week's."""
    own = hours.days.get((member_id, day))
    if own is not None:
        return own
    return [(s, e) for d, s, e in hours.weekly.get(member_id, ()) if d == day.weekday()]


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


def _checked(shifts: List[Shift], day_name: str) -> List[Shift]:
    if len(shifts) > MAX_SHIFTS_A_DAY:
        raise ValueError(f"Keep it to {MAX_SHIFTS_A_DAY} shifts a day.")
    shifts = sorted(shifts)
    for start, end in shifts:
        if start == end:
            raise ValueError("A shift can't start and end at the same time.")
    for (_, end), (start, _) in zip([(s, e if e > s else e + DAY_MINUTES) for s, e in shifts], shifts[1:]):
        if start < end:
            raise ValueError(f"Two shifts overlap on {day_name}.")
    return shifts


def _entries(body) -> list:
    items = body.get("shifts") if isinstance(body, dict) else None
    if not isinstance(items, list) or len(items) > MAX_SHIFTS_A_DAY * 7 or not all(isinstance(i, dict) for i in items):
        raise ValueError("Send a list of shifts.")
    return items


def read_weekly(body) -> List[Tuple[int, int, int]]:
    """[(day, start, end)] from a request, or ValueError with what to say."""
    by_day: dict = {}
    for i in _entries(body):
        day = i.get("day")
        if isinstance(day, bool) or not isinstance(day, int) or not 0 <= day <= 6:
            raise ValueError("Choose a day of the week.")
        by_day.setdefault(day, []).append((_minutes(i.get("start")), _minutes(i.get("end"))))
    return [(day, s, e) for day in sorted(by_day) for s, e in _checked(by_day[day], DAY_NAMES[day])]


def read_day(body) -> List[Shift]:
    return _checked([(_minutes(i.get("start")), _minutes(i.get("end"))) for i in _entries(body)], "that day")


def read_date(value) -> date:
    try:
        day = datetime.strptime(str(value), "%Y-%m-%d").date()
    except ValueError:
        raise ValueError("Send the date as YYYY-MM-DD.")
    if not 2020 <= day.year <= 2100:
        raise ValueError("That date is out of range.")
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
    weekly: dict = {}
    for s in db.query(OrgShift).filter(OrgShift.org_id == org.id).order_by(OrgShift.day, OrgShift.start_min).all():
        weekly.setdefault(s.member_id, []).append((s.day, s.start_min, s.end_min))
    days = {(d.member_id, d.day): [tuple(s) for s in d.shifts or []] for d in db.query(OrgScheduleDay).filter(
        OrgScheduleDay.org_id == org.id, OrgScheduleDay.day >= first, OrgScheduleDay.day <= last).all()}
    off = dict(db.query(OrgDutyOff.member_id, OrgDutyOff.until).filter(OrgDutyOff.org_id == org.id).all())
    on = {i: t for i, t in db.query(OrgMember.id, OrgMember.on_duty_until).filter(OrgMember.org_id == org.id).all() if t}
    return SimpleNamespace(zone=zone, tz=tz, today=today_there, weekly=weekly, days=days, off=off, on=on)


def has_any(db, org, hours) -> bool:
    """Whether anybody has hours: weekly, or for a date from today on."""
    return bool(hours.weekly) or db.query(OrgScheduleDay.id).filter(
        OrgScheduleDay.org_id == org.id, OrgScheduleDay.day >= hours.today).first() is not None


def _own(db, member) -> None:
    """One change to somebody's hours at a time, so two saves can't mix."""
    db.query(OrgMember.id).filter(OrgMember.id == member.id).with_for_update().first()


def save_weekly(db, member, shifts: List[Tuple[int, int, int]]) -> None:
    _own(db, member)
    db.query(OrgShift).filter(OrgShift.member_id == member.id).delete(synchronize_session=False)
    db.add_all([OrgShift(org_id=member.org_id, member_id=member.id, day=d, start_min=s, end_min=e) for d, s, e in shifts])


def clear_day(db, member, day: date) -> None:
    db.query(OrgScheduleDay).filter(OrgScheduleDay.member_id == member.id, OrgScheduleDay.day == day).delete(
        synchronize_session=False)


def save_day(db, member, day: date, shifts: List[Shift]) -> None:
    """This date's own hours instead of the week's. None at all: a day off."""
    _own(db, member)
    clear_day(db, member, day)
    db.add(OrgScheduleDay(org_id=member.org_id, member_id=member.id, day=day, shifts=[list(s) for s in shifts]))


def switch_off_until(db, member, until: Optional[datetime]) -> None:
    """Off by hand until then, or not at all (None)."""
    _own(db, member)
    db.query(OrgDutyOff).filter(OrgDutyOff.member_id == member.id).delete(synchronize_session=False)
    if until is not None:
        db.add(OrgDutyOff(member_id=member.id, org_id=member.org_id, until=until))


def forget(db, org_id, member_id=None) -> None:
    """Drop the hours of one member, or of a whole organization."""
    for table in (OrgShift, OrgScheduleDay, OrgDutyOff):
        q = db.query(table).filter(table.org_id == org_id)
        if member_id is not None:
            q = q.filter(table.member_id == member_id)
        q.delete(synchronize_session=False)


def week_json(hours, people: list, start: date) -> list:
    """The week from `start` for each (id, name, is it the reader)."""
    out = []
    for member_id, name, you in people:
        days = []
        for day in (start + timedelta(days=n) for n in range(7)):
            own = (member_id, day) in hours.days
            shifts = shifts_on(hours, member_id, day)
            days.append({"date": day.isoformat(), "own": own, "off": own and not shifts,
                         "shifts": [{"start": clock(s), "end": clock(e)} for s, e in shifts]})
        out.append({"id": str(member_id), "name": name, "you": you, "days": days,
                    "weekly": [{"day": d, "start": clock(s), "end": clock(e)} for d, s, e in hours.weekly.get(member_id, ())]})
    return out
