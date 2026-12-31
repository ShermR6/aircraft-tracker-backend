"""What the website's Stripe webhook does here: a plan starts, renews and ends,
in both the licence and what is tracked, however often and in whatever order
the calls arrive."""
import asyncio
from datetime import datetime, timedelta

import pytest

import phone_verify
import test_api_integration as api
from models import License
from test_api_integration import _fresh_db  # noqa: F401  (autouse: clean database per test)
from test_orgs import CFI, call, join, real_auth  # noqa: F401  (real sign-in checks)

main, client, db = api.main, api.client, api._shared
User, USER_ID = api.User, api.USER_ID
EMAIL = "pilot@example.com"
KEY = "FP-AAAA-BBBB-CCCC-DDDD"
SECRET = {"X-Webhook-Secret": main.WEBHOOK_INTERNAL_SECRET, "x-internal-secret": main.WEBHOOK_INTERNAL_SECRET}


@pytest.fixture(autouse=True)
def an_account_set_up_and_without_a_plan(real_auth):  # noqa: F811
    assert call(USER_ID, "POST", "/api/airport/config", api.AIRPORT).status_code == 200
    assert call(USER_ID, "POST", "/api/aircraft", {"tail_number": "N1FP", "icao24": "a00001"}).status_code == 200
    api._drop_plan()
    main.tracker.user_trackers.clear()
    main.forget_entitlement()


def buy(key=KEY, email=EMAIL):
    return client.post("/api/licenses/provision", headers=SECRET, json={
        "license_key": key, "tier": "org", "email": email, "stripe_subscription_id": f"sub_{key[-4:]}"})


def renew(until, key=KEY):
    return client.post("/api/licenses/renew", headers=SECRET, json={"license_key": key, "expires_at": until.isoformat() + "Z"})


def end(key=KEY):
    return client.post(f"/api/licenses/{key}/expire", headers=SECRET)


def user():
    db.expire_all()
    return db.get(User, USER_ID)


def lic(key=KEY):
    db.expire_all()
    return db.query(License).filter(License.license_key == key).one()


def tier():
    return main.get_user_tier(user(), db)


def tracked():
    return str(USER_ID) in main.tracker.user_trackers


def test_only_the_website_may_call_these():
    for method, path in (("POST", "/api/licenses/provision"), ("POST", "/api/licenses/renew"),
                         ("POST", f"/api/licenses/{KEY}/expire"), ("POST", "/api/internal/membership")):
        body = {"license_key": KEY, "tier": "org", "email": EMAIL}
        assert client.request(method, path, json=body).status_code == 403, path


def test_buying_starts_the_plan_and_the_tracking_without_opening_the_app():
    assert buy().status_code == 200
    assert tier() == "org" and tracked()
    row = lic()
    assert (row.status, row.expires_at, row.stripe_subscription_id) == ("active", None, "sub_DDDD")


def test_what_the_app_remembered_from_before_paying_does_not_take_the_plan_away():
    """"free" was looked up seconds before the payment and is kept for a minute."""
    main._entitlement_cache[EMAIL] = (__import__("time").monotonic(), {"tier": "free", "license_key": None})
    buy()
    assert EMAIL not in main._entitlement_cache


def test_the_same_purchase_twice_is_one_plan():
    buy()
    before = main.tracker.user_trackers[str(USER_ID)]
    assert buy().json()["message"] == "License already exists"
    assert db.query(License).filter(License.license_key == KEY).count() == 1
    assert main.tracker.user_trackers[str(USER_ID)] is before      # it still knows which alerts went out


def test_a_repeat_finishes_a_purchase_that_was_left_half_done():
    db.add(License(license_key=KEY, tier="org", status="inactive", activations_max=-1))
    db.commit()
    assert tier() == "free"
    buy()
    assert tier() == "org" and tracked() and lic().stripe_subscription_id == "sub_DDDD"


def test_a_buyer_the_backend_has_never_seen():
    buy(email="New@Example.com ")
    assert db.query(User).filter(User.email == "new@example.com").one().license_id == lic().id


def test_renewing_moves_the_date_forward_only():
    buy()
    later, earlier = datetime(2030, 3, 1), datetime(2030, 2, 1)
    assert renew(later).status_code == 200 and lic().expires_at == later
    renew(later)
    renew(earlier)
    assert lic().expires_at == later


def test_a_payment_that_arrives_after_the_plan_lapsed_starts_the_alerts_again():
    buy()
    lic().expires_at = datetime.utcnow() - timedelta(days=5)
    db.commit()
    assert tier() == "free"
    main.tracker.user_trackers.clear()
    renew(datetime.utcnow() + timedelta(days=25))
    assert tier() == "org" and tracked()


def test_lapsed_dropped_and_then_paid():
    """The app was opened while the plan was lapsed, so the account had been
    taken off it. The webhook sends the purchase again before the renewal."""
    buy()
    lic().expires_at = datetime.utcnow() - timedelta(days=5)
    db.commit()
    asyncio.run(main.refresh_entitlement(db, user(), {"tier": "free", "license_key": None}))
    assert user().license_id is None
    buy()
    renew(datetime.utcnow() + timedelta(days=25))
    assert tier() == "org" and tracked()


def test_cancelled_at_period_end_runs_until_then():
    buy()
    renew(datetime.utcnow() + timedelta(days=12))
    assert tier() == "org" and tracked()


