"""The account's Ground Station and adsb.lol working together so an alert is
not missed: the receiver's positions are used for alerts when fresh, adsb.lol
covers the rest, rings re-arm properly, and nothing fires twice.

Drives the real tracker cycle (track_all_users) with a fake adsb.lol and the
throwaway database from test_api_integration.
"""
import asyncio
from dataclasses import replace
from datetime import datetime, timedelta

import test_api_integration as api
from test_api_integration import _fresh_db  # noqa: F401  (autouse: clean database per test)

import ground_state as _gs
import tracker as tracker_mod

main = api.main
client = api.client
db = api._shared
USER_ID = api.USER_ID
UID = str(USER_ID)
ICAO = "abc123"
TAIL = "N172AK"
LAT0, LON0 = 33.2007, -97.1980          # the test airport (KDTO)


# ── fakes ────────────────────────────────────────────────────────────────────

class _Resp:
    def __init__(self, status, body):
        self.status, self._body = status, body

    async def json(self):
        return self._body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


class _Session:
    """aiohttp.ClientSession stand-in answering with whatever ADSB holds."""
    def __init__(self, *a, **k):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    def get(self, url, timeout=None, headers=None):
        if ADSB["fail"]:
            return _Resp(503, {})
        return _Resp(200, {"ac": ADSB["ac"]})


ADSB = {"fail": False, "ac": []}


AIRPORTS = []


def _setup(monkeypatch, rings=(15, 10, 5, 2), corridor=None, away=False, away_airports=()):
    payload = dict(api.AIRPORT, alert_distances_nm=list(rings), away_field_alerts=away,
                   away_airports=list(away_airports))
    if corridor is not None:
        payload.update(approach_corridor_enabled=True, approach_runway_heading=corridor, approach_runway_headings=[corridor])
    assert client.post("/api/airport/config", json=payload).status_code == 200
    db.add(api.Aircraft(user_id=USER_ID, tail_number=TAIL, icao24=ICAO))
    db.commit()
    asyncio.run(main.tracker.update_user_aircraft(UID, db))

    ADSB.update(fail=False, ac=[])
    main.tracker._network_down_at = None
    _gs.ground_positions.pop(UID, None)
    _gs.ground_positions_at.pop(UID, None)
    monkeypatch.setattr(tracker_mod.aiohttp, "ClientSession", _Session)

    sent = []
    AIRPORTS.clear()

    async def fake_send(user_id, notifications):
        sent.extend(n["type"] for n in notifications)
        AIRPORTS.extend(n.get("airport") for n in notifications)
        # Log like the real sender does, so repeat checks can see it.
        for n in notifications:
            db.add(api.NotificationLog(user_id=USER_ID, aircraft_tail=n["tail"], alert_type=n["type"],
                                       message="x", integration_type="discord", status="sent", sent_at=datetime.utcnow()))
        db.commit()

    monkeypatch.setattr(main.tracker, "send_notifications", fake_send)
    return sent


def _north(nm):
    return LAT0 + nm / 60.0


def adsb_at(nm, alt=2500, gs=110, track=180):
    """adsb.lol sees the aircraft nm north of the field, heading south."""
    ADSB["ac"] = [{"hex": ICAO, "lat": _north(nm), "lon": LON0, "alt_baro": alt, "gs": gs, "track": track, "seen_pos": 1}]


def adsb_gone():
    ADSB["ac"] = []


def ground_at(nm, speed=90, on_ground=False, heading=180, age_s=2):
    """The account's own receiver hears the aircraft nm north of the field."""
    now = datetime.utcnow()
    _gs.ground_positions[UID] = {ICAO: {
        "lat": _north(nm), "lon": LON0, "altitude": 642 if on_ground else 1500,
        "speed": speed, "heading": heading, "on_ground": on_ground,
        "updated_at": (now - timedelta(seconds=age_s)).isoformat(),
    }}
    _gs.ground_positions_at[UID] = now - timedelta(seconds=age_s)


