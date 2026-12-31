"""Phone numbers have to be verified before anything but a code is texted to
them. Twilio is never asked: send_text is replaced, or the web client under it.
"""
import asyncio
import re
import uuid
from datetime import datetime, timedelta

import pytest

import orgs
import phone_verify
import test_api_integration as api
from models import NotificationLog, OrgMember, PhoneEvent, PhoneVerification
from test_api_integration import _fresh_db  # noqa: F401  (autouse: clean database per test)
from test_orgs import (  # noqa: F401
    CFI, OWNER, call, db, fire, fleet, join, main, member_row, new_user, outbox, real_auth, text,
)

MINE, OTHER = "+19405551234", "+19405555678"
MY, SHARED = "/api/org/my-alerts", "/api/integrations"
TWILIO = {"says": None}         # the error code it answers with; None: it took the text


@pytest.fixture(autouse=True)
def texts(monkeypatch):
    """Every code that went out, as (number, the whole text)."""
    sent = []

    async def send(phone, body):
        sent.append((phone, body))
        return TWILIO["says"]
    TWILIO["says"] = None
    monkeypatch.setattr(phone_verify, "send_text", send)
    return sent


def twilio_says(code):
    TWILIO["says"] = code


def later(**kw):
    """Move everything about codes into the past, as if time had gone by."""
    gone = timedelta(**kw)
    for row in db.query(PhoneVerification).all():
        if row.sent_at:
            row.sent_at, row.expires_at = row.sent_at - gone, row.expires_at - gone
    for e in db.query(PhoneEvent).all():
        e.at = e.at - gone
    db.commit()


def ask(who=CFI, phone=MINE, at=MY):
    return call(who, "POST", f"{at}/phone/code", {"phone": phone})


def answer(code, who=CFI, phone=MINE, at=MY):
    return call(who, "POST", f"{at}/phone/verify", {"phone": phone, "code": code})


def code_in(texts):
    return re.search(r"\b\d{6}\b", texts[-1][1]).group()


def wrong(texts):
    return f"{(int(code_in(texts)) + 1) % 1_000_000:06d}"


def verify(texts, who=CFI, phone=MINE, at=MY):
    r = ask(who, phone, at)
    assert r.status_code == 200 and r.json()["verified"] is False, r.text
    r = answer(code_in(texts), who, phone, at)
    assert r.status_code == 200, r.text


def mine(who=CFI):
    return call(who, "GET", MY).json()


def channel():
    db.expire_all()
    return next((i for i in call(OWNER, "GET", SHARED).json() if i["type"] == "sms"), None)


def webhook(monkeypatch, phone, body):
    monkeypatch.setattr(main, "_verify_twilio_signature", lambda request, form: True)
    r = api.client.post("/api/webhooks/twilio/sms", data={"From": phone, "Body": body})
    assert r.status_code == 200
    db.expire_all()
    return r.text


# ── codes ────────────────────────────────────────────────────────────────────

def test_the_code_proves_the_number_and_texts_go_there(texts):
    join()
    r = ask(phone="+1 (940) 555-1234")
    assert r.json() == {"verified": False, "resend_in": 60}
    assert texts[0][0] == MINE
    assert mine()["phone"] is None                       # nothing changed yet
    assert answer(code_in(texts)).json() == {"verified": True}
    now = mine()
    assert (now["phone"], now["sms_on"], now["phone_verified"]) == (MINE, True, True)


def test_the_code_is_in_no_answer_and_not_in_the_database(texts, capsys, caplog):
    join()
    r = ask()
    code = code_in(texts)
    assert code not in r.text
    row = db.query(PhoneVerification).one()
    assert code not in str(row.code_hash) and len(row.code_hash) == 64
    assert code not in answer(wrong(texts)).text
    assert MINE not in str(db.query(PhoneEvent).one().phone_hash)
    answer(code)
    seen = "".join(capsys.readouterr()) + caplog.text
    assert code not in seen and MINE not in seen


