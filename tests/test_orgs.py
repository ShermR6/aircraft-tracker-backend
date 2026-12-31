"""Organizations: invites, roles, whose account a person works in, and the
alerts members get on their own phone or email.

These run the real sign-in checks: who may see and change what is the point.
"""
import asyncio
import uuid
from datetime import datetime, timedelta

import pytest

import orgs
import phone_verify
import plans
import test_api_integration as api
from models import NotificationLog, OrgInvite, OrgMember, Organization
from test_api_integration import _fresh_db  # noqa: F401  (autouse: clean database per test)

main, client, db = api.main, api.client, api._shared
User = api.User
OWNER, CFI = api.USER_ID, api.OTHER_ID          # pilot@example.com, other@example.com


@pytest.fixture(autouse=True)
def real_auth(monkeypatch):
    saved = dict(main.app.dependency_overrides)
    main.app.dependency_overrides.clear()
    # The limiter counts across tests, and the website is never really asked.
    monkeypatch.setattr(main.limiter, "enabled", False)

    async def no_answer(email):
        return None
    monkeypatch.setattr(main, "fetch_entitlement", no_answer)
    main.app.dependency_overrides[main.get_db] = api._get_db
    api._give_plan("org")
    yield
    main.app.dependency_overrides.clear()
    main.app.dependency_overrides.update(saved)


def call(who, method, path, body=None):
    headers = {"Authorization": f"Bearer {main.create_access_token(str(who))}", "x-internal-secret": main.WEBHOOK_INTERNAL_SECRET}
    return client.request(method, path, headers=headers, json=body)


def invite(email="other@example.com", role="member", who=OWNER):
    return call(who, "POST", "/api/org/invites", {"email": email, "role": role})


def join(role="member"):
    token = invite(role=role).json()["token"]
    assert call(CFI, "POST", "/api/org/join", {"token": token}).status_code == 200


def new_user(email):
    u = User(id=uuid.uuid4(), email=email)
    db.add(u)
    db.commit()
    return u.id


def member_row(user_id=CFI):
    db.expire_all()
    return db.query(OrgMember).filter(OrgMember.user_id == user_id).first()


def fleet(n=2):
    assert call(OWNER, "POST", "/api/airport/config", api.AIRPORT).status_code == 200
    out = []
    for i in range(n):
        r = call(OWNER, "POST", "/api/aircraft", {"tail_number": f"N{100 + i}FP", "icao24": f"a{i:05x}"})
        assert r.status_code == 200
        out.append(r.json()["id"])
    return out


# ── working in an organization ───────────────────────────────────────────────

def test_everyone_starts_as_the_owner_of_their_own():
    me = call(CFI, "GET", "/api/user/me").json()
    assert (me["org_role"], me["org_name"], me["license_tier"]) == ("owner", "other", "free")
    org = call(OWNER, "GET", "/api/org").json()
    assert org["role"] == "owner" and org["member_limit"] is None
    assert [m["email"] for m in org["members"]] == ["pilot@example.com"]
    call(OWNER, "GET", "/api/org")
    assert db.query(Organization).count() == 1


def test_a_member_sees_the_owners_account_and_plan():
    fleet()
    assert call(CFI, "GET", "/api/aircraft").json() == []
    join()
    assert len(call(CFI, "GET", "/api/aircraft").json()) == 2
    assert call(CFI, "GET", "/api/airport/config").json()["airport_code"] == "KDTO"
    me = call(CFI, "GET", "/api/user/me").json()
    assert (me["email"], me["license_tier"], me["org_role"], me["org_name"]) == ("other@example.com", "org", "member", "pilot")


def test_a_stranger_sees_nothing_of_it():
    ids = fleet()
    join()
    stranger = new_user("stranger@example.com")
    assert call(stranger, "GET", "/api/aircraft").json() == []
    assert call(stranger, "DELETE", f"/api/aircraft/{ids[0]}").status_code == 404
    mine = member_row()
    assert call(stranger, "DELETE", f"/api/org/members/{mine.id}").status_code == 404
    assert len(call(stranger, "GET", "/api/org").json()["members"]) == 1


