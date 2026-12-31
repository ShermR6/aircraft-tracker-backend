"""Reading other people's calendars: what is in them, and never being talked
into reading something else. No network: names and connections are made up."""
import asyncio
import gzip
import socket
from datetime import datetime, timedelta

import aiohttp
import pytest
import pytz

import calendar_feed as cf
from calendar_feed import FeedError

CHICAGO = pytz.timezone("America/Chicago")
FROM, TO = datetime(2026, 5, 31, 5), datetime(2026, 8, 1, 5)       # midnight to midnight in Chicago


def ics(*events, head=""):
    body = "".join(f"BEGIN:VEVENT\r\n{e.strip()}\r\nEND:VEVENT\r\n" for e in events)
    return f"BEGIN:VCALENDAR\r\nVERSION:2.0\r\n{head}{body}END:VCALENDAR\r\n".replace("\r\n", "\n").replace("\n", "\r\n").encode()


def ev(start="DTSTART;TZID=America/Chicago:20260601T130000", end="DTEND;TZID=America/Chicago:20260601T160000", *more, uid="a@x", title="N584SF"):
    return "\n".join([f"UID:{uid}", f"SUMMARY:{title}", start, end, *more])


def read(*events, head="", home=CHICAGO, first=FROM, last=TO):
    return cf.parse(ics(*events, head=head), home, first, last)


def times(*events, **kw):
    return [(e.starts_at, e.ends_at) for e in sorted(read(*events, **kw).events, key=lambda e: e.starts_at)]


def starts(*events, **kw):
    """Local (month, day, hour, minute) of every start."""
    return [(t.month, t.day, t.hour, t.minute) for a, _ in times(*events, **kw)
            for t in [pytz.utc.localize(a).astimezone(CHICAGO)]]


ONE_TO_FOUR = [(datetime(2026, 6, 1, 18), datetime(2026, 6, 1, 21))]


# ── real-looking calendars ───────────────────────────────────────────────────

GOOGLE = b"""BEGIN:VCALENDAR\r
PRODID:-//Google Inc//Google Calendar 70.9054//EN\r
VERSION:2.0\r
CALSCALE:GREGORIAN\r
METHOD:PUBLISH\r
X-WR-CALNAME:Club aircraft\r
X-WR-TIMEZONE:America/Chicago\r
BEGIN:VTIMEZONE\r
TZID:America/Chicago\r
BEGIN:DAYLIGHT\r
TZOFFSETFROM:-0600\r
TZOFFSETTO:-0500\r
DTSTART:19700308T020000\r
RRULE:FREQ=YEARLY;BYMONTH=3;BYDAY=2SU\r
END:DAYLIGHT\r
END:VTIMEZONE\r
BEGIN:VEVENT\r
DTSTART:20260601T180000Z\r
DTEND:20260601T210000Z\r
DTSTAMP:20260530T120000Z\r
ORGANIZER;CN=Club aircraft:mailto:abc123@group.calendar.google.com\r
UID:5v2k@google.com\r
ATTENDEE;CUTYPE=INDIVIDUAL;ROLE=REQ-PARTICIPANT;PARTSTAT=ACCEPTED;CN="Doe, C\r
 hris";X-NUM-GUESTS=0:mailto:Chris@Example.com\r
ATTENDEE;PARTSTAT=DECLINED;CN=Pat Lee:mailto:pat@example.com\r
DESCRIPTION:Dual\\, first solo\\nCall: 555\r
LOCATION:Denton\r
SEQUENCE:0\r
STATUS:CONFIRMED\r
SUMMARY:N584SF - Chris \xe2\x9c\r
 \x88\r
TRANSP:OPAQUE\r
BEGIN:VALARM\r
ACTION:DISPLAY\r
DESCRIPTION:N999ZZ\r
TRIGGER:-P0DT0H30M0S\r
END:VALARM\r
END:VEVENT\r
BEGIN:VEVENT\r
DTSTART;TZID=America/Chicago:20260602T080000\r
DTEND;TZID=America/Chicago:20260602T100000\r
RRULE:FREQ=WEEKLY;WKST=SU;UNTIL=20260617T045959Z;BYDAY=TH,TU\r
EXDATE;TZID=America/Chicago:20260604T080000\r
UID:rep@google.com\r
SUMMARY:N100FP lesson\r
STATUS:CONFIRMED\r
END:VEVENT\r
BEGIN:VEVENT\r
DTSTART;TZID=America/Chicago:20260609T140000\r
DTEND;TZID=America/Chicago:20260609T150000\r
UID:rep@google.com\r
RECURRENCE-ID;TZID=America/Chicago:20260609T080000\r
SUMMARY:N100FP lesson (moved)\r
SEQUENCE:1\r
STATUS:CONFIRMED\r
END:VEVENT\r
BEGIN:VEVENT\r
DTSTART;VALUE=DATE:20260603\r
DTEND;VALUE=DATE:20260604\r
UID:day@google.com\r
SUMMARY:N584SF annual\r
END:VEVENT\r
END:VCALENDAR\r
"""