def test_a_wrong_code_and_five_tries(texts):
    join()
    ask()
    bad = wrong(texts)
    assert answer(bad).json()["detail"] == "That isn't the code. 4 tries left."
    for _ in range(4):
        r = answer(bad)
        assert r.status_code == 400
    assert "Send a new one" in r.json()["detail"]
    assert answer(code_in(texts)).status_code == 429     # even the right one
    assert mine()["phone_verified"] is False
    later(minutes=2)
    verify(texts)                                        # a new code has its own tries


def test_things_that_are_not_codes_do_not_use_up_a_try(texts):
    join()
    ask()
    for junk in ("", None, "12345", "1234567", "abcdef", 123456, ["1"], "١٢٣٤٥٦"):
        assert answer(junk).status_code == 400, junk
    assert db.query(PhoneVerification).one().attempts == 0
    assert answer(" ".join(code_in(texts))).status_code == 200


def test_an_expired_code(texts):
    join()
    ask()
    later(minutes=10, seconds=1)
    r = answer(code_in(texts))
    assert r.status_code == 400 and "expired" in r.json()["detail"]
    assert mine()["phone_verified"] is False


def test_a_code_works_once_and_only_the_newest(texts):
    join()
    ask()
    first = code_in(texts)
    later(minutes=2)
    ask()
    if first != code_in(texts):
        assert answer(first).status_code == 400
    assert answer(code_in(texts)).status_code == 200
    assert answer(code_in(texts)).status_code == 400


def test_no_code_was_asked_for(texts):
    join()
    assert answer("123456").status_code == 400
    ask()
    assert answer(code_in(texts), phone=OTHER).status_code == 400       # sent to another number


def test_a_code_is_for_who_asked_and_what_for(texts):
    join()
    stranger = new_user("stranger@example.com")
    db.get(api.User, stranger).license_id = db.get(api.User, OWNER).license_id
    db.commit()
    ask()
    code = code_in(texts)
    assert answer(code, who=stranger).status_code == 400
    assert answer(code, who=OWNER).status_code == 400
    assert answer(code, who=OWNER, at=SHARED).status_code == 400
    assert db.query(PhoneVerification).filter(PhoneVerification.verified_at.isnot(None)).count() == 0
    assert answer(code).status_code == 200


def test_which_numbers_can_get_a_code(texts, monkeypatch):
    join()
    for bad in ("940-555-1234", "", None, "+1940555", "+11405551234", "+1940555123456", "nonsense", ["x"]):
        assert ask(phone=bad).status_code == 400, bad
    r = ask(phone="+447700900123")
    assert r.status_code == 400 and "country" in r.json()["detail"]
    assert texts == [] and db.query(PhoneEvent).count() == 0
    monkeypatch.setattr(phone_verify, "PREFIXES", ("+1", "+44"))
    assert ask(phone="+447700900123").status_code == 200


def test_no_codes_without_texts_in_the_plan(texts):
    join()
    for tier in ("feeder", None):
        api._drop_plan() if tier is None else api._give_plan(tier)
        assert ask().status_code in (402, 403)
        assert ask(who=OWNER, at=SHARED).status_code in (402, 403)
        assert answer("123456").status_code in (402, 403)
    assert texts == []


# ── limits ───────────────────────────────────────────────────────────────────

def test_another_code_after_a_minute(texts):
    join()
    ask()
    r = ask()
    assert r.status_code == 429 and "seconds" in r.json()["detail"]
    assert ask(who=OWNER).status_code == 429             # the number's minute, whoever asks
    later(seconds=61)
    assert ask().status_code == 200
    assert len(texts) == 2


def test_codes_per_number_a_day(texts):
    join()
    for n in range(phone_verify.PER_NUMBER):
        assert ask(who=CFI if n % 2 else OWNER).status_code == 200
        later(minutes=2)
    assert ask().status_code == ask(who=OWNER, at=SHARED).status_code == 429
    assert ask(phone=OTHER).status_code == 200
    later(days=1)
    assert ask().status_code == 200


def test_codes_per_person_a_day_even_after_starting_over(texts):
    join()
    for n in range(phone_verify.PER_PERSON):
        assert ask(phone=f"+1940555{n:04d}").status_code == 200
    assert ask(phone="+19405559999").status_code == 429
    assert ask(who=OWNER, phone="+19405559999").status_code == 200
    call(CFI, "POST", "/api/org/leave")
    join()
    assert ask(phone="+19405559998").status_code == 429