def ground_gone():
    _gs.ground_positions.pop(UID, None)
    _gs.ground_positions_at.pop(UID, None)


def last_heard(seconds_ago):
    """The aircraft's last position was heard this long ago."""
    state = main.tracker.user_trackers[UID].aircraft_state[ICAO]
    state["fix"] = replace(state["fix"], at=datetime.utcnow() - timedelta(seconds=seconds_ago))


def age(state, seconds):
    """What is known about an aircraft, as it stands `seconds` later."""
    for k in ("fix", "fix_before"):
        if state.get(k) is not None:
            state[k] = replace(state[k], at=state[k].at - timedelta(seconds=seconds))
    for k in ("inbound_since", "turned_at", "gone_since"):
        if k in state:
            state[k] -= seconds
    state["trend"] = [(t - seconds, h) for t, h in state.get("trend") or []]
    state["outside"] = {k: t - seconds for k, t in (state.get("outside") or {}).items()}


def cycle(after=0):
    """A tracker cycle, `after` seconds on from the last one. An aircraft is
    arriving only once it has headed in for 45 s."""
    if after:
        for state in main.tracker.user_trackers[UID].aircraft_state.values():
            age(state, after)
    asyncio.run(main.tracker.track_all_users())


def minutes_pass(n=10):
    """Age the per-alert cooldown, as a real return flight takes minutes."""
    ut = main.tracker.user_trackers[UID]
    ut.last_notifications = {k: v - timedelta(minutes=n) for k, v in ut.last_notifications.items()}


# ── the receiver fills the gaps ──────────────────────────────────────────────

def test_rings_below_public_coverage_come_from_the_receiver(monkeypatch):
    sent = _setup(monkeypatch)
    for nm in (18, 14, 9):            # adsb.lol has it out here
        adsb_at(nm); cycle(after=60)
    assert sent == ["15nm", "10nm"]
    adsb_gone()                        # dropped below public coverage
    for nm in (4.5, 1.5):
        ground_at(nm); cycle(after=60)
    assert sent == ["15nm", "10nm", "5nm", "2nm"]
    ground_at(0.2, speed=20, on_ground=True); cycle(after=60)
    assert sent[-1] == "landing"


def test_receiver_is_preferred_when_both_have_the_aircraft(monkeypatch):
    sent = _setup(monkeypatch, rings=(10, 2))
    adsb_at(12, alt=1500); ground_at(12); cycle(after=60)
    adsb_at(12, alt=1500)                        # adsb.lol is behind
    ground_at(1.5); cycle(after=60)            # the receiver has it on short final
    assert sent == ["10nm", "2nm"]


def test_adsb_failure_does_not_stop_the_receiver_or_fake_a_landing(monkeypatch):
    sent = _setup(monkeypatch, rings=(10, 2))
    adsb_at(12); cycle(after=60)
    adsb_at(3); cycle(after=60)                # last public sight 3 nm out, airborne
    ADSB["fail"] = True
    ground_gone()
    cycle(); cycle(); cycle()          # adsb.lol down: no "vanished near the field" landing
    assert "landing" not in sent
    ground_at(1.0); cycle(after=60)            # the receiver still covers it
    assert sent == ["10nm", "2nm"]


def test_stale_receiver_positions_are_ignored(monkeypatch):
    sent = _setup(monkeypatch, rings=(10, 2))
    adsb_at(12); cycle()
    adsb_at(11.5)
    ground_at(1.0, age_s=45); cycle()  # receiver data too old: adsb.lol is used
    assert sent == []


# ── re-arming ────────────────────────────────────────────────────────────────