# Every website route that changes the account, whatever it is: a plain member
# is refused before the route runs. Their own things are the exceptions: their
# alerts and duty, claims (anyone can say "I have this one") and flights (see test_flights.py).
OWN = {"/api/org/join", "/api/org/leave", "/api/org/my-alerts", "/api/org/my-alerts/test", "/api/org/my-duty",
       "/api/org/my-alerts/phone/code", "/api/org/my-alerts/phone/verify", "/api/org/claims", "/api/org/claims/{claim_id}",
       "/api/org/flights", "/api/org/flights/{flight_id}", "/api/org/flights/{flight_id}/back"}


def _changes_the_account():
    for r in main.app.routes:
        deps = {d.call for d in getattr(getattr(r, "dependant", None), "dependencies", [])}
        if deps & {main.get_current_user, main.get_person, main.get_admin_user, main.get_ground_user}:
            for m in r.methods - {"GET", "HEAD"}:
                if r.path not in OWN and r.path != "/api/billing/portal":
                    yield m, r.path


def test_a_member_can_change_nothing_but_their_own_alerts():
    join()
    routes = list(_changes_the_account())
    assert len(routes) > 30
    for method, path in routes:
        url = path
        while "{" in url:
            url = url[:url.index("{")] + str(uuid.uuid4()) + url[url.index("}") + 1:]
        res = call(CFI, method, url, {})
        assert res.status_code in (403, 422), (method, path, res.status_code)
        if res.status_code == 422:      # body checked first: the dependency still refuses a good one
            assert path in ("/api/aircraft", "/api/settings/alerts", "/api/settings/routing", "/api/integrations") \
                or path.startswith(("/api/teams", "/api/aircraft/")), path


def test_a_good_request_from_a_member_is_refused_too():
    ids = fleet()
    join()
    for method, path, body in (
        ("POST", "/api/aircraft", {"tail_number": "N999ZZ"}),
        ("PUT", f"/api/aircraft/{ids[0]}", {"friendly_name": "x"}),
        ("POST", "/api/settings/alerts", {"alert_type": "landing", "enabled": True, "message_template": "x"}),
        ("PUT", "/api/settings/routing", {"routing": {}}),
        ("POST", "/api/integrations", {"type": "discord", "config": {"webhook_url": "https://x.example/y"}, "enabled": True}),
    ):
        res = call(CFI, method, path, body)
        assert res.status_code == 403 and res.json()["detail"] == main.ADMINS_ONLY, path


def test_members_do_not_see_secrets():
    api._integration("discord")
    join()
    assert call(OWNER, "GET", "/api/integrations").json()[0]["config"]["webhook_url"]
    seen = call(CFI, "GET", "/api/integrations").json()
    assert [i["type"] for i in seen] == ["discord"] and seen[0]["config"] == {}
    assert call(CFI, "GET", "/api/ground/key").status_code == 403
    assert call(OWNER, "GET", "/api/ground/key").status_code == 200
    assert call(CFI, "GET", "/api/org").json()["invites"] == []


def test_an_admin_runs_the_fleet_but_not_the_admins():
    join(role="admin")
    assert call(CFI, "POST", "/api/airport/config", api.AIRPORT).status_code == 200
    assert call(CFI, "POST", "/api/aircraft", {"tail_number": "N1AD", "icao24": "abcdef"}).status_code == 200
    assert len(call(OWNER, "GET", "/api/aircraft").json()) == 1
    assert str(OWNER) in main.tracker.user_trackers and str(CFI) not in main.tracker.user_trackers
    assert invite("new@example.com", who=CFI).status_code == 200
    assert invite("boss@example.com", role="admin", who=CFI).status_code == 403
    owner_row = member_row(OWNER)
    assert call(CFI, "DELETE", f"/api/org/members/{owner_row.id}").status_code == 400
    assert call(CFI, "PUT", f"/api/org/members/{member_row().id}", {"role": "member"}).status_code == 403
    assert call(OWNER, "PUT", f"/api/org/members/{member_row().id}", {"role": "member"}).status_code == 200
    assert call(CFI, "POST", "/api/aircraft", {"tail_number": "N2AD"}).status_code == 403


