"""Reading somebody else's calendar: fetching an iCalendar link safely, and
finding the events in it.

The link is typed in by a stranger and fetched by this server, so it must not
reach anything the stranger could not reach themselves: only https on the
usual port, only a name (never an address), and only a name whose every
address is a public one. The connection is made to the addresses that were
checked, not to a second lookup of the name, and each redirect is checked like
the first link. Links are secrets: they are never logged or put in an error.

No database in here, and nothing about flights: see flight_calendars.py.
"""
import asyncio
import hashlib
import ipaddress
import re
import socket
import zlib
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional, Tuple, Union

import aiohttp
import pytz
from aiohttp.abc import AbstractResolver
from yarl import URL

import schedule

MAX_BYTES = 5 * 1024 * 1024
MAX_REDIRECTS = 3
TIMEOUT_SECONDS = 10
MAX_EVENTS = 20_000                  # found in one calendar, repeats counted each time


class FeedError(Exception):
    """Why a calendar could not be read, as a sentence to show."""


BAD_LINK = "Paste the whole calendar link. It starts with https:// or webcal://."
NOT_REACHED = "That calendar could not be reached. Check the link."
NOT_A_CALENDAR = "That link does not give a calendar. Look for one called iCal or ICS."
TOO_BIG = "That calendar is too big to read (over 5 MB)."


# ── Fetching ─────────────────────────────────────────────────────────────────

_HOST = re.compile(r"(?=.{4,253}$)(?:[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9])?\.)+[a-z](?:[a-z0-9-]{0,61}[a-z0-9])")


def is_public(address: str) -> bool:
    """Whether this is the address of something on the open internet."""
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return False
    if ip.version == 6:
        # Only ordinary addresses: the others can carry a private IPv4 one
        # (mapped, NAT64, 6to4, Teredo) or are for special uses.
        if ip not in ipaddress.ip_network("2000::/3") or ip.sixtofour or ip in ipaddress.ip_network("2001::/23"):
            return False
    return ip.is_global and not (ip.is_multicast or ip.is_reserved or ip.is_private or ip.is_loopback
                                 or ip.is_link_local or ip.is_unspecified)


def clean_url(text) -> URL:
    """The link as it will be fetched, or FeedError."""
    text = text.strip() if isinstance(text, str) else ""
    if not 10 <= len(text) <= 2000 or not text.isascii() or re.search(r"[\x00-\x20\x7f\\<>\"]", text):
        raise FeedError(BAD_LINK)
    text = re.sub(r"^webcals?://", "https://", text, flags=re.I)
    try:
        # encoded: a secret link is sent exactly as it was given.
        url = URL(text, encoded=True).with_fragment(None)
        host, port = (url.raw_host or "").lower(), url.explicit_port
    except ValueError:
        raise FeedError(BAD_LINK)
    if url.scheme != "https":
        raise FeedError(BAD_LINK)
    if url.raw_user is not None or url.raw_password is not None:
        raise FeedError("A link with a user name or password in it can't be used.")
    if port not in (None, 443) or not _HOST.fullmatch(host):
        raise FeedError("That link can't be used. " + BAD_LINK)
    return url


class PublicResolver(AbstractResolver):
    """Looks a name up once and gives aiohttp the addresses to connect to,
    unless any of them is not public."""

    async def resolve(self, host, port=0, family=socket.AF_UNSPEC):
        found = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM, family=family)
        if not found or not all(is_public(address[0]) for *_, address in found):
            raise OSError("not a public address")
        return [{"hostname": host, "host": address[0], "port": port, "family": fam, "proto": proto,
                 "flags": socket.AI_NUMERICHOST} for fam, _, proto, _, address in found]

    async def close(self) -> None:
        pass


def _unpacked(data: bytes, encoding: str) -> bytes:
    """The body as it was before it was compressed, never past the limit."""
    encoding = encoding.strip().lower()
    if encoding in ("", "identity"):
        return data
    if encoding not in ("gzip", "x-gzip", "deflate"):
        raise FeedError(NOT_A_CALENDAR)
    try:
        out = zlib.decompressobj(47 if "gzip" in encoding else 15).decompress(data, MAX_BYTES + 1)
    except zlib.error:
        raise FeedError(NOT_A_CALENDAR)
    if len(out) > MAX_BYTES:
        raise FeedError(TOO_BIG)
    return out


