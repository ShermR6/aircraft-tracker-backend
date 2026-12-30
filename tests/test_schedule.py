"""Working hours: who is working when, who may change it, and who gets alerts."""
import uuid
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest
import pytz

import orgs
import schedule
import test_api_integration as api
from models import OrgDutyOff, OrgMember, OrgShift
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


def shift(first, start, end, weekdays=0, last=None, skip=()):
    return SimpleNamespace(first=first, last=last if weekdays else first, weekdays=weekdays, start_min=start, end_min=end, skip=list(skip))


def hours(weekly=(), days=None, off=None, on=None, tz=CHICAGO):
    """weekly: (weekday, start, end) every week. days: a date's own hours instead of those."""
    days = days or {}
    out = [d.isoformat() for d in days]
    shifts = [shift(date(2026, 1, 1), s, e, 1 << d, skip=out) for d, s, e in weekly]
    shifts += [shift(d, s, e) for d, own in days.items() for s, e in own]
    return SimpleNamespace(tz=tz, shifts={ME: shifts}, off={ME: off} if off else {}, on={ME: on} if on else {})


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


def test_a_repeating_shift_keeps_to_its_dates():
    s = shift(TUE, H(8), H(9), 0b0000011, last=date(2026, 6, 15), skip=["2026-06-08"])       # Mondays and Tuesdays
    assert [d.day for d in schedule.dates_of(s, date(2026, 5, 1), date(2026, 7, 1))] == [2, 9, 15]
    assert [d.day for d in schedule.dates_of(s, TUE, WED)] == [2]
    assert list(schedule.dates_of(shift(MON, 0, 1), TUE, WED)) == []


GOOD = {"date": "2026-06-03", "start": "08:00", "end": "17:00"}


@pytest.mark.parametrize("bad", [
    None, "x", {}, {"date": None}, {"date": "2026-02-30"}, {"date": "2026-06-01"}, {"date": "2027-06-10"},
    {"start": "8:00"}, {"end": "24:00"}, {"start": "17:00"}, {"end": "17:00\n"}, {"start": 800},
    {"repeat": "Mon"}, {"repeat": [7]}, {"repeat": [True]}, {"repeat": ["1"]},
    {"repeat": [0], "until": "2026-06-07"}, {"repeat": [0], "until": "soon"},
])
def test_a_bad_shift_is_refused(bad):
    with pytest.raises(ValueError):
        schedule.read_shift({**GOOD, **bad} if isinstance(bad, dict) and bad else bad, WED)


def test_a_repeating_shift_starts_on_the_first_day_it_can():
    new = schedule.read_shift({**GOOD, "repeat": [0, 4]}, WED)
    assert (new.first, new.last, new.weekdays) == (date(2026, 6, 5), None, 0b0010001)
    assert schedule.read_shift({**GOOD, "until": "2020-01-01"}, WED).last == WED      # not repeating: until means nothing


# ── over the API ─────────────────────────────────────────────────────────────

EVERY_DAY = list(range(7))


def add(members, day, start="08:00", end="17:00", repeat=(), until=None, who=OWNER):
    body = {"member_ids": [str(m) for m in (members if isinstance(members, list) else [members])],
            "date": str(day), "start": start, "end": end, "repeat": list(repeat), "until": str(until) if until else None}
    return call(who, "POST", "/api/org/shifts", body)


def change(entry, scope="one", who=OWNER, **new):
    body = {**{k: entry[k] for k in ("member_id", "date", "start", "end")}, "on": entry["date"], "scope": scope,
            "repeat": entry["repeat"] if scope == "later" else [], "until": entry["until"], **new}
    return call(who, "PUT", f"/api/org/shifts/{entry['id']}", body)


def delete(entry, scope="one", who=OWNER):
    return call(who, "DELETE", f"/api/org/shifts/{entry['id']}?on={entry['date']}&scope={scope}")


def calendar(day, n=28, who=OWNER):
    r = call(who, "GET", f"/api/org/shifts?start={day}&end={day + timedelta(days=n - 1)}")
    assert r.status_code == 200, r.text
    return r.json()


def seen(day, n=28):
    """[(days from `day`, start)] for every shift in the calendar."""
    return [((date.fromisoformat(s["date"]) - day).days, s["start"]) for s in calendar(day, n)["shifts"]]


def there_today():
    return date.fromisoformat(calendar(date(2026, 1, 1), 1)["today"])


def in_shift(member):
    """On shift around now, whatever time the test runs."""
    yesterday = there_today() - timedelta(days=1)
    assert add(member, yesterday, "00:00", "12:00", EVERY_DAY).status_code == 200
    assert add(member, yesterday, "12:00", "00:00", EVERY_DAY).status_code == 200


def people():
    return {m["name"]: m for m in call(OWNER, "GET", "/api/org").json()["members"]}


