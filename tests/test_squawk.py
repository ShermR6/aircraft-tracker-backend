"""Emergency squawks: when one is an alert, who gets it, and what it says."""
import asyncio
from datetime import datetime, timedelta

import pytest

import squawk
import test_gs_and_adsb_together as g
import tracker as tracker_mod
import tracker_memory as tm
from test_api_integration import _fresh_db  # noqa: F401  (autouse: clean database per test)

db, main, api, UID, ICAO = g.db, g.main, g.api, g.UID, g.ICAO
REAL_SEND = type(main.tracker).send_notifications


# ── the rules ────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("raw, code", [
    ("7700", "7700"), (7700, "7700"), (7700.0, "7700"), (" 7600 ", "7600"), (21, "0021"), ("0021", "0021"), ("21", "0021"),
    (None, None), ("", None), ("7800", None), ("77000", None), (-1, None), (True, None), (77.5, None), (float("nan"), None),
    ([7700], None), ("general", None)])
def test_reading_a_squawk(raw, code):
    assert squawk.clean(raw) == code


def heard(*steps, rec=None):
    """steps: (seconds, code) or (seconds, code, may it alert). The times it alerted."""
    rec = {} if rec is None else rec
    return [(t, code) for t, code, *may in steps if squawk.observe(rec, code, 1e9 + t, may[0] if may else True)]


def every_10s(start, end, code):
    return [(t, code) for t in range(start, end, 10)]


def test_two_sightings_apart_are_one_alert():
    assert heard((0, "7700"), (10, "7700"), (20, "7700"), (30, "7700")) == [(10, "7700")]
    assert heard((0, "7700"), (90, "7700")) == [(90, "7700")]           # adsb.lol alone


@pytest.mark.parametrize("steps", [
    [(0, "7700")], [(0, "7700"), (5, "7700")], [(0, "7700"), (10, "1200"), (20, "7700"), (30, "1200")],
    [(0, "7500"), (10, "7600"), (20, "7700"), (30, "7000")], [(0, "7700"), (400, "7700")]])
def test_a_code_passed_on_the_dial_is_not_an_alert(steps):
    assert heard(*steps) == []


@pytest.mark.parametrize("code", ["1200", "7000", "7501", "7777", "0000", "7400", "7770", "0770"])
def test_ordinary_codes_never_alert(code):
    assert heard(*every_10s(0, 7200, code)) == []


def test_another_emergency_code_is_a_new_alert():
    assert heard(*every_10s(0, 60, "7600"), *every_10s(60, 120, "7700"), *every_10s(120, 180, "7600")) == [(10, "7600"), (70, "7700")]


def test_the_same_code_again_needs_ten_minutes_without_it():
    first = every_10s(0, 60, "7700")
    assert heard(*first, *every_10s(60, 300, "1200"), *every_10s(300, 400, "7700")) == [(10, "7700")]
    assert heard(*first, *every_10s(60, 700, "1200"), *every_10s(700, 800, "7700")) == [(10, "7700"), (710, "7700")]
    # Not heard is not the same as gone, until it has been half an hour.
    assert heard(*first, *every_10s(1000, 1100, "7700")) == [(10, "7700")]
    assert heard(*first, *every_10s(1900, 2000, "7700")) == [(10, "7700"), (1910, "7700")]


def test_a_low_pass_is_not_a_new_flight_but_a_departure_is():
    for on_ground_s, again in ((40, False), (300, True)):
        rec = {}
        squawk.note_flight(rec, True, 1e9)
        assert heard(*every_10s(0, 60, "7700"), rec=rec) == [(10, "7700")]
        squawk.note_flight(rec, False, 1e9 + 60)
        squawk.note_flight(rec, True, 1e9 + 60 + on_ground_s)
        assert bool(heard(*every_10s(60 + on_ground_s, 90 + on_ground_s, "7700"), rec=rec)) == again


@pytest.mark.parametrize("rec", [{"told": 1}, {"run": {}}, {"at": "x"}, {"air_at": "x"}, {"age": None, "content": None}])
def test_a_damaged_record_heals(monkeypatch, rec):
    g._setup(monkeypatch)
    ut().squawks[ICAO] = rec
    squawk.live(ut(), ICAO)
    sent = capture(monkeypatch)
    for s in range(3):
        fly(s * 10)
    assert len(sent) == 1


# ── through the tracker ──────────────────────────────────────────────────────

def ut():
    return main.tracker.user_trackers[UID]


def capture(monkeypatch):
    """The text of every alert, by the real wording."""
    sent = []

    async def one(integration, message):
        sent.append((integration.type, message))
        return True
    monkeypatch.setattr(main.tracker, "send_via_integration", one)
    monkeypatch.setattr(main.tracker, "send_notifications", REAL_SEND.__get__(main.tracker))
    if not db.query(main.Integration).count():
        db.add(main.Integration(user_id=api.USER_ID, type="discord", config={"webhook_url": "x"}, enabled=True))
        db.commit()
    api._give_plan("org")
    return sent