def test_a_google_calendar():
    feed = cf.parse(GOOGLE, CHICAGO, FROM, TO)
    events = sorted(feed.events, key=lambda e: e.starts_at)
    first = events[0]
    assert (first.starts_at, first.ends_at) == ONE_TO_FOUR[0]
    assert first.title == "N584SF - Chris \u2708" and first.description == "Dual, first solo\nCall: 555"
    assert first.attendees == [("chris@example.com", "Doe, Chris")]            # not the one who declined
    assert first.organizer == [("abc123@group.calendar.google.com", "Club aircraft")]
    assert [(e.title, e.starts_at) for e in events[1:]] == [
        ("N100FP lesson", datetime(2026, 6, 2, 13)), ("N100FP lesson (moved)", datetime(2026, 6, 9, 19)),
        ("N100FP lesson", datetime(2026, 6, 11, 13)), ("N100FP lesson", datetime(2026, 6, 16, 13))]
    assert list(feed.skipped.values()) == ["N584SF annual"]


OUTLOOK = """BEGIN:VCALENDAR
METHOD:PUBLISH
PRODID:Microsoft Exchange Server 2010
VERSION:2.0
X-WR-CALNAME:Calendar
BEGIN:VTIMEZONE
TZID:Central Standard Time
BEGIN:STANDARD
DTSTART:16010101T020000
TZOFFSETFROM:-0500
TZOFFSETTO:-0600
RRULE:FREQ=YEARLY;INTERVAL=1;BYDAY=1SU;BYMONTH=11
END:STANDARD
END:VTIMEZONE
BEGIN:VEVENT
RRULE:FREQ=WEEKLY;COUNT=3;INTERVAL=2;BYDAY=MO;WKST=SU
EXDATE;TZID=Central Standard Time:20260615T130000
UID:040000008200E00074C5B7101A82E008
SUMMARY:584 lesson
DTSTART;TZID=Central Standard Time:20260601T130000
DTEND;TZID=Central Standard Time:20260601T160000
CLASS:PUBLIC
STATUS:CONFIRMED
LOCATION:n584sf
X-MICROSOFT-CDO-BUSYSTATUS:BUSY
END:VEVENT
BEGIN:VEVENT
UID:2
SUMMARY:Busy
DTSTART;TZID="(UTC-05:00) Eastern Time (US & Canada)":20260602T130000
DTEND;TZID="(UTC-05:00) Eastern Time (US & Canada)":20260602T140000
END:VEVENT
END:VCALENDAR
"""


def test_an_outlook_calendar():
    feed = cf.parse(OUTLOOK.encode(), pytz.utc, FROM, TO)
    assert sorted(e.starts_at for e in feed.events) == [
        datetime(2026, 6, 1, 18), datetime(2026, 6, 2, 17), datetime(2026, 6, 29, 18)]
    assert feed.skipped == {}


