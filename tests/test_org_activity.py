"""The organization's activity list, and claims that follow the flight."""
import asyncio
import uuid
from datetime import datetime, timedelta

import pytest

import test_api_integration as api  # first: it stands in for the database
import orgs
import test_gs_and_adsb_together as flying
from models import OrgActivity, OrgClaim
from test_api_integration import _fresh_db  # noqa: F401  (autouse: clean database per test)
from test_orgs import CFI, OWNER, call, db, fire, fleet, invite, join, main, new_user, outbox, prefs, real_auth, text  # noqa: F401


def feed(who=OWNER, query=""):
    r = call(who, "GET", "/api/org/activity" + query)
    assert r.status_code == 200, r.text
    return r.json()


def rows(who=OWNER):
    """(kind, who, tail, about), oldest first."""
    return [(i["kind"], i["who"], i["tail"], i["about"]) for i in reversed(feed(who, "?limit=100")["items"])]


def since(n, who=OWNER):
    return rows(who)[n:]


# ── what is recorded ─────────────────────────────────────────────────────────

def test_people_coming_and_going():
    join()
    assert rows() == [("invited", "pilot", None, "other@example.com"), ("joined", "other", None, None)]
    mid = next(m["id"] for m in call(OWNER, "GET", "/api/org").json()["members"] if m["role"] == "member")
    for _ in range(2):                                      # the second changes nothing
        assert call(OWNER, "PUT", f"/api/org/members/{mid}", {"role": "admin"}).status_code == 200
    call(OWNER, "PUT", "/api/org", {"name": "Denton Flying"})
    call(OWNER, "PUT", "/api/org", {"name": "Denton Flying"})
    call(OWNER, "PUT", "/api/org", {"duty_only": True})
    assert since(2) == [("role_changed", "pilot", None, "other: admin"), ("renamed", "pilot", None, "Denton Flying")]
    assert call(CFI, "POST", "/api/org/leave").status_code == 200
    join()
    mid = next(m["id"] for m in call(OWNER, "GET", "/api/org").json()["members"] if m["role"] == "member")
    assert call(OWNER, "DELETE", f"/api/org/members/{mid}").status_code == 200
    assert since(4) == [("left", "other", None, None), ("invited", "pilot", None, "other@example.com"),
                        ("joined", "other", None, None), ("removed", "pilot", None, "other")]


def test_claims_are_recorded_once():
    ids = fleet()
    join()
    c = call(CFI, "POST", "/api/org/claims", {"aircraft_id": ids[0]}).json()
    call(CFI, "POST", "/api/org/claims", {"aircraft_id": ids[0]})       # theirs already
    call(OWNER, "POST", "/api/org/claims", {"aircraft_id": ids[0]})     # refused
    call(OWNER, "DELETE", f"/api/org/claims/{c['id']}")
    call(OWNER, "DELETE", f"/api/org/claims/{c['id']}")                 # ended already
    c = call(CFI, "POST", "/api/org/claims", {"aircraft_id": ids[1]}).json()
    call(CFI, "DELETE", f"/api/org/claims/{c['id']}")
    assert since(2) == [("claimed", "other", "N100FP", None), ("released", "pilot", "N100FP", "other"),
                        ("claimed", "other", "N101FP", None), ("released", "other", "N101FP", None)]


def test_someone_who_leaves_or_is_removed_keeps_no_claim():
    ids = fleet()
    for go in ("leave", "remove"):
        join()
        assert call(CFI, "POST", "/api/org/claims", {"aircraft_id": ids[0]}).status_code == 200
        assert call(OWNER, "POST", "/api/org/claims", {"aircraft_id": ids[1]}).status_code == 200
        if go == "leave":
            assert call(CFI, "POST", "/api/org/leave").status_code == 200
        else:
            mid = next(m["id"] for m in call(OWNER, "GET", "/api/org").json()["members"] if m["role"] == "member")
            assert call(OWNER, "DELETE", f"/api/org/members/{mid}").status_code == 200
        assert [c["tail_number"] for c in call(OWNER, "GET", "/api/org/claims").json()["claims"]] == ["N101FP"], go


def test_texts_are_recorded(outbox):
    fleet()
    join()
    prefs(sms_on=True, phone="+19405551234")
    call(OWNER, "POST", "/api/integrations", {"type": "sms", "config": {"to_phone": "+19405557777"}, "enabled": True})
    fire()
    assert "ends 15 minutes after it lands for good, or in 3 hours" in text("+19405551234", "CLAIM")
    text("+19405551234", "ACK")
    text("+19405551234", "ACK")                                         # answered already
    text("+19405551234", "UNCLAIM")
    text("+19405551234", "UNCLAIM")                                     # none open
    fire("5nm", "N101FP")
    text("+19405557777", "ACK")
    assert since(2) == [("claimed", "other", "N100FP", None), ("acked", "other", "N100FP", "landing"),
                        ("released", "other", "N100FP", None), ("acked", None, "N101FP", "5nm")]