def test_a_ring_re_arms_once_the_aircraft_is_well_outside_it(monkeypatch):
    sent = _setup(monkeypatch)
    for nm in (18, 14, 9, 4, 1.5):
        adsb_at(nm, alt=2500 if nm > 2 else 1500); cycle(after=60)
    assert sent == ["15nm", "10nm", "5nm", "2nm"]
    sent.clear()
    minutes_pass()
    minutes_pass(15)                     # a local flight out to 17 nm and back takes a while
    for nm in (6, 17, 9, 4, 1.5):
        adsb_at(nm, alt=2500 if nm > 2 else 1500); cycle(after=60)
    assert sent == ["10nm", "5nm", "2nm"]   # 15 nm re-arms only beyond 24 (1.6 x 15)


def test_an_extended_downwind_past_a_ring_does_not_repeat_it(monkeypatch):
    """N80896 on 28 Nov: crossed 5 nm at 11:46, sent out to ~8.6 nm for
    traffic, and "crossed 5 nm" again at 11:57."""
    sent = _setup(monkeypatch, rings=(10, 5, 2))
    for nm in (12, 9, 4.5):
        adsb_at(nm, alt=1800, gs=95); cycle(after=60)
    assert sent == ["10nm", "5nm"]
    minutes_pass(5)
    for nm in (6, 8.6):
        adsb_at(nm, alt=1800, gs=95, track=0); cycle(after=60)      # extended downwind, outbound
    minutes_pass(6)
    for nm in (7, 4.5, 1.5):
        adsb_at(nm, alt=1500, gs=85); cycle(after=60)               # back in for the runway
    assert sent == ["10nm", "5nm", "2nm"]


def test_a_ring_passed_long_ago_can_fire_again(monkeypatch):
    """The wait is a time window, so a missed takeoff never blocks the next
    arrival for good."""
    sent = _setup(monkeypatch, rings=(10, 5, 2))
    for nm in (12, 9, 4.5):
        adsb_at(nm); cycle(after=60)
    minutes_pass(25)
    for nm in (8.6, 4.5):
        adsb_at(nm); cycle(after=60)
    assert sent == ["10nm", "5nm", "5nm"]


def test_pattern_work_does_not_repeat_the_2_nm_alert(monkeypatch):
    sent = _setup(monkeypatch, rings=(10, 2))
    for nm in (12, 9, 1.5):
        adsb_at(nm); cycle()
    sent.clear()
    minutes_pass()
    for nm in (2.5, 3.5, 2.5, 1.5, 3.5, 1.0):   # circuits stay inside 4 nm
        adsb_at(nm); cycle()
    assert sent == []


def test_a_long_absence_re_arms_every_ring(monkeypatch):
    sent = _setup(monkeypatch, rings=(10, 2))
    for nm in (12, 9):
        adsb_at(nm); cycle(after=60)
    adsb_gone()
    state = main.tracker.user_trackers[UID].aircraft_state[ICAO]
    state["last_update"] = datetime.now() - timedelta(minutes=45)
    last_heard(45 * 60)
    state["last_distance"] = 12.0               # last seen outside, back after a long time
    minutes_pass(45)
    sent.clear()
    adsb_at(9); cycle(after=60)
    assert sent == []                            # just heard again: is it coming in?
    adsb_at(7.5); cycle(after=60)
    assert sent == ["10nm"]


# ── approach filter holds instead of dropping ────────────────────────────────

def test_approach_filter_fires_once_the_aircraft_lines_up(monkeypatch):
    sent = _setup(monkeypatch, rings=(10, 2), corridor=180)
    adsb_at(12, track=90); cycle(after=60)
    adsb_at(9.5, track=90); cycle(after=60)    # crossed 10 nm on a base leg: held
    assert sent == []
    adsb_at(8, track=178); cycle(after=60)     # turned final, still inside the ring
    assert sent == []                  # not for long enough yet
    adsb_at(6.5, track=178); cycle(after=60)
    assert sent == ["10nm"]


# ── state survives a settings save ───────────────────────────────────────────

def test_saving_settings_mid_approach_keeps_the_alert(monkeypatch):
    sent = _setup(monkeypatch, rings=(10, 2))
    adsb_at(12); cycle(after=60)
    asyncio.run(main.tracker.update_user_aircraft(UID, db))   # e.g. airport settings saved
    adsb_at(9); cycle(after=60)
    assert sent == ["10nm"]
    asyncio.run(main.tracker.update_user_aircraft(UID, db))
    adsb_at(8); cycle(after=60)
    assert sent == ["10nm"]                                     # and no second one