def test_a_scheduling_apps_calendar():
    # Floating times, durations, no UID, lone line feeds, lower-case names, a byte order mark.
    text = """\ufeffBEGIN:VCALENDAR
PRODID:-//Some Scheduler//EN
BEGIN:VEVENT
summary:Rental: N-584SF
dtstart:20260601T130000
duration:PT3H
END:VEVENT
BEGIN:VEVENT
SUMMARY:Rental: N 100FP
DTSTART:20260601T130000
DURATION:P1DT30M
END:VEVENT
END:VCALENDAR"""
    feed = cf.parse(text.encode(), CHICAGO, FROM, TO)
    assert [(e.starts_at, e.ends_at) for e in feed.events] == [
        ONE_TO_FOUR[0], (datetime(2026, 6, 1, 18), datetime(2026, 6, 2, 18, 30))]
    assert len({e.id for e in feed.events}) == 2


# ── times ────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("start, end", [
    ("DTSTART:20260601T180000Z", "DTEND:20260601T210000Z"),
    ("DTSTART:20260601T130000", "DTEND:20260601T160000"),
    ("DTSTART;TZID=US/Central:20260601T130000", "DTEND;TZID=America/New_York:20260601T170000"),
    ("DTSTART;TZID=/freeassociation.sourceforge.net/America/Chicago:20260601T130000", "DURATION:PT180M"),
    ("DTSTART;VALUE=DATE-TIME;TZID=Central Standard Time:20260601T130000", "DURATION:PT10800S"),
    ("DTSTART;TZID=US Mountain Standard Time:20260601T110000", "DTEND;TZID=GMT Standard Time:20260601T220000"),
])
def test_the_same_time_written_differently(start, end):
    assert times(ev(start, end)) == ONE_TO_FOUR


def test_an_unknown_time_zone_is_not_guessed():
    feed = read(ev("DTSTART;TZID=Customized Time Zone:20260601T130000", "DURATION:PT1H", title="Odd"), ev(uid="b"))
    assert len(feed.events) == 1 and list(feed.skipped.values()) == ["Odd"]


def test_every_windows_name_is_a_real_zone():
    assert all(z in pytz.all_timezones_set for z in cf._WINDOWS.values())


def test_when_the_clocks_change():
    autumn = dict(first=datetime(2026, 10, 30), last=datetime(2026, 11, 5))
    spring = dict(first=datetime(2026, 3, 6), last=datetime(2026, 3, 12))
    # Across the change the clock time counts, a duration in hours is exact.
    assert times(ev("DTSTART:20261031T220000", "DTEND:20261101T060000"), **autumn) == [(datetime(2026, 11, 1, 3), datetime(2026, 11, 1, 12))]
    assert times(ev("DTSTART:20261031T220000", "DURATION:PT8H"), **autumn) == [(datetime(2026, 11, 1, 3), datetime(2026, 11, 1, 11))]
    assert times(ev("DTSTART:20260307T100000", "DURATION:P1D"), **spring) == [(datetime(2026, 3, 7, 16), datetime(2026, 3, 8, 15))]
    # 01:45 and then 01:15, the second time round.
    twice = [(datetime(2026, 11, 1, 6, 45), datetime(2026, 11, 1, 7, 15))]
    assert times(ev("DTSTART:20261101T014500", "DTEND:20261101T011500"), **autumn) == twice
    assert times(ev("DTSTART:20261101T064500Z", "DTEND;TZID=America/Chicago:20261101T011500"), **autumn) == twice
    # 02:30 does not exist: it is 03:30.
    assert times(ev("DTSTART:20260308T023000", "DTEND:20260308T050000"), **spring) == [(datetime(2026, 3, 8, 8, 30), datetime(2026, 3, 8, 10))]
    # A weekly flight stays at the same time on the clock.
    weekly = ev("DTSTART:20261025T080000", "DTEND:20261025T100000", "RRULE:FREQ=WEEKLY")
    assert times(weekly, first=datetime(2026, 10, 24), last=datetime(2026, 11, 3)) == [
        (datetime(2026, 10, 25, 13), datetime(2026, 10, 25, 15)), (datetime(2026, 11, 1, 14), datetime(2026, 11, 1, 16))]


