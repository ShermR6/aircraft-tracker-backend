"""Quiet hours: whose clock they follow, when they start and end, and that
nothing but new times moves them."""
import asyncio
from datetime import datetime

import pytest

import test_api_integration as api  # first: it stands in for the database
import quiet_hours
import test_gs_and_adsb_together as flying
from models import AirportConfig
from test_api_integration import _fresh_db  # noqa: F401  (autouse: clean database per test)

client, db, main = api.client, api._shared, api.main
CHICAGO, PACIFIC, INDIA = "America/Chicago", "America/Los_Angeles", "Asia/Kolkata"
KLAX = {"airport_code": "KLAX", "latitude": "33.9425", "longitude": "-118.408", "elevation_ft_msl": 125}


def quiet_at(stamp, zone=CHICAGO, start="23:00", end="06:00", enabled=True):
    return quiet_hours.is_quiet({"enabled": enabled, "start": start, "end": end}, zone, datetime.fromisoformat(stamp))


def save(**body):
    res = client.post("/api/airport/config", json=body)
    assert res.status_code == 200, res.text


def home(**body):
    save(**dict(api.AIRPORT, **body))


def night(zone=None, start="23:00", end="06:00", **body):
    if zone:
        body["quiet_hours_timezone"] = zone
    save(quiet_hours_enabled=True, quiet_hours_start=start, quiet_hours_end=end, **body)


def shown():
    c = client.get("/api/airport/config").json()
    return c["quiet_hours_start"], c["quiet_hours_end"], c["quiet_hours_timezone"]


def stored():
    db.expire_all()
    return db.query(AirportConfig).filter(AirportConfig.user_id == api.USER_ID).first().timezone


# ── the rules ────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("stamp, quiet", [
    ("2026-01-15T04:59:59", False), ("2026-01-15T05:00:00", True),       # January: UTC-6
    ("2026-01-15T11:59:59", True), ("2026-01-15T12:00:00", False),
    ("2026-07-15T03:59:59", False), ("2026-07-15T04:00:00", True),       # July: UTC-5
    ("2026-07-15T10:59:59", True), ("2026-07-15T11:00:00", False),
    ("2026-07-15T23:30:00", False),                                      # 23:30 UTC is a Chicago afternoon
])
def test_a_chicago_night_is_a_chicago_night_all_year(stamp, quiet):
    assert quiet_at(stamp) is quiet


@pytest.mark.parametrize("stamp, quiet", [
    ("2026-03-08T04:59:00", False), ("2026-03-08T05:00:00", True),       # clocks go forward: 6 hours long
    ("2026-03-08T10:59:59", True), ("2026-03-08T11:00:00", False),
    ("2026-11-01T03:59:00", False), ("2026-11-01T04:00:00", True),       # clocks go back: 8 hours long
    ("2026-11-01T11:59:59", True), ("2026-11-01T12:00:00", False),
])
def test_the_nights_the_clocks_change(stamp, quiet):
    assert quiet_at(stamp) is quiet


def test_an_end_the_clocks_skip_still_ends():
    # 02:30 does not happen on 8 March: 01:59 is followed by 03:00.
    assert quiet_at("2026-03-08T07:59:59", start="22:00", end="02:30")
    assert not quiet_at("2026-03-08T08:00:00", start="22:00", end="02:30")


def test_a_stretch_within_one_day_and_a_half_hour_zone():
    assert quiet_at("2026-01-15T06:30:00", INDIA, "12:00", "13:00")       # 12:00 in India
    assert not quiet_at("2026-01-15T07:30:00", INDIA, "12:00", "13:00")   # 13:00
    assert not quiet_at("2026-01-15T06:29:00", INDIA, "12:00", "13:00")


def test_the_same_start_and_end_holds_nothing():
    assert not any(quiet_at(f"2026-01-15T{h:02d}:00:00", "UTC", "06:00", "06:00") for h in range(24))


@pytest.mark.parametrize("bad", [None, "", "25:00", "late"])
def test_times_that_make_no_sense_hold_nothing(bad):
    assert not quiet_at("2026-01-15T05:30:00", start=bad)
    assert not quiet_at("2026-01-15T05:30:00", end=bad)
    assert not quiet_at("2026-01-15T05:30:00", enabled=None)


def test_whose_zone():
    kdto = ("33.2007", "-97.198")
    assert quiet_hours.zone_of(PACIFIC, *kdto) == PACIFIC
    assert quiet_hours.zone_of(None, *kdto) == CHICAGO
    assert quiet_hours.zone_of("Mars/Olympus", *kdto) == CHICAGO
    assert quiet_hours.zone_of(None, "0.0", "-140.0") == "UTC"            # nothing near
    assert quiet_hours.zone_of(None, "None", None) == "UTC"
    assert quiet_hours.known(["UTC"]) is None and quiet_hours.known("UTC") == "UTC"


# ── saved and read back ──────────────────────────────────────────────────────

def test_saved_in_the_zone_of_the_person_and_read_back():
    home()
    assert shown() == ("23:00", "06:00", CHICAGO) and stored() is None
    night(PACIFIC, "21:00", "04:00")
    assert shown() == ("21:00", "04:00", PACIFIC) and stored() == PACIFIC
    assert client.get("/api/airport/config").json()["airport_timezone"] == CHICAGO


@pytest.mark.parametrize("zone", ["Mars/Olympus", "", 7, None])
def test_a_zone_that_is_not_one_means_the_airports(zone):
    home()
    night(PACIFIC, "21:00", "04:00")
    save(quiet_hours_start="22:00", quiet_hours_end="05:00", quiet_hours_timezone=zone)
    assert shown() == ("22:00", "05:00", CHICAGO)


