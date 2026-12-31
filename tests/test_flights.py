"""Flights: what counts as out, back and overdue, who may book what, the one
alert, and flights read from linked calendars."""
import asyncio
import uuid
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest
import pytz

import calendar_feed
import flight_calendars
import flights
import orgs
import test_api_integration as api
from flight_phase import Fix
from flights import Seen
from models import NotificationLog, OrgActivity, OrgCalendar, OrgFlight, OrgFlightSettings, OrgMember
from test_api_integration import _fresh_db  # noqa: F401  (autouse: clean database per test)
from test_orgs import (  # noqa: F401
    CFI, OWNER, call, fleet, join, member_row, new_user, prefs, real_auth,
)

db, main, client = api._shared, api.main, api.client
CHICAGO = pytz.timezone("America/Chicago")
DAY = date(2026, 6, 1)
NOW0 = timedelta()


def T(h, m=0, day=DAY):
    """A local time as the UTC everything is kept in."""
    return CHICAGO.localize(datetime(day.year, day.month, day.day, h, m)).astimezone(pytz.utc).replace(tzinfo=None)


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setattr(flight_calendars, "AT_ONCE", 1)       # the test database is a single connection
    flights._events.clear()
    flights._again.clear()
    main.tracker.flights_since = datetime(2000, 1, 1)
    yield
    main.tracker.flights_since = None


# ── the rules, on made-up days ───────────────────────────────────────────────

def F(start, end, **kw):
    return SimpleNamespace(**{**dict(aircraft_id=1, starts_at=T(*start), ends_at=T(*end), cancelled_at=None, departed_at=None, returned_at=None,
                                     overdue_sent_at=None, back_sent_at=None, changed_at=T(6)), **kw})


def day(fl, *marks, now, after=0):
    """Statuses at `now` after these marks: ("up"|"down", hour, minute)."""
    flights.follow(fl, [(T(h, m), kind) for kind, h, m in marks])
    return [flights.status(f, timedelta(minutes=after), T(*now)) for f in fl]


def due(f, now, after=0):
    return flights.alert_due(f, timedelta(minutes=after), T(*now))


def test_on_time():
    f = F((13,), (16,))
    assert day([f], now=(12, 59)) == ["scheduled"]
    assert day([f], ("up", 13, 5), now=(14,)) == ["out"]
    assert day([f], ("down", 15, 50), now=(16,)) == ["back"] and not due(f, (16,))
    assert (f.departed_at, f.returned_at) == (T(13, 5), T(15, 50))


def test_late():
    f = F((13,), (16,))
    assert day([f], ("up", 13, 5), now=(15, 59)) == ["out"] and not due(f, (15, 59))
    assert day([f], now=(16,)) == ["overdue"] and due(f, (16,))
    f.overdue_sent_at = T(16)
    assert not due(f, (16, 1))
    assert day([f], ("down", 16, 20), now=(16, 21)) == ["back"]
    assert not flights.back_due(f, T(16, 21)) and flights.back_due(f, T(16, 23))


def test_an_organization_can_wait_a_while():
    f = F((13,), (16,), departed_at=T(13))
    assert not due(f, (16, 29), 30) and due(f, (16, 30), 30) and day([f], now=(16, 29), after=30) == ["out"]
    assert due(f, (17,), 30) and not due(f, (17, 1), 30)


def test_early_departure_and_never_seen():
    assert day([F((13,), (16,))], ("up", 12, 15), now=(13,)) == ["out"]
    f = F((13,), (16,))
    assert day([f], ("up", 12, 14), now=(16, 1)) == ["not_seen"] and not due(f, (16, 1))
    assert day([F((13,), (16,))], ("up", 16, 1), now=(16, 5)) == ["not_seen"]


def test_touch_and_goes_are_not_a_return():
    f = F((13,), (16,))
    laps = [x for m in range(5, 55, 10) for x in (("up", 13, m), ("down", 13, m + 9))]
    assert day([f], *laps, now=(13, 55)) == ["back"]              # on the ground just now
    assert day([f], ("up", 13, 55), now=(16,)) == ["overdue"]
    assert f.departed_at == T(13, 5) and due(f, (16,))
    # Laps still going when it is due, and a full stop after.
    g = F((13,), (16,))
    assert day([g], ("up", 13, 5), ("down", 15, 59), now=(16,)) == ["back"]
    assert day([g], ("up", 16, 1), now=(16, 1)) == ["overdue"] and due(g, (16, 1))
    assert day([g], ("down", 16, 9), now=(16, 20)) == ["back"]
    # Parked at the end, and off again later: that is no longer this flight.
    assert day([g], ("up", 16, 40), now=(16, 41)) == ["back"]


def test_a_stop_for_fuel_is_the_same_flight():
    f = F((13,), (16,))
    assert day([f], ("up", 13, 5), ("down", 14, 0), ("up", 14, 40), now=(15,)) == ["out"]


def test_back_to_back_bookings():
    a, b = F((13,), (16,)), F((16,), (18,))
    assert day([a, b], ("up", 13, 5), ("down", 15, 40), ("up", 15, 55), now=(16,)) == ["back", "out"]
    assert not due(a, (16,)) and b.departed_at == T(15, 55)
    assert day([a, b], ("down", 17, 50), now=(18,)) == ["back", "back"]
    # Late, then handed over quickly.
    a, b = F((13,), (16,)), F((16,), (18,))
    assert day([a, b], ("up", 13, 5), now=(16,)) == ["overdue", "scheduled"]
    assert day([a, b], ("down", 16, 10), ("up", 16, 14), now=(16, 15)) == ["back", "out"]
    # Still out when the next begins: the next one has not left.
    a, b = F((13,), (16,)), F((16,), (18,))
    assert day([a, b], ("up", 13, 5), ("up", 16, 30), now=(18, 1)) == ["overdue", "not_seen"]


def test_laps_just_before_the_next_booking_stay_with_the_first():
    a, b = F((13,), (16,)), F((16,), (18,))
    assert day([a, b], ("up", 13, 5), ("down", 15, 30), ("up", 15, 31), now=(16,)) == ["overdue", "scheduled"]
    # A landing long before the next one's time says nothing about the next.
    a, b = F((13,), (16,)), F((16,), (18,))
    assert day([a, b], ("up", 13, 5), ("down", 14, 0), ("up", 14, 20), now=(16,)) == ["overdue", "scheduled"]


def test_a_flight_before_the_booking_is_not_the_booking():
    f = F((13,), (16,))
    assert day([f], ("up", 12, 20), ("down", 12, 40), now=(12, 41)) == ["scheduled"]
    assert day([f], ("up", 13, 10), now=(14,)) == ["out"] and f.departed_at == T(13, 10)