async def _get(session, url: URL):
    """(next link, None) for a redirect, (None, body) for an answer."""
    async with session.get(url, allow_redirects=False) as response:
        if response.status in (301, 302, 303, 307, 308):
            try:
                target = url.join(URL(response.headers.get("Location", ""), encoded=True))
            except ValueError:
                raise FeedError(NOT_REACHED)
            return clean_url(str(target)), None
        if response.status in (401, 403, 404, 410):
            raise FeedError("That link does not work any more. Copy it again from the app it came from.")
        if response.status != 200:
            raise FeedError(f"The calendar's website answered with an error ({response.status}).")
        if (response.content_length or 0) > MAX_BYTES:
            raise FeedError(TOO_BIG)
        body = bytearray()
        async for chunk in response.content.iter_chunked(65536):
            body += chunk
            if len(body) > MAX_BYTES:
                raise FeedError(TOO_BIG)
        return None, _unpacked(bytes(body), response.headers.get("Content-Encoding", ""))


async def fetch(link: str) -> bytes:
    """What the link gives, or FeedError. TIMEOUT_SECONDS for all of it."""
    url = clean_url(link)

    async def follow() -> bytes:
        nonlocal url
        connector = aiohttp.TCPConnector(resolver=PublicResolver(), use_dns_cache=False, force_close=True)
        async with aiohttp.ClientSession(
                connector=connector, cookie_jar=aiohttp.DummyCookieJar(), auto_decompress=False, trust_env=False,
                timeout=aiohttp.ClientTimeout(total=TIMEOUT_SECONDS),
                headers={"User-Agent": "Calendar reader/1.0", "Accept": "text/calendar, */*;q=0.5",
                         "Accept-Encoding": "gzip"}) as session:
            session.trace_configs.clear()        # Sentry's, which would keep the link
            for _ in range(MAX_REDIRECTS + 1):
                url, body = await _get(session, url)
                if body is not None:
                    return body
        raise FeedError(NOT_REACHED)

    try:
        return await asyncio.wait_for(follow(), TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        raise FeedError("The calendar's website took too long to answer.") from None
    except (aiohttp.ClientError, OSError, ValueError):
        raise FeedError(NOT_REACHED) from None       # without the cause: it names the link


# ── Reading ──────────────────────────────────────────────────────────────────

@dataclass
class Event:
    """One event, or one time of an event that repeats. Times are UTC."""
    id: str                          # stays the same when the event is moved
    series: str                      # the same for every time of a repeating one
    title: str
    location: str
    description: str
    starts_at: datetime
    ends_at: datetime
    attendees: List[Tuple[str, str]] = field(default_factory=list)       # (email, name)
    organizer: List[Tuple[str, str]] = field(default_factory=list)


@dataclass
class Feed:
    events: List[Event]
    skipped: Dict[str, str]          # series -> title of what could not be used


# Windows' names for time zones, as Outlook and Exchange write them.
_WINDOWS = {
    name: zone for zone, names in {
        "UTC": "UTC|Coordinated Universal Time|tzone://Microsoft/Utc|GMT|Z",
        "Pacific/Honolulu": "Hawaiian Standard Time|Hawaii",
        "America/Anchorage": "Alaskan Standard Time|Alaska",
        "America/Los_Angeles": "Pacific Standard Time|Pacific Time (US & Canada)",
        "America/Tijuana": "Pacific Standard Time (Mexico)|Baja California",
        "America/Phoenix": "US Mountain Standard Time|Arizona",
        "America/Denver": "Mountain Standard Time|Mountain Time (US & Canada)",
        "America/Mazatlan": "Mountain Standard Time (Mexico)",
        "America/Chicago": "Central Standard Time|Central Time (US & Canada)",
        "America/Mexico_City": "Central Standard Time (Mexico)|Guadalajara, Mexico City, Monterrey",
        "America/Regina": "Canada Central Standard Time|Saskatchewan",
        "America/Guatemala": "Central America Standard Time|Central America",
        "America/New_York": "Eastern Standard Time|Eastern Time (US & Canada)",
        "America/Indiana/Indianapolis": "US Eastern Standard Time|Indiana (East)",
        "America/Cancun": "Eastern Standard Time (Mexico)",
        "America/Bogota": "SA Pacific Standard Time|Bogota, Lima, Quito, Rio Branco",
        "America/Halifax": "Atlantic Standard Time|Atlantic Time (Canada)",
        "America/La_Paz": "SA Western Standard Time",
        "America/Santiago": "Pacific SA Standard Time|Santiago",
        "America/St_Johns": "Newfoundland Standard Time|Newfoundland",
        "America/Sao_Paulo": "E. South America Standard Time|Brasilia",
        "America/Argentina/Buenos_Aires": "Argentina Standard Time",
        "Europe/London": "GMT Standard Time|Dublin, Edinburgh, Lisbon, London",
        "Atlantic/Reykjavik": "Greenwich Standard Time",
        "Europe/Berlin": "W. Europe Standard Time|Amsterdam, Berlin, Bern, Rome, Stockholm, Vienna",
        "Europe/Paris": "Romance Standard Time|Brussels, Copenhagen, Madrid, Paris",
        "Europe/Warsaw": "Central European Standard Time|Sarajevo, Skopje, Warsaw, Zagreb",
        "Europe/Budapest": "Central Europe Standard Time|Belgrade, Bratislava, Budapest, Ljubljana, Prague",
        "Europe/Athens": "GTB Standard Time|Athens, Bucharest",
        "Europe/Kyiv": "FLE Standard Time|Helsinki, Kyiv, Riga, Sofia, Tallinn, Vilnius",
        "Europe/Istanbul": "Turkey Standard Time|Istanbul",
        "Europe/Moscow": "Russian Standard Time",
        "Asia/Jerusalem": "Israel Standard Time|Jerusalem",
        "Africa/Cairo": "Egypt Standard Time|Cairo",
        "Africa/Johannesburg": "South Africa Standard Time|Harare, Pretoria",
        "Africa/Lagos": "W. Central Africa Standard Time",
        "Africa/Nairobi": "E. Africa Standard Time",
        "Asia/Riyadh": "Arab Standard Time",
        "Asia/Dubai": "Arabian Standard Time|Abu Dhabi, Muscat",
        "Asia/Karachi": "Pakistan Standard Time",
        "Asia/Kolkata": "India Standard Time|Chennai, Kolkata, Mumbai, New Delhi",
        "Asia/Bangkok": "SE Asia Standard Time|Bangkok, Hanoi, Jakarta",
        "Asia/Shanghai": "China Standard Time|Beijing, Chongqing, Hong Kong, Urumqi",
        "Asia/Singapore": "Singapore Standard Time|Kuala Lumpur, Singapore",
        "Asia/Taipei": "Taipei Standard Time",
        "Asia/Tokyo": "Tokyo Standard Time|Osaka, Sapporo, Tokyo",
        "Asia/Seoul": "Korea Standard Time|Seoul",
        "Australia/Perth": "W. Australia Standard Time|Perth",
        "Australia/Adelaide": "Cen. Australia Standard Time|Adelaide",
        "Australia/Darwin": "AUS Central Standard Time|Darwin",
        "Australia/Brisbane": "E. Australia Standard Time|Brisbane",
        "Australia/Sydney": "AUS Eastern Standard Time|Canberra, Melbourne, Sydney",
        "Australia/Hobart": "Tasmania Standard Time|Hobart",
        "Pacific/Auckland": "New Zealand Standard Time|Auckland, Wellington",
    }.items() for name in names.casefold().split("|")
}
_ZONES = {name.casefold(): name for name in pytz.all_timezones}


def zone(name: str):
    """The time zone a calendar means by this name, or ValueError: guessing
    would put a flight at the wrong hour."""
    text = name.strip().strip('"').strip()
    plain = re.sub(r"^\((?:utc|gmt)[^)]*\)\s*", "", text, flags=re.I).casefold()      # "(UTC-06:00) Central Time ..."
    found = _ZONES.get(plain) or _WINDOWS.get(plain)
    if found is None and "/" in plain:
        # "/freeassociation.sourceforge.net/America/Chicago"
        parts = plain.split("/")
        found = next((_ZONES[tail] for n in (3, 2) if (tail := "/".join(parts[-n:])) in _ZONES), None)
    if found is None:
        raise ValueError("unknown time zone")
    return pytz.timezone(found)


@dataclass
class _When:
    """A date, or a time at some place."""
    local: datetime
    tz: object = None                # None: a date without a time

    def utc(self, last: bool = False) -> datetime:
        return _utc(self.local, self.tz, last)


def _utc(local: datetime, tz, last: bool = False) -> datetime:
    at = schedule._utc(local.date(), local.hour * 60 + local.minute, tz, last)
    return at + timedelta(seconds=local.second)


_WHEN = re.compile(r"(\d{4})(\d\d)(\d\d)(?:T(\d\d)(\d\d)(\d\d)?(Z)?)?")
_DURATION = re.compile(r"\+?P(?:(\d{1,4})W)?(?:(\d{1,4})D)?(?:T(?:(\d{1,5})H)?(?:(\d{1,6})M)?(?:(\d{1,7})S)?)?")


def _when(params: dict, value: str, home) -> _When:
    m = _WHEN.fullmatch(value.strip().upper())
    if not m or not 1900 <= int(m[1]) <= 2200:
        raise ValueError("not a time")
    day = int(m[1]), int(m[2]), int(m[3])
    if m[4] is None:
        return _When(datetime(*day))
    if params.get("VALUE", "").upper() == "DATE":
        raise ValueError("a date with a time")
    local = datetime(*day, int(m[4]), int(m[5]), min(int(m[6] or 0), 59))
    return _When(local, pytz.utc if m[7] else zone(params["TZID"]) if params.get("TZID") else home)


def _duration(value: str) -> Tuple[timedelta, timedelta]:
    """(whole days, the rest): a day is a day on the clock, an hour an hour."""
    m = _DURATION.fullmatch(value.strip().upper())
    if not m or not any(m.groups()):
        raise ValueError("not a duration")
    weeks, days, hours, minutes, seconds = (int(x or 0) for x in m.groups())
    return timedelta(days=weeks * 7 + days), timedelta(hours=hours, minutes=minutes, seconds=seconds)


_LINE = re.compile(r'([A-Za-z0-9-]+)((?:;[A-Za-z0-9-]+=(?:"[^"]*"|[^";:]*))*):(.*)', re.S)
_PARAM = re.compile(r';([A-Za-z0-9-]+)=("[^"]*"|[^";:]*)')
_READ = {"UID", "SUMMARY", "LOCATION", "DESCRIPTION", "DTSTART", "DTEND", "DURATION", "STATUS", "SEQUENCE",
         "RECURRENCE-ID", "RRULE", "RDATE", "EXRULE", "EXDATE", "ORGANIZER", "ATTENDEE"}


def _text(value: str) -> str:
    return re.sub(r"\\([nN,;:\\\"])", lambda m: "\n" if m[1] in "nN" else m[1], value)


def _components(data: bytes) -> List[Optional[dict]]:
    """Every VEVENT as {name: [(params, value)]}; None for one that is broken."""
    data = data.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    data = re.sub(rb"\n[ \t]", b"", data)       # before decoding: a line may be folded inside a character
    text = data.decode("utf-8-sig", errors="replace")
    if "BEGIN:VCALENDAR" not in text[:2000].upper():
        raise FeedError(NOT_A_CALENDAR)
    if "END:VCALENDAR" not in text[-2000:].upper():
        raise FeedError("The calendar did not arrive whole.")      # the missing half is not cancelled
    out: list = []
    event, inside = None, 0
    for line in text.split("\n"):
        name = line[:20].split(":", 1)[0].split(";", 1)[0].strip().upper()
        if name in ("BEGIN", "END"):
            what = line.split(":", 1)[-1].strip().upper()
            if what == "VEVENT":
                if name == "BEGIN":
                    if event is not None:
                        out.append(None)        # the one before never ended
                    event, inside = {}, 0
                elif event is not None:
                    out.append(event)
                    event = None
            elif event is not None:
                inside += 1 if name == "BEGIN" else -1      # an alarm has a title and times of its own
        elif event is not None and inside <= 0 and name in _READ:
            m = _LINE.fullmatch(line)
            if m:
                params = {k.upper(): v.strip('"') for k, v in _PARAM.findall(m[2])}
                event.setdefault(name, []).append((params, m[3]))
            elif name not in ("ORGANIZER", "ATTENDEE"):
                event["bad"] = True
    if event is not None:
        out.append(None)
    return out


def _one(event: dict, name: str) -> str:
    return event[name][0][1] if name in event else ""


def _people(event: dict, name: str) -> List[Tuple[str, str]]:
    return [(re.sub(r"^mailto:", "", value[:300].strip(), flags=re.I).lower(), params.get("CN", "")[:200])
            for params, value in event.get(name, [])[:50] if params.get("PARTSTAT", "").upper() != "DECLINED"]


_DAYS = ("MO", "TU", "WE", "TH", "FR", "SA", "SU")


class _Unsupported(ValueError):
    pass


def _rule(value: str, start: _When, home) -> tuple:
    """(weekly, interval, weekdays, count, until, first weekday) of an RRULE."""
    parts = {}
    for part in value.strip().strip(";").split(";"):
        key, _, v = part.partition("=")
        parts[key.strip().upper()] = v.strip().upper()
    freq = parts.pop("FREQ", "")
    interval, count = int(parts.pop("INTERVAL", "1")), parts.pop("COUNT", None)
    until, days, first = parts.pop("UNTIL", None), parts.pop("BYDAY", None), parts.pop("WKST", "MO")
    count = int(count) if count is not None else None
    until = _when({}, until, start.tz or home) if until else None
    if interval < 1 or (count is not None and count < 1):
        raise ValueError("not a rule")
    if parts or freq not in ("DAILY", "WEEKLY") or first not in _DAYS:
        raise _Unsupported()
    names = days.split(",") if days else []
    if any(d not in _DAYS for d in names):
        raise _Unsupported()
    weekdays = sorted({_DAYS.index(d) for d in names})
    if freq == "DAILY" and weekdays:
        if interval > 1:
            raise _Unsupported()
        freq = "WEEKLY"
    return freq == "WEEKLY", interval, weekdays or [start.local.weekday()], count, until, _DAYS.index(first)


def _repeats(start: _When, rule: tuple, first: date, last: date) -> List[datetime]:
    """The local times it starts at from one date to another. Goes straight to
    the first date asked for, however long ago the event began."""
    weekly, interval, weekdays, count, until, week_start = rule
    began, lo, hi = start.local.toordinal(), first.toordinal(), last.toordinal()
    days = []                        # (date, how many came before it)
    if weekly:
        week = began - (start.local.weekday() - week_start) % 7
        offsets = sorted((d - week_start) % 7 for d in weekdays)
        early = sum(1 for o in offsets if week + o < began)
        n = max(0, (lo - week) // 7 // interval)
        while week + 7 * interval * n <= hi:
            for i, o in enumerate(offsets):
                days.append((week + 7 * interval * n + o, n * len(offsets) + i - early))
            n += 1
    else:
        n = max(0, -((began - lo) // interval))
        days = [(began + interval * k, k) for k in range(n, max(n, (hi - began) // interval + 1))]
    out = []
    for day, before in days:
        if not max(began, lo) <= day <= hi or (count is not None and before >= count):
            continue
        local = datetime.combine(date.fromordinal(day), start.local.time())
        if until is not None:
            if until.tz is None:
                if local.date() > until.local.date():
                    continue
            elif _utc(local, start.tz) > until.utc():
                continue
        out.append(local)
    return out


def _end(event: dict, start: _When, home) -> tuple:
    """How long it is: (days on the clock, exact time after that)."""
    if "DTEND" in event:
        end = _when(*event["DTEND"][0], home)
        if end.tz is None:
            raise ValueError("a time with an end that is a date")
        if end.tz is start.tz and end.local > start.local:
            return end.local - start.local, timedelta()
        # Over the hour that comes twice, 01:45 to 01:15 is half an hour.
        return timedelta(), (end.utc() if end.utc() > start.utc() else end.utc(last=True)) - start.utc()
    if "DURATION" in event:
        return _duration(_one(event, "DURATION"))
    return timedelta(), timedelta()


def parse(data: bytes, home, first: datetime, last: datetime) -> Feed:
    """The events on at any time from `first` until `last` (UTC). `home` is
    the zone of times that name none. What can't be used is skipped, one event
    at a time; only a calendar that is no calendar at all is a FeedError."""
    feed = Feed([], {})
    series: Dict[str, dict] = {}
    for n, event in enumerate(_components(data)):
        if not event:
            feed.skipped[f"broken {n}"] = ""
            continue
        title = " ".join(_text(_one(event, "SUMMARY")).split())[:300]
        uid = _one(event, "UID").strip() or f"none {title} {_one(event, 'DTSTART')}"
        key = hashlib.sha256(uid.encode()).hexdigest()[:40]
        try:
            if event.get("bad") or "DTSTART" not in event:
                raise ValueError("broken")
            event["title"], event["start"] = title, _when(*event["DTSTART"][0], home)
            sequence = _one(event, "SEQUENCE").strip()
            event["sequence"] = int(sequence) if sequence.isdigit() and len(sequence) < 10 else 0
            instead_of = _when(*event["RECURRENCE-ID"][0], home) if "RECURRENCE-ID" in event else None
        except (ValueError, OverflowError):
            feed.skipped[key] = title
            continue
        entry = series.setdefault(key, {"whole": [], "changed": {}})
        if instead_of is None:
            entry["whole"].append(event)
        else:
            at = instead_of.local.date() if instead_of.tz is None else instead_of.utc()
            was = entry["changed"].get(at)
            if was is None or event["sequence"] >= was["sequence"]:
                entry["changed"][at] = event
    for key, entry in series.items():
        newest = max((e["sequence"] for e in entry["whole"]), default=0)
        # Some apps send every version of an event, others give all of theirs one UID.
        whole = {e["start"].local: e for e in entry["whole"] if e["sequence"] == newest}
        for event in whole.values():
            _add(feed, key, event, entry["changed"], len(whole) > 1, home, first, last)
        for at, event in entry["changed"].items():
            _add(feed, key, event, None, at, home, first, last)
    return feed


def _still_on(event: dict, first: datetime) -> bool:
    """Whether an event repeats, and has not stopped doing so long ago."""
    until = re.search(r"UNTIL=(\d{8})", _one(event, "RRULE").upper())
    return "RRULE" in event and (until is None or until[1] >= (first - timedelta(days=1)).strftime("%Y%m%d"))


def _add(feed: Feed, key: str, event: dict, changed: Optional[dict], stamp: Union[bool, date, datetime], home,
         first: datetime, last: datetime) -> None:
    """Put an event's times between `first` and `last` in the feed. `changed`:
    the times that have an event of their own instead. `stamp`: what tells
    this one from others with the same UID, True for its start."""
    start, title = event["start"], event["title"]
    if _one(event, "STATUS").strip().upper() == "CANCELLED":
        return
    try:
        if start.tz is None:
            # All day: nothing is due back at a time.
            if first - timedelta(days=1) <= start.local < last or _still_on(event, first):
                feed.skipped[key] = title
            return
        days, rest = _end(event, start, home)
        if days + rest <= timedelta():
            if first <= start.utc() < last or _still_on(event, first):
                feed.skipped[key] = title       # a reminder, not a booking
            return
        times = [start.local]
        if changed is not None and ("RRULE" in event or "RDATE" in event or "EXRULE" in event):
            stamp = True
            try:
                if len(event.get("RRULE", ())) != 1 or "RDATE" in event or "EXRULE" in event:
                    raise _Unsupported()
                times = _repeats(start, _rule(_one(event, "RRULE"), start, home),
                                 (first - days - rest).date() - timedelta(days=2), last.date() + timedelta(days=2))
            except _Unsupported:
                if "RRULE" not in event or _still_on(event, first):
                    feed.skipped[key] = title       # only its first time is known
        left_out = set()
        for params, value in event.get("EXDATE", ()):
            for one in value.split(","):
                gone = _when(params, one, home)
                left_out.add(gone.local.date() if gone.tz is None else gone.utc())
        # Once for all its times: a long text on an event that repeats is a lot of work.
        location, description = _text(_one(event, "LOCATION")[:1000])[:500], _text(_one(event, "DESCRIPTION")[:10_000])[:5000]
        attendees, organizer = _people(event, "ATTENDEE"), _people(event, "ORGANIZER")
        for local in times:
            starts_at = _utc(local, start.tz)
            if left_out & {starts_at, local.date()} or (changed and (starts_at in changed or local.date() in changed)):
                continue
            ends_at = _utc(local + days, start.tz) + rest
            if ends_at <= starts_at or not (starts_at < last and ends_at > first):
                continue
            if len(feed.events) >= MAX_EVENTS:
                raise FeedError("That calendar has too many events to read.")
            feed.events.append(Event(
                id=f"{key}@{'' if stamp is False else (starts_at if stamp is True else stamp).strftime('%Y%m%dT%H%M%S')}",
                series=key, title=title, location=location, description=description, starts_at=starts_at, ends_at=ends_at,
                attendees=attendees, organizer=organizer))
    except (ValueError, OverflowError):
        feed.skipped[key] = title