# ── landings: no early ones, no repeats ──────────────────────────────────────

def later(minutes):
    """Move time on: the in-memory cooldown and the alert log both age."""
    minutes_pass(minutes)
    for row in db.query(api.NotificationLog).all():
        row.sent_at = row.sent_at - timedelta(minutes=minutes)
    db.commit()


def lap(receiver_too=True):
    """One stop-and-go or touch-and-go as adsb.lol reports it (the transponder
    says "ground" on the runway), with the receiver hearing it as well."""
    adsb_at(0.4, alt="ground", gs=45)
    if receiver_too:
        ground_at(0.4, speed=55)          # the receiver alone would call this airborne
    cycle()
    adsb_at(0.8, alt=925, gs=80)
    if receiver_too:
        ground_at(0.8, speed=80)
    cycle()


def test_pattern_laps_report_every_landing_and_takeoff(monkeypatch):
    """Like the log of 14 Nov: laps 4 min 43 s apart, each one reported."""
    sent = _setup(monkeypatch, rings=(15, 10, 5, 2))
    adsb_at(1.5, alt=1500, gs=75); ground_at(1.5, speed=75); cycle()
    for _ in range(3):
        lap()
        later(4)
    assert sent.count("landing") == 3
    assert sent.count("takeoff") == 3


def test_laps_still_count_when_only_adsb_sees_them(monkeypatch):
    sent = _setup(monkeypatch, rings=(10, 2))
    adsb_at(1.5, alt=1500, gs=75); cycle()
    for _ in range(2):
        lap(receiver_too=False)
        later(4)
    assert sent.count("landing") == 2 and sent.count("takeoff") == 2


def test_receiver_decides_landing_when_adsb_has_lost_the_aircraft(monkeypatch):
    sent = _setup(monkeypatch, rings=(10, 2))
    adsb_at(3, alt=1200, gs=70); cycle()
    adsb_gone()                                         # below public coverage
    ground_at(0.3, speed=40, on_ground=True); cycle()   # receiver: on the runway
    assert sent.count("landing") == 1


def test_a_landing_already_logged_is_not_sent_again(monkeypatch):
    sent = _setup(monkeypatch, rings=(10, 2))
    db.add(api.NotificationLog(user_id=USER_ID, aircraft_tail=TAIL, alert_type="landing", message="x",
                               integration_type="discord", status="sent", sent_at=datetime.utcnow()))
    db.commit()
    ground_at(2, speed=70); cycle()
    ground_at(0.1, speed=15, on_ground=True); cycle()
    assert "landing" not in sent


# ── an aircraft lost from sight ──────────────────────────────────────────────

def test_lost_from_sight_at_pattern_height_is_not_a_landing(monkeypatch):
    """Like N7231Q on 14 Nov: "landed" between its 5 nm and 2 nm alerts."""
    sent = _setup(monkeypatch, rings=(15, 10, 5, 2))
    for nm in (18, 12, 4.5):
        adsb_at(nm, alt=1700, gs=95); cycle(after=60)
    assert sent == ["15nm", "10nm", "5nm"]
    adsb_gone()
    for _ in range(5):                 # a coverage gap 3-5 nm out, at pattern height
        cycle()
    assert "landing" not in sent
    adsb_at(1.5, alt=1400, gs=90); cycle(after=60)
    assert sent == ["15nm", "10nm", "5nm", "2nm"]