# ── repeating ────────────────────────────────────────────────────────────────

def repeat(rule, *more, start="20260601T080000", **kw):
    return starts(ev(f"DTSTART:{start}", "DURATION:PT1H", f"RRULE:{rule}", *more), **kw)


@pytest.mark.parametrize("rule, days", [
    ("FREQ=DAILY;COUNT=3", [1, 2, 3]),
    ("FREQ=DAILY;INTERVAL=3;UNTIL=20260610T130000Z", [1, 4, 7, 10]),
    ("FREQ=DAILY;INTERVAL=3;UNTIL=20260610T125959Z", [1, 4, 7]),
    ("FREQ=DAILY;UNTIL=20260603", [1, 2, 3]),
    ("FREQ=DAILY;UNTIL=20260603T080000", [1, 2, 3]),
    ("FREQ=DAILY;BYDAY=MO,TU,WE,TH,FR;COUNT=7", [1, 2, 3, 4, 5, 8, 9]),
    ("FREQ=WEEKLY;COUNT=3", [1, 8, 15]),
    ("FREQ=WEEKLY;BYDAY=MO,WE;COUNT=4", [1, 3, 8, 10]),
    ("FREQ=WEEKLY;INTERVAL=2;BYDAY=MO,SU;COUNT=4", [1, 7, 15, 21]),
    ("FREQ=WEEKLY;INTERVAL=2;BYDAY=MO,SU;WKST=SU;COUNT=4", [1, 14, 15, 28]),
])
def test_repeating_events(rule, days):
    assert repeat(rule) == [(6, d, 8, 0) for d in days]


def test_one_that_began_years_ago_is_counted_from_there():
    # Mondays since 5 January 2015: the 596th is on 1 June 2026.
    assert repeat("FREQ=WEEKLY;COUNT=597", start="20150105T080000") == [(6, 1, 8, 0), (6, 8, 8, 0)]
    assert repeat("FREQ=DAILY;INTERVAL=1;COUNT=4168", start="20150105T080000")[-1] == (6, 3, 8, 0)
    assert repeat("FREQ=WEEKLY;UNTIL=20200101T000000Z", start="20150105T080000") == []
    assert len(repeat("FREQ=DAILY", start="19700101T080000")) == 62


def test_times_left_out_moved_and_cancelled():
    master = ev("DTSTART:20260601T080000", "DURATION:PT1H", "RRULE:FREQ=DAILY;COUNT=5",
                "EXDATE:20260602T130000Z,20260603T130000Z", "EXDATE;VALUE=DATE:20260605", title="N1 old")
    moved = ev("DTSTART:20260710T080000", "DURATION:PT2H", "RECURRENCE-ID:20260604T130000Z", title="N1 new")
    assert starts(master) == [(6, 1, 8, 0), (6, 4, 8, 0)]
    for order in ((master, moved), (moved, master)):
        feed = read(*order)
        assert sorted((e.title, e.starts_at.day) for e in feed.events) == [("N1 new", 10), ("N1 old", 1)]
    was = next(e.id for e in read(master).events if e.starts_at.day == 4)
    assert next(e.id for e in read(master, moved).events if e.title == "N1 new") == was      # moved, not another one
    gone = ev("DTSTART:20260604T080000", "DURATION:PT1H", "RECURRENCE-ID:20260604T130000Z", "STATUS:CANCELLED")
    assert starts(master, gone) == [(6, 1, 8, 0)]
    assert starts(ev("DTSTART:20260601T080000", "DURATION:PT1H", "RRULE:FREQ=DAILY", "STATUS:CANCELLED")) == []