def test_duty_is_recorded_when_it_changes(outbox):
    join()
    prefs(sms_on=True, phone="+19405551234")
    for on in (False, True, True, False, False):
        assert call(CFI, "PUT", "/api/org/my-duty", {"on": on}).status_code == 200
    for word in ("ON", "ON", "OFF", "OFF"):
        text("+19405551234", f"DUTY {word}")
    assert [r[:2] for r in since(2)] == [("duty_on", "other"), ("duty_off", "other")] * 2


def test_schedule_changes_are_one_row_per_sitting():
    join()
    mid = {m["name"]: m["id"] for m in call(OWNER, "GET", "/api/org").json()["members"]}
    day = (datetime.utcnow() + timedelta(days=3)).date().isoformat()
    shift = {"date": day, "start": "08:00", "end": "17:00"}
    assert call(OWNER, "POST", "/api/org/shifts", {**shift, "member_ids": [mid["other"]]}).status_code == 200
    entry = call(OWNER, "GET", f"/api/org/shifts?start={day}&end={day}").json()["shifts"][0]
    assert call(OWNER, "DELETE", f"/api/org/shifts/{entry['id']}?on={day}").status_code == 200
    assert call(OWNER, "POST", "/api/org/shifts", {**shift, "member_ids": [mid["other"]]}).status_code == 200
    assert call(OWNER, "DELETE", f"/api/org/members/{mid['pilot']}/shifts").status_code == 200
    assert call(OWNER, "POST", "/api/org/shifts", {**shift, "end": "08:00", "member_ids": [mid["other"]]}).status_code == 400
    assert call(CFI, "DELETE", f"/api/org/members/{mid['other']}/shifts").status_code == 403
    assert since(2)[0] == ("schedule_changed", "pilot", None, "other")
    assert [r[3] for r in since(2)].count("other") == 1
    db.query(OrgActivity).filter(OrgActivity.kind == "schedule_changed").update(
        {"at": datetime.utcnow() - timedelta(minutes=11)})
    db.commit()
    assert call(OWNER, "DELETE", f"/api/org/members/{mid['other']}/shifts").status_code == 200
    assert [r[3] for r in rows() if r[0] == "schedule_changed"].count("other") == 2


# ── who sees it, and how much ────────────────────────────────────────────────

def test_members_do_not_see_invited_addresses_and_strangers_see_nothing():
    join()
    assert [r[0] for r in rows(CFI)] == ["joined"]
    assert feed(CFI)["items"][0]["you"] is True and feed(OWNER)["items"][0]["you"] is False
    stranger = new_user("stranger@example.com")
    assert feed(stranger) == {"items": [], "more": False}
    call(stranger, "PUT", "/api/org", {"name": "Elsewhere"})
    assert [r[0] for r in rows(stranger)] == ["renamed"] and len(rows()) == 2


def test_pages():
    call(OWNER, "GET", "/api/org")
    org = orgs.org_of(db, db.get(api.User, OWNER))
    t0 = datetime.utcnow() - timedelta(hours=1)
    # Three of them in the same instant, across the end of a page.
    for i, m in enumerate([0, 1, 2, 2, 2, 3, 4]):
        db.add(OrgActivity(org_id=org.id, at=t0 + timedelta(minutes=m), kind="renamed", about=str(i)))
    db.commit()
    seen, before = [], ""
    for _ in range(10):
        page = feed(query=f"?limit=3{before}")
        seen += [i["about"] for i in page["items"]]
        if not page["more"]:
            break
        before = f"&before={page['items'][-1]['at']}"
    assert sorted(seen) == list("0123456") and seen[:2] == ["6", "5"] and seen[-1] == "0"
    assert len(feed(query="?limit=0")["items"]) == 1
    assert call(OWNER, "GET", "/api/org/activity?before=soon").status_code == 400
    assert feed(query=f"?before={(t0 + timedelta(seconds=30)).isoformat()}Z")["items"][0]["about"] == "0"


def test_old_rows_go():
    call(OWNER, "GET", "/api/org")
    org = orgs.org_of(db, db.get(api.User, OWNER))
    db.add(OrgActivity(org_id=org.id, at=datetime.utcnow() - timedelta(days=91), kind="renamed", about="old"))
    db.commit()
    assert feed()["items"] == []
    call(OWNER, "PUT", "/api/org", {"name": "New"})
    assert [r.about for r in db.query(OrgActivity).all()] == ["New"]


def test_deleting_an_account_takes_its_history():
    join()
    fleet_owner = db.get(api.User, CFI)
    orgs.forget_user(db, fleet_owner)
    db.commit()
    assert [r[0] for r in rows()] == ["invited"]
    orgs.forget_user(db, db.get(api.User, OWNER))
    db.commit()
    assert db.query(OrgActivity).count() == 0