def test_codes_for_everyone_a_day(texts, monkeypatch):
    monkeypatch.setattr(phone_verify, "IN_ALL", 2)
    join()
    assert ask(phone="+19405550001").status_code == ask(who=OWNER, phone="+19405550002").status_code == 200
    assert ask(phone="+19405550003").status_code == 429
    assert len(texts) == 2


def test_a_code_that_did_not_go_out_counts_and_cannot_be_used(texts):
    join()
    twilio_says(0)
    assert ask().status_code == 502
    assert answer(code_in(texts)).status_code == 400
    assert ask().status_code == 429
    twilio_says(21614)
    r = ask(phone=OTHER)
    assert r.status_code == 400 and "can't get texts" in r.json()["detail"]


def test_codes_are_not_counted_as_the_months_texts(texts):
    join()
    verify(texts)
    verify(texts, who=OWNER, phone=OTHER, at=SHARED)
    assert call(OWNER, "GET", "/api/integrations/sms-usage").json()["sent"] == 0
    assert db.query(NotificationLog).count() == 0


def test_old_codes_are_cleared_away(texts):
    join()
    ask()
    later(days=3)
    ask(phone=OTHER)
    assert db.query(PhoneEvent).count() == 1
    assert [r.phone for r in db.query(PhoneVerification).all()] == [OTHER]


# ── nothing goes to a number that is not verified ────────────────────────────

def statuses():
    db.expire_all()
    return sorted(((r.integration_type, r.status, r.recipient) for r in db.query(NotificationLog).all()), key=str)


def test_a_persons_alerts_wait_for_the_code(texts, outbox):
    fleet()
    join()
    assert call(CFI, "PUT", MY, {"phone": MINE, "sms_on": True, "email_on": True}).json()["phone_verified"] is False
    fire()
    assert outbox == [("email", "other@example.com")]
    assert statuses() == [("email", "sent", "other"), ("sms", "unverified", "other")]
    assert next(m for m in call(OWNER, "GET", "/api/org").json()["members"] if m["role"] == "member")["sms_on"] is False
    outbox.clear()
    verify(texts)
    fire()
    assert ("sms", MINE) in outbox
    assert next(m for m in call(OWNER, "GET", "/api/org").json()["members"] if m["role"] == "member")["sms_on"] is True


def test_the_shared_channel_waits_too_and_says_so(texts, outbox):
    # As production has it: a channel from before numbers were verified.
    fleet()
    api._integration("discord")
    made = call(OWNER, "POST", SHARED, {"type": "sms", "config": {"to_phone": "+1 940 555 1234"}, "enabled": True}).json()
    assert made["verified"] is False and channel()["verified"] is False
    assert [i["verified"] for i in call(OWNER, "GET", SHARED).json() if i["type"] == "discord"] == [None]
    fire()
    assert outbox == [("discord", "discord")]
    assert statuses() == [("discord", "sent", None), ("sms", "unverified", None)]
    verify(texts, who=OWNER, at=SHARED)
    assert channel()["id"] == made["id"] and channel()["verified"] is True
    fire()
    assert ("sms", MINE) in outbox


def test_receiver_alerts_are_held_back_as_well(texts, outbox, monkeypatch):
    fleet()
    join()
    call(OWNER, "POST", SHARED, {"type": "sms", "config": {"to_phone": MINE}, "enabled": True})
    call(CFI, "PUT", MY, {"phone": OTHER, "sms_on": True})
    main.app.dependency_overrides[main.get_ground_user] = lambda: db.get(api.User, OWNER)
    body = {"type": "landing", "tail": "N100FP"}
    assert call(OWNER, "POST", "/api/ground/ingest", body).status_code == 200
    assert outbox == []
    assert statuses() == [("sms", "unverified", "other"), ("sms", "unverified", None)]
    verify(texts, who=OWNER, at=SHARED)
    verify(texts, phone=OTHER)
    call(OWNER, "POST", "/api/ground/ingest", body)
    assert sorted(outbox) == [("sms", MINE), ("sms", OTHER)]