def test_never_heard_landing_then_flying_in_a_later_booking():
    a, b = F((9,), (10,), overdue_sent_at=T(10)), F((17,), (18,))
    assert day([a, b], ("up", 9, 5), now=(17,)) == ["overdue", "scheduled"]
    assert day([a, b], ("up", 17, 5), now=(17, 6)) == ["back", "out"]
    assert not flights.back_due(a, T(17, 20))                     # nothing to announce: nobody saw it


def test_a_restart_and_changes_near_the_end():
    f = F((13,), (16,), departed_at=T(13))
    assert due(f, (16, 30)) and not due(f, (16, 31))
    # Made due by a change long after its new end: that is when it counts from.
    flights.reschedule(f, 1, T(13), T(15), T(15, 50))
    assert due(f, (15, 50)) and due(f, (16, 20)) and not due(f, (16, 21))
    g = F((13,), (16,), departed_at=T(13))
    assert flights.alert_due(g, NOW0, T(16, 50), after_changed=T(16, 45))


def test_a_later_end_is_a_new_time_to_be_overdue():
    f = F((13,), (16,), departed_at=T(13), overdue_sent_at=T(16), back_sent_at=None)
    flights.reschedule(f, 1, T(13), T(17), T(16, 5))
    assert day([f], now=(16, 5)) == ["out"] and not due(f, (16, 59)) and due(f, (17,))
    f.overdue_sent_at = T(17)
    flights.reschedule(f, 1, T(13), T(16, 30), T(17, 1))
    assert not due(f, (17, 1))                                    # an earlier one is not
    flights.reschedule(f, 1, T(18), T(19), T(17, 1))
    assert f.departed_at is None                                  # what left at 13:00 was not this
    f.departed_at = T(18)
    flights.reschedule(f, 2, T(18), T(19), T(18, 1))
    assert f.departed_at is None                                  # nor another aircraft


def test_cancelled_while_out():
    f = F((13,), (16,), departed_at=T(13), cancelled_at=T(14))
    assert day([f], now=(16,)) == ["cancelled"] and not due(f, (16,))


# ── the words ────────────────────────────────────────────────────────────────

def test_what_the_alert_says():
    def says(seen, now=T(16)):
        return flights.overdue_text("N584SF", "KDTO", T(16), "Chris", seen, now, CHICAGO)
    start = "N584SF is overdue: due back at KDTO 16:00 (Chris). "
    assert says(Seen(True, T(15, 59), nm=12.2, way="NW", altitude=3412)) == start + "12 nm NW at 3,400 ft."
    assert says(Seen(True, T(15, 59), nm=0.2, way="N", altitude=900)) == start + "Over the field at 900 ft."
    assert says(Seen(True, T(15, 59), nm=3.2, way="S")) == start + "3 nm S."
    assert says(Seen(True, T(15, 20), nm=12.2, way="NW", altitude=3412)) == start + "Last heard 15:20, 12 nm NW at 3,400 ft."
    assert says(Seen(False, T(15, 59), nm=30, way="E", airport="KGLE")) == start + "On the ground at KGLE."
    assert says(Seen(False, T(14), nm=30, way="E", airport="KGLE")) == start + "Last heard 14:00, on the ground at KGLE."
    assert says(Seen(False, T(15, 59), nm=30, way="E")) == start + "On the ground 30 nm E."
    assert says(None) == start + "Its position is not known."
    late = T(0, 10, DAY + timedelta(days=1))
    assert flights.overdue_text("N1", "", T(16), "", None, late, CHICAGO).startswith("N1 is overdue: due back Jun 1 16:00. ")
    assert flights.back_text("N584SF", "KDTO", T(16, 20), T(16, 24), CHICAGO) == "N584SF is back at KDTO, 16:20."
    for text in (says(None), says(Seen(True, T(15, 20)))):
        assert not any(w in text.lower() for w in ("missing", "crash", "safe", "lost"))


# ── the times of a booking ───────────────────────────────────────────────────

def times(start, end, d):
    return flights.read_times({"start": start, "end": end}, d, CHICAGO)


def test_a_booking_over_midnight_and_over_the_change_of_clocks():
    spring, autumn = date(2026, 3, 8), date(2026, 11, 1)
    a, b = times("13:00", "16:00", DAY)
    assert (a, b) == (T(13), T(16))
    assert times("22:00", "02:00", DAY)[1] == T(2, 0, DAY + timedelta(days=1))
    assert (lambda x: x[1] - x[0])(times("13:00", "13:00", DAY)) == timedelta(days=1)
    # The night the clocks go forward is an hour shorter, back an hour longer.
    assert (lambda x: x[1] - x[0])(times("22:00", "06:00", spring - timedelta(days=1))) == timedelta(hours=7)
    assert (lambda x: x[1] - x[0])(times("22:00", "06:00", autumn - timedelta(days=1))) == timedelta(hours=9)
    # 02:30 does not exist in spring: 03:30. 01:30 comes twice in autumn: due back the second time.
    assert times("01:00", "02:30", spring)[1] == T(3, 30, spring)
    assert times("00:30", "01:30", autumn) == (datetime(2026, 11, 1, 5, 30), datetime(2026, 11, 1, 7, 30))
    with pytest.raises(ValueError):
        times("02:30", "03:00", spring)


def test_the_dates_of_a_repeated_booking():
    def dates(**body):
        return flights.read_dates({"date": "2026-06-01", **body}, DAY)
    assert dates() == [DAY] and dates(until="2030-01-01") == [DAY]
    assert [d.day for d in dates(repeat=[0, 3], until="2026-06-11")] == [1, 4, 8, 11]
    assert [d.day for d in dates(repeat=[2], until="2026-06-10")] == [3, 10]
    assert len(dates(repeat=list(range(7)))) == 60 and len(dates(repeat=[0])) == 53        # no last date: 60, or a year
    for bad in ({"repeat": [0], "until": "2026-05-31"}, {"repeat": [7]}, {"repeat": "Mon"}, {"repeat": [True]}, {"repeat": [2], "until": "2026-06-02"},
                {"repeat": list(range(7)), "until": "2026-08-01"}, {"repeat": [0], "until": "2028-01-01"}, {"date": "2026-05-30"}, {"date": None}):
        with pytest.raises(ValueError):
            dates(**bad)


# ── over the API ─────────────────────────────────────────────────────────────

def page(who=OWNER, days=0, n=1):
    first = there_today() + timedelta(days=days)
    r = call(who, "GET", f"/api/org/flights?start={first}&end={first + timedelta(days=n - 1)}")
    assert r.status_code == 200, r.text
    return r.json()


def there_today():
    return date.fromisoformat(call(OWNER, "GET", "/api/org/flights?start=2026-01-01&end=2026-01-01").json()["today"])


def book(aircraft, who=OWNER, member=None, start="13:00", end="16:00", days=1, path="", method="POST", **more):
    body = {"aircraft_id": aircraft, "member_id": str(member or member_row(who).id), "date": str(there_today() + timedelta(days=days)),
            "start": start, "end": end, "note": None, **more}
    return call(who, method, "/api/org/flights" + path, body)