def test_a_failing_history_breaks_nothing(monkeypatch):
    ids = fleet()
    OrgActivity.__table__.drop(db.get_bind())
    token = invite().json()["token"]
    assert call(CFI, "POST", "/api/org/join", {"token": token}).status_code == 200
    c = call(CFI, "POST", "/api/org/claims", {"aircraft_id": ids[0]})
    assert c.status_code == 200 and len(call(OWNER, "GET", "/api/org/claims").json()["claims"]) == 1
    assert call(CFI, "DELETE", f"/api/org/claims/{c.json()['id']}").status_code == 200
    assert call(OWNER, "PUT", "/api/org", {"name": "Still"}).json()["name"] == "Still"
    assert call(CFI, "PUT", "/api/org/my-duty", {"on": True}).json()["on_duty_until"]
    assert call(CFI, "POST", "/api/org/leave").status_code == 200


# ── claims and flying ────────────────────────────────────────────────────────

def _claim(ids):
    assert call(OWNER, "POST", "/api/org/claims", {"aircraft_id": ids[0]}).status_code == 200


def _left():
    """Minutes the claim still has; None when it is over."""
    db.expire_all()
    c = db.query(OrgClaim).order_by(OrgClaim.claimed_at.desc()).first()
    left = (c.expires_at - datetime.utcnow()).total_seconds() / 60
    return round(left) if left > 0 and c.released_at is None else None


def _later(minutes):
    c = db.query(OrgClaim).order_by(OrgClaim.claimed_at.desc()).first()
    c.expires_at -= timedelta(minutes=minutes)
    db.commit()


def happens(*kinds, tail="N100FP", **extra):
    main.tracker._claims_follow_flight(str(OWNER), [{"type": k, "tail": tail, **extra} for k in kinds])


def test_a_claim_lasts_through_touch_and_goes_and_ends_after_a_full_stop():
    _claim(fleet())
    _later(170)                                  # ten minutes left of the first three hours
    for _ in range(3):
        happens("landing")
        assert _left() == 15
        _later(1)
        happens("takeoff")
        assert _left() == 180
    happens("landing")
    _later(10)
    happens("takeoff")                           # taxied back
    assert _left() == 180
    happens("landing")
    _later(16)
    assert _left() is None and call(OWNER, "GET", "/api/org/claims").json()["claims"] == []
    happens("takeoff")                           # the next flight is nobody's
    assert _left() is None


def test_claimed_while_parked_then_flown():
    _claim(fleet())
    _later(60)
    assert _left() == 120
    happens("takeoff")
    assert _left() == 180


def test_what_leaves_a_claim_alone(monkeypatch):
    _claim(fleet())
    _later(60)
    happens("landing", airport="KGLE")           # at another airport
    happens("landing", tail="N101FP")            # another aircraft
    happens("10nm", "5nm")
    main.tracker._claims_follow_flight(f"team:{uuid.uuid4()}", [{"type": "landing", "tail": "N100FP"}])
    main.tracker._claims_follow_flight(str(CFI), [{"type": "landing", "tail": "N100FP"}])      # another account
    assert _left() == 120

    asked = []
    monkeypatch.setattr(orgs, "claims_follow_flight", lambda *a: asked.append(a))
    happens("10nm")
    happens()
    assert asked == []




def _land_for_real(monkeypatch, quiet=False):
    """The real tracker cycle, from final to the runway."""
    main.app.dependency_overrides[main.get_current_user] = api._current_user
    sent = flying._setup(monkeypatch, rings=(10, 2))
    if quiet:
        monkeypatch.setattr(main.tracker.user_trackers[str(OWNER)], "in_quiet_hours", lambda: True)
    ac = db.query(api.Aircraft).first()
    _claim([str(ac.id)])
    flying.adsb_at(1.5, alt=1500, gs=75)
    flying.cycle()
    flying.lap(receiver_too=False)
    return sent


@pytest.mark.parametrize("quiet", [False, True])
def test_the_tracker_moves_the_claim_even_in_quiet_hours(monkeypatch, quiet):
    moves = []
    real = orgs.claims_follow_flight

    def watched(session, account, events, now=None):
        n = real(session, account, events)
        moves.append((events[0][1], n, _left()))
        return n
    monkeypatch.setattr(orgs, "claims_follow_flight", watched)
    sent = _land_for_real(monkeypatch, quiet)
    assert moves == [("landing", 1, 15), ("takeoff", 1, 180)]
    assert sent == ([] if quiet else ["landing", "takeoff"])


def test_trouble_with_claims_never_stops_an_alert(monkeypatch):
    def broken(*a, **k):
        raise RuntimeError("no database")
    monkeypatch.setattr(orgs, "claims_follow_flight", broken)
    assert _land_for_real(monkeypatch) == ["landing", "takeoff"]
