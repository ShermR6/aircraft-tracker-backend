"""Flights from linked calendars: which events are flights, whose they are,
and keeping the schedule the same as the calendar.

Every calendar is read again about every REFRESH_EVERY, a few at a time, by a
task of its own: tracking and requests never wait for somebody else's website,
and reading and storing a calendar happens in another thread. When one can't
be read the flights from the last good copy stay.
"""
import asyncio
import re
import uuid
from datetime import datetime, timedelta
from typing import Dict, List, Optional

import pytz

import calendar_feed
import flights
import orgs
import schedule
from calendar_feed import Event, Feed, FeedError
from models import Aircraft, OrgCalendar, OrgFlight, Organization, User

MAX_CALENDARS = 5
MAX_FLIGHTS = 6000                   # from one calendar
DAYS_AHEAD = 60
REFRESH_EVERY = timedelta(minutes=15)
ASK_AGAIN = timedelta(minutes=1)     # by hand
# The background task looks this often for calendars that are due, and reads
# at most this many each time, so a restart does not read them all at once.
ROUND_SECONDS = 20
EACH_ROUND = 10
AT_ONCE = 4

GONE = "That calendar is no longer linked. Reload the page."


# ── Which events are flights ─────────────────────────────────────────────────

def tail_finder(fleet: Dict[str, object]):
    """A function giving the first of these tail numbers in a text:
    (what it stands for, the text without it), or None. In any case, and with
    or without a dash or space where letters meet digits ("N584SF", "n-584 sf")."""
    known, patterns = {}, []
    for tail, what in fleet.items():
        plain = re.sub(r"[^A-Z0-9]", "", tail.upper())
        if len(plain) < 2:
            continue
        known[plain] = what
        # Where a dash may be: where the tail has one, and between letters and digits.
        parts = [p for part in re.split(r"[^A-Z0-9]+", tail.upper()) for p in re.findall(r"[A-Z]+|[0-9]+", part)]
        patterns.append("[- ]?".join(parts))
    if not patterns:
        return lambda text: None
    pattern = re.compile(r"(?<![A-Z0-9])(?:" + "|".join(sorted(patterns, key=len, reverse=True)) + r")(?![A-Z0-9])", re.I)

    def find(text: str):
        m = pattern.search(text)
        return m and (known[re.sub(r"[- ]", "", m[0]).upper()], text[:m.start()] + " " + text[m.end():])
    return find


def _tidy(text: str) -> Optional[str]:
    """What is left of a title, to show as who is flying."""
    text = " ".join("".join(c if c.isprintable() else " " for c in text).split())
    text = re.sub(r"\(\s*\)|\[\s*\]", "", text).strip(" -–—:;,|/·")
    return text[:120].strip() or None


def person_finder(people: list):
    """A function giving the member an event is for, from [(member, user)]:
    by email or full name, in the title, those invited, the description, and
    last whoever made the event. None when it is none of them."""
    emails = {u.email.lower(): m.id for m, u in people}
    names: dict = {}
    for m, u in people:
        words = (u.display_name or "").casefold().split()
        if len(words) < 2:
            continue                 # "Sam" is not a full name
        for name in (" ".join(words), f"{words[-1]}, {' '.join(words[:-1])}"):
            names[name] = None if name in names else m.id      # two people with one name: nobody can tell
    names = {n: i for n, i in names.items() if i is not None}
    email_re = re.compile(r"(?<![^\s@<>\"'(),;:])[^\s@<>\"'(),;:]{1,64}@[^\s@<>\"'(),;:]{1,254}(?<!\.)")
    name_re = re.compile(r"(?<!\w)(?:" + "|".join(re.escape(n) for n in sorted(names, key=len, reverse=True)) + r")(?!\w)") if names else None

    def in_text(text: str):
        text = " ".join(text.casefold().split())
        for m in email_re.finditer(text):
            if m[0] in emails:
                return emails[m[0]]
        m = name_re.search(text) if name_re else None
        return m and names[m[0]]

    def in_list(listed: list):
        return next((found for email, name in listed if (found := emails.get(email) or in_text(name)) is not None), None)

    def find(event: Event):
        for found in (in_text(event.title), in_list(event.attendees), in_text(event.description), in_list(event.organizer)):
            if found is not None:
                return found
        return None
    return find


def match(feed: Feed, fleet: Dict[str, object], people: list, only=None) -> tuple:
    """([(event, aircraft, member, title)], {series: title of the events that
    are no flight}). `only`: the aircraft every event is a flight of."""
    find_tail, find_person = tail_finder(fleet), person_finder(people)
    found, skipped = [], dict(feed.skipped)
    for event in feed.events:
        hit = find_tail(event.title)
        title = hit[1] if hit else event.title
        if only is None:
            hit = hit or find_tail(event.location) or find_tail(event.description)
            if not hit:
                skipped[event.series] = event.title
                continue
        member = find_person(event)
        found.append((event, only if only is not None else hit[0], member, None if member else _tidy(title)))
    return found, skipped


# ── Storing ──────────────────────────────────────────────────────────────────