def test_the_end_of_the_plan_stops_everything_at_once_and_keeps_the_setup(monkeypatch):
    buy()
    renew(datetime.utcnow() + timedelta(days=1))
    assert end().status_code == 200
    assert tier() == "free" and not tracked() and lic().status == "expired"
    # The account opens as a preview, not as an error, with its aircraft there.
    assert call(USER_ID, "GET", "/api/user/me").json()["license_tier"] == "free"
    assert [a["tail_number"] for a in call(USER_ID, "GET", "/api/aircraft").json()] == ["N1FP"]
    assert call(USER_ID, "POST", "/api/aircraft", {"tail_number": "N2FP", "icao24": "a00002"}).status_code == 402

    sent = []

    async def fake_send(integration, message):
        sent.append(integration.type)
        return True
    monkeypatch.setattr(main.tracker, "send_via_integration", fake_send)
    api._integration("sms")
    note = {"type": "10nm", "tail": "N1FP", "distance": 10.2, "altitude": 2500, "eta": 6, "speed": 95, "time": datetime.now()}
    asyncio.run(main.tracker.send_notifications(str(USER_ID), [note]))
    assert sent == []


def test_nothing_that_arrives_late_brings_an_ended_plan_back():
    buy()
    end()
    ended_at = lic().expires_at
    renew(datetime.utcnow() + timedelta(days=30))
    buy()
    end()
    assert tier() == "free" and not tracked()
    assert lic().status == "expired" and lic().expires_at == ended_at


def test_a_ground_station_paid_for_separately_outlives_the_plan():
    buy()
    end()
    assert user().ground_station_enabled is True


def test_subscribing_again_picks_up_where_it_left_off():
    buy()
    end()
    again = "FP-EEEE-FFFF-GGGG-HHHH"
    buy(again)
    assert tier() == "org" and tracked()
    # The end of the old one, delivered once more, is not the end of the new one.
    end()
    assert tier() == "org" and tracked()


def test_the_members_lose_and_regain_access_with_the_owner():
    buy()
    join()
    assert call(CFI, "GET", "/api/user/me").json()["license_tier"] == "org"
    end()
    assert call(CFI, "GET", "/api/user/me").json()["license_tier"] == "free"
    buy("FP-EEEE-FFFF-GGGG-HHHH")
    me = call(CFI, "GET", "/api/user/me").json()
    assert me["license_tier"] == "org" and me["org_role"] == "member"


def test_a_receiver_that_feeds_keeps_the_free_plan_when_the_paid_one_ends():
    today = datetime.utcnow().date()
    user().gs_feed = {"since": today.isoformat(), "days": {today.isoformat(): 5}, "last": None}
    db.commit()
    buy()
    end()
    assert tier() == "feeder" and tracked()
    buy("FP-EEEE-FFFF-GGGG-HHHH")
    assert tier() == "org"


def test_who_is_in_somebody_elses_organization():
    def member_of(email):
        return client.post("/api/internal/membership", headers=SECRET, json={"email": email}).json()["member_of"]
    buy()
    assert member_of("other@example.com") is None
    join()
    assert member_of("OTHER@example.com") == "pilot"
    assert member_of(EMAIL) is None and member_of("nobody@example.com") is None


@pytest.mark.parametrize("flag", [True, False])
def test_an_ended_pro_plan_leaves_nothing_a_customer_can_use_through_the_receiver(monkeypatch, flag):
    """Pro used to switch ground_station_enabled on by itself, and nothing says
    whether it was that, the paid add-on or a grant by hand. So it is left
    alone when the plan ends. That is only safe while the flag on its own gives
    no alerts, no positions and no tracking: this is what holds it to that."""
    client.post("/api/licenses/provision", headers=SECRET, json={"license_key": KEY, "tier": "pro", "email": EMAIL})
    user().ground_station_enabled = flag
    db.commit()
    api._integration("discord")
    db.add(main.Integration(user_id=USER_ID, type="sms", config={"to_phone": "+19405551234"}, enabled=True))
    phone_verify._prove(db, USER_ID, USER_ID, "+19405551234", True, datetime.utcnow())
    db.commit()
    fix = {"a00001": {"lat": 33.2, "lon": -97.2, "altitude": 1500, "speed": 80, "heading": 180, "on_ground": False}}

    sent = []

    async def fake_send(integration, message):
        sent.append(integration.type)
        return True
    monkeypatch.setattr(main.tracker, "send_via_integration", fake_send)

    def receiver_reports():
        call(USER_ID, "POST", "/api/ground/positions", {"positions": fix})
        return call(USER_ID, "POST", "/api/ground/ingest", {"type": "landing", "tail": "N1FP"})

    # While the plan runs, all of it works (so the checks below can fail).
    assert receiver_reports().json()["alerts_sent"] == 2 and sorted(sent) == ["discord", "sms"]
    assert [a["tail_number"] for a in call(USER_ID, "GET", "/api/aircraft/live").json()] == ["N1FP"]

    sent.clear()
    end()
    res = receiver_reports()
    assert (res.status_code == 403) if not flag else (res.json()["alerts_sent"] == 0)
    assert sent == [] and not tracked()
    assert call(USER_ID, "GET", "/api/aircraft/live").json() == []
    assert call(USER_ID, "POST", "/api/aircraft", {"tail_number": "N2FP", "icao24": "a00002"}).status_code == 402