def test_test_texts_are_refused(texts, outbox):
    join()
    call(CFI, "PUT", MY, {"phone": MINE, "sms_on": True})
    assert call(CFI, "POST", f"{MY}/test", {"channel": "sms"}).status_code == 409
    shared = call(OWNER, "POST", SHARED, {"type": "sms", "config": {"to_phone": OTHER}, "enabled": True}).json()
    r = call(OWNER, "POST", f"{SHARED}/{shared['id']}/test")
    assert r.status_code == 409 and r.json()["detail"] == phone_verify.NOT_VERIFIED
    assert outbox == []
    verify(texts)
    verify(texts, who=OWNER, phone=OTHER, at=SHARED)
    assert call(CFI, "POST", f"{MY}/test", {"channel": "sms"}).status_code == 200
    assert call(OWNER, "POST", f"{SHARED}/{shared['id']}/test").status_code == 200
    assert outbox == [("sms", MINE), ("sms", OTHER)]


def test_a_whatsapp_channel_is_no_way_around_it(outbox):
    fleet()
    api._give_plan("pro")
    db.add(main.Integration(id=uuid.uuid4(), user_id=OWNER, type="whatsapp", config={"to_phone": MINE}, enabled=True))
    db.commit()
    fire()
    assert outbox == [] and statuses() == [("whatsapp", "unverified", None)]


def test_an_unverified_shared_number_does_not_hide_the_persons_own(texts, outbox):
    fleet()
    join()
    call(OWNER, "POST", SHARED, {"type": "sms", "config": {"to_phone": MINE}, "enabled": True})
    verify(texts)
    fire()
    assert outbox == [("sms", MINE)]
    assert statuses() == [("sms", "sent", "other"), ("sms", "unverified", None)]


def test_other_channels_go_out_when_the_table_cannot_be_read(outbox, monkeypatch):
    fleet()
    join()
    api._integration("discord")
    call(OWNER, "POST", SHARED, {"type": "sms", "config": {"to_phone": MINE}, "enabled": True})
    call(CFI, "PUT", MY, {"phone": OTHER, "sms_on": True, "email_on": True})

    def boom(*a):
        raise RuntimeError("no such table")
    monkeypatch.setattr(phone_verify, "_proved", boom)
    fire()
    assert sorted(outbox) == [("discord", "discord"), ("email", "other@example.com")]


# ── another number ───────────────────────────────────────────────────────────

def test_a_new_number_needs_its_own_code_and_the_old_one_keeps_nothing(texts, outbox):
    fleet()
    join()
    verify(texts)
    later(minutes=2)
    ask(phone=OTHER)
    assert mine()["phone"] == MINE                       # still the old one until the code is back
    answer(code_in(texts), phone=OTHER)
    fire()
    assert outbox == [("sms", OTHER)]
    assert main._sms_sender(MINE, db) is None
    assert main._sms_sender(OTHER, db).person.id == CFI
    # Typed straight into the settings, it is not verified.
    assert call(CFI, "PUT", MY, {"phone": "+19405550000"}).json()["phone_verified"] is False
    outbox.clear()
    fire()
    assert outbox == []


def test_going_back_to_a_number_already_proved_needs_no_code(texts):
    join()
    verify(texts)
    verify(texts, phone=OTHER)
    n = len(texts)
    assert ask().json()["verified"] is True
    assert (mine()["phone"], mine()["phone_verified"], len(texts)) == (MINE, True, n)
    assert call(CFI, "PUT", MY, {"phone": OTHER}).json()["phone_verified"] is True


def test_the_newest_proof_wins(texts, outbox):
    fleet()
    join()
    verify(texts)
    third = new_user("third@example.com")
    db.get(api.User, third).license_id = db.get(api.User, OWNER).license_id
    db.commit()
    call(third, "PUT", MY, {"phone": MINE, "sms_on": True})
    later(minutes=2)
    assert ask(who=third).status_code == 200             # typing it, or asking for a code, takes nothing
    assert mine()["phone_verified"] is True
    assert main._sms_sender(MINE, db).person.id == CFI
    assert answer(code_in(texts), who=third).status_code == 200
    assert mine()["phone_verified"] is False
    assert main._sms_sender(MINE, db).person.id == third
    fire()
    assert outbox == [] and statuses() == [("sms", "unverified", "other")]


# ── who may ──────────────────────────────────────────────────────────────────

