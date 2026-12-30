"""Working hours: who is working when, who may change it, and who gets alerts."""
import uuid
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest
import pytz

import orgs
import schedule
import test_api_integration as api
from models import OrgDutyOff, OrgMember, OrgScheduleDay, OrgShift
from test_api_integration import _fresh_db  # noqa: F401  (autouse: clean database per test)
from test_orgs import (  # noqa: F401
    CFI, OWNER, call, fire, fleet, join, member_row, new_user, outbox, prefs, real_auth, text,
)

db, main = api._shared, api.main
CHICAGO = pytz.timezone("America/Chicago")
ME = "me"
MON, TUE, WED = date(2026, 6, 1), date(2026, 6, 2), date(2026, 6, 3)


def H(hours, minutes=0):
    return hours * 60 + minutes


def hours(weekly=(), days=None, off=None, on=None, tz=CHICAGO):
    return SimpleNamespace(tz=tz, weekly={ME: list(weekly)}, days={(ME, d): s for d, s in (days or {}).items()},
                           off={ME: off} if off else {}, on={ME: on} if on else {})


def at(day, h, m=0, tz=CHICAGO):
    """A local time as the UTC the server works in."""
    return tz.localize(datetime(day.year, day.month, day.day, h, m)).astimezone(pytz.utc).replace(tzinfo=None)


def on_at(hrs, *when):
    return schedule.status(hrs, ME, at(*when)).on


# ── the rules ────────────────────────────────────────────────────────────────

def test_inside_and_outside_a_weekly_shift():
    h = hours([(0, H(8), H(17))])
    assert schedule.status(h, ME, at(MON, 9)) == schedule.Status(True, "shift", at(MON, 17))
    assert on_at(h, MON, 8) and not on_at(h, MON, 7, 59) and not on_at(h, MON, 17) and not on_at(h, TUE, 9)


def test_nobody_scheduled_is_off_with_nothing_next():
    assert schedule.status(hours(), ME, at(MON, 9)) == schedule.Status(False)


def test_the_next_shift_is_found_within_two_weeks():
    h = hours([(0, H(8), H(17))])
    assert schedule.status(h, ME, at(MON, 7)).next == at(MON, 8)
    assert schedule.status(h, ME, at(MON, 18)).next == at(date(2026, 6, 8), 8)
    far = hours(days={MON + timedelta(days=13): [(H(8), H(9))]})
    assert schedule.status(far, ME, at(MON, 7)).next is not None
    assert schedule.status(hours(days={MON + timedelta(days=15): [(H(8), H(9))]}), ME, at(MON, 7)).next is None


def test_a_shift_past_midnight_belongs_to_the_day_it_starts():
    h = hours([(0, H(22), H(6))])
    assert not on_at(h, MON, 5)
    assert schedule.status(h, ME, at(MON, 23)).until == at(TUE, 6)
    assert on_at(h, TUE, 5) and not on_at(h, TUE, 6) and not on_at(h, TUE, 22)
    # A day off on Tuesday does not cut Monday's night short.
    assert on_at(hours([(0, H(22), H(6))], {TUE: []}), TUE, 5)


def test_shifts_that_touch_are_one_stretch():
    h = hours([(0, H(8), H(12)), (0, H(12), H(17)), (1, H(0), H(4))], {MON: [(H(20), H(0))]})
    assert schedule.status(h, ME, at(MON, 21)).until == at(TUE, 4)
    assert schedule.status(hours([(0, H(8), H(12)), (0, H(12), H(17))]), ME, at(MON, 9)).until == at(MON, 17)


def test_a_date_can_have_its_own_hours_or_none():
    h = hours([(0, H(8), H(17)), (1, H(8), H(17))], {MON: [], TUE: [(H(18), H(20))]})
    assert not on_at(h, MON, 9) and not on_at(h, TUE, 9) and on_at(h, TUE, 19)
    assert schedule.status(h, ME, at(MON, 9)).next == at(TUE, 18)