def _window(now: datetime, tz) -> tuple:
    today = schedule.local_date(now, tz)
    return schedule._utc(today - timedelta(days=1), 0, tz, False), schedule._utc(today + timedelta(days=DAYS_AHEAD + 1), 0, tz, False)


def _store(db, org, account, calendar: OrgCalendar, data: bytes, now: datetime) -> dict:
    """Make this calendar's flights those in `data`. The caller commits.
    Returns {matched, skipped, examples}."""
    tz = pytz.timezone(schedule.zone_name(db, account.id))
    feed = calendar_feed.parse(data, tz, *_window(now, tz))
    fleet = {tail: i for i, tail in db.query(Aircraft.id, Aircraft.tail_number).filter(
        Aircraft.user_id == account.id, Aircraft.active == True).all()}  # noqa: E712
    found, skipped = match(feed, fleet, orgs.members_of(db, org), calendar.aircraft_id)
    if len(found) > MAX_FLIGHTS:
        raise FeedError("That calendar has too many flights to read.")
    source = str(calendar.id)
    # Only now, with the reading done: requests may be waiting for this.
    schedule.lock(db, org)
    if db.query(OrgCalendar.id).filter(OrgCalendar.id == calendar.id).first() is None:
        raise FeedError(GONE)
    ids = {event.id for event, *_ in found}
    old = {}
    for f in db.query(OrgFlight).filter(OrgFlight.source == source, OrgFlight.ends_at > now - timedelta(days=3)).all():
        if f.external_id in ids:
            old[f.external_id] = f
        elif f.starts_at > now and f.departed_at is None:
            db.delete(f)             # gone from the calendar. One that has begun stays.
    db.flush()
    # Moved here from long ago: still the same event.
    others = sorted(ids - set(old))
    for n in range(0, len(others), 500):
        for f in db.query(OrgFlight).filter(OrgFlight.source == source, OrgFlight.external_id.in_(others[n:n + 500])).all():
            old[f.external_id] = f
    new = {}
    for event, aircraft_id, member_id, title in found:
        f = old.get(event.id)
        if f is None:
            new[event.id] = OrgFlight(
                id=uuid.uuid4(), org_id=org.id, aircraft_id=aircraft_id, member_id=member_id, title=title, starts_at=event.starts_at,
                ends_at=event.ends_at, source=source, external_id=event.id, created_at=now, changed_at=now)
            continue
        flights.reschedule(f, aircraft_id, event.starts_at, event.ends_at, now)
        if (f.member_id, f.title) != (member_id, title):
            f.member_id, f.title = member_id, title
    db.add_all(new.values())
    calendar.checked_at = calendar.last_ok_at = now
    calendar.last_error, calendar.matched, calendar.skipped = None, len(found), len(skipped)
    db.flush()
    examples = [t[:80] for t in dict.fromkeys(skipped.values()) if t][:5]
    return {"matched": len(found), "skipped": len(skipped), "examples": examples}


def _link(session_factory, org_id, person_id, name: str, url: str, aircraft_id, data: bytes, now: datetime) -> dict:
    db = session_factory()
    try:
        org = db.get(Organization, org_id)
        account = db.get(User, org.owner_user_id) if org else None
        if account is None:
            raise FeedError(GONE)
        schedule.lock(db, org)
        _room(db, org, url)
        calendar = OrgCalendar(id=uuid.uuid4(), org_id=org.id, name=name, url=url, aircraft_id=aircraft_id,
                               added_by=person_id, created_at=now)
        db.add(calendar)
        db.flush()
        found = _store(db, org, account, calendar, data, now)
        db.commit()
        return {"id": str(calendar.id), **found}
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def _refresh(session_factory, calendar_id, data: Optional[bytes], error: Optional[str], now: datetime) -> dict:
    """Store what was read, or note why it could not be. FeedError if it is no good."""
    db = session_factory()
    try:
        calendar = db.get(OrgCalendar, calendar_id)
        if calendar is None:
            raise FeedError(GONE)
        if error is None:
            org = db.get(Organization, calendar.org_id)
            try:
                found = _store(db, org, db.get(User, org.owner_user_id), calendar, data, now)
                db.commit()
                return found
            except FeedError as e:
                db.rollback()
                error = str(e)
        db.query(OrgCalendar).filter(OrgCalendar.id == calendar_id).update(
            {"checked_at": now, "last_error": error[:200]}, synchronize_session=False)
        db.commit()
        raise FeedError(error)
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


# ── From the app ─────────────────────────────────────────────────────────────

def _room(db, org, url: str) -> None:
    linked = [u for (u,) in db.query(OrgCalendar.url).filter(OrgCalendar.org_id == org.id).all()]
    if url in linked:
        raise orgs.OrgError(400, "That calendar is already linked.")
    if len(linked) >= MAX_CALENDARS:
        raise orgs.OrgError(400, f"You can link {MAX_CALENDARS} calendars. Remove one first.")