@pytest.fixture
def club():
    """An organization with two aircraft and one member besides the owner."""
    ids = fleet()
    join()
    call(OWNER, "GET", "/api/org")
    return SimpleNamespace(a=ids[0], b=ids[1], owner=str(member_row(OWNER).id), cfi=str(member_row().id))


def test_a_flight_is_booked_and_everybody_sees_it(club):
    assert book(club.a, CFI, note="  Pattern\nwork ").json() == {"ok": True}
    seen = page(OWNER, 1)
    assert {k: seen[k] for k in ("timezone", "can_edit_all", "you", "overdue_after")} == {
        "timezone": "America/Chicago", "can_edit_all": True, "you": club.owner, "overdue_after": 0}
    assert sorted((m["name"], m["you"]) for m in seen["members"]) == [("other", False), ("pilot", True)]
    assert seen["aircraft"] == [{"id": club.a, "tail_number": "N100FP"}, {"id": club.b, "tail_number": "N101FP"}]
    f = seen["flights"][0]
    tomorrow = there_today() + timedelta(days=1)
    assert {k: v for k, v in f.items() if k not in ("id", "due_at")} == {
        "aircraft_id": club.a, "tail": "N100FP", "member_id": club.cfi, "who": "other", "date": str(tomorrow), "start": "13:00", "end": "16:00",
        "ends_next_day": False, "note": "Pattern work", "source": "app", "calendar": None, "status": "scheduled", "can_change": True, "can_mark_back": False,
        "departed_at": None, "returned_at": None}
    assert f["due_at"] == T(16, 0, tomorrow).isoformat()
    assert page(CFI, 1)["can_edit_all"] is False and page(CFI, 2)["flights"] == [] == page(CFI)["flights"]


def test_members_change_only_their_own(club):
    assert book(club.a, CFI, club.owner).status_code == 403
    assert book(club.a).status_code == 200 and book(club.a, OWNER, club.cfi, "17:00", "18:00").status_code == 200
    by = {f["who"]: f for f in page(CFI, 1)["flights"]}
    assert (by["pilot"]["can_change"], by["other"]["can_change"]) == (False, True)
    theirs, mine = f"/{by['pilot']['id']}", f"/{by['other']['id']}"
    assert book(club.a, CFI, path=theirs, method="PUT").status_code == 403
    assert call(CFI, "DELETE", "/api/org/flights" + theirs).status_code == 403
    assert book(club.b, CFI, start="09:00", end="08:00", path=mine, method="PUT").status_code == 200
    assert book(club.b, CFI, club.owner, path=mine, method="PUT").status_code == 403          # not given away either
    f = next(f for f in page(OWNER, 1)["flights"] if f["who"] == "other")
    assert (f["tail"], f["start"], f["end"], f["ends_next_day"]) == ("N101FP", "09:00", "08:00", True)
    assert call(CFI, "DELETE", "/api/org/flights" + mine).json() == {"ok": True}
    assert call(CFI, "DELETE", "/api/org/flights" + mine).status_code == 404
    assert [f["who"] for f in page(OWNER, 1)["flights"]] == ["pilot"]
    assert book(club.a, OWNER, club.cfi, path=theirs, method="PUT").status_code == 200        # an admin may, for anyone
    assert call(CFI, "PUT", "/api/org/flights-settings", {"overdue_after": 15}).status_code == 403


def test_another_organization_sees_and_changes_nothing(club):
    book(club.a)
    fid = page(OWNER, 1)["flights"][0]["id"]
    stranger = new_user("stranger@example.com")
    call(stranger, "GET", "/api/org")
    assert page(stranger, 1)["flights"] == []
    assert call(stranger, "DELETE", f"/api/org/flights/{fid}").status_code == 404
    assert book(club.a, stranger, path=f"/{fid}", method="PUT").status_code == 404
    assert book(club.a, stranger).status_code == 404                                          # nor book its aircraft
    assert book(club.a, OWNER, member_row(stranger).id).status_code == 404                    # nor be booked in it
    calendar = OrgCalendar(id=uuid.uuid4(), org_id=member_row(OWNER).org_id, name="x", url="https://example.com/x.ics")
    db.add(calendar)
    db.commit()
    for method, path in (("POST", f"/{calendar.id}/refresh"), ("DELETE", f"/{calendar.id}")):
        assert call(stranger, method, "/api/org/calendars" + path).status_code == 404
        assert call(CFI, method, "/api/org/calendars" + path).status_code == 403
    assert call(stranger, "GET", "/api/org/calendars").json() == {"calendars": [], "can_edit": True}


def test_an_aircraft_is_not_booked_twice(club):
    assert book(club.a, CFI).status_code == 200
    r = book(club.a, start="15:59", end="17:00")
    assert r.status_code == 400 and r.json()["detail"] == "N100FP is already booked 13:00 to 16:00 (other)."
    assert book(club.a, start="16:00", end="17:00").status_code == 200
    assert book(club.a, start="22:00", end="13:01", days=0).status_code == 400                # over midnight into it
    assert book(club.b).status_code == 200
    fid = next(f["id"] for f in page(OWNER, 1)["flights"] if f["start"] == "16:00")
    assert book(club.a, start="16:30", end="18:00", path=f"/{fid}", method="PUT").status_code == 200     # not with itself
    assert book(club.a, start="15:30", end="18:00", path=f"/{fid}", method="PUT").status_code == 400
    first = next(f["id"] for f in page(OWNER, 1)["flights"] if f["who"] == "other")
    call(OWNER, "DELETE", f"/api/org/flights/{first}")
    assert book(club.a).status_code == 200                                                    # free again


def test_repeats_are_flights_of_their_own_all_or_none(club):
    until = str(there_today() + timedelta(days=10))
    assert book(club.a, start="08:00", end="09:00", days=5).status_code == 200
    r = book(club.a, start="08:30", end="10:00", repeat=list(range(7)), until=until)
    assert r.status_code == 400 and "already booked 08:00 to 09:00 on " in r.json()["detail"]
    assert len(page(OWNER, 0, 30)["flights"]) == 1
    assert book(club.a, repeat=list(range(7)), until=until).status_code == 200
    rows = [f for f in page(OWNER, 0, 30)["flights"] if f["start"] == "13:00"]
    assert len(rows) == 10 and len({f["id"] for f in rows}) == 10
    call(OWNER, "DELETE", f"/api/org/flights/{rows[3]['id']}")
    assert len(page(OWNER, 0, 30)["flights"]) == 10
    assert book(club.b, start="10:00", end="09:59", repeat=list(range(7)), until=until).status_code == 200
    assert book(club.b, start="10:00", end="10:00", days=20, repeat=list(range(7))).status_code == 200