def test_clocks_going_forward_and_back():
    spring, autumn = date(2026, 3, 8), date(2026, 11, 1)        # both Sundays, at 02:00
    h = hours([(6, H(1), H(4))])
    a, b = schedule.windows(h, ME, spring, spring)[0]
    assert b - a == timedelta(hours=2) and b == at(spring, 4)
    a, b = schedule.windows(h, ME, autumn, autumn)[0]
    assert b - a == timedelta(hours=4)
    # 02:30 does not exist in spring; 01:30 comes twice in autumn.
    assert schedule.windows(hours([(6, H(2, 30), H(5))]), ME, spring, spring)[0][0] == at(spring, 3, 30)
    a, b = schedule.windows(hours([(6, H(0), H(1, 30))]), ME, autumn, autumn)[0]
    assert b - a == timedelta(hours=2, minutes=30)
    assert schedule.windows(hours([(6, H(2, 15), H(2, 45))], tz=pytz.utc), ME, spring, spring)


def test_switched_on_and_off_by_hand():
    week = [(0, H(8), H(17))]
    nine = at(MON, 9)
    off = hours(week, off=at(MON, 17), on=at(MON, 20))
    assert schedule.status(off, ME, nine) == schedule.Status(False, next=at(date(2026, 6, 8), 8))     # off wins
    assert schedule.status(hours(week, off=at(MON, 8, 30)), ME, nine).why == "shift"                  # ran out
    assert schedule.status(hours(week, on=at(MON, 6)), ME, at(MON, 5)) == schedule.Status(True, "manual", at(MON, 6))
    assert schedule.status(hours(week, on=at(MON, 9)), ME, at(MON, 5)).until == at(MON, 17)           # on into the shift
    assert not schedule.status(hours(on=at(MON, 4)), ME, at(MON, 5)).on


@pytest.mark.parametrize("shifts", [
    None, "x", [1], [{"day": 7, "start": "08:00", "end": "09:00"}], [{"day": True, "start": "08:00", "end": "09:00"}],
    [{"day": 0, "start": "8:00", "end": "09:00"}], [{"day": 0, "start": "08:00", "end": "24:00"}],
    [{"day": 0, "start": "08:00", "end": "08:00"}], [{"day": 0, "start": "08:00\n", "end": "09:00"}],
    [{"day": 0, "start": "08:00", "end": "12:00"}, {"day": 0, "start": "11:00", "end": "13:00"}],
    [{"day": 0, "start": "20:00", "end": "02:00"}, {"day": 0, "start": "23:00", "end": "23:30"}],
    [{"day": 0, "start": f"0{n}:00", "end": f"0{n}:30"} for n in range(5)],
])
def test_bad_weekly_hours_are_refused(shifts):
    with pytest.raises(ValueError):
        schedule.read_weekly({"shifts": shifts})


# ── over the API ─────────────────────────────────────────────────────────────

ALL_DAY = [{"start": "00:00", "end": "00:00"}]


def weekly(member, shifts, who=OWNER):
    return call(who, "PUT", f"/api/org/schedule/{member}/weekly", {"shifts": shifts})


def day(member, date_, shifts, who=OWNER):
    return call(who, "PUT", f"/api/org/schedule/{member}/days/{date_}", {"shifts": shifts})


def in_shift(member):
    """Hours around now, whatever time the test runs."""
    every = [{"day": d, "start": "00:00", "end": "12:00"} for d in range(7)]
    every += [{"day": d, "start": "12:00", "end": "00:00"} for d in range(7)]
    assert weekly(member, every).status_code == 200


def people():
    return {m["name"]: m for m in call(OWNER, "GET", "/api/org").json()["members"]}


@pytest.mark.parametrize("lat, lon, zone", [
    ("33.2007", "-97.198", "America/Chicago"), (33.4343, -112.0116, "America/Phoenix"),
    (51.4706, -0.4619, "Europe/London"), (-33.9461, 151.1772, "Australia/Sydney"), (0.0, -140.0, None), ("", None, None),
])
def test_the_time_zone_comes_from_the_nearest_airport(lat, lon, zone):
    import airports
    assert airports.timezone_at(lat, lon) == zone