def test_leaving_and_being_removed():
    fleet()
    join()
    assert call(CFI, "POST", "/api/org/leave").status_code == 200
    assert call(CFI, "GET", "/api/aircraft").json() == []
    join()
    assert call(OWNER, "DELETE", f"/api/org/members/{member_row().id}").status_code == 200
    assert call(CFI, "GET", "/api/aircraft").json() == []
    assert call(OWNER, "POST", "/api/org/leave").status_code == 400


def test_the_owners_lapsed_plan_stops_the_member_and_theirs_does_not():
    join()
    from models import License
    old = License(id=uuid.uuid4(), license_key="old", tier="starter", activations_max=1, status="active",
                  expires_at=datetime.utcnow() - timedelta(days=30))
    db.add(old)
    db.get(User, CFI).license_id = old.id
    db.commit()
    assert call(CFI, "GET", "/api/aircraft").status_code == 200
    api._give_plan("org", expires_at=datetime.utcnow() - timedelta(days=30))
    res = call(CFI, "GET", "/api/aircraft")
    assert res.status_code == 401 and res.json()["detail"] == "license_expired"
    assert call(CFI, "POST", "/api/org/leave").status_code == 200      # never stuck in it


def test_a_lapsed_plan_does_not_stop_anyone_signing_in(monkeypatch):
    """Or they could not take an invite, or leave. The plan is checked per route."""
    import aiohttp

    class Answer:
        status = 200
        async def json(self): return {"valid": True, "name": None}
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False

    class Session(Answer):
        def post(self, *a, **k): return Answer()
    monkeypatch.setattr(aiohttp, "ClientSession", Session)
    api._give_plan("org", expires_at=datetime.utcnow() - timedelta(days=30))
    res = client.post("/api/auth/google-desktop", json={"email": "pilot@example.com", "token": "x"},
                      headers={"x-internal-secret": main.WEBHOOK_INTERNAL_SECRET})
    assert res.status_code == 200 and res.json()["license_tier"] == "free"
    res = call(OWNER, "GET", "/api/aircraft")
    assert res.status_code == 401 and res.json()["detail"] == "license_expired"


def test_a_new_account_signing_in_several_times_at_once(monkeypatch):
    """The first page load of somebody new makes the same account twice at the
    same moment. Seen 30 Dec 2026: an invite answered "tracker_unavailable"."""
    import aiohttp

    class Answer:
        status = 200
        async def json(self): return {"valid": True, "name": "New Person"}
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False

    class Session(Answer):
        def post(self, *a, **k): return Answer()
    monkeypatch.setattr(aiohttp, "ClientSession", Session)
    add, others = db.add, []

    def beaten_to_it(row):
        if isinstance(row, User) and not others:
            others.append(uuid.uuid4())
            db.execute(User.__table__.insert().values(id=others[0], email="new@example.com"))
            db.commit()
        add(row)
    monkeypatch.setattr(db, "add", beaten_to_it)
    res = client.post("/api/auth/google-desktop", json={"email": "new@example.com", "token": "x"},
                      headers={"x-internal-secret": main.WEBHOOK_INTERNAL_SECRET})
    assert res.status_code == 200 and res.json()["user_id"] == str(others[0])
    assert db.query(User).filter(User.email == "new@example.com").count() == 1


# ── invites ──────────────────────────────────────────────────────────────────

def test_an_invite_is_for_one_address_once():
    token = invite().json()["token"]
    other = new_user("someone@example.com")
    assert "other@example.com" in call(other, "GET", f"/api/org/join?token={token}").json()["problem"]
    assert call(other, "POST", "/api/org/join", {"token": token}).status_code == 409
    assert call(CFI, "GET", f"/api/org/join?token={token}").json()["problem"] is None
    assert call(CFI, "POST", "/api/org/join", {"token": token}).status_code == 200
    assert call(CFI, "POST", "/api/org/join", {"token": token}).status_code == 404
    assert call(CFI, "POST", "/api/org/join", {"token": "x" * 43}).status_code == 404
    assert call(CFI, "POST", "/api/org/join", {"token": None}).status_code == 404