def test_lost_from_sight_on_short_final_is_a_landing(monkeypatch):
    sent = _setup(monkeypatch, rings=(10, 2))
    for nm in (12, 4, 1.2):
        adsb_at(nm, alt=1000 if nm < 2 else 2000, gs=75); cycle()   # 358 ft above the field at 1.2 nm
    adsb_gone()
    cycle(); cycle(); cycle()
    assert "landing" not in sent       # three quick polls is not enough: it is time, not polls
    last_heard(60)
    cycle()
    assert "landing" not in sent       # missing about 60 s
    last_heard(95)
    cycle()
    assert sent.count("landing") == 1  # missing 95 s: landed below coverage


def test_the_cycle_is_10_s_and_slows_as_aircraft_are_added(monkeypatch):
    import tracker as tm
    monkeypatch.setattr(tm, "FLYITALY_API_KEY", "k")
    trk = main.tracker
    saved = dict(trk.user_trackers)
    class _T:
        def __init__(self, n): self.aircraft_to_track = {f"a{i:05x}": "N" for i in range(n)}
    try:
        for n, want in [(1, 10), (50, 10), (51, 20), (100, 20), (101, 30), (150, 30)]:
            trk.user_trackers = {"x": _T(n)}
            assert trk.cycle_seconds() == want, n
        monkeypatch.setattr(tm, "FLYITALY_API_KEY", "")
        assert trk.cycle_seconds() == 30
    finally:
        trk.user_trackers = saved


# ── no alerts for departures or for working an area near a ring ─────────────

def test_turning_back_after_take_off_is_not_an_arrival(monkeypatch):
    """Like N73784 on 14 Nov: took off 16:48, "crossed 2 nm" at 16:50."""
    sent = _setup(monkeypatch)
    for nm in (18, 14, 9, 4, 1.5):
        adsb_at(nm); cycle()
    adsb_at(0.2, alt="ground", gs=10); cycle()            # landed
    minutes_pass(50)
    state = main.tracker.user_trackers[UID].aircraft_state[ICAO]
    state["last_update"] = datetime.now() - timedelta(minutes=50)   # parked out of sight
    adsb_at(0.2, alt="ground", gs=10); cycle()
    sent.clear()
    adsb_at(0.6, alt=1000, gs=67, track=0); cycle()       # took off, northbound
    adsb_at(3.5, alt=1800, gs=90, track=0); cycle()
    adsb_at(2.5, alt=1600, gs=90, track=180); cycle()     # turned back toward the field
    assert sent == ["takeoff"]


def test_working_an_area_near_the_15_nm_ring_alerts_once(monkeypatch):
    """Like N73784: "crossed 15 nm" at 17:01 and again at 17:47."""
    sent = _setup(monkeypatch)
    adsb_at(20); cycle(after=60)
    adsb_at(14.5); cycle(after=60)
    assert sent == ["15nm"]
    minutes_pass()
    for nm in (18.5, 14.8, 19, 14.6):                     # in and out around the ring
        adsb_at(nm); cycle(after=60)
    assert sent == ["15nm"]


def test_crossing_a_ring_sideways_waits_until_it_turns_in(monkeypatch):
    sent = _setup(monkeypatch, rings=(10, 2))
    adsb_at(11.5, track=90); cycle(after=60)
    adsb_at(10.2, track=90); cycle(after=60)                      # inside 10.3, heading east: not inbound
    assert sent == []
    adsb_at(10.1, track=200); cycle(after=60)                     # turned toward the field
    assert sent == []                                     # not for long enough yet
    adsb_at(8.6, track=200); cycle(after=60)
    assert sent == ["10nm"]


# ── landings and takeoffs at other airports ─────────────────────────────────

KGLE_NM = 27.0          # KGLE (Gainesville) is 27 nm north of the test field


def away_laps(n=2):
    adsb_at(KGLE_NM + 1.5, alt=1500, gs=80); cycle()
    for _ in range(n):
        adsb_at(KGLE_NM, alt="ground", gs=45); cycle()
        adsb_at(KGLE_NM + 0.4, alt=1300, gs=75); cycle()
        later(4)


def test_pattern_work_at_another_airport_sends_nothing_by_default(monkeypatch):
    """N20381 on 28 Nov: five "took off from KDTO" for laps at KGLE."""
    sent = _setup(monkeypatch, rings=(10, 2))
    away_laps()
    assert sent == []