def test_a_week_is_set_and_read_back():
    fleet()
    join()
    cfi = str(member_row().id)
    assert weekly(cfi, [{"day": 0, "start": "13:00", "end": "17:00"}, {"day": 0, "start": "08:00", "end": "12:00"}]).json() == {"ok": True}
    now = call(CFI, "GET", "/api/org/schedule").json()
    assert (now["timezone"], now["can_edit"], len(now["members"])) == ("America/Chicago", False, 2)
    monday = date.fromisoformat(now["week_start"])
    assert monday.weekday() == 0 and monday <= date.fromisoformat(now["today"]) <= monday + timedelta(days=6)
    next_monday = monday + timedelta(days=7)
    assert day(cfi, next_monday, []).status_code == 200
    assert day(cfi, next_monday + timedelta(days=1), [{"start": "22:00", "end": "06:00"}]).status_code == 200
    week = call(OWNER, "GET", f"/api/org/schedule?start={next_monday + timedelta(days=3)}").json()
    assert week["week_start"] == next_monday.isoformat() and week["can_edit"] is True
    mine = next(m for m in week["members"] if m["id"] == cfi)
    assert mine["weekly"] == [{"day": 0, "start": "08:00", "end": "12:00"}, {"day": 0, "start": "13:00", "end": "17:00"}]
    assert mine["days"][0] == {"date": next_monday.isoformat(), "own": True, "off": True, "shifts": []}
    assert mine["days"][1]["shifts"] == [{"start": "22:00", "end": "06:00"}] and not mine["days"][1]["off"]
    assert mine["days"][2] == {"date": (next_monday + timedelta(days=2)).isoformat(), "own": False, "off": False, "shifts": []}
    assert call(OWNER, "DELETE", f"/api/org/schedule/{cfi}/days/{next_monday}").status_code == 200
    week = call(OWNER, "GET", f"/api/org/schedule?start={next_monday}").json()
    assert len(next(m for m in week["members"] if m["id"] == cfi)["days"][0]["shifts"]) == 2
    assert weekly(cfi, []).status_code == 200
    assert db.query(OrgShift).count() == 0


def test_only_admins_change_hours_and_only_in_their_own_organization():
    fleet()
    join()
    cfi, owner = str(member_row().id), str(member_row(OWNER).id)
    today = call(OWNER, "GET", "/api/org/schedule").json()["today"]
    for target in (cfi, owner):
        assert weekly(target, [], CFI).status_code == 403
        assert day(target, today, [], CFI).status_code == 403
        assert call(CFI, "DELETE", f"/api/org/schedule/{target}/days/{today}").status_code == 403
    stranger = new_user("stranger@example.com")
    for target in (cfi, str(uuid.uuid4()), "nonsense"):
        assert weekly(target, [], stranger).status_code == 404
        assert day(target, today, [], stranger).status_code == 404
        assert call(stranger, "DELETE", f"/api/org/schedule/{target}/days/{today}").status_code == 404
    assert len(call(stranger, "GET", "/api/org/schedule").json()["members"]) == 1
    member_row().role = "admin"
    db.commit()
    assert weekly(owner, [], CFI).status_code == 200


def test_bad_input_gets_a_sentence():
    call(OWNER, "GET", "/api/org")
    me = str(member_row(OWNER).id)
    today = date.fromisoformat(call(OWNER, "GET", "/api/org/schedule").json()["today"])
    overlap = [{"day": 2, "start": "08:00", "end": "12:00"}, {"day": 2, "start": "11:00", "end": "13:00"}]
    r = weekly(me, overlap)
    assert r.status_code == 400 and r.json()["detail"] == "Two shifts overlap on Wednesday."
    assert call(OWNER, "PUT", f"/api/org/schedule/{me}/weekly", {}).status_code == 400
    assert day(me, "2026-02-30", []).status_code == 400
    assert day(me, today - timedelta(days=2), []).status_code == 400
    assert day(me, today + timedelta(days=367), []).status_code == 400
    assert day(me, today - timedelta(days=1), []).status_code == 200
    assert day(me, today, [{"start": "09:00"}]).status_code == 400
    for start in ("soon", "9999-12-31", "0001-01-01"):
        assert call(OWNER, "GET", f"/api/org/schedule?start={start}").status_code == 400


def test_nobody_scheduled_works_as_before():
    org = call(OWNER, "GET", "/api/org").json()
    assert (org["named"], org["has_schedule"], org["timezone"]) == (False, False, "UTC")
    assert org["members"][0]["working"] == {"on": False, "why": None, "until": None, "next": None}
    r = call(OWNER, "PUT", "/api/org/my-duty", {"on": True}).json()
    assert r["working"]["why"] == "manual" and r["on_duty_until"] == r["working"]["until"]
    left = datetime.fromisoformat(r["on_duty_until"]) - datetime.utcnow()
    assert timedelta(hours=orgs.DUTY_HOURS) - left < timedelta(minutes=1)
    assert call(OWNER, "PUT", "/api/org/my-duty", {"on": False}).json()["working"]["on"] is False
    assert db.query(OrgDutyOff).count() == 0