def test_a_member_verifies_their_own_number_and_not_the_shared_one(texts):
    join()
    call(OWNER, "POST", SHARED, {"type": "sms", "config": {"to_phone": MINE}, "enabled": True})
    assert ask(at=SHARED).status_code == 403
    ask(who=OWNER, at=SHARED)
    assert answer(code_in(texts), at=SHARED).status_code == 403
    later(minutes=2)
    verify(texts)                                        # the same number, as their own
    assert channel()["verified"] is False
    seen = next(i for i in call(CFI, "GET", SHARED).json())
    assert seen["config"] == {} and seen["verified"] is False


def test_an_admin_can_use_one_number_for_both(texts):
    join("admin")
    verify(texts)
    assert ask(at=SHARED).json()["verified"] is True     # proved it already
    assert len(texts) == 1
    assert channel()["config"] == {"to_phone": MINE} and channel()["verified"] is True
    assert mine()["phone_verified"] is True


def test_proof_belongs_to_the_account_it_was_made_for(texts):
    join()
    verify(texts, who=OWNER, at=SHARED)
    third = new_user("third@example.com")
    db.get(api.User, third).license_id = db.get(api.User, OWNER).license_id
    db.commit()
    made = call(third, "POST", SHARED, {"type": "sms", "config": {"to_phone": MINE}, "enabled": True}).json()
    assert made["verified"] is False
    assert call(third, "POST", f"{SHARED}/{made['id']}/test").status_code == 409


# ── texting back ─────────────────────────────────────────────────────────────

def test_commands_need_a_verified_number(texts, outbox, monkeypatch):
    fleet()
    join()
    call(CFI, "PUT", MY, {"phone": MINE, "sms_on": True})
    call(OWNER, "POST", SHARED, {"type": "sms", "config": {"to_phone": OTHER}, "enabled": True})
    for phone in (MINE, OTHER):
        for word in ("STATUS", "ACK", "CLAIM N100FP", "DUTY ON", "WHOSON", "HELP"):
            assert "not linked" in webhook(monkeypatch, phone, word), (phone, word)
    assert call(OWNER, "GET", "/api/org/claims").json()["claims"] == []
    verify(texts)
    verify(texts, who=OWNER, phone=OTHER, at=SHARED)
    assert "claimed N100FP" in webhook(monkeypatch, MINE, "CLAIM N100FP")
    assert "shared number" in webhook(monkeypatch, OTHER, "CLAIM N101FP")


def test_stop_works_for_any_number_until_start(texts, outbox, monkeypatch):
    fleet()
    join()
    verify(texts)
    call(OWNER, "POST", SHARED, {"type": "sms", "config": {"to_phone": OTHER}, "enabled": True})   # never verified
    for phone in (MINE, OTHER, "+19405550000"):          # the last is nobody's
        assert "<Message>" not in webhook(monkeypatch, phone, "Stop")
        webhook(monkeypatch, phone, "STOP")
    assert member_row().sms_on is False and channel()["enabled"] is False
    assert mine()["phone_verified"] is False
    later(minutes=2)
    monkeypatch.setenv("TWILIO_PHONE_NUMBER", "+18005550100")
    n = len(texts)
    for who, phone, at in ((CFI, MINE, MY), (OWNER, OTHER, SHARED), (OWNER, "+19405550000", MY)):
        r = ask(who, phone, at)
        assert r.status_code == 409 and "START" in r.json()["detail"] and "+18005550100" in r.json()["detail"]
    # Switching it back on in the app changes nothing.
    call(CFI, "PUT", MY, {"sms_on": True})
    fire()
    assert outbox == [] and len(texts) == n
    assert "<Message>" not in webhook(monkeypatch, MINE, "start")
    assert mine()["phone_verified"] is False
    verify(texts)
    assert mine()["phone_verified"] is True


def test_stop_ends_a_code_that_is_on_its_way(texts, monkeypatch):
    join()
    ask()
    webhook(monkeypatch, MINE, "STOP")
    assert answer(code_in(texts)).status_code == 400