def test_a_chosen_airport_alerts_named_after_itself(monkeypatch):
    sent = _setup(monkeypatch, rings=(10, 2), away=True, away_airports=["kgle", "52F", "KGLE"])
    cfg = client.get("/api/airport/config").json()
    assert cfg["away_field_alerts"] is True and cfg["away_airports"] == ["KGLE", "52F"]
    away_laps()
    assert sent == ["landing", "takeoff", "landing", "takeoff"]
    assert set(AIRPORTS) == {"KGLE"}


def test_an_airport_not_chosen_sends_nothing(monkeypatch):
    sent = _setup(monkeypatch, rings=(10, 2), away=True, away_airports=["52F"])
    away_laps()
    assert sent == []


def test_chosen_airports_wait_for_the_toggle(monkeypatch):
    sent = _setup(monkeypatch, rings=(10, 2), away=False, away_airports=["KGLE"])
    away_laps()
    assert sent == []


def test_the_home_field_is_its_own_however_far_out_a_ring_is(monkeypatch):
    """No distance rule: a landing 20 nm out at an airport not chosen is not
    the home field's, and the home field always is."""
    _setup(monkeypatch, rings=(10, 2))
    ut = main.tracker.user_trackers[UID]
    assert ut.event_field(LAT0 + 0.01, LON0) == (True, None)                 # on the field
    assert ut.event_field(33.6514, -97.197) == (False, None)                 # KGLE, not chosen
    assert ut.event_field(31.0, -101.9)[0] is False                          # far from anywhere chosen


def test_with_away_alerts_on_the_home_field_is_still_its_own(monkeypatch):
    sent = _setup(monkeypatch, rings=(10, 2), away=True)
    adsb_at(1.5, alt=1500, gs=75); cycle()
    lap(receiver_too=False)
    assert sent == ["landing", "takeoff"] and AIRPORTS == [None, None]


def test_away_alerts_can_be_turned_off_and_airports_changed(monkeypatch):
    _setup(monkeypatch, away=True, away_airports=["KGLE"])
    assert client.post("/api/airport/config", json={"away_field_alerts": False, "away_airports": ["T31"]}).status_code == 200
    cfg = client.get("/api/airport/config").json()
    assert cfg["away_field_alerts"] is False and cfg["away_airports"] == ["T31"]
    ut = main.tracker.user_trackers[UID]
    assert ut.config["away_field_alerts"] is False and ut.config["away_airports"] == {"T31"}


def test_an_airport_is_found_by_position():
    import airports
    assert airports.nearest_airport(33.6514, -97.197) == "KGLE"
    assert airports.nearest_airport(33.2018, -97.198) == "KDTO"
    assert airports.nearest_airport(0.0, -140.0) is None          # mid-Pacific


# ── the live map: the newer of the receiver's last fix and the network ───────

def _post_fix(nm, on_ground=False, speed=60, age_s=0):
    at = (datetime.utcnow() - timedelta(seconds=age_s)).isoformat()
    body = {"positions": {ICAO: {"lat": _north(nm), "lon": LON0, "altitude": 642 if on_ground else 1500,
                                 "speed": speed, "heading": 180, "on_ground": on_ground, "updated_at": at}}}
    assert client.post("/api/ground/positions", json=body).status_code == 200


def _live():
    rows = asyncio.run(main.tracker.get_live_aircraft(UID))
    return next(r for r in rows if r["icao24"] == ICAO)