@pytest.mark.parametrize("rule", ["FREQ=MONTHLY;BYDAY=1MO", "FREQ=YEARLY", "FREQ=WEEKLY;BYDAY=1MO", "FREQ=DAILY;BYHOUR=8,9"])
def test_other_rules_give_the_first_time_and_are_counted(rule):
    feed = read(ev("DTSTART:20260601T080000", "DURATION:PT1H", f"RRULE:{rule}"))
    assert [e.starts_at for e in feed.events] == [datetime(2026, 6, 1, 13)] and len(feed.skipped) == 1
    assert read(ev("DTSTART:20150601T080000", "DURATION:PT1H", f"RRULE:{rule};UNTIL=20160101T000000Z")).skipped == {}


def test_an_event_keeps_its_id_when_it_moves():
    a, b = read(ev()).events[0], read(ev("DTSTART:20260605T100000", "DURATION:PT1H")).events[0]
    assert a.id == b.id and len(a.id) <= 80


def test_the_newest_version_counts_and_one_uid_for_everything_does_not_lose_any():
    old, new = ev(), ev("DTSTART:20260605T130000", "DURATION:PT1H", "SEQUENCE:2")
    assert starts(new, old) == [(6, 5, 13, 0)]
    same = [ev(f"DTSTART:2026060{d}T130000", "DURATION:PT1H", uid="booking") for d in (1, 2, 3)]
    assert len({e.id for e in read(*same).events}) == 3


# ── what is skipped, and what is refused ─────────────────────────────────────

def test_a_bad_event_costs_only_itself():
    bad = [
        ev("DTSTART:soon", title="bad 1", uid="1"), ev("DTSTART:20260231T080000", title="bad 2", uid="2"),
        ev(end="DTEND:20260601", title="bad 3", uid="3"), ev(end="DURATION:PTX", title="bad 4", uid="4"),
        ev("DTSTART:20260601T080000", "DURATION:PT1H", "RRULE:FREQ=DAILY;INTERVAL=0", title="bad 5", uid="5"),
        ev("DTSTART:20260601T080000", "DURATION:PT1H", "RRULE:FREQ=DAILY;COUNT=x", title="bad 6", uid="6"),
        ev(end="DTEND:20260601T100000", title="ends first", uid="7"), ev(end="X:1", title="a reminder", uid="8"),
        ev("X:1", "X:2", title="no start", uid="9"), ev("DTSTART:99999999T999999", title="bad 7", uid="10"),
        ev("DTSTART:20260601T080000", "DURATION:PT1H", "RRULE:FREQ=WEEKLY;INTERVAL=999999999999", title="fine", uid="11"),
    ]
    feed = read(*bad, ev())
    assert sorted(e.title for e in feed.events) == ["N584SF", "fine"]
    assert len(feed.skipped) == 10 and "ends first" in feed.skipped.values()
    unfinished = ics(ev(uid="z")).replace(b"END:VEVENT", b"BEGIN:VEVENT\r\n" + ev(uid="y").replace("\n", "\r\n").encode() + b"\r\nEND:VEVENT")
    feed = cf.parse(unfinished, CHICAGO, FROM, TO)
    assert len(feed.events) == 1 and len(feed.skipped) == 1


def test_only_what_is_in_the_window_counts():
    feed = read(ev("DTSTART:20260501T080000", "DURATION:PT1H", uid="1"), ev("DTSTART:20260901T080000", "DURATION:PT1H", uid="2"),
                ev("DTSTART;VALUE=DATE:20200101", "X:1", uid="3"), ev("DTSTART:20260530T230000", "DURATION:PT3H", uid="4"))
    assert [e.starts_at for e in feed.events] == [datetime(2026, 5, 31, 4)] and feed.skipped == {}


