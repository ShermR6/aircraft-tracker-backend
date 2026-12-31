"""Who gets an emergency squawk alert, on which channels, and what it says there."""
import asyncio
from datetime import datetime

import pytest

import alert_rules
import plans
import squawk
import test_orgs as o
from test_api_integration import _fresh_db  # noqa: F401  (autouse: clean database per test)
from test_orgs import outbox, real_auth  # noqa: F401

db, main, api = o.db, o.main, o.api


def emergency(code="7700", tail="N100FP"):
    note = {"type": "emergency", "tail": tail, "icao24": "a00000", "code": code, "time": datetime.now(), "distance": 12.2, "bearing": 315.0,
            "altitude": 3420.0, "speed": 95, "on_ground": False, "old": False}
    asyncio.run(main.tracker.send_notifications(str(o.OWNER), [note]))


def test_everyone_but_those_who_said_no(outbox):  # noqa: F811
    ids = o.fleet()
    o.join()
    o.prefs(o.OWNER, email_on=True)
    o.prefs(email_on=True)
    assert o.call(o.OWNER, "PUT", "/api/org", {"duty_only": True}).status_code == 200
    o.fire()
    assert outbox == []                                          # nobody is on duty
    emergency()
    assert sorted(outbox) == [("email", "other@example.com"), ("email", "pilot@example.com")]
    for no in ({"muted": True}, {"off_types": ["emergency"]}, {"aircraft_ids": [ids[1]]}):
        outbox.clear()
        assert o.prefs(**{"muted": False, "off_types": [], "aircraft_ids": None, **no}).status_code == 200
        emergency()
        assert outbox == [("email", "pilot@example.com")]
    assert o.call(o.CFI, "GET", "/api/org/my-alerts").status_code == 200


def test_off_duty_still_misses_ordinary_alerts(outbox):  # noqa: F811
    o.fleet()
    o.join()
    o.prefs(email_on=True)
    o.prefs(o.OWNER, email_on=True)
    o.call(o.CFI, "PUT", "/api/org/my-duty", {"on": True})
    o.call(o.OWNER, "PUT", "/api/org", {"duty_only": True})
    o.fire()
    assert outbox == [("email", "other@example.com")]


def test_routing_off_and_routing_from_before(outbox):  # noqa: F811
    o.fleet()
    one = str(api._integration("discord"))
    two = str(api._integration("slack"))
    everything_else = {"10nm": [one, two], "landing": [one, two], "takeoff": [one, two]}
    assert o.call(o.OWNER, "PUT", "/api/settings/routing", {"routing": everything_else}).status_code == 200
    emergency()
    assert sorted(k for k, _ in outbox) == ["discord", "slack"]
    outbox.clear()
    r = o.call(o.OWNER, "PUT", "/api/settings/routing", {"routing": {**everything_else, "emergency": [one]}})
    assert r.json()["routing"]["emergency"] == [one]
    emergency()
    assert [k for k, _ in outbox] == ["slack"]


def test_texts_go_out_beyond_the_monthly_allowance(outbox, monkeypatch):  # noqa: F811
    monkeypatch.setattr(plans, "SMS_ORG_MONTHLY_LIMIT", 0)
    o.fleet()
    o.join()
    o.call(o.OWNER, "POST", "/api/integrations", {"type": "sms", "config": {"to_phone": "+19405551234"}, "enabled": True})
    o.prove(o.OWNER, "+19405551234", shared=True)
    o.prefs(sms_on=True, phone="+19405550002")
    o.fire()
    assert outbox == []
    emergency()
    assert sorted(outbox) == [("sms", "+19405550002"), ("sms", "+19405551234")]


def test_only_an_email_carries_the_notice(monkeypatch):
    o.fleet()
    sent = {}

    async def one(integration, message):
        sent[integration.type] = message
        return True

    async def many(addresses, message):
        if addresses:
            sent["member"] = message
        return True
    monkeypatch.setattr(main.tracker, "send_via_integration", one)
    monkeypatch.setattr(main.tracker, "send_email_to_each", many)
    for kind, config in (("discord", {"webhook_url": "https://discord.com/api/webhooks/1/x"}), ("email", {"to_email": "desk@example.com"})):
        db.add(main.Integration(user_id=o.OWNER, type=kind, config=config, enabled=True))
    db.commit()
    o.prefs(o.OWNER, email_on=True)
    emergency("7500")
    assert sent["discord"] == "**N100FP** is squawking 7500 (unlawful interference).\n12 nm NW of KDTO at 3,400 ft."
    assert sent["email"] == sent["member"] == sent["discord"] + "\n\n" + squawk.EMAIL_NOTICE
    assert all(r.message == sent["discord"] for r in db.query(api.NotificationLog).all())


def test_own_wording_and_the_settings_that_take_the_type(outbox):  # noqa: F811
    o.fleet()
    body = {"alert_type": "emergency", "enabled": True, "message_template": "{tail}: {code}, {where} {altitude}ft {speed}kt {distance}"}
    assert o.call(o.OWNER, "POST", "/api/settings/alerts", body).status_code == 200
    note = {"type": "emergency", "tail": "N1", "code": "7600", "time": datetime.now()}
    assert main.tracker.format_message(body["message_template"], note) == "N1: 7600, Its position is not known. unknownft unknownkt unknown"
    for bad in ("{nope}", "{", "{tail.x}", "{0}", "{altitude:.0f}"):
        assert main.tracker.format_message(bad, dict(note)).startswith("**N1** is squawking 7600 (radio failure).")
    # Saving the rings keeps it.
    assert o.call(o.OWNER, "POST", "/api/airport/config", {**api.AIRPORT, "alert_distances_nm": [5]}).status_code == 200
    assert [s["alert_type"] for s in o.call(o.OWNER, "GET", "/api/settings/alerts").json()] == ["emergency"]
    assert alert_rules.normalize_alert_type("emergency") == "emergency"
    emergency()
    assert o.call(o.OWNER, "GET", "/api/notifications/logs?alert_type=emergency").json()["total"] == 0      # nobody to send it to


@pytest.mark.parametrize("bearing, word", [(0, "N"), (44, "NE"), (180, "S"), (292, "W"), (315, "NW"), (359, "N")])
def test_the_direction_from_the_field(bearing, word):
    assert squawk.where({"distance": 3.6, "bearing": bearing}) == f"4 nm {word} of your airport."