class _Clock(datetime):
    """Moves only when a test says so. datetime.now() stays real."""
    value = datetime.utcnow()

    @classmethod
    def utcnow(cls):
        return cls.value


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    _Clock.value = datetime.utcnow()
    monkeypatch.setattr(tracker_mod, "datetime", _Clock)
    monkeypatch.setattr(squawk, "datetime", _Clock)
    monkeypatch.setattr(tm, "_loaded", {})
    monkeypatch.setattr(tm, "_written", {})
    monkeypatch.setattr(tm, "_next_prune", None)


START = {}


def fly(seconds, code="7700", nm=12.0, alt=3400, gs=100, **more):
    """One tracker cycle `seconds` in, a little closer each time."""
    START.setdefault(id(db), datetime.utcnow())
    _Clock.value = START[id(db)] + timedelta(seconds=seconds)
    ac = {"hex": ICAO, "lat": g._north(nm) - seconds / 40000, "lon": g.LON0, "alt_baro": alt, "gs": gs, "track": 90, "seen_pos": 1, "seen": 0.4,
          "messages": 1000 + seconds, "squawk": code, **more}
    g.ADSB["ac"] = [{k: v for k, v in ac.items() if v is not None}]
    asyncio.run(main.tracker.track_all_users())


@pytest.fixture(autouse=True)
def _start():
    START.clear()


def shown():
    api._give_plan("org")
    live = asyncio.run(main.tracker.get_live_aircraft(UID))
    assert len(live) == 1
    main.LiveAircraftResponse(**live[0])
    return live[0]["squawk"], live[0]["emergency"]


def test_one_alert_saying_what_and_where(monkeypatch):
    g._setup(monkeypatch)
    sent = capture(monkeypatch)
    fly(0)
    assert sent == [] and shown() == ("7700", None)             # once is not enough
    fly(10)
    assert sent == [("discord", "**N172AK** is squawking 7700 (general emergency).\n12 nm N of KDTO at 3,400 ft.")]
    assert shown() == ("7700", "7700")
    for s in range(20, 200, 10):
        fly(s)
    assert len(sent) == 1
    fly(200, "1200")
    assert shown() == ("1200", None) and len(sent) == 1
    log = db.query(api.NotificationLog).one()
    assert (log.alert_type, log.status) == ("emergency", "sent")


def test_a_stale_copy_repeated_is_one_sighting(monkeypatch):
    g._setup(monkeypatch)
    sent = capture(monkeypatch)
    same = {"lat": g._north(12), "messages": 500}
    fly(0, **same)
    for s in range(10, 60, 10):
        fly(s, seen=0.4 + s, seen_pos=1 + s, **same)             # the same message, getting older
    fly(60, seen=0.4, **same)                                    # ...or served from a cache with its old age
    fly(70, seen=0.4, **same)
    assert sent == []
    fly(80, seen=45.0, lat=g._north(12), messages=501, code="1200")      # heard before the copy was made
    fly(90, "1200")
    assert sent == []


def test_an_older_code_from_the_other_network_does_not_bring_it_back(monkeypatch):
    g._setup(monkeypatch)
    sent = capture(monkeypatch)
    for s in range(0, 60, 10):
        fly(s, "1200", _also={"squawk": "7700", "seen": 20 + s, "messages": 5})
    assert sent == [] and shown() == ("1200", None)


def test_messages_with_nothing_to_tell_them_apart_go_by_their_age():
    rec, ac, t0, new = {}, {"squawk": "7700", "alt_baro": 3400}, datetime(2026, 12, 31), []
    for s, seen in ((0, 2), (10, 12), (20, 12), (30, 1), (40, 11)):
        r, = squawk.reports({**ac, "seen": seen}, None, t0 + timedelta(seconds=s))
        if squawk._is_new(rec, r):
            rec.update(content=r.content, age=r.age, at=r.at)
            new.append(s)
    assert new == [0, 30]


def test_parked_with_a_test_code_is_quiet(monkeypatch):
    g._setup(monkeypatch)
    sent = capture(monkeypatch)
    for s in range(0, 100, 10):
        fly(s, nm=0.1, alt="ground", gs=0)
    for s in range(100, 200, 10):
        fly(s, nm=0.1, alt=650, gs=0)                           # a transponder with no ground bit
    # The same at another field, high up (KSPS, 1,020 ft)...
    for s in range(200, 300, 10):
        fly(s, lat=33.9888, lon=-98.4919, alt=1050, gs=0, messages=s)
    assert sent == [] and shown() == ("7700", None)
    # ...and once it flies, it counts.
    for s in range(800, 830, 10):
        fly(s, lat=33.9888 + s / 10000, lon=-98.4919, alt=2500, gs=90)
    assert len(sent) == 1


def test_landed_with_the_code_still_on(monkeypatch):
    g._setup(monkeypatch)
    sent = capture(monkeypatch)
    fly(0, "1200", nm=0.6, alt=900, gs=70)
    fly(10, nm=0.3, alt=750, gs=65)
    fly(20, nm=0.1, alt="ground", gs=40)
    texts = [m for _, m in sent if "squawking" in m]
    assert texts == ["**N172AK** is squawking 7700 (general emergency).\nOn the ground less than 1 nm from KDTO."]