def test_a_stop_only_twilio_knows_about(texts, monkeypatch):
    join()
    twilio_says(21610)
    r = ask()
    assert r.status_code == 409 and "START" in r.json()["detail"]
    later(minutes=2)
    twilio_says(None)
    assert ask().status_code == 409 and len(texts) == 1
    webhook(monkeypatch, MINE, "START")
    assert ask().status_code == 200


def test_stop_is_not_forgotten_with_the_account(texts, monkeypatch):
    join()
    verify(texts)
    webhook(monkeypatch, MINE, "STOP")
    orgs.forget_user(db, db.get(api.User, CFI))
    db.commit()
    later(days=30)
    assert ask(who=OWNER).status_code == 409


# ── people going ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("how", ["leave", "remove", "member deleted", "owner deleted"])
def test_the_proof_goes_with_the_person(texts, how):
    join()
    verify(texts)
    if how == "leave":
        assert call(CFI, "POST", "/api/org/leave").status_code == 200
    elif how == "remove":
        assert call(OWNER, "DELETE", f"/api/org/members/{member_row().id}").status_code == 200
    else:
        orgs.forget_user(db, db.get(api.User, OWNER if how == "owner deleted" else CFI))
        db.commit()
    assert db.query(PhoneVerification).count() == 0
    assert main._sms_sender(MINE, db) is None


def test_the_shared_channel_outlives_the_admin_who_proved_it(texts):
    join("admin")
    verify(texts, at=SHARED)
    call(OWNER, "DELETE", f"/api/org/members/{member_row().id}")
    assert channel()["verified"] is True
    # The owner did not prove it, so can't have it as their own without a code.
    later(minutes=2)
    assert ask(who=OWNER).json()["verified"] is False
    # And whoever has that phone can take it back.
    later(minutes=2)
    db.get(api.User, CFI).license_id = db.get(api.User, OWNER).license_id
    db.commit()
    verify(texts)
    assert channel()["verified"] is False


def test_deleting_the_account_takes_its_shared_number(texts):
    verify(texts, who=OWNER, at=SHARED)
    r = api.client.request("DELETE", "/api/internal/user", headers={"x-internal-secret": main.WEBHOOK_INTERNAL_SECRET},
                           json={"email": "pilot@example.com"})
    assert r.status_code == 200
    assert db.query(PhoneVerification).count() == 0


# ── Twilio ───────────────────────────────────────────────────────────────────

class FakeTwilio:
    status, body, asked = 201, "{}", []

    def __init__(self, *a, **k):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    def post(self, url, auth=None, data=None):
        FakeTwilio.asked.append(data)
        return self

    async def text(self):
        return self.body


def test_twilios_answers_are_read_and_never_logged(monkeypatch, capsys):
    monkeypatch.undo()                                   # the real send_text, with the web client replaced
    for name in ("TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN", "TWILIO_PHONE_NUMBER"):
        monkeypatch.setenv(name, "x")
    monkeypatch.setattr(phone_verify.aiohttp, "ClientSession", FakeTwilio)
    monkeypatch.setattr(phone_verify.aiohttp, "BasicAuth", lambda *a: None)
    send = lambda: asyncio.run(phone_verify.send_text(MINE, "Your code is 123456"))  # noqa: E731
    assert send() is None
    assert FakeTwilio.asked[-1]["To"] == MINE
    monkeypatch.setattr(FakeTwilio, "status", 400)
    monkeypatch.setattr(FakeTwilio, "body", '{"code": 21610, "message": "blocked: %s"}' % MINE)
    assert send() == 21610
    assert asyncio.run(main.tracker.send_sms({"to_phone": MINE}, "hello")) is False
    monkeypatch.setattr(FakeTwilio, "body", f"<html>{MINE}")
    assert send() == 0
    monkeypatch.delenv("TWILIO_AUTH_TOKEN")
    assert send() == 0
    out = "".join(capsys.readouterr())
    assert "21610" in out and MINE not in out and "123456" not in out


def test_nobody_signed_out_can_ask(texts):
    for path in (f"{MY}/phone/code", f"{MY}/phone/verify", f"{SHARED}/phone/code", f"{SHARED}/phone/verify"):
        assert api.client.post(path, json={"phone": MINE, "code": "123456"}).status_code in (401, 403)
    assert texts == [] and db.query(OrgMember).count() == 0