@pytest.mark.parametrize("lat, lon, zone", [
    ("33.2007", "-97.198", "America/Chicago"), (33.4343, -112.0116, "America/Phoenix"),
    (51.4706, -0.4619, "Europe/London"), (-33.9461, 151.1772, "Australia/Sydney"), (0.0, -140.0, None), ("", None, None),
])
def test_the_time_zone_comes_from_the_nearest_airport(lat, lon, zone):
    import airports
    assert airports.timezone_at(lat, lon) == zone


def test_a_shift_is_added_for_several_people_and_read_back():
    fleet()
    join()
    cfi, owner = str(member_row().id), str(member_row(OWNER).id)
    day = there_today() + timedelta(days=3)
    assert add([cfi, owner, cfi], day, "22:00", "06:00").json() == {"ok": True}
    now = calendar(day, 7, CFI)
    assert (now["timezone"], now["can_edit"], now["start"]) == ("America/Chicago", False, str(day))
    assert {(m["name"], m["you"]) for m in now["members"]} == {("other", True), ("pilot", False)}
    assert calendar(day)["can_edit"] is True
    assert sorted(s["member_id"] for s in now["shifts"]) == sorted([cfi, owner])
    assert {k: now["shifts"][0][k] for k in ("date", "start", "end", "repeat", "until")} == {
        "date": str(day), "start": "22:00", "end": "06:00", "repeat": [], "until": None}
    assert call(OWNER, "GET", "/api/org").json()["has_schedule"] is True


def test_one_date_of_a_repeating_shift_is_changed_and_deleted():
    call(OWNER, "GET", "/api/org")
    me, day = member_row(OWNER).id, there_today()
    until = day + timedelta(days=21)
    assert add(me, day, repeat=[day.weekday()], until=until).status_code == 200
    entries = calendar(day)["shifts"]
    assert [e["until"] for e in entries] == [str(until)] * 4 and entries[0]["repeat"] == [day.weekday()]
    assert delete(entries[1]).status_code == 200
    assert change(entries[2], start="10:00").status_code == 200
    assert seen(day) == [(0, "08:00"), (14, "10:00"), (21, "08:00")]
    # Changing the rest keeps the day off and the day with other hours.
    assert change(entries[0], "later", start="07:00").status_code == 200
    assert seen(day) == [(0, "07:00"), (14, "10:00"), (21, "07:00")]
    # Deleting from a date on takes the changed one too, and leaves what came before.
    assert delete(calendar(day)["shifts"][0], "later").status_code == 200
    assert seen(day) == [] and db.query(OrgShift).count() == 0


def test_this_and_later_leaves_what_came_before():
    call(OWNER, "GET", "/api/org")
    me, day = member_row(OWNER).id, there_today()
    add(me, day, repeat=[day.weekday()])
    third = calendar(day)["shifts"][2]
    assert change(third, "later", start="09:00", end="12:00").status_code == 200
    assert seen(day) == [(0, "08:00"), (7, "08:00"), (14, "09:00"), (21, "09:00")]
    assert delete(calendar(day)["shifts"][3], "later").status_code == 200
    assert seen(day, 60) == [(0, "08:00"), (7, "08:00"), (14, "09:00")]
    # Into one date only, and the other way round.
    first = calendar(day)["shifts"][0]
    assert change(first, "later", repeat=[]).status_code == 200
    assert seen(day, 60) == [(0, "08:00"), (14, "09:00")]
    assert change(calendar(day)["shifts"][0], repeat=EVERY_DAY, until=str(day + timedelta(days=2))).status_code == 200
    assert seen(day, 60) == [(0, "08:00"), (1, "08:00"), (2, "08:00"), (14, "09:00")]


def test_a_shift_is_given_to_somebody_else():
    fleet()
    join()
    cfi, owner, day = str(member_row().id), str(member_row(OWNER).id), there_today()
    add(cfi, day, repeat=[day.weekday()])
    assert change(calendar(day)["shifts"][1], member_id=owner).status_code == 200
    assert [s["member_id"] for s in calendar(day)["shifts"]] == [cfi, owner, cfi, cfi]
    # What was handed over stays theirs when the rest is deleted.
    assert delete(calendar(day)["shifts"][0], "later").status_code == 200
    assert [s["member_id"] for s in calendar(day)["shifts"]] == [owner]