def test_bad_input_gets_a_sentence(club):
    for bad in ({"start": "1 PM"}, {"end": None}, {"date": "tomorrow"}, {"date": str(there_today() - timedelta(days=2))},
                {"date": str(there_today() + timedelta(days=400))}, {"note": "x" * 201}, {"note": 5}, {"member_id": None}, {"repeat": [9]}):
        r = book(club.a, **{k: v for k, v in bad.items() if k in ("start", "end")}, **{k: v for k, v in bad.items() if k not in ("start", "end")})
        assert r.status_code == 400 and r.json()["detail"].endswith("."), bad
    assert book("nonsense").status_code == 404 and book(str(uuid.uuid4())).status_code == 404 and book(club.a, member="x").status_code == 404
    for a, b in (("soon", "2026-01-01"), ("2026-01-02", "2026-01-01"), ("2026-01-01", "2026-03-05")):
        assert call(OWNER, "GET", f"/api/org/flights?start={a}&end={b}").status_code == 400
    assert call(OWNER, "GET", "/api/org/flights?start=2026-01-01&end=2026-03-04").status_code == 200
    for minutes in (10, "15", None, True, -15):
        assert call(OWNER, "PUT", "/api/org/flights-settings", {"overdue_after": minutes}).status_code == 400
    assert call(OWNER, "PUT", "/api/org/flights-settings", {"overdue_after": 30}).status_code == 200
    book(club.a)
    seen = page(OWNER, 1)
    assert seen["overdue_after"] == 30 and seen["flights"][0]["due_at"] == T(16, 30, there_today() + timedelta(days=1)).isoformat()


def test_a_flight_long_over_is_history(club):
    book(club.a)
    row = db.query(OrgFlight).one()
    row.starts_at, row.ends_at = datetime.utcnow() - timedelta(days=3), datetime.utcnow() - timedelta(days=2)
    db.commit()
    when = {"path": f"/{row.id}", "method": "PUT"}
    f = page(OWNER, -4, 4)["flights"][0]
    assert (f["status"], f["can_change"]) == ("not_seen", False)
    assert book(club.a, **when).status_code == 400
    row.departed_at = row.starts_at
    db.commit()
    f = page(OWNER, -4, 4)["flights"][0]
    assert (f["status"], f["can_change"]) == ("overdue", True)
    r = call(OWNER, "PUT", f"/api/org/flights/{row.id}", {**{k: f[k] for k in ("aircraft_id", "member_id", "date", "start")}, "end": "23:58"})
    assert r.status_code == 200, r.text                       # its own old date is fine


def test_what_was_done_is_in_the_activity(club):
    book(club.a, CFI)
    fid = page(OWNER, 1)["flights"][0]["id"]
    book(club.a, OWNER, club.cfi, start="14:00", path=f"/{fid}", method="PUT")
    call(OWNER, "DELETE", f"/api/org/flights/{fid}")
    items = call(OWNER, "GET", "/api/org/activity").json()["items"][:3]
    assert sorted((i["kind"], i["who"], i["tail"], i["about"]) for i in items) == [
        ("flight_added", "other", "N100FP", "other"), ("flight_cancelled", "pilot", "N100FP", "other"), ("flight_changed", "pilot", "N100FP", "other")]


# ── the alert ────────────────────────────────────────────────────────────────

@pytest.fixture
def out(monkeypatch):
    """[(channel or address, message)] of everything sent."""
    sent = []

    async def one(integration, message):
        sent.append((integration.config.get("to_phone") or integration.config.get("to_email") or integration.type, message))
        return True

    async def many(addresses, message):
        sent.extend((a, message) for a in addresses)
        return True
    monkeypatch.setattr(main.tracker, "send_via_integration", one)
    monkeypatch.setattr(main.tracker, "send_email_to_each", many)
    return sent


def flight(aircraft, start=(13,), end=(16,), member=None, **kw):
    f = OrgFlight(id=uuid.uuid4(), org_id=member_row(OWNER).org_id, aircraft_id=uuid.UUID(aircraft), member_id=uuid.UUID(member) if member else None,
                  starts_at=T(*start), ends_at=T(*end), source="app", changed_at=T(6), **kw)
    db.add(f)
    db.commit()
    return f


def put(at, up=True, nm=0.0, agl=2800, tail="N100FP", **more):
    """Where the tracker last heard it: `nm` north of the field."""
    ut = main.tracker.user_trackers[str(OWNER)]
    icao = next(i for i, t in ut.aircraft_to_track.items() if t == tail)
    ut.aircraft_state[icao] = {"on_ground": not up, "latitude": 33.2007 + nm / 60, "longitude": -97.1980, "altitude_msl": 642 + agl,
                               "fix": Fix(at=T(*at), nm=nm, agl=agl if up else 0, gs=90), **more}


def tick(*now):
    n = asyncio.run(flights.watch(main.tracker, api._SessionLocal, T(*now)))
    db.expire_all()
    return n


def state(f):
    db.expire_all()
    f = db.get(OrgFlight, f.id)
    return f.departed_at, f.returned_at, f.overdue_sent_at, f.back_sent_at


def test_overdue_is_said_once_and_then_that_it_is_back(club, out):
    api._integration("discord")
    f = flight(club.a, member=club.cfi)
    put((13, 5), nm=2)
    assert tick(13, 5) == 0 and state(f)[0] == T(13, 5)
    put((15, 59), nm=12)
    assert tick(15, 59) == 0
    assert tick(16) == 1 and tick(16) == 0 and tick(16, 1) == 0
    assert out == [("discord", "N100FP is overdue: due back at KDTO 16:00 (other). 12 nm N at 3,400 ft.")]
    log = db.query(NotificationLog).one()
    assert (log.aircraft_tail, log.alert_type, log.status, log.recipient) == ("N100FP", "overdue", "sent", None)
    put((16, 20), up=False)
    assert tick(16, 20) == 0 and tick(16, 23) == 1 and tick(16, 24) == 0
    assert out[1:] == [("discord", "N100FP is back at KDTO, 16:20.")]
    assert db.query(NotificationLog).filter(NotificationLog.alert_type == "overdue").count() == 2


def test_back_in_time_says_nothing(club, out):
    api._integration("discord")
    f = flight(club.a)
    for at, up in (((13, 5), True), ((15, 50), False)):
        put(at, up=up)
        tick(*at)
    for now in ((16,), (16, 1), (16, 30)):
        assert tick(*now) == 0
    assert out == [] and state(f)[1] == T(15, 50)