async def link(db, session_factory, ws, org, body: dict, now: datetime = None) -> dict:
    """Read a calendar and add its flights. Nothing is kept if it can't be read."""
    url = str(calendar_feed.clean_url(body.get("url")))
    name = " ".join("".join(c if c.isprintable() else " " for c in str(body.get("name") or "")).split())
    if not name:
        raise orgs.OrgError(400, "Give the calendar a name.")
    if len(name) > 80:
        raise orgs.OrgError(400, "Keep the name to 80 characters.")
    aircraft_id = flights._aircraft(db, ws.account, body["aircraft_id"]).id if body.get("aircraft_id") else None
    _room(db, org, url)
    org_id, person_id = org.id, ws.person.id
    db.commit()                      # no connection is held while the other website answers
    data = await calendar_feed.fetch(url)
    return await asyncio.to_thread(_link, session_factory, org_id, person_id, name, url, aircraft_id, data, now or datetime.utcnow())


async def refresh(session_factory, calendar_id, url: str, now: datetime = None) -> dict:
    """Read a linked calendar again. FeedError if it can't be, noted on the
    calendar too."""
    data = error = None
    try:
        data = await calendar_feed.fetch(url)
    except FeedError as e:
        error = str(e)
    return await asyncio.to_thread(_refresh, session_factory, calendar_id, data, error, now or datetime.utcnow())


def find(db, org, calendar_id: str) -> OrgCalendar:
    try:
        key = uuid.UUID(str(calendar_id))
    except ValueError:
        key = None
    found = db.query(OrgCalendar).filter(OrgCalendar.id == key, OrgCalendar.org_id == org.id).first() if key else None
    if found is None:
        raise orgs.OrgError(404, GONE)
    return found


def ask_again(db, calendar: OrgCalendar, now: datetime = None) -> str:
    """Take this minute's turn to read a calendar by hand. Returns its link."""
    now, url = now or datetime.utcnow(), calendar.url
    if calendar.checked_at is not None and now - calendar.checked_at < ASK_AGAIN:
        raise orgs.OrgError(429, "It was read less than a minute ago.")
    calendar.checked_at = now
    db.commit()
    return url


def unlink(db, org, calendar: OrgCalendar, now: datetime = None) -> None:
    """Remove a calendar and its flights that have not begun. The caller commits."""
    schedule.lock(db, org)
    db.query(OrgFlight).filter(
        OrgFlight.source == str(calendar.id), OrgFlight.starts_at > (now or datetime.utcnow()), OrgFlight.departed_at.is_(None),
    ).delete(synchronize_session=False)
    db.delete(calendar)
    db.flush()


def listed(db, org) -> List[dict]:
    """The calendars, without their links: those are private."""
    return [
        {"id": str(c.id), "name": c.name, "host": calendar_feed.URL(c.url, encoded=True).raw_host,
         "aircraft_id": str(c.aircraft_id) if c.aircraft_id else None,
         "last_ok_at": c.last_ok_at.isoformat() if c.last_ok_at else None, "last_error": c.last_error,
         "matched": c.matched, "skipped": c.skipped}
        for c in db.query(OrgCalendar).filter(OrgCalendar.org_id == org.id).order_by(OrgCalendar.created_at, OrgCalendar.id).all()
    ]


# ── In the background ────────────────────────────────────────────────────────

_task: Optional[asyncio.Task] = None


def _due(session_factory, accounts: set, now: datetime) -> list:
    """[(id, link)] of the calendars to read now, the longest waiting first.
    Only of accounts being tracked: a lapsed one has no use for them."""
    db = session_factory()
    try:
        rows = (
            db.query(OrgCalendar.id, OrgCalendar.url, OrgCalendar.checked_at, Organization.owner_user_id)
            .join(Organization, Organization.id == OrgCalendar.org_id)
            .filter((OrgCalendar.checked_at.is_(None)) | (OrgCalendar.checked_at <= now - REFRESH_EVERY)).all()
        )
        rows = sorted((r for r in rows if str(r[3]) in accounts), key=lambda r: r[2] or datetime.min)
        return [(r[0], r[1]) for r in rows[:EACH_ROUND]]
    finally:
        db.close()


async def refresh_due(tracker, session_factory, now: datetime = None) -> int:
    """Read the calendars whose turn it is. Returns how many could be read."""
    due = await asyncio.to_thread(_due, session_factory, set(tracker.user_trackers), now or datetime.utcnow())
    room = asyncio.Semaphore(AT_ONCE)

    async def one(calendar_id, url) -> bool:
        async with room:
            try:
                await refresh(session_factory, calendar_id, url, now)
                return True
            except FeedError:
                return False         # noted on the calendar
            except Exception as e:
                print(f"Calendar not refreshed: {type(e).__name__}")
                return False
    return sum(await asyncio.gather(*(one(*c) for c in due)))


async def _run(tracker, session_factory) -> None:
    while True:
        await asyncio.sleep(ROUND_SECONDS)
        try:
            await refresh_due(tracker, session_factory)
        except Exception as e:
            print(f"Calendars not refreshed: {type(e).__name__}")


def start(tracker, session_factory) -> None:
    global _task
    if _task is None or _task.done():
        _task = asyncio.create_task(_run(tracker, session_factory))


async def stop() -> None:
    global _task
    task, _task = _task, None
    if task is not None:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