def test_an_invite_expires_can_be_cancelled_and_resent():
    first = invite().json()
    assert first["token"] not in str([i.token_hash for i in db.query(OrgInvite).all()])
    assert invite().status_code == 409                       # already out
    row = db.query(OrgInvite).first()
    assert call(OWNER, "POST", f"/api/org/invites/{row.id}/resend").status_code == 429
    row.sent_at -= timedelta(minutes=5)
    db.commit()
    second = call(OWNER, "POST", f"/api/org/invites/{row.id}/resend").json()["token"]
    assert call(CFI, "POST", "/api/org/join", {"token": first["token"]}).status_code == 404
    db.query(OrgInvite).update({"expires_at": datetime.utcnow() - timedelta(minutes=1)})
    db.commit()
    assert call(CFI, "POST", "/api/org/join", {"token": second}).status_code == 404
    third = invite().json()                                  # an expired one is replaced
    assert call(OWNER, "DELETE", f"/api/org/invites/{third['id']}").status_code == 200
    assert call(CFI, "POST", "/api/org/join", {"token": third["token"]}).status_code == 404


def test_how_many_people_each_plan_covers():
    api._give_plan("starter")
    assert invite("a@example.com").status_code == 200
    assert invite("b@example.com").status_code == 200
    full = invite("c@example.com")
    assert full.status_code == 403 and "3 people" in full.json()["detail"]
    api._give_plan("org")
    assert invite("c@example.com").status_code == 200
    api._drop_plan()
    assert invite("d@example.com").status_code == 402


def test_one_organization_at_a_time():
    boss = new_user("boss@example.com")
    api._give_plan("org")
    from models import License
    lic = License(id=uuid.uuid4(), license_key="two", tier="org", activations_max=1, status="active")
    db.add(lic)
    db.get(User, boss).license_id = lic.id
    db.commit()
    join()
    token = invite("other@example.com", who=boss).json()["token"]
    assert call(CFI, "POST", "/api/org/join", {"token": token}).status_code == 409
    # An owner with people in theirs cannot walk off into another.
    token = invite("pilot@example.com", who=boss).json()["token"]
    assert call(OWNER, "POST", "/api/org/join", {"token": token}).status_code == 409


def test_names_cannot_carry_links():
    assert call(OWNER, "PUT", "/api/org", {"name": "  Denton   Flight School "}).json()["name"] == "Denton Flight School"
    for bad in ("Win at http://x.example", "www.x.example", "<b>hi</b>", "x" * 61):
        assert call(OWNER, "PUT", "/api/org", {"name": bad}).status_code == 400, bad
    assert call(OWNER, "PUT", "/api/org", {"name": ""}).json()["name"] == "pilot"
    for bad in ("nope", "a@b", "a b@example.com", "", None):
        assert invite(bad).status_code == 400, bad


def test_deleting_the_owner_sends_members_home():
    fleet()
    join()
    res = client.request("DELETE", "/api/internal/user", headers={"x-internal-secret": main.WEBHOOK_INTERNAL_SECRET},
                         json={"email": "pilot@example.com"})
    assert res.status_code == 200
    db.expire_all()
    assert db.query(OrgMember).count() == 0 and db.query(Organization).count() == 0
    assert call(CFI, "GET", "/api/user/me").json()["org_role"] == "owner"


# ── alerts of one's own ──────────────────────────────────────────────────────

@pytest.fixture
def outbox(monkeypatch):
    sent = []

    async def one(integration, message):
        sent.append((integration.type, integration.config.get("to_phone") or integration.config.get("to_email") or integration.type))
        return True

    async def many(addresses, message):
        sent.extend(("email", a) for a in addresses)
        return True

    monkeypatch.setattr(main.tracker, "send_via_integration", one)
    monkeypatch.setattr(main.tracker, "send_email_to_each", many)
    return sent


def fire(kind="landing", tail="N100FP"):
    note = {"type": kind, "tail": tail, "distance": 5.0, "altitude": 2500, "eta": 6, "speed": 95, "time": datetime.now()}
    asyncio.run(main.tracker.send_notifications(str(OWNER), [note]))


def prove(who, phone, shared=False, account=None):
    """As if `who` had sent the code back (test_phone_verify.py does it for real)."""
    phone_verify._prove(db, who, account or who, phone_verify.normal(phone), shared, datetime.utcnow())
    db.commit()


def prefs(who=CFI, **body):
    """Save someone's own alerts. The number, if there is one, is verified."""
    if body.get("phone"):
        prove(who, body["phone"])
    return call(who, "PUT", "/api/org/my-alerts", body)