def test_somebody_says_it_is_back(club, out):
    """The landing was not heard. The person flying or an admin can say so, for a calendar's flight too."""
    f = flight(club.a, member=club.owner)
    f.source = "some calendar"
    f.starts_at, f.ends_at, f.departed_at = (datetime.utcnow() - timedelta(minutes=m) for m in (120, 20, 110))
    f.overdue_sent_at = f.ends_at
    db.commit()
    url = f"/api/org/flights/{f.id}/back"
    shown = lambda who: next(x for x in page(who, -1, 2)["flights"] if x["id"] == str(f.id))
    assert (shown(OWNER)["status"], shown(OWNER)["can_mark_back"], shown(CFI)["can_mark_back"]) == ("overdue", True, False)
    assert call(CFI, "POST", url).status_code == 403
    assert call(OWNER, "POST", url).json() == {"ok": True}
    assert (shown(OWNER)["status"], shown(OWNER)["can_mark_back"]) == ("back", False)
    assert call(OWNER, "POST", url).status_code == 400
    db.refresh(f)
    assert not flights.back_due(f, datetime.utcnow() + timedelta(minutes=10)), "no alert says it again"


def test_never_seen_leaving_says_nothing(club, out):
    api._integration("discord")
    flight(club.a)
    assert tick(16) == 0                                        # never heard at all
    put((9,), nm=40)                                            # an old position from this morning
    assert tick(16) == 0 and tick(16, 5) == 0
    put((12, 59), up=False)
    assert tick(16, 6) == 0 and out == []


def test_on_the_ground_somewhere_else_and_gone_quiet(club, out):
    api._integration("discord")
    a, b = flight(club.a), flight(club.b)
    put((13, 5), nm=5), put((13, 5), nm=5, tail="N101FP")
    tick(13, 5)
    icao = next(iter(main.tracker.user_trackers[str(OWNER)].aircraft_to_track))
    put((15, 58), up=False)
    main.tracker.user_trackers[str(OWNER)].aircraft_state[icao].update(latitude=33.6514, longitude=-97.1970)      # KGLE
    put((14, 40), nm=25, agl=1858, tail="N101FP")
    assert tick(16) == 2
    assert sorted(m for _, m in out) == ["N100FP is overdue: due back at KDTO 16:00. On the ground at KGLE.",
                                         "N101FP is overdue: due back at KDTO 16:00. Last heard 14:40, 25 nm N at 2,500 ft."]
    assert state(a)[1] is None and state(b)[1] is None


def test_landings_and_takeoffs_between_two_looks_count(club, out, monkeypatch):
    # A crew change quicker than a look, from the tracker's own events.
    a, b = flight(club.a), flight(club.a, (16,), (18,))
    put((13, 5), nm=5)
    tick(13, 5)
    clock = [T(15, 50)]
    monkeypatch.setattr(flights, "datetime", SimpleNamespace(utcnow=lambda: clock[0], now=datetime.now))
    main.tracker._claims_follow_flight(str(OWNER), [{"type": "landing", "tail": "N100FP"}, {"type": "10nm", "tail": "N100FP"}])
    clock[0] = T(16, 0)
    main.tracker._claims_follow_flight(str(OWNER), [{"type": "takeoff", "tail": "N100FP"}])
    main.tracker._claims_follow_flight(str(OWNER), [{"type": "landing", "tail": "N100FP", "airport": "KGLE"}])      # not at home
    put((16, 1), nm=1)
    assert tick(16, 1) == 0
    assert state(a)[:2] == (T(13, 5), T(15, 50)) and state(b)[:2] == (T(16), None) and flights._events == {}


def test_a_whole_flight_through_the_real_tracker(club, out, monkeypatch):
    import test_gs_and_adsb_together as g
    monkeypatch.setattr(g.tracker_mod.aiohttp, "ClientSession", g._Session)
    now = datetime.utcnow()
    f = OrgFlight(id=uuid.uuid4(), org_id=member_row(OWNER).org_id, aircraft_id=uuid.UUID(club.a), starts_at=now - timedelta(minutes=30),
                  ends_at=now + timedelta(minutes=5), source="app", changed_at=now)
    db.add(f)
    db.commit()

    def heard(nm, alt, gs, track=0):
        g.adsb_at(nm, alt=alt, gs=gs, track=track)
        g.ADSB["ac"][0]["hex"] = "a00000"
        asyncio.run(main.tracker.track_all_users())
        return asyncio.run(flights.watch(main.tracker, api._SessionLocal, datetime.utcnow()))
    heard(0.1, "ground", 10)
    assert state(f)[:2] == (None, None)
    heard(0.6, 1100, 75)
    assert state(f)[0] is not None and state(f)[1] is None
    heard(6, 2642, 100)
    api._integration("discord")
    db.query(OrgFlight).update({"ends_at": datetime.utcnow() - timedelta(seconds=1)})
    db.commit()
    assert heard(6.5, 2642, 100) == 1
    assert out[-1][1].endswith(" 7 nm N at 2,600 ft.") and " is overdue: due back at KDTO " in out[-1][1]
    heard(0.05, "ground", 30, 180)
    assert state(f)[1] is not None
    assert asyncio.run(flights.watch(main.tracker, api._SessionLocal, datetime.utcnow() + timedelta(minutes=4))) == 1
    assert out[-1][1].startswith("N100FP is back at KDTO, ") and flights._events == {}


def test_quiet_hours_duty_and_the_person_flying_are_no_reason_to_skip(club, out):
    api._integration("discord")
    ut = main.tracker.user_trackers[str(OWNER)]
    ut.config["quiet_hours"] = {"enabled": True, "start": "00:00", "end": "23:59"}
    assert ut.in_quiet_hours()
    prefs(CFI, email_on=True, sms_on=True, phone="+19405551234")
    prefs(OWNER, email_on=True)
    call(OWNER, "PUT", "/api/org", {"duty_only": True})          # and nobody is on duty
    flight(club.a, member=club.cfi, departed_at=T(13))
    assert tick(16) == 1
    assert sorted(where for where, _ in out) == ["+19405551234", "discord", "other@example.com", "pilot@example.com"]
    out.clear()
    from test_orgs import fire
    fire()
    assert [where for where, _ in out] == ["discord"]            # other alerts still ask who is on duty


def test_routing_and_what_people_switched_off(club, out):
    d, s = api._integration("discord"), api._integration("slack")
    saved = call(OWNER, "PUT", "/api/settings/routing", {"routing": {"overdue": [d], "landing": [s]}}).json()
    assert saved == {"routing": {"overdue": [d], "landing": [s]}}
    assert prefs(CFI, email_on=True, off_types=["overdue"]).json()["off_types"] == ["overdue"]
    prefs(OWNER, email_on=True, off_types=["10nm"], aircraft_ids=[club.b])
    flight(club.a, departed_at=T(13)), flight(club.b, departed_at=T(13))
    assert tick(16) == 2
    assert sorted((where, m[:6]) for where, m in out) == [("pilot@example.com", "N101FP"), ("slack", "N100FP"), ("slack", "N101FP")]


def test_a_saved_wording_or_claim_does_not_change_it(club, out):
    api._integration("discord")
    call(CFI, "POST", "/api/org/claims", {"aircraft_id": club.a})
    flight(club.a, title="@everyone [x](https://evil.example) **Sam**", departed_at=T(13))
    tick(16)
    assert out[0][1] == "N100FP is overdue: due back at KDTO 16:00 (everyone xhttpsevilexample Sam). Its position is not known."