def test_live_map_says_departing_after_a_touch_and_go(monkeypatch):
    # N584SF, 29 Dec 2026: on the upwind after a touch-and-go, 59 nm out earlier
    # that flight, the app said "On final" with a 1 min ETA.
    _setup(monkeypatch, rings=(10, 5, 2))
    _gs.ground_last_fix.pop(UID, None)
    state = main.tracker.user_trackers[UID].aircraft_state
    state[ICAO] = {**state.get(ICAO, {}), "status": "departing", "on_ground": False, "last_distance": 1.0,
                   "max_distance": 59.2, "altitude_agl": 771, "altitude_msl": 1414, "velocity": 91,
                   "last_update": datetime.now()}
    row = _live()
    assert row["flight_status"] == "departing" and row["is_approaching"] is False
    state[ICAO]["status"] = "arriving"
    row = _live()
    assert row["flight_status"] == "arriving" and row["is_approaching"] is True
    state[ICAO]["status"] = None
    assert _live()["flight_status"] == "away"


def test_live_map_uses_the_receiver_when_it_is_newer(monkeypatch):
    _setup(monkeypatch, rings=(10, 2))
    _gs.ground_last_fix.pop(UID, None)
    adsb_at(3); cycle()                       # the network: 3 nm out
    _post_fix(0.3, on_ground=True, speed=40)  # the receiver: on the runway, just now
    row = _live()
    assert row["source"] == "ground_station" and row["on_ground"] is True
    assert row["distance_nm"] < 0.5


def test_live_map_corrects_the_receivers_altitude_for_the_pressure(monkeypatch):
    _setup(monkeypatch, rings=(10, 2))
    _gs.ground_last_fix.pop(UID, None)
    monkeypatch.setattr(tracker_mod.pressure, "correction_ft", lambda lat, lon: -250.0)
    fix = {"lat": LAT0 + 3 / 60, "lon": LON0, "altitude": 2000, "speed": 90, "heading": 180, "on_ground": False}
    for extra, shown in (({}, 1750), ({"alt_baro": 2000}, 1750),
                         ({"alt_baro": None}, 2000),        # no altitude heard: the field's, not a reading
                         ({"on_ground": True}, 2000)):
        _gs.ground_last_fix[UID] = {ICAO: ({**fix, **extra}, datetime.utcnow())}
        assert _live()["altitude_ft_msl"] == shown, extra
    _gs.ground_last_fix.pop(UID, None)


def test_live_map_holds_the_runway_position_through_a_receiver_gap(monkeypatch):
    _setup(monkeypatch, rings=(10, 2))
    _gs.ground_last_fix.pop(UID, None)
    adsb_at(3); cycle()
    state = main.tracker.user_trackers[UID].aircraft_state[ICAO]
    state["last_update"] = datetime.now() - timedelta(seconds=120)   # network lost it 2 min ago (tracker stamps are local time)
    _post_fix(0.2, on_ground=True, speed=15, age_s=60)                   # receiver last heard it 1 min ago
    _gs.ground_positions_at[UID] = datetime.utcnow() - timedelta(seconds=60)
    row = _live()
    assert row["distance_nm"] < 0.5, "jumped back to the older network position"


def _unheard_for(seconds):
    state = main.tracker.user_trackers[UID].aircraft_state[ICAO]
    state["last_update"] = datetime.now() - timedelta(seconds=seconds)


def test_live_map_shows_an_aircraft_lost_low_on_final_as_landed(monkeypatch):
    """N7231Q on 16 Nov: last heard 1.2 nm out, still drawn there 19 minutes
    later as "signal lost"."""
    _setup(monkeypatch, rings=(10, 2))
    _gs.ground_last_fix.pop(UID, None)
    for nm in (12, 4):
        adsb_at(nm, alt=2000, gs=90); cycle()
    adsb_at(1.2, alt=1500, gs=75); cycle()            # 858 ft above the field: too high for the alert rule
    adsb_gone()
    _unheard_for(120)
    row = _live()
    assert row["on_ground"] is False and row["latitude"] is not None, "two minutes is still a coverage gap"
    _unheard_for(19 * 60)
    row = _live()
    assert row["on_ground"] is True and row["status"] == "on_ground"
    assert row["latitude"] is None and row["longitude"] is None
    assert row["velocity_kts"] == 0 and row["altitude_ft_agl"] == 0
    # heard again (it was a long gap, or it has taken off): back on the map
    adsb_at(1.0, alt=1300, gs=80); cycle()
    row = _live()
    assert row["on_ground"] is False and row["latitude"] is not None