def shared_texts(phone, who=OWNER):
    """The account's shared text channel, verified."""
    prove(who, phone, shared=True, account=OWNER)
    return call(OWNER, "POST", "/api/integrations", {"type": "sms", "config": {"to_phone": phone}, "enabled": True})


def test_members_get_what_they_asked_for(outbox):
    ids = fleet()
    api._integration("discord")
    join()
    fire()
    assert outbox == [("discord", "discord")]               # nothing until they ask
    outbox.clear()
    assert prefs(email_on=True, sms_on=True, phone="+1 (940) 555-1234", aircraft_ids=[ids[0]], off_types=["10nm"]).status_code == 200
    fire()
    assert sorted(outbox) == [("discord", "discord"), ("email", "other@example.com"), ("sms", "+19405551234")]
    outbox.clear()
    fire(tail="N101FP")                                      # not one of theirs
    fire(kind="10.0nm")                                      # not a kind they want
    assert outbox == [("discord", "discord")] * 2
    outbox.clear()
    prefs(muted=True)
    fire()
    assert outbox == [("discord", "discord")]
    outbox.clear()
    prefs(muted=False)
    call(OWNER, "DELETE", f"/api/org/members/{member_row().id}")
    fire()
    assert outbox == [("discord", "discord")]


def test_an_event_off_in_every_channel_is_off_for_everyone(outbox):
    fleet()
    discord, slack = api._integration("discord"), api._integration("slack")
    join()
    prefs(email_on=True)
    route = lambda r: call(OWNER, "PUT", "/api/settings/routing", {"routing": r})  # noqa: E731
    assert route({"takeoff": [discord]}).status_code == 200
    fire("takeoff")                                          # off in one channel only
    assert sorted(outbox) == [("email", "other@example.com"), ("slack", "slack")]
    outbox.clear()
    route({"takeoff": [discord, slack]})
    fire("takeoff")
    assert outbox == []
    receiver = {"type": "takeoff", "tail": "N100FP", "distance": 1, "altitude": 900, "speed": 70}
    assert call(OWNER, "POST", "/api/ground/ingest", receiver).json()["alerts_sent"] == 0
    assert outbox == []
    fire("landing")                                          # the rest goes on
    assert len(outbox) == 3
    outbox.clear()
    route({})
    fire("takeoff")
    assert len(outbox) == 3
    # A paused channel does not count, and with none left people still get their own.
    outbox.clear()
    route({"takeoff": [discord]})
    call(OWNER, "PUT", f"/api/integrations/{discord}", {"enabled": False})
    call(OWNER, "PUT", f"/api/integrations/{slack}", {"enabled": False})
    fire("takeoff")
    assert outbox == [("email", "other@example.com")]


def test_logs_say_who_was_told(outbox):
    fleet()
    join()
    prefs(email_on=True)
    fire()
    logs = call(OWNER, "GET", "/api/notifications/logs").json()["logs"]
    assert [(n["integration_type"], n["recipient"], n["status"]) for n in logs] == [("email", "other", "sent")]
    assert call(CFI, "GET", "/api/notifications/logs").json()["total"] == 1


def test_nobody_is_told_twice_in_one_place(outbox):
    fleet()
    call(OWNER, "POST", "/api/integrations", {"type": "email", "config": {"to_email": "Pilot@example.com"}, "enabled": True})
    shared_texts("+19405551234")
    prefs(OWNER, email_on=True, sms_on=True, phone="+19405551234")
    fire()
    assert sorted(outbox) == [("email", "Pilot@example.com"), ("sms", "+19405551234")]


def test_texts_share_the_organizations_allowance(outbox, monkeypatch):
    monkeypatch.setattr(plans, "SMS_ORG_MONTHLY_LIMIT", 2)
    fleet()
    join()
    prefs(OWNER, sms_on=True, phone="+19405550001")
    prefs(CFI, sms_on=True, phone="+19405550002")
    db.add(NotificationLog(user_id=OWNER, aircraft_tail="N100FP", alert_type="landing", message="x", integration_type="sms",
                           status="sent", sent_at=datetime.utcnow()))
    db.commit()
    fire()
    assert outbox == [("sms", "+19405550001")]
    db.expire_all()
    assert sorted(r.status for r in db.query(NotificationLog).all()) == ["limit", "sent", "sent"]