@pytest.mark.parametrize("data", [b"", b"<html>Sign in</html>", b"\x00\xff" * 50, ics(ev())[:-20], b"BEGIN:VCALENDAR"])
def test_what_is_no_whole_calendar_is_refused(data):
    with pytest.raises(FeedError):
        cf.parse(data, CHICAGO, FROM, TO)


def test_too_many_events(monkeypatch):
    monkeypatch.setattr(cf, "MAX_EVENTS", 100)
    with pytest.raises(FeedError):
        read(*(ev("DTSTART:20260601T080000", "DURATION:PT1H", "RRULE:FREQ=DAILY", uid=str(i)) for i in range(3)))


def test_a_big_calendar_is_read_in_reasonable_time():
    import time
    data = ics(*(ev("DTSTART:20100104T080000", "DURATION:PT1H", "RRULE:FREQ=WEEKLY;COUNT=20", "DESCRIPTION:" + "x" * 400, uid=str(i))
                 for i in range(9000)))
    assert 4_000_000 < len(data) < cf.MAX_BYTES
    began = time.perf_counter()
    assert cf.parse(data, CHICAGO, FROM, TO).events == []
    assert time.perf_counter() - began < 20


# ── fetching: the guards ─────────────────────────────────────────────────────

@pytest.mark.parametrize("link, fetched", [
    ("https://calendar.google.com/calendar/ical/a%40group.calendar.google.com/private-1/basic.ics", None),
    ("webcal://Example.com/x.ics?k=a%2Fb", "https://example.com/x.ics?k=a%2Fb"),
    ("WEBCALS://example.com/x.ics", "https://example.com/x.ics"),
    ("  https://example.com:443/x.ics#top ", "https://example.com/x.ics"),
])
def test_links_that_are_used(link, fetched):
    assert str(cf.clean_url(link)).replace("Example", "example") == (fetched or link)


@pytest.mark.parametrize("link", [
    None, 5, "", "example.com/x.ics", "http://example.com/x.ics", "ftp://example.com/x", "file:///etc/passwd", "gopher://example.com/x",
    "https://", "https:///x.ics", "https://example.com:8443/x", "https://example.com:80/x", "webcal://example.com:22/x", "https://example.com:0/x",
    "https://user:pw@example.com/x", "https://user@example.com/x", "https://example.com\\@127.0.0.1/x", "https://example.com/a b",
    "https://example.com/\r\nHost: x", "https://localhost/x.ics", "https://metadata/x.ics", "https://example.com:99999/x",
    "https://127.0.0.1/x.ics", "https://10.0.0.1/x.ics", "https://169.254.169.254/latest", "https://8.8.8.8/x.ics",
    "https://2130706433/x.ics", "https://0x7f000001/x.ics", "https://0177.0.0.1/x.ics", "https://127.1/x.ics", "https://0x7f.1/x.ics",
    "https://[::1]/x.ics", "https://[::ffff:127.0.0.1]/x.ics", "https://[fd00::1]/x.ics", "https://[2606:4700::1111]/x.ics",
    "https://ex%61mple.com/x.ics", "https://\u24d4xample.com/x.ics", "https://" + "a" * 2000 + ".com/",
])
def test_links_that_are_refused(link):
    with pytest.raises(FeedError):
        cf.clean_url(link)


@pytest.mark.parametrize("address", [
    "127.0.0.1", "127.8.8.8", "0.0.0.0", "10.1.2.3", "172.16.0.1", "172.31.255.255", "192.168.1.1", "169.254.169.254", "100.64.0.1",
    "192.0.2.1", "198.18.0.1", "224.0.0.1", "224.0.1.1", "240.0.0.1", "255.255.255.255", "nonsense",
    "::", "::1", "::ffff:127.0.0.1", "::ffff:10.0.0.1", "::ffff:8.8.8.8", "::127.0.0.1", "fe80::1", "fe80::1%eth0", "fc00::1",
    "fd12:3456::1", "fd00:ec2::254", "ff02::1", "64:ff9b::a9fe:a9fe", "64:ff9b:1::1", "2002:7f00:1::1", "2002:a9fe:a9fe::", "2001::1", "2001:db8::1", "100::1",
])
def test_addresses_that_are_not_public(address):
    assert not cf.is_public(address)