def test_moved_later_cancelled_and_two_servers_at_once(club, out):
    api._integration("discord")
    f = flight(club.a, departed_at=T(13))
    assert tick(16) == 1
    f = db.get(OrgFlight, f.id)
    flights.reschedule(f, f.aircraft_id, f.starts_at, T(17), T(16, 5))
    db.commit()
    assert tick(16, 59) == 0 and tick(17) == 1 and tick(17, 1) == 0

    # Another server claims it between this one's look and its alert.
    g = flight(club.b, departed_at=T(13))
    rows = flights._read(api._SessionLocal, T(16), {str(OWNER)})
    alerts = [a for a in flights._decide(main.tracker, rows, T(16))[1] if a.id == g.id]
    assert len(flights._save(api._SessionLocal, [], alerts, T(16))) == 1 and flights._save(api._SessionLocal, [], alerts, T(16)) == []

    # Cancelled, or given a later end, in that same moment.
    for change in ({"cancelled_at": T(15)}, {"ends_at": T(19)}):
        h = flight(club.b, departed_at=T(13))
        alerts = [a for a in flights._decide(main.tracker, flights._read(api._SessionLocal, T(16), {str(OWNER)}), T(16))[1] if a.id == h.id]
        db.query(OrgFlight).filter(OrgFlight.id == h.id).update(change)
        db.commit()
        assert len(alerts) == 1 and flights._save(api._SessionLocal, [], alerts, T(16)) == []


def test_after_a_restart(club, out):
    api._integration("discord")
    flight(club.a, departed_at=T(13)), flight(club.b, end=(15, 40), departed_at=T(13))
    main.tracker.flights_since = None
    put((15, 58), nm=9), put((15, 30), nm=9, tail="N101FP")
    assert tick(16, 10) == 0 and tick(16, 11) == 0              # it may have landed meanwhile
    assert tick(16, 12) == 1 and out[0][1].startswith("N100FP")  # the other is 32 minutes late: too late
    assert tick(16, 13) == 0


def test_low_on_final_and_just_gone_quiet_waits_for_the_landing(club, out):
    f = flight(club.a, departed_at=T(13))
    put((15, 59), nm=1.5, agl=400)
    assert tick(16) == 0 and state(f)[2] is None
    put((15, 59), nm=1.5, agl=400, up=False, landed_unheard=True, unheard_landing_at=T(16, 0))
    assert tick(16, 1) == 0 and state(f)[1] == T(16)
    f = flight(club.b, departed_at=T(13))
    put((15, 59), nm=1.5, agl=400, tail="N101FP")
    assert tick(16) == 0 and tick(16, 2) == 1                   # not called: then it is overdue


def test_a_failed_alert_is_tried_once_more(club, out, monkeypatch):
    f, calls = flight(club.a, departed_at=T(13)), []

    async def broken(*a):
        calls.append(a)
        raise RuntimeError("someone@example.com")
    monkeypatch.setattr(main.tracker, "send_notifications", broken)
    assert tick(16) == 0 and state(f)[2] is None
    assert tick(16, 1) == 0 and tick(16, 2) == 0 and len(calls) == 2


def test_nothing_here_can_stop_the_tracker(club, out, monkeypatch, capsys):
    def broken(*a, **k):
        raise RuntimeError("secret@example.com")
    flight(club.a, departed_at=T(13))
    with monkeypatch.context() as m:
        m.setattr(flights, "_read", broken)
        assert tick(16) == 0
    with monkeypatch.context() as m:
        m.setattr(flights, "look", broken)                      # its position can't be read: still said
        assert tick(16) == 1
    flights.note(None, 5)
    assert "secret" not in "".join(capsys.readouterr())


def test_the_tracking_loop_looks_once_a_minute_and_does_not_wait(monkeypatch):
    from tracker import CloudAircraftTracker
    import tracker as tr
    t, looks, cycles = CloudAircraftTracker(), [], []

    async def slow(*a):
        looks.append(1)
        await asyncio.sleep(30)

    async def cycle(self):
        cycles.append(1)
        self.running = len(cycles) < 5

    async def nothing(*a, **k):
        pass
    real_sleep = asyncio.sleep
    monkeypatch.setattr(flights, "watch", slow)
    monkeypatch.setattr(CloudAircraftTracker, "track_all_users", cycle)
    for name in ("run_escalation_check", "_auto_link_expected_arrivals"):
        monkeypatch.setattr(CloudAircraftTracker, name, nothing)
    monkeypatch.setattr(tr.pressure, "refresh", nothing)

    async def run():
        monkeypatch.setattr(tr.asyncio, "sleep", lambda s: real_sleep(0 if s < 30 else s))
        t.running = True
        await t.tracking_loop()
        t.flights_task.cancel()
    asyncio.run(asyncio.wait_for(run(), 10))
    assert len(cycles) == 5 and len(looks) == 1


def test_a_lapsed_plan_is_left_alone(club, out):
    api._integration("discord")
    f = flight(club.a, departed_at=T(13))
    main.tracker.user_trackers.clear()
    assert tick(16) == 0 and state(f)[2] is None


# ── leaving ──────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("how, name", [("leave", "other"), ("remove", "other"), ("member deleted", "Former member")])
def test_flights_stay_booked_when_someone_goes(club, how, name):
    book(club.a, CFI)
    if how == "leave":
        assert call(CFI, "POST", "/api/org/leave").status_code == 200
    elif how == "remove":
        assert call(OWNER, "DELETE", f"/api/org/members/{club.cfi}").status_code == 200
    else:
        orgs.forget_user(db, db.get(api.User, CFI))
        db.commit()
    f = page(OWNER, 1)["flights"][0]
    assert (f["member_id"], f["who"]) == (None, name)
    r = call(OWNER, "PUT", f"/api/org/flights/{f['id']}", {**f, "end": "17:00"})
    assert r.status_code == 200 and page(OWNER, 1)["flights"][0]["who"] == name       # still theirs until given away
    assert book(club.a, path=f"/{f['id']}", method="PUT").status_code == 200
    assert page(OWNER, 1)["flights"][0]["who"] == "pilot"


def test_everything_goes_with_the_account_and_the_aircraft(club):
    org_id = member_row(OWNER).org_id
    book(club.a), book(club.b), call(OWNER, "PUT", "/api/org/flights-settings", {"overdue_after": 15})
    for aircraft in (club.a, None):
        db.add(OrgCalendar(id=uuid.uuid4(), org_id=org_id, name="x", url=f"https://example.com/{aircraft}",
                           aircraft_id=uuid.UUID(aircraft) if aircraft else None))
    db.commit()
    assert call(OWNER, "DELETE", f"/api/aircraft/{club.a}").status_code == 200
    assert [f["tail"] for f in page(OWNER, 1)["flights"]] == ["N101FP"] and db.query(OrgCalendar).count() == 1
    orgs.forget_user(db, db.get(api.User, OWNER))
    db.commit()
    assert [db.query(t).count() for t in (OrgFlight, OrgCalendar, OrgFlightSettings, OrgMember)] == [0, 0, 0, 0]