def test_feeder_plan_has_no_texts_for_members_either(outbox):
    fleet()
    join()
    prefs(sms_on=True, phone="+19405550002", email_on=True)
    api._give_plan("feeder")
    fire()
    assert outbox == [("email", "other@example.com")]
    assert call(CFI, "GET", "/api/org/my-alerts").json()["channels"] == ["email"]


def test_a_failure_reading_members_never_stops_the_shared_channels(outbox, monkeypatch):
    fleet()
    api._integration("discord")

    def boom(*a):
        raise RuntimeError("no such table")
    monkeypatch.setattr(orgs, "members_of", boom)
    call(OWNER, "GET", "/api/user/me")
    db.add(Organization(owner_user_id=OWNER))
    db.commit()
    fire()
    assert outbox == [("discord", "discord")]


def test_preferences_are_checked():
    ids = fleet()
    join()
    assert prefs(phone="940-555-1234").status_code == 400
    assert prefs(sms_on=True).status_code == 400              # no number yet
    assert prefs(email="nope").status_code == 400
    saved = prefs(aircraft_ids=[ids[0], str(uuid.uuid4())], off_types=["landing", "landing", "5.0nm", "nonsense"]).json()
    assert saved["aircraft_ids"] == [ids[0]] and saved["off_types"] == ["landing", "5nm"]
    assert prefs(aircraft_ids=None).json()["aircraft_ids"] is None
    assert prefs(phone="+19405551234", sms_on=True).json()["sms_on"] is True
    assert prefs(phone="").json()["sms_on"] is False


def test_stop_turns_a_members_texts_off():
    join()
    prefs(phone="+19405551234", sms_on=True)
    assert orgs.account_by_phone(db, "+19405551234").id == OWNER
    assert orgs.stop_texts(db, "+19405551234") == 1
    db.commit()
    assert member_row().sms_on is False


# ── claims, on duty, and answering alerts ────────────────────────────────────

def test_anyone_can_claim_and_everyone_sees_it():
    ids = fleet()
    join()
    r = call(CFI, "POST", "/api/org/claims", {"aircraft_id": ids[0]})
    assert r.status_code == 200 and r.json()["by"] == "other"
    seen = call(OWNER, "GET", "/api/org/claims").json()["claims"]
    assert [(c["tail_number"], c["by"], c["yours"]) for c in seen] == [("N100FP", "other", False)]
    assert call(OWNER, "POST", "/api/org/claims", {"aircraft_id": ids[0]}).status_code == 409
    assert call(CFI, "POST", "/api/org/claims", {"aircraft_id": ids[0]}).status_code == 200   # their own: more time
    assert len(call(OWNER, "GET", "/api/org/claims").json()["claims"]) == 1
    assert call(CFI, "POST", "/api/org/claims", {"aircraft_id": str(uuid.uuid4())}).status_code == 404
    assert call(CFI, "POST", "/api/org/claims", {"aircraft_id": "nonsense"}).status_code == 404


def test_only_admins_release_other_peoples_claims():
    ids = fleet()
    join()
    mine = call(OWNER, "POST", "/api/org/claims", {"aircraft_id": ids[0]}).json()
    assert call(CFI, "DELETE", f"/api/org/claims/{mine['id']}").status_code == 403
    theirs = call(CFI, "POST", "/api/org/claims", {"aircraft_id": ids[1]}).json()
    assert call(OWNER, "DELETE", f"/api/org/claims/{theirs['id']}").status_code == 200
    assert call(OWNER, "DELETE", f"/api/org/claims/{mine['id']}").status_code == 200
    assert call(OWNER, "DELETE", f"/api/org/claims/{mine['id']}").status_code == 404
    assert call(OWNER, "GET", "/api/org/claims").json()["claims"] == []


def test_a_claim_runs_out():
    ids = fleet()
    ws = orgs.workspace(db, db.get(User, OWNER))
    orgs.claim(db, ws, aircraft_id=ids[0], now=datetime.utcnow() - timedelta(hours=orgs.CLAIM_HOURS, minutes=1))
    assert call(OWNER, "GET", "/api/org/claims").json()["claims"] == []