@pytest.mark.parametrize("address", ["8.8.8.8", "142.250.1.1", "172.32.0.1", "2607:f8b0:4000:80a::200e", "2606:4700::1111"])
def test_addresses_that_are_public(address):
    assert cf.is_public(address)


@pytest.fixture
def dns(monkeypatch):
    """Answers for names, one list per lookup (the last one repeats), and
    where connections were tried. Nothing is connected to."""
    book = {"answers": {}, "asked": [], "tried": []}

    async def getaddrinfo(self, host, port, **kw):
        book["asked"].append(host)
        answers = book["answers"][host]
        now = answers.pop(0) if len(answers) > 1 else answers[0]
        return [(socket.AF_INET6 if ":" in a else socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, port)) for a in now]

    async def start_connection(addr_infos, **kw):
        book["tried"] += [info[4][:2] for info in addr_infos]
        raise OSError("no network in tests")
    monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", getaddrinfo)
    monkeypatch.setattr(aiohttp.connector.aiohappyeyeballs, "start_connection", start_connection)
    return book


def fetch(link="https://example.com/x.ics"):
    return asyncio.run(cf.fetch(link))


def test_it_connects_to_the_address_that_was_checked(dns):
    # The second answer is the trap: public when checked, private when used.
    dns["answers"]["example.com"] = [["93.184.216.34"], ["127.0.0.1"]]
    with pytest.raises(FeedError) as e:
        fetch()
    assert str(e.value) == cf.NOT_REACHED
    assert dns["asked"] == ["example.com"] and dns["tried"] == [("93.184.216.34", 443)]


@pytest.mark.parametrize("answer", [
    ["127.0.0.1"], ["169.254.169.254"], ["10.0.0.5"], ["::1"], ["fd12::5"], ["::ffff:10.0.0.5"], ["93.184.216.34", "10.0.0.5"], []])
def test_a_name_with_any_private_address_is_never_connected_to(dns, answer):
    dns["answers"]["example.com"] = [answer]
    with pytest.raises(FeedError) as e:
        fetch()
    assert dns["tried"] == [] and str(e.value) == cf.NOT_REACHED        # and does not say what was wrong


class Answer:
    def __init__(self, status=200, body=b"", headers=None, chunk=65536, wait=0):
        self.status, self.body, self.headers, self.chunk, self.wait = status, body, headers or {}, chunk, wait
        self.content_length = int(self.headers["Content-Length"]) if "Content-Length" in self.headers else None
        self.content, self.read = self, 0

    async def __aenter__(self):
        await asyncio.sleep(self.wait)
        return self

    async def __aexit__(self, *a):
        pass

    async def iter_chunked(self, n):
        for i in range(0, len(self.body), self.chunk):
            self.read += self.chunk
            yield self.body[i:i + self.chunk]


@pytest.fixture
def web(monkeypatch):
    """{link: Answer}, and the links asked for."""
    pages, asked = {}, []

    # Sentry adds a tracer to every session, which keeps the links asked for.
    init = aiohttp.ClientSession.__init__

    def traced(self, *a, **kw):
        init(self, *a, **{**kw, "trace_configs": [aiohttp.TraceConfig()]})
    monkeypatch.setattr(aiohttp.ClientSession, "__init__", traced)

    def get(self, url, allow_redirects=True, **kw):
        assert self.trace_configs == []
        assert allow_redirects is False
        asked.append(str(url))
        return pages[str(url)]
    monkeypatch.setattr(aiohttp.ClientSession, "get", get)
    return pages, asked


A = "https://example.com/x.ics"


def to(link):
    return Answer(302, headers={"Location": link})