# ── linked calendars ─────────────────────────────────────────────────────────

LINK = "https://calendar.example.com/private-secret/basic.ics"


@pytest.fixture
def feed(monkeypatch):
    """What the calendar holds: [(uid, title, days from today, start, end, more lines)], or a FeedError."""
    held = SimpleNamespace(events=[], error=None, asked=[])

    async def fetch(url):
        held.asked.append(url)
        if held.error:
            raise calendar_feed.FeedError(held.error)
        out = ["BEGIN:VCALENDAR"]
        for uid, title, days, start, end, *more in held.events:
            d = (there_today() + timedelta(days=days)).strftime("%Y%m%d")
            out += ["BEGIN:VEVENT", f"UID:{uid}", f"SUMMARY:{title}", f"DTSTART:{d}T{start}00", f"DTEND:{d}T{end}00", *more, "END:VEVENT"]
        return "\r\n".join(out + ["END:VCALENDAR", ""]).encode()
    monkeypatch.setattr(calendar_feed, "fetch", fetch)
    return held


def link(who=OWNER, **body):
    return call(who, "POST", "/api/org/calendars", {"name": "Club bookings", "url": LINK, **body})


def refreshed():
    """Read every linked calendar again, as the background task does."""
    db.query(OrgCalendar).update({"checked_at": datetime.utcnow() - timedelta(minutes=15)})
    db.commit()
    done = asyncio.run(flight_calendars.refresh_due(main.tracker, api._SessionLocal))
    db.expire_all()
    return done


def shown(n=61):
    return [(f["tail"], f["who"], f["start"], f["end"]) for f in page(OWNER, 0, n)["flights"]]


def test_a_calendar_is_linked(club, feed):
    db.get(api.User, CFI).display_name = "Chris Doe"
    db.commit()
    feed.events = [
        ("1", "n-100fp Chris Doe", 1, "0800", "0900"), ("2", "Rental - N101 FP - Sam", 1, "1000", "1100"),
        ("3", "Lesson", 1, "1200", "1300", "LOCATION:N100FP", "ATTENDEE;CN=x:mailto:Other@example.com"),
        ("4", "Solo", 1, "1400", "1500", "DESCRIPTION:Aircraft: N 100FP\\nPilot: Doe\\, Chris"),
        ("5", "N100FP", 1, "1600", "1700", "ORGANIZER:mailto:pilot@example.com"),
        ("6", "Staff meeting", 1, "0800", "0900"), ("7", "N100FPX and XN100FP", 1, "0800", "0900"), ("8", "N100FP", 99, "0800", "0900"),
    ]
    r = link()
    assert r.status_code == 200, r.text
    assert {k: r.json()[k] for k in ("matched", "skipped", "examples")} == {
        "matched": 5, "skipped": 2, "examples": ["Staff meeting", "N100FPX and XN100FP"]}
    assert shown() == [("N100FP", "Chris Doe", "08:00", "09:00"), ("N101FP", "Rental - - Sam", "10:00", "11:00"), ("N100FP", "Chris Doe", "12:00", "13:00"),
                       ("N100FP", "Chris Doe", "14:00", "15:00"), ("N100FP", "pilot", "16:00", "17:00")]
    f = page(CFI, 1)["flights"][0]
    assert (f["source"], f["calendar"], f["can_change"], f["member_id"]) == ("calendar", "Club bookings", False, club.cfi)
    for method in ("PUT", "DELETE"):
        r = call(OWNER, method, f"/api/org/flights/{f['id']}", f)
        assert r.status_code == 400 and r.json()["detail"] == "Change it in Club bookings, where it came from."
    listed = call(CFI, "GET", "/api/org/calendars")
    assert "secret" not in listed.text and listed.json()["can_edit"] is False
    c = listed.json()["calendars"][0]
    assert (c["host"], c["matched"], c["skipped"], c["last_error"], c["aircraft_id"]) == ("calendar.example.com", 5, 2, None, None) and c["last_ok_at"]
    # A calendar's flight never stands in the way of one made here, nor the other way round.
    assert book(club.a, start="08:30", end="09:30").status_code == 200 and refreshed() == 1


def test_a_calendar_for_one_aircraft(club, feed):
    feed.events = [("1", "Chris - dual", 1, "0800", "0900"), ("2", "N101FP swap", 1, "1000", "1100"),
                   ("3", "Reminder", 1, "1000", "1000")]
    r = link(aircraft_id=club.a)
    assert (r.json()["matched"], r.json()["examples"]) == (2, ["Reminder"])
    assert shown() == [("N100FP", "Chris - dual", "08:00", "09:00"), ("N100FP", "swap", "10:00", "11:00")]
    assert call(OWNER, "GET", "/api/org/calendars").json()["calendars"][0]["aircraft_id"] == club.a
    assert link(aircraft_id=str(uuid.uuid4()), url=LINK + "2").status_code == 404
    assert link(aircraft_id="nonsense", url=LINK + "2").status_code == 404
    stranger = new_user("stranger@example.com")
    assert link(stranger, aircraft_id=club.a).status_code == 404


def test_a_refresh_follows_the_calendar(club, feed):
    feed.events = [("stays", "N100FP A", 1, "0800", "0900"), ("moves", "N100FP B", 1, "1000", "1100"), ("goes", "N100FP C", 1, "1200", "1300")]
    link()
    assert asyncio.run(flight_calendars.refresh_due(main.tracker, api._SessionLocal)) == 0      # not yet its turn
    before = {f["who"]: f["id"] for f in page(OWNER, 0, 9)["flights"]}
    feed.events = [("stays", "N100FP A", 1, "0800", "0900"), ("moves", "N101FP Bee", 2, "1100", "1200"), ("new", "N100FP D", 3, "0800", "0900")]
    assert refreshed() == 1
    after = {f["who"]: (f["id"], f["tail"], f["start"]) for f in page(OWNER, 0, 9)["flights"]}
    assert after["A"][0] == before["A"] and after["Bee"] == (before["B"], "N101FP", "11:00") and set(after) == {"A", "Bee", "D"}
    # It can't be read: the last good copy stays, and it says so.
    feed.error = "That calendar could not be reached."
    assert refreshed() == 0 and len(shown()) == 3
    assert call(OWNER, "GET", "/api/org/calendars").json()["calendars"][0]["last_error"] == "That calendar could not be reached."
    feed.error, feed.events = None, []
    assert refreshed() == 1 and shown() == []
    assert call(OWNER, "GET", "/api/org/calendars").json()["calendars"][0]["last_error"] is None