def test_new_times_with_no_zone_are_the_airports():
    home()
    night(PACIFIC, "21:00", "04:00")
    night(None, "22:00", "05:00")
    assert shown() == ("22:00", "05:00", CHICAGO)


def test_the_first_save_can_bring_everything():
    home(quiet_hours_enabled=True, quiet_hours_start="21:00", quiet_hours_end="04:00", quiet_hours_timezone=PACIFIC)
    assert shown() == ("21:00", "04:00", PACIFIC)


def test_other_settings_leave_quiet_hours_alone():
    home()
    night(PACIFIC, "21:00", "04:00")
    save(alert_distances_nm=[8, 3])
    save(away_field_alerts=True)
    save(quiet_hours_enabled=False)
    save(quiet_hours_enabled=True)
    save(quiet_hours_start="21:00", quiet_hours_end="04:00")              # the same again
    save(quiet_hours_start="20:00")                                       # one of the two: same zone
    save(quiet_hours_timezone=INDIA)                                      # a zone and no times
    home()
    assert shown() == ("20:00", "04:00", PACIFIC)


def test_moving_the_home_airport_keeps_the_same_stretch():
    home()
    night()                                                               # the airport's local time
    assert stored() is None
    save(**KLAX)
    assert shown() == ("23:00", "06:00", CHICAGO)
    home()                                                                # and back
    assert shown() == ("23:00", "06:00", CHICAGO)


def test_moving_with_quiet_hours_off_follows_the_airport():
    home()
    save(**KLAX)
    assert shown() == ("23:00", "06:00", PACIFIC) and stored() is None


@pytest.mark.parametrize("zone", [None, INDIA])
def test_switching_between_saved_locations_keeps_the_same_stretch(zone):
    home()
    night(zone)
    ids = [client.post("/api/locations", json=dict(loc, name=loc["airport_code"])).json()["id"]
           for loc in (KLAX, dict(KLAX, airport_code="KDTO", latitude="33.2007", longitude="-97.198"))]
    for i in ids:
        assert client.post(f"/api/locations/{i}/activate").status_code == 200
        assert shown() == ("23:00", "06:00", zone or CHICAGO)


# ── alerts ───────────────────────────────────────────────────────────────────

def fly(monkeypatch, utc):
    """The real tracker cycle, from 12 miles out to 9, at `utc`."""
    sent = flying._setup(monkeypatch, rings=(10, 2))
    monkeypatch.setattr(quiet_hours, "_utcnow", lambda: datetime.fromisoformat(utc))
    for nm in (12, 9):
        flying.adsb_at(nm)
        flying.cycle(after=60)
    return sent


@pytest.mark.parametrize("utc, sends", [
    ("2026-01-15T05:30:00", False),      # 23:30 in Chicago
    ("2026-01-15T11:59:00", False),      # 05:59
    ("2026-01-15T12:00:00", True),       # 06:00
    ("2026-01-15T23:30:00", True),       # 17:30: 23:30 only in UTC, which used to hold it
    ("2026-07-15T04:30:00", False),      # 23:30 in summer
    ("2026-07-15T11:00:00", True),       # 06:00 in summer
])
def test_alerts_are_held_inside_and_sent_outside(monkeypatch, utc, sends):
    home()
    night()
    assert fly(monkeypatch, utc) == (["10nm"] if sends else [])


def test_alerts_follow_the_zone_it_was_saved_in(monkeypatch):
    home()
    night(PACIFIC)                       # 07:00 to 14:00 UTC in January
    assert fly(monkeypatch, "2026-01-15T06:30:00") == ["10nm"]


def test_alerts_are_held_in_the_zone_it_was_saved_in(monkeypatch):
    home()
    night(PACIFIC)
    assert fly(monkeypatch, "2026-01-15T13:30:00") == []


def test_a_landing_below_coverage_is_held_too(monkeypatch):
    home()
    night()
    sent = flying._setup(monkeypatch, rings=(10, 2))
    lost = [{"type": "landing", "tail": flying.TAIL, "airport": "KDTO"}]
    monkeypatch.setattr(main.tracker.user_trackers[flying.UID], "landed_unheard", lambda *a: list(lost))
    monkeypatch.setattr(main.tracker, "_drop_recent_repeats", lambda user_id, n: n)
    monkeypatch.setattr(quiet_hours, "_utcnow", lambda: datetime(2026, 1, 15, 5, 30))
    flying.cycle()
    assert sent == []
    monkeypatch.setattr(quiet_hours, "_utcnow", lambda: datetime(2026, 1, 15, 12, 0))
    flying.cycle()
    assert sent == ["landing"]


def test_the_time_in_a_message_is_the_airports(monkeypatch):
    home()
    db.add(api.Aircraft(user_id=api.USER_ID, tail_number="N1", icao24="abc123"))
    db.commit()
    api._integration("discord")
    client.post("/api/settings/alerts", json={"alert_type": "landing", "enabled": True, "message_template": "{tail} at {time}"})
    asyncio.run(main.tracker.update_user_aircraft(str(api.USER_ID), db))
    said = []

    async def send(integration, message):
        said.append(message)
        return True
    monkeypatch.setattr(main.tracker, "send_via_integration", send)
    # The tracker stamps with the server's own clock; say when that is in UTC.
    here = datetime(2026, 1, 15, 18, 5) + (datetime.fromtimestamp(1768500300) - datetime.utcfromtimestamp(1768500300))
    asyncio.run(main.tracker.send_notifications(str(api.USER_ID), [{"type": "landing", "tail": "N1", "time": here}]))
    assert said == ["N1 at 12:05"]
    assert quiet_hours.clock(here, None) == here.strftime("%H:%M")