def test_alerts_say_who_claimed_the_aircraft(monkeypatch):
    messages = []

    async def one(integration, message):
        messages.append(message)
        return True
    monkeypatch.setattr(main.tracker, "send_via_integration", one)
    ids = fleet()
    api._integration("discord")
    join()
    call(CFI, "POST", "/api/org/claims", {"aircraft_id": ids[0]})
    fire()
    fire(tail="N101FP")
    assert messages[0].endswith("(claimed by other)") and "claimed" not in messages[1]


def test_on_duty_and_alerts_only_to_whoever_is_on_duty(outbox):
    fleet()
    join()
    prefs(email_on=True)
    prefs(OWNER, email_on=True)
    assert call(CFI, "PUT", "/api/org/my-duty", {"on": True}).json()["on_duty_until"]
    people = {m["name"]: m["on_duty_until"] for m in call(OWNER, "GET", "/api/org").json()["members"]}
    assert people["other"] and people["pilot"] is None
    fire()
    assert len(outbox) == 2                     # on duty changes nothing until an admin asks for it
    outbox.clear()
    assert call(CFI, "PUT", "/api/org", {"duty_only": True}).status_code == 403
    assert call(OWNER, "PUT", "/api/org", {"duty_only": True}).json() == {"name": "pilot", "duty_only": True}
    fire()
    assert outbox == [("email", "other@example.com")]
    outbox.clear()
    member_row().on_duty_until = datetime.utcnow() - timedelta(minutes=1)   # ran out by itself
    db.commit()
    fire()
    assert outbox == []
    assert call(CFI, "PUT", "/api/org/my-duty", {"on": False}).json()["on_duty_until"] is None


def text(phone, body):
    sender = main._sms_sender(phone, db)
    assert sender is not None
    return asyncio.run(main._org_sms_command(body, sender, db)).body.decode()


def test_texted_commands(outbox):
    fleet()
    join()
    prefs(sms_on=True, phone="+19405551234")
    prefs(OWNER, phone="+19405550000")          # texts off: commands still work
    fire()
    assert "Acknowledged: N100FP landing." in text("+1 940 555 1234", "ack")
    db.expire_all()
    assert {(r.status, r.acked_by) for r in db.query(NotificationLog).all()} == {("sent", "other")}
    assert call(OWNER, "GET", "/api/notifications/logs").json()["logs"][0]["acked_by"] == "other"
    assert "already acknowledged by other" in text("+19405550000", "ACK")
    assert "claimed N100FP" in text("+19405551234", "CLAIM")             # the last alert's aircraft
    assert "already claimed by other" in text("+19405550000", "claim n100fp")
    assert "isn't one of your aircraft" in text("+19405550000", "CLAIM N999XX")
    assert "Released 1 claim." in text("+19405551234", "UNCLAIM")
    assert "on duty" in text("+19405551234", "DUTY ON")
    assert "On duty: other" in text("+19405550000", "WHOSON")
    assert "Reply DUTY ON or DUTY OFF" in text("+19405551234", "duty")
    assert "off duty" in text("+19405551234", "duty off")
    assert "Nobody is on duty" in text("+19405550000", "WHOSON")
    help_text = text("+19405551234", "HELP")
    assert "WHOSON" in help_text and "ARRIVALS" not in help_text
    assert "Unknown command" in text("+19405551234", "hello")
    assert main._sms_sender("+15555550123", db) is None


def test_the_shared_text_number_answers_but_is_nobody_in_particular(outbox):
    ids = fleet()
    join()
    shared_texts("+19405557777")
    fire()
    assert "Acknowledged" in text("+19405557777", "ACK")
    db.expire_all()
    assert {r.acked_by for r in db.query(NotificationLog).all()} == {"Shared phone"}
    for command in ("CLAIM", "CLAIM N100FP", "UNCLAIM", "DUTY ON"):
        assert "shared number" in text("+19405557777", command)
    assert call(OWNER, "GET", "/api/org/claims").json()["claims"] == []
    assert "Nobody is on duty" in text("+19405557777", "WHOSON")