def test_a_flight_that_has_begun_outlives_its_event_and_keeps_its_alert(club, feed):
    feed.events = [("1", "N100FP A", 1, "0800", "0900"), ("2", "N101FP B", 1, "0800", "0900")]
    link()
    now = datetime.utcnow()
    a, b = sorted(db.query(OrgFlight).all(), key=lambda f: f.title)
    a.starts_at, a.ends_at, a.departed_at = now - timedelta(hours=1), now + timedelta(hours=1), now - timedelta(hours=1)
    b.departed_at = now                                                        # left early
    db.commit()
    feed.events = []
    refreshed()
    assert db.query(OrgFlight).count() == 2
    assert call(OWNER, "DELETE", f"/api/org/calendars/{db.query(OrgCalendar).one().id}").json() == {"ok": True}
    assert db.query(OrgFlight).count() == 2 and db.query(OrgCalendar).count() == 0
    f = page(OWNER, -1, 4)["flights"][0]
    assert (f["source"], f["calendar"], f["can_change"]) == ("calendar", None, False)


def test_an_event_moved_from_long_ago(club, feed):
    feed.events = [("1", "N100FP A", 1, "0800", "0900")]
    link()
    row = db.query(OrgFlight).one()
    row.starts_at = row.departed_at = datetime.utcnow() - timedelta(days=9)
    row.ends_at = row.starts_at + timedelta(hours=1)
    db.commit()
    assert refreshed() == 1
    row = db.query(OrgFlight).one()
    assert row.starts_at > datetime.utcnow() and row.departed_at is None


def test_who_may_link_and_what_is_refused(club, feed):
    assert link(CFI).status_code == 403
    for bad in ({"url": "http://example.com/x.ics"}, {"url": "https://127.0.0.1/x.ics"}, {"url": None}, {"name": " "}, {"name": "x" * 81}):
        assert link(**bad).status_code == 400
    assert feed.asked == []
    feed.error = "That link does not give a calendar."
    r = link()
    assert r.status_code == 400 and r.json()["detail"] == feed.error and db.query(OrgCalendar).count() == 0
    feed.error = None
    for n in range(flight_calendars.MAX_CALENDARS):
        assert link(url=f"webcal://example.com/{n}.ics").status_code == 200
    assert link(url="https://example.com/0.ics").json()["detail"] == "That calendar is already linked."
    assert link(url="https://example.com/9.ics").status_code == 400


def test_an_unexpected_failure_keeps_the_link_to_itself(club, feed, monkeypatch, capsys):
    def broken(*a, **k):
        raise RuntimeError(LINK)
    monkeypatch.setattr(flight_calendars, "_store", broken)
    r = link()
    assert r.status_code == 400 and "secret" not in r.text + "".join(capsys.readouterr()) and db.query(OrgCalendar).count() == 0


def test_refresh_by_hand_once_a_minute(club, feed):
    feed.events = [("1", "N100FP A", 1, "0800", "0900")]
    path = f"/api/org/calendars/{link().json()['id']}/refresh"
    assert call(OWNER, "POST", path).status_code == 429
    db.query(OrgCalendar).update({"checked_at": datetime.utcnow() - timedelta(seconds=61)})
    db.commit()
    assert call(OWNER, "POST", path).json() == {"matched": 1, "skipped": 0, "examples": []}
    db.query(OrgCalendar).update({"checked_at": None})
    db.commit()
    feed.error = "That calendar could not be reached."
    r = call(OWNER, "POST", path)
    assert r.status_code == 400 and r.json()["detail"] == feed.error and len(shown()) == 1


def test_only_accounts_being_tracked_are_read_a_few_at_a_time(club, feed, monkeypatch):
    org = member_row(OWNER).org_id
    db.add_all(OrgCalendar(id=uuid.uuid4(), org_id=org, name=str(n), url=f"https://example.com/{n}") for n in range(4))
    db.commit()
    monkeypatch.setattr(flight_calendars, "EACH_ROUND", 3)
    assert refreshed() == 3
    trackers = dict(main.tracker.user_trackers)
    main.tracker.user_trackers.clear()
    assert refreshed() == 0
    main.tracker.user_trackers.update(trackers)


def test_one_calendar_failing_does_not_stop_the_others(club, feed, monkeypatch, capsys):
    org, real = member_row(OWNER).org_id, flight_calendars._store
    db.add_all(OrgCalendar(id=uuid.uuid4(), org_id=org, name=str(n), url=f"https://example.com/secret{n}") for n in range(2))
    db.commit()

    def store(d, o, account, calendar, *rest):
        if calendar.name == "0":
            raise RuntimeError(calendar.url)
        return real(d, o, account, calendar, *rest)
    monkeypatch.setattr(flight_calendars, "_store", store)
    assert refreshed() == 1 and "secret" not in "".join(capsys.readouterr())


def test_two_people_with_one_name_are_nobody():
    def member(name, email, i):
        return SimpleNamespace(id=i), SimpleNamespace(display_name=name, email=email)

    def who(title="", **kw):
        return find(calendar_feed.Event("", "", title, "", kw.get("description", ""), T(8), T(9), kw.get("attendees", []), kw.get("organizer", [])))
    find = flight_calendars.person_finder([member("Pat Lee", "a@x.com", 1), member("pat  lee", "b@x.com", 2), member("Sam", "s@x.com", 3),
                                           member("Chris O'Neil", "c@x.com", 4)])
    assert who("Pat Lee") is None and who("Lesson b@x.com.") == 2 and who("Sam") is None and who("chris o'neil / dual") == 4
    assert who("Chris O'Neilson") is None and who("O'Neil, Chris") == 4
    assert who(organizer=[("a@x.com", "")], attendees=[("z@z.com", "Chris O'Neil")]) == 4        # invited before who made it


def test_tail_numbers_in_any_spelling():
    find = flight_calendars.tail_finder({"N584SF": 1, "G-ABCD": 2, "N5": 3})
    for text in ("N584SF", "n584sf", "N-584SF", "N 584 SF", "(N584SF)", "x/N584SF."):
        assert find(text)[0] == 1, text
    assert find("GABCD")[0] == find("g-abcd")[0] == find("G ABCD")[0] == 2 and find("N5 today")[0] == 3
    for text in ("N584SFX", "XN584SF", "584SF", "N58", "", "N5841"):
        assert find(text) is None, text
    assert flight_calendars.tail_finder({})("N1") is None


def test_the_background_task_starts_and_stops():
    async def run():
        flight_calendars.start(main.tracker, api._SessionLocal)
        task = flight_calendars._task
        flight_calendars.start(main.tracker, api._SessionLocal)
        assert flight_calendars._task is task
        await asyncio.sleep(0)
        await flight_calendars.stop()
        assert task.cancelled() and flight_calendars._task is None
        await flight_calendars.stop()
        await flights.finish(main.tracker)
    asyncio.run(run())