def test_a_calendar_is_fetched_through_redirects(web):
    pages, asked = web
    pages.update({A: to("/y.ics"), "https://example.com/y.ics": to("https://cdn.example.com/z"), "https://cdn.example.com/z": Answer(body=ics(ev()))})
    assert fetch() == ics(ev()) and len(asked) == 3


@pytest.mark.parametrize("target", [
    "http://example.com/x", "https://127.0.0.1/x", "https://169.254.169.254/latest", "https://[::1]/", "https://localhost/", "//10.0.0.1/x",
    "https://example.com:8080/x", "https://u:p@example.com/x", "file:///etc/passwd", ""])
def test_a_redirect_is_checked_like_the_link(web, target):
    pages, asked = web
    pages[A] = to(target)
    with pytest.raises(FeedError):
        fetch()
    assert set(asked) == {A}


def test_a_redirect_to_a_name_with_a_private_address(dns, monkeypatch):
    real = cf._get

    async def first_redirects(session, url):
        if url.raw_host == "example.com":
            return cf.clean_url("https://inside.example.net/x"), None
        return await real(session, url)
    monkeypatch.setattr(cf, "_get", first_redirects)
    dns["answers"]["inside.example.net"] = [["192.168.0.10"]]
    with pytest.raises(FeedError):
        fetch()
    assert dns["asked"] == ["inside.example.net"] and dns["tried"] == []


def test_too_many_redirects(web):
    pages, asked = web
    for n in range(9):
        pages[f"https://example.com/{n}"] = to(f"/{n + 1}")
    with pytest.raises(FeedError):
        fetch("https://example.com/0")
    assert len(asked) == cf.MAX_REDIRECTS + 1


def test_a_huge_file_is_not_read_to_the_end(web):
    pages, _ = web
    pages[A] = Answer(headers={"Content-Length": str(cf.MAX_BYTES + 1)}, body=b"x")
    with pytest.raises(FeedError) as e:
        fetch()
    assert str(e.value) == cf.TOO_BIG and pages[A].read == 0
    pages[A] = Answer(body=b"x" * (cf.MAX_BYTES * 2))                          # says nothing of its size
    with pytest.raises(FeedError):
        fetch()
    assert pages[A].read <= cf.MAX_BYTES + 65536 * 2
    pages[A] = Answer(body=gzip.compress(b"x" * (cf.MAX_BYTES * 20)), headers={"Content-Encoding": "gzip"})
    with pytest.raises(FeedError) as e:
        fetch()
    assert str(e.value) == cf.TOO_BIG


def test_a_compressed_calendar(web):
    web[0][A] = Answer(body=gzip.compress(ics(ev())), headers={"Content-Encoding": "gzip"})
    assert fetch() == ics(ev())


@pytest.mark.parametrize("status, says", [(404, "does not work any more"), (403, "does not work any more"), (500, "error (500)"), (206, "error (206)")])
def test_answers_that_are_no_calendar(web, status, says):
    web[0][A] = Answer(status, body=b"x")
    with pytest.raises(FeedError) as e:
        fetch()
    assert says in str(e.value)


def test_a_slow_website_is_given_up_on(web, monkeypatch):
    monkeypatch.setattr(cf, "TIMEOUT_SECONDS", 0.05)
    web[0][A] = Answer(wait=5)
    with pytest.raises(FeedError) as e:
        fetch()
    assert "too long" in str(e.value)


def test_a_failure_never_names_the_link(web, capsys):
    pages, _ = web

    def boom(self, url, **kw):
        raise aiohttp.ClientConnectionError(f"cannot connect to {url}")
    aiohttp.ClientSession.get, was = boom, aiohttp.ClientSession.get
    try:
        with pytest.raises(FeedError) as e:
            fetch("https://example.com/private-secret/basic.ics")
    finally:
        aiohttp.ClientSession.get = was
    assert "secret" not in str(e.value) and e.value.__suppress_context__
    assert "secret" not in "".join(capsys.readouterr())