def test_quiet_hours_hold_the_ring_but_not_the_emergency(monkeypatch):
    kinds = g._setup(monkeypatch, rings=(10, 5))
    monkeypatch.setattr(tracker_mod.UserTracker, "in_quiet_hours", lambda self: True)

    async def rings(self, data):
        return [{"type": "10nm", "tail": g.TAIL}] if data["icao24"] == ICAO else []
    fly(0)
    monkeypatch.setattr(tracker_mod.UserTracker, "check_and_notify", rings)
    ut().aircraft_state[ICAO]["on_ground"] = False
    fly(10)
    assert kinds == ["emergency"]
    monkeypatch.setattr(tracker_mod.UserTracker, "in_quiet_hours", lambda self: False)
    fly(20)
    assert kinds == ["emergency", "10nm"]


def test_a_failure_to_send_does_not_stop_the_other_alerts(monkeypatch):
    g._setup(monkeypatch)
    kinds = []

    async def send(user_id, notifications):
        if notifications[0]["type"] == "emergency":
            raise RuntimeError("someone@example.com")
        kinds.extend(n["type"] for n in notifications)
    monkeypatch.setattr(main.tracker, "send_notifications", send)

    async def rings(self, data):
        return [{"type": "10nm", "tail": g.TAIL}]
    fly(0)
    monkeypatch.setattr(tracker_mod.UserTracker, "check_and_notify", rings)
    fly(10)
    assert kinds == ["10nm"]


def test_the_corridor_radius_and_altitude_do_not_hold_it(monkeypatch):
    g._setup(monkeypatch, corridor=360)
    sent = capture(monkeypatch)
    fly(0, nm=300, alt=37000, gs=430); fly(10, nm=299, alt=37000, gs=430)
    assert len(sent) == 1 and "nm N of KDTO at 37,000 ft." in sent[0][1]


def test_no_position(monkeypatch):
    g._setup(monkeypatch)
    sent = capture(monkeypatch)
    gone = {"lat": None, "lon": None, "seen_pos": None}
    fly(0, alt=None, gs=None, **gone); fly(10, alt=None, gs=None, **gone)
    assert sent == []                                            # nothing says it is flying
    fly(20, gs=None, **gone)
    assert sent == [("discord", "**N172AK** is squawking 7700 (general emergency).\nIts position is not known.")]
    restart()
    fly(30, gs=None, **gone); fly(40, gs=None, **gone)
    assert len(sent) == 1


def test_a_position_from_a_while_ago_is_called_that(monkeypatch):
    g._setup(monkeypatch)
    sent = capture(monkeypatch)
    fly(0, "1200")
    fly(300, lat=None, lon=None); fly(310, lat=None, lon=None)
    assert sent[0][1].endswith("Last heard 12 nm N of KDTO at 3,400 ft.")


def restart():
    tm.save(db, main.tracker.user_trackers)
    main.tracker.user_trackers.clear()
    tm._written.clear()
    assert tm.load(db) == 1
    asyncio.run(main.tracker.update_user_aircraft(UID, db))
    tm.loading_done()


def test_a_restart_neither_repeats_nor_forgets(monkeypatch):
    g._setup(monkeypatch)
    sent = capture(monkeypatch)
    fly(0)
    restart()
    fly(10)
    assert len(sent) == 1
    restart()
    fly(20); fly(30)
    assert len(sent) == 1 and shown() == ("7700", "7700")
    asyncio.run(main.tracker.update_user_aircraft(UID, db))      # an edit rebuilds the tracker
    fly(40); fly(50)
    assert len(sent) == 1
    fly(60, "7600"); fly(70, "7600")
    assert len(sent) == 2 and "7600 (radio failure)" in sent[1][1]


def test_both_networks_and_the_receiver_are_read(monkeypatch):
    now = datetime.utcnow()
    a = {"squawk": "7700", "seen": 3, "seen_pos": 9}
    f = {"seen": 1, "seen_pos": 2}
    merged = tracker_mod._merge_sources({ICAO: a}, {ICAO: f})[ICAO]
    assert merged["_src"] == "FlyItalyADSB" and [r.code for r in squawk.reports(merged, None, now)] == ["7700"]
    fix = {"lat": 1, "lon": 1, "squawk": 7600, "updated_at": (now - timedelta(seconds=1)).isoformat()}
    assert [r.code for r in squawk.reports(merged, fix, now)] == ["7700", "7600"]        # oldest first
    assert squawk.reports(None, {"lat": 1, "lon": 1, "updated_at": now.isoformat()}, now) == []      # today's receivers
    assert squawk.reports({"squawk": "7700", "seen": 61}, None, now) == []


def test_not_shown_long_after_it_was_heard(monkeypatch):
    g._setup(monkeypatch)
    capture(monkeypatch)
    fly(0); fly(10)
    assert shown() == ("7700", "7700")
    _Clock.value += timedelta(minutes=6)
    assert shown() == (None, None)