def test_live_map_keeps_an_aircraft_lost_far_out_or_high_where_it_was(monkeypatch):
    _setup(monkeypatch, rings=(10, 2))
    _gs.ground_last_fix.pop(UID, None)
    adsb_at(8, alt=1400, gs=100); cycle()             # low, but 8 nm out
    adsb_gone(); _unheard_for(19 * 60)
    assert _live()["on_ground"] is False and _live()["latitude"] is not None
    adsb_at(1.5, alt=4500, gs=140); cycle()           # overhead, well above the pattern
    adsb_gone(); _unheard_for(19 * 60)
    assert _live()["on_ground"] is False and _live()["latitude"] is not None


def test_live_map_agrees_with_a_landing_the_alert_rule_called(monkeypatch):
    sent = _setup(monkeypatch, rings=(10, 2))
    _gs.ground_last_fix.pop(UID, None)
    for nm in (12, 4, 1.2):
        adsb_at(nm, alt=1000 if nm < 2 else 2000, gs=75); cycle()
    adsb_gone()
    cycle()
    last_heard(95)
    cycle()
    assert sent.count("landing") == 1
    _unheard_for(90)
    row = _live()
    assert row["on_ground"] is True and row["latitude"] is None


def test_live_map_lost_airborne_receiver_fix_near_the_field_counts_too(monkeypatch):
    _setup(monkeypatch, rings=(10, 2))
    _gs.ground_last_fix.pop(UID, None)
    adsb_at(4, alt=2000, gs=90); cycle()
    _unheard_for(12 * 60)
    _post_fix(0.8, on_ground=False, speed=70, age_s=600)   # the receiver last heard it on short final, 10 min ago
    row = _live()
    assert row["source"] == "ground_station"
    assert row["on_ground"] is True and row["latitude"] is None


def test_live_map_uses_the_network_when_it_is_newer(monkeypatch):
    _setup(monkeypatch, rings=(10, 2))
    _gs.ground_last_fix.pop(UID, None)
    _post_fix(0.5, age_s=300)                 # receiver heard it 5 minutes ago
    adsb_at(8); cycle()                       # network has it now, 8 nm out
    row = _live()
    assert row["source"] == "cloud" and row["distance_nm"] > 7


def test_live_map_does_not_leave_a_stale_fix_on_final_on_the_ground_there(monkeypatch):
    """N584SF on 25 Nov: its last network fix, 1.4 nm out at 71 kt and just
    above the field, went stale and was called "on the ground". The map then
    showed it sitting there, 1.4 nm short of the runway, for 18 minutes."""
    _setup(monkeypatch, rings=(10, 2))
    _gs.ground_last_fix.pop(UID, None)
    for nm in (12, 4):
        adsb_at(nm, alt=2000, gs=90); cycle()
    adsb_at(1.4, alt=643, gs=71); cycle()
    adsb_gone()
    last_heard(40); cycle()
    row = _live()
    assert row["on_ground"] is False and row["latitude"] is not None, "40 s unheard on final is not a landing"
    last_heard(95); cycle()
    _unheard_for(90)
    row = _live()
    assert row["on_ground"] is True and row["latitude"] is None and row["velocity_kts"] == 0


def test_live_map_keeps_an_aircraft_on_the_runway_where_it_is(monkeypatch):
    _setup(monkeypatch, rings=(10, 2))
    _gs.ground_last_fix.pop(UID, None)
    ADSB["ac"] = [{"hex": ICAO, "lat": _north(0.3), "lon": LON0, "alt_baro": "ground", "gs": 45, "track": 180, "seen_pos": 1}]
    cycle()
    adsb_gone(); _unheard_for(10 * 60)
    row = _live()
    assert row["on_ground"] is True and row["latitude"] is not None