def test_in_a_shift_people_switch_off_and_back_on():
    fleet()
    join()
    in_shift(member_row().id)
    who = people()["other"]
    assert who["working"]["why"] == "shift" and who["on_duty_until"] and people()["pilot"]["working"]["on"] is False
    assert call(OWNER, "GET", "/api/org").json()["has_schedule"] is True
    assert call(CFI, "PUT", "/api/org/my-duty", {"on": False}).json()["working"]["on"] is False
    assert people()["other"]["on_duty_until"] is None
    back = call(CFI, "PUT", "/api/org/my-duty", {"on": True}).json()
    assert back["working"]["why"] == "shift" and member_row().on_duty_until is None


def test_only_people_on_shift_get_their_own_alerts(outbox):
    fleet()
    join()
    prefs(email_on=True)
    prefs(OWNER, email_on=True)
    call(OWNER, "PUT", "/api/org", {"duty_only": True})
    in_shift(member_row().id)
    fire()
    assert outbox == [("email", "other@example.com")]
    outbox.clear()
    call(CFI, "PUT", "/api/org/my-duty", {"on": False})
    fire()
    assert outbox == []


def test_shared_channels_still_go_out_when_hours_cannot_be_read(outbox, monkeypatch):
    fleet()
    api._integration("discord")
    prefs(OWNER, email_on=True)
    call(OWNER, "PUT", "/api/org", {"duty_only": True})

    def broken(*a, **k):
        raise RuntimeError("no such table")
    monkeypatch.setattr(schedule, "load", broken)
    fire()
    assert [kind for kind, _ in outbox] == ["discord"]


def test_duty_by_text_knows_about_shifts():
    fleet()
    join()
    prefs(sms_on=True, phone="+19405551234")
    in_shift(member_row().id)
    assert "On duty: other" in text("+19405551234", "WHOSON")
    assert "rest of this shift, until " in text("+19405551234", "DUTY OFF")
    assert "Nobody is on duty" in text("+19405551234", "WHOSON")
    assert "until your shift ends at " in text("+19405551234", "DUTY ON")
    assert "On duty: other" in text("+19405551234", "WHOSON")


@pytest.mark.parametrize("how", ["leave", "remove", "owner deleted", "member deleted"])
def test_hours_go_with_the_person(how):
    fleet()
    join()
    cfi = member_row()
    today = call(OWNER, "GET", "/api/org/schedule").json()["today"]
    in_shift(cfi.id)
    day(cfi.id, today, ALL_DAY[:0])
    db.add(OrgDutyOff(member_id=cfi.id, org_id=cfi.org_id, until=datetime.utcnow() + timedelta(hours=1)))
    db.commit()
    if how == "leave":
        assert call(CFI, "POST", "/api/org/leave").status_code == 200
    elif how == "remove":
        assert call(OWNER, "DELETE", f"/api/org/members/{cfi.id}").status_code == 200
    else:
        orgs.forget_user(db, db.get(api.User, OWNER if how == "owner deleted" else CFI))
        db.commit()
    assert [db.query(t).count() for t in (OrgShift, OrgScheduleDay, OrgDutyOff)] == [0, 0, 0]
    assert db.query(OrgMember).filter(OrgMember.user_id == CFI).count() == 0


def test_reading_everybodys_hours_takes_the_same_queries_however_many_there_are():
    from sqlalchemy import event
    fleet()
    join()
    in_shift(member_row().id)
    org = orgs.org_of(db, db.get(api.User, OWNER))
    seen = []

    def spy(conn, cursor, statement, *rest):
        seen.append(statement)

    def count():
        seen.clear()
        event.listen(api._engine, "before_cursor_execute", spy)
        try:
            schedule.load(db, org)
        finally:
            event.remove(api._engine, "before_cursor_execute", spy)
        return len(seen)
    before = count()
    for n in range(5):
        db.add(OrgMember(org_id=org.id, user_id=new_user(f"p{n}@example.com"), role="member"))
    db.commit()
    db.refresh(org)
    assert count() == before <= 6