def test_typing_someone_elses_number_takes_nothing_from_them():
    join()
    prefs(phone="+19405551234")
    third = new_user("third@example.com")
    call(third, "PUT", "/api/org/my-alerts", {"phone": "+19405551234", "sms_on": True})
    db.add(main.Integration(id=uuid.uuid4(), user_id=third, type="sms", config={"to_phone": "+19405551234"}, enabled=True))
    db.commit()
    assert main._sms_sender("+19405551234", db).person.id == CFI


def test_one_persons_number_in_two_accounts_answers_for_neither():
    # The shared channel of their own account, and their own alerts in the one they joined.
    join()
    prefs(phone="+19405551234")
    prove(CFI, "+19405551234", shared=True)
    db.add(main.Integration(id=uuid.uuid4(), user_id=CFI, type="sms", config={"to_phone": "+19405551234"}, enabled=True))
    db.commit()
    assert main._sms_sender("+19405551234", db) == main.SMS_AMBIGUOUS


def test_a_badly_saved_text_channel_breaks_nobodys_commands():
    join()
    prefs(phone="+19405551234")
    third = new_user("third@example.com")
    for bad in ("+19405550000", ["x"], {"to_phone": 19405550000}, {"to_phone": None}):
        db.add(main.Integration(id=uuid.uuid4(), user_id=third, type="sms", config=bad, enabled=True))
    db.commit()
    assert main._sms_sender("+19405551234", db).account.id == OWNER
    integration = call(OWNER, "POST", "/api/integrations", {"type": "sms", "config": {"to_phone": "+19405559999"}}).json()
    assert call(OWNER, "PUT", f"/api/integrations/{integration['id']}", {"config": "nonsense"}).status_code == 400


def test_a_number_two_people_gave_is_whoevers_proved_it_last():
    fleet()
    join()
    prefs(phone="+19405551234")
    prefs(OWNER, phone="+19405551234")
    assert main._sms_sender("+19405551234", db).person.id == OWNER
    assert "claimed N100FP" in text("+19405551234", "CLAIM N100FP")


def test_names_in_alerts_cannot_ping_or_format(monkeypatch):
    messages = []

    async def one(integration, message):
        messages.append(message)
        return True
    monkeypatch.setattr(main.tracker, "send_via_integration", one)
    ids = fleet()
    api._integration("discord")
    join()
    db.get(User, CFI).display_name = "@everyone <b>**Sam**</b> see www.evil.example"
    db.commit()
    call(CFI, "POST", "/api/org/claims", {"aircraft_id": ids[0]})
    fire()
    tail = messages[0].rsplit("(claimed by ", 1)[1]
    assert not any(x in tail for x in ("@", "<", ">", "*", "www."))
    assert tail.startswith("everyone bSamb see wwwevilexample")
    for sneaky in ("evil..example", "evil...example", "evil. .example"):
        db.get(User, CFI).display_name = sneaky
        assert "." not in orgs.message_name(db.get(User, CFI))
    db.get(User, CFI).display_name = "@@@"
    db.commit()
    fire()
    assert messages[1].endswith("(claimed by a member)")


def test_someone_who_left_cannot_text_commands():
    join()
    prefs(phone="+19405551234")
    assert main._sms_sender("+19405551234", db).account.id == OWNER
    call(CFI, "POST", "/api/org/leave")
    sender = main._sms_sender("+19405551234", db)
    assert sender is None or sender.account.id != OWNER


def test_startup_never_shadows_the_sql_text_helper():
    # A second `from sqlalchemy import text` inside startup_event made `text` a
    # local name there, and every migration before it failed (2026-12-26): the
    # new columns were never added and every signed-in request broke.
    assert "text" not in main.startup_event.__code__.co_varnames


def test_the_organization_still_works_without_the_duty_columns():
    # The columns are deferred: only reading them can fail, not every query.
    from sqlalchemy import event
    join()
    seen = []

    def spy(conn, cursor, statement, *rest):
        seen.append(statement)
    event.listen(api._engine, "before_cursor_execute", spy)
    try:
        assert call(CFI, "GET", "/api/user/me").status_code == 200
        assert call(CFI, "GET", "/api/aircraft").status_code == 200
    finally:
        event.remove(api._engine, "before_cursor_execute", spy)
    assert any("org_members" in q for q in seen)
    assert not any("on_duty_until" in q or "duty_only" in q for q in seen)