def test_shifts_of_one_person_cannot_overlap():
    fleet()
    join()
    cfi, owner, day = str(member_row().id), str(member_row(OWNER).id), there_today() + timedelta(days=7)
    assert add(cfi, day, "22:00", "06:00", repeat=[day.weekday()]).status_code == 200
    after = day + timedelta(days=15)
    r = add([owner, cfi], after, "05:00", "09:00")
    was = after - timedelta(days=1)
    assert r.status_code == 400 and r.json()["detail"] == f"other already works 22:00 to 06:00 on {was:%a, %b} {was.day}."
    assert all(s["member_id"] == cfi for s in calendar(day)["shifts"])                  # nobody got it
    assert add(cfi, after, "06:00", "09:00").status_code == 200                          # touching is fine
    assert add(cfi, day - timedelta(days=1), "21:00", "23:00", EVERY_DAY).status_code == 400
    entry = calendar(day)["shifts"][0]
    assert change(entry, start="21:00").status_code == 200                               # not over itself
    before = seen(day)
    assert change(calendar(day)["shifts"][-1], "later", repeat=EVERY_DAY, start="03:00", end="02:00").status_code in (200, 400)
    assert len(seen(day)) >= len(before)


def test_a_whole_schedule_is_deleted():
    fleet()
    join()
    cfi, owner, day = str(member_row().id), str(member_row(OWNER).id), there_today()
    add([cfi, owner], day, repeat=EVERY_DAY)
    assert call(CFI, "DELETE", f"/api/org/members/{cfi}/shifts").status_code == 403
    assert call(OWNER, "DELETE", f"/api/org/members/{cfi}/shifts").status_code == 200
    assert {s["member_id"] for s in calendar(day)["shifts"]} == {owner}


def test_only_admins_change_the_schedule_and_only_in_their_own_organization():
    fleet()
    join()
    cfi, day = str(member_row().id), there_today()
    add(cfi, day)
    entry = calendar(day)["shifts"][0]
    stranger = new_user("stranger@example.com")
    for who, code in ((CFI, 403), (stranger, 404)):
        assert add(cfi, day + timedelta(days=1), who=who).status_code == code
        assert change(entry, who=who).status_code == code
        assert delete(entry, who=who).status_code == code
        assert call(who, "DELETE", f"/api/org/members/{cfi}/shifts").status_code == code
    mine = calendar(day, who=stranger)
    assert len(mine["members"]) == 1 and mine["shifts"] == []
    # Their own organization's admin cannot hand a shift to somebody outside it.
    assert change(entry, member_id=mine["members"][0]["id"]).status_code == 404
    assert len(seen(day)) == 1
    member_row().role = "admin"
    db.commit()
    assert delete(entry, who=CFI).status_code == 200


def test_bad_input_gets_a_sentence():
    call(OWNER, "GET", "/api/org")
    me, day = str(member_row(OWNER).id), there_today()
    assert add([], day).status_code == 400 and add("nonsense", day).status_code == 404
    assert add(me, day - timedelta(days=2)).status_code == 400
    assert add(me, day + timedelta(days=367)).status_code == 400
    assert add(me, day, start="soon").json()["detail"] == "Enter times like 08:00 and 17:00."
    assert add(me, day - timedelta(days=1)).status_code == 200
    entry = calendar(day - timedelta(days=1))["shifts"][0]
    assert change(entry, "all").status_code == 400
    assert delete({**entry, "date": str(day)}).status_code == 404            # not on that date
    assert delete({**entry, "id": "nonsense"}).status_code == 404
    assert delete(entry).status_code == 200 and delete(entry).status_code == 404
    for a, b in (("soon", day), (day, "9999-12-31"), (day, day - timedelta(days=1)), (day, day + timedelta(days=63))):
        assert call(OWNER, "GET", f"/api/org/shifts?start={a}&end={b}").status_code == 400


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
    in_shift(cfi.id)
    db.add(OrgDutyOff(member_id=cfi.id, org_id=cfi.org_id, until=datetime.utcnow() + timedelta(hours=1)))
    db.commit()
    if how == "leave":
        assert call(CFI, "POST", "/api/org/leave").status_code == 200
    elif how == "remove":
        assert call(OWNER, "DELETE", f"/api/org/members/{cfi.id}").status_code == 200
    else:
        orgs.forget_user(db, db.get(api.User, OWNER if how == "owner deleted" else CFI))
        db.commit()
    assert [db.query(t).count() for t in (OrgShift, OrgDutyOff)] == [0, 0]
    assert db.query(OrgMember).filter(OrgMember.user_id == CFI).count() == 0


def test_reading_everybodys_hours_takes_the_same_queries_however_many_there_are():
    from sqlalchemy import event
    fleet()
    join()
    in_shift(member_row().id)
    org = orgs.org_of(db, db.get(api.User, OWNER))
    queries = []

    def spy(conn, cursor, statement, *rest):
        queries.append(statement)

    def count():
        queries.clear()
        event.listen(api._engine, "before_cursor_execute", spy)
        try:
            schedule.load(db, org)
        finally:
            event.remove(api._engine, "before_cursor_execute", spy)
        return len(queries)
    before = count()
    for n in range(5):
        db.add(OrgMember(org_id=org.id, user_id=new_user(f"p{n}@example.com"), role="member"))
    db.commit()
    db.refresh(org)
    assert count() == before <= 6
