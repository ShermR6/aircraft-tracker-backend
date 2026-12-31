"""What a replay shows (flight_replay.py) and the pressure it corrects
altitudes with (pressure_history.py)."""
import asyncio
import time
from datetime import datetime, timedelta

import pytest

import flight_history as fh
import flight_replay as fr
import pressure
import pressure_history as ph
import test_api_integration as api
from test_api_integration import _fresh_db  # noqa: F401  (autouse: clean database per test)

client = api.client
db = api._shared
UID = str(api.USER_ID)
ICAO = "abc123"
HOME = {"lat": 33.2018, "lon": -97.198, "elevation_ft": 642.0}
KEY = (33.2, -97.2)
T = 1_798_500_000.0
NO_AIR = ph.Air()


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    fh._open.clear(); fh._closed.clear()
    fh._last_prune = ph._last_prune = None
    ph._saved.clear(); ph._tried.clear()
    monkeypatch.setattr(pressure, "_reports", {})
    asked = []

    async def nobody(session, place):
        asked.append(place)
        return []
    monkeypatch.setattr(ph, "_history", nobody)

    async def no_track(icao, day):
        return None
    monkeypatch.setattr(api.main, "_flyitaly_trace", no_track)
    yield asked


def air(hpa=1025.0, t=T, place=KEY):
    return ph.Air([(*place, t + h * 3600, hpa) for h in range(-3, 4)])


ADD = round((1025.0 - 1013.25) * 27.3)          # 321 ft


def pt(s, alt=2000, gs=100, trk=0, ground=0, nm=5.0, src="a"):
    """`nm` south of the field, moving north."""
    return [T + s, round(HOME["lat"] - nm / 60, 5), HOME["lon"], alt, gs, trk, ground, src]


def final(n=8, **kw):
    """100 kt up final, one point every 10 s."""
    return [pt(i * 10, alt=1500 - i * 50, nm=5 - i * 10 * 100 / 3600, **kw) for i in range(n)]


# ── altitude ─────────────────────────────────────────────────────────────────

def test_altitude_is_corrected_once_and_the_recording_is_left_alone():
    raw = final()
    before = [list(p) for p in raw]
    shown, uncorrected = fr.prepare(raw, air(), HOME)
    assert raw == before
    assert [p[3] for p in shown] == [p[3] + ADD for p in raw]
    assert uncorrected == [] and fr.highest_ft(shown) == 1500 + ADD


def test_with_the_pressure_of_the_moment_not_of_now():
    a = ph.Air([(*KEY, T, 1013.25), (*KEY, T + 3600, 1023.25)])
    assert a.correction_ft(*KEY, T) == pytest.approx(0)
    assert a.correction_ft(*KEY, T + 1800) == pytest.approx(136.5)
    assert a.correction_ft(*KEY, T + 3600) == pytest.approx(273)
    assert a.correction_ft(*KEY, T + 3600 + 2 * 3600) == pytest.approx(273)
    assert a.correction_ft(*KEY, T + 3600 + 4 * 3600) is None
    assert a.correction_ft(*KEY, T - 4 * 3600) is None


def test_the_same_as_the_live_map_at_the_field(monkeypatch):
    now = time.time()
    monkeypatch.setitem(pressure._reports, KEY, pressure.Report(1002.0, now))
    assert ph.Air([(*KEY, now, 1002.0)]).correction_ft(33.21, -97.19, now) == pytest.approx(pressure.correction_ft(*KEY))


def test_without_a_reading_it_is_left_as_reported_and_said_so():
    shown, uncorrected = fr.prepare(final(), NO_AIR, HOME)
    assert [p[3] for p in shown] == [p[3] for p in final()]
    assert uncorrected == [[T, T + 70]]


def test_far_from_home_the_pressure_there_is_used():
    here, there = KEY, (32.0, -102.0)
    a = ph.Air([(*here, T, 1030.0), (*there, T, 1005.0)])
    assert a.correction_ft(32.1, -102.1, T) == pytest.approx((1005 - 1013.25) * 27.3)
    assert a.correction_ft(*here, T) == pytest.approx((1030 - 1013.25) * 27.3)
    assert a.correction_ft(32.6, -99.6, T) is None                  # halfway: neither says anything
    # Only that stretch is said to be uncorrected.
    pts = [[T, 33.2, -97.2, 5000, 100, 270, 0, "a"], [T + 5000, 32.6, -99.6, 5000, 100, 270, 0, "a"],
           [T + 10000, 32.1, -102.0, 5000, 100, 270, 0, "a"]]
    assert fr.prepare(pts, a, HOME)[1] == [[T + 5000, T + 5000]]


def test_no_step_in_altitude_between_two_places():
    a = ph.Air([(33.0, -97.0, T, 1020.0), (33.0, -98.0, T, 1024.0)])
    adds = [a.correction_ft(33.0, -96.2 - i * 0.02, T) for i in range(130)]
    known = [x for x in adds if x is not None]
    assert max(abs(x - y) for x, y in zip(known, known[1:])) < 10


# ── impossible values ────────────────────────────────────────────────────────

def test_one_bad_altitude_speed_and_position_are_left_out():
    raw = [pt(i * 10, alt=2000, nm=5 - i * 10 * 100 / 3600) for i in range(12)]
    raw[3][3], raw[5][4], raw[7][1] = 31000, 305, raw[7][1] + 0.5
    raw[9][3] = raw[10][3] = -900                                   # two in a row
    shown, _ = fr.prepare(raw, NO_AIR, HOME)
    by = {p[0] - T: p for p in shown}
    assert by[30][3] is None and by[50][4] is None and 70 not in by
    assert by[90][3] is None and by[100][3] is None
    assert len(shown) == 11 and {p[3] for p in shown} == {2000, None} and {p[4] for p in shown} == {100, None}


def test_a_spin_is_not_a_bad_value():
    """N79919, 29 Dec 2026: 5,600 to 4,300 ft in ten seconds, 11 to 131 kt."""
    raw = [pt(0, 5600, 74), pt(9, 5600, 57), pt(20, 5600, 44), pt(30, 5300, 11), pt(38, 5000, 100),
           pt(48, 5300, 48), pt(58, 4000, 131), pt(68, 4600, 110)]
    for p in raw:
        p[1] = raw[0][1]
    shown, _ = fr.prepare(raw, NO_AIR, HOME)
    assert shown == raw


def test_a_bad_first_and_last_value_and_a_change_that_lasts():
    raw = [pt(i * 5, alt=a, nm=5) for i, a in enumerate([9000, 2000, 2000, 2050, 2100, 12000])]
    assert [p[3] for p in fr.prepare(raw, NO_AIR, HOME)[0]] == [None, 2000, 2000, 2050, 2100, None]
    raw = [pt(i * 5, alt=a, nm=5) for i, a in enumerate([2000, 2000, 6000, 6000, 6050, 6000, 6000])]
    assert None not in [p[3] for p in fr.prepare(raw, NO_AIR, HOME)[0]]


# ── the ground ───────────────────────────────────────────────────────────────

def test_on_the_ground_it_is_at_the_fields_elevation():
    raw = final(5) + [pt(60, None, 50, ground=1, nm=0.1), pt(70, None, 20, ground=1, nm=0.05)]
    shown, _ = fr.prepare(raw, air(), HOME)
    assert [(p[6], p[3]) for p in shown[-2:]] == [(1, 642), (1, 642)]
    assert fr.highest_ft(shown) == 1500 + ADD                       # an elevation is not a height flown
    nowhere = [[T + i * 10, 0.0, -150.0, None, 20, 0, 1, "a"] for i in range(3)]
    assert all(p[3] is None for p in fr.prepare(nowhere, air(), HOME)[0])


def test_on_the_ground_at_another_known_airport():
    kdfw = [[T + i * 10, 32.8968, -97.038, None, 20, 0, 1, "a"] for i in range(3)]
    assert {p[3] for p in fr.prepare(kdfw, air(), HOME)[0]} == {607}


def test_ground_said_in_slow_flight_at_altitude_is_not_the_ground():
    """N7231Q, 29 Dec 2026: 3,100 ft at 48 kt, reported as on the ground."""
    raw = [pt(0, 3100, 69), pt(12, None, 48, ground=1), pt(17, None, 46, ground=1), pt(30, 3100, 49)]
    shown, _ = fr.prepare(raw, air(), HOME)
    assert [p[6] for p in shown] == [0, 0, 0, 0] and [p[3] for p in shown] == [3421, None, None, 3421]
    # A touch-and-go is still one, corrected or not.
    raw = [pt(0, 500, 65, nm=0.5), pt(12, None, 55, ground=1, nm=0.1), pt(30, 600, 70, nm=-0.5)]
    for a in (air(), NO_AIR):
        assert [p[6] for p in fr.prepare(raw, a, HOME)[0]] == [0, 1, 0]


def test_the_long_stand_at_the_end_is_not_shown():
    raw = [pt(0, 700, 70, nm=0.5), pt(20, None, 40, ground=1, nm=0.1)] + [pt(100 + 15 * i, None, 0, ground=1, nm=0) for i in range(40)]
    shown, _ = fr.prepare(raw, air(), HOME)
    assert shown[-1][0] == T + 130


# ── what the receiver sends ──────────────────────────────────────────────────

def _airspace():
    return {"center_lat": HOME["lat"], "center_lon": HOME["lon"], "field_elevation_ft_msl": 642,
            "airport": {"elevation_ft": 642, "named": True, "half_nm": 0.6, "reach_nm": 0.6}, "away": []}


def rx(alt_baro=2000, speed=90, heading=10, on_ground=False, nm=0.5, **kw):
    return dict({"lat": HOME["lat"] - nm / 60, "lon": HOME["lon"], "alt_baro": alt_baro, "altitude": alt_baro or 642,
                 "speed": speed, "heading": heading, "on_ground": on_ground, "decoder_ground": False}, **kw)


def test_receiver_numbers_it_never_heard_are_not_recorded():
    assert fr.receiver_fix(rx(), _airspace()) == (2000, 90, 10, False)
    # No altitude heard: it sends the field's elevation in its place.
    assert fr.receiver_fix(rx(alt_baro=None), _airspace())[0] is None
    # No speed and track heard: it sends 0 for both.
    assert fr.receiver_fix(rx(speed=0, heading=0), _airspace())[1:3] == (None, None)
    assert fr.receiver_fix(rx(speed=0, heading=0, on_ground=True, decoder_ground=True), None)[1] == 0
    old = {k: v for k, v in rx().items() if k not in ("alt_baro", "decoder_ground")}
    assert fr.receiver_fix(old, _airspace())[0] == 2000


def test_receiver_slow_on_final_is_not_on_the_ground(monkeypatch):
    slow = rx(alt_baro=1000, speed=45, on_ground=True, nm=0.9)
    assert fr.receiver_fix(slow, _airspace())[3] is True            # height not to be trusted: as it says
    monkeypatch.setitem(pressure._reports, KEY, pressure.Report(1013.25, time.time()))
    assert fr.receiver_fix(slow, _airspace())[3] is False
    assert fr.receiver_fix(rx(alt_baro=640, speed=12, on_ground=True), _airspace())[3] is True
    assert fr.receiver_fix(rx(alt_baro=1000, speed=45, on_ground=True, decoder_ground=True), _airspace())[3] is True


# ── FlyItalyADSB's track ─────────────────────────────────────────────────────

def _track(lag, n=40, flags=0):
    """The flight of final(), as FlyItalyADSB has it: 5 s apart, `lag` s earlier than our clock."""
    return {"timestamp": T - lag, "trace": [
        [i * 5 + 2.5, HOME["lat"] - (5 - (i * 5 + 2.5) * 100 / 3600) / 60, HOME["lon"], 1500, 100.0, 0.0, flags] for i in range(n)]}


def test_the_track_is_moved_onto_our_clock():
    ours = [p for p in final(12)]
    lag = fh.clock_lag_s(ours, [_track(1.4)])
    assert lag == pytest.approx(1.4, abs=0.05)
    assert fh.clock_lag_s(ours[:2], [_track(1.4)]) == fh.USUAL_LAG_S
    merged = fh.fill_from_history(ours, [_track(1.4), _track(1.4)], pad_s=0, apart_s=2.0, lag_s=lag)
    assert any(p[7] == "h" for p in merged)
    for a, b in zip(merged, merged[1:]):
        assert b[0] - a[0] >= 1.9                                   # the same track twice adds nothing
        assert (b[1] - a[1]) * 60 / (b[0] - a[0]) * 3600 == pytest.approx(100, rel=0.05)


def test_an_altitude_from_gps_is_not_mixed_in():
    merged = fh.fill_from_history(final(), [_track(0, flags=fh.GPS_ALTITUDE)])
    assert {p[3] for p in merged if p[7] == "h"} == {None}
    merged = fh.fill_from_history(final(), [_track(0, flags=1)])
    assert {p[3] for p in merged if p[7] == "h"} == {1500}


def test_filled_in_points_are_corrected_like_the_rest():
    shown, _ = fr.prepare(fh.fill_from_history(final(), [_track(0)]), air(), HOME)
    assert {p[3] for p in shown if p[7] == "h"} == {1500 + ADD}


# ── readings ─────────────────────────────────────────────────────────────────

def _readings():
    from models import PressureReading
    db.expire_all()
    return sorted((r.lat, r.lon, r.at, r.hpa) for r in db.query(PressureReading))


class _Keep:
    """The shared test session, not closed by who borrows it."""
    def __getattr__(self, name):
        return (lambda: None) if name == "close" else getattr(db, name)


def test_readings_are_kept_once_and_dropped_when_old(monkeypatch):
    now = datetime.utcnow().replace(microsecond=0)
    t = ph._epoch(now)
    pressure._reports[KEY] = pressure.Report(1020.0, t)
    ph.save(_Keep); ph.save(_Keep)
    ph._saved.clear(); ph.save(_Keep)                               # after a restart
    assert _readings() == [(*KEY, now, 1020.0)]
    pressure._reports[KEY] = pressure.Report(1021.0, t + 3600)
    ph.save(_Keep)
    assert len(_readings()) == 2
    ph._last_prune = None
    ph.save(_Keep, now=now + ph.KEEP + timedelta(minutes=30))
    assert _readings() == [(*KEY, now + timedelta(hours=1), 1021.0)]


def test_a_failure_to_keep_them_stops_nothing(capsys):
    def broken():
        raise RuntimeError("secret")
    pressure._reports[KEY] = pressure.Report(1020.0, time.time())
    ph.save(broken)
    assert "secret" not in capsys.readouterr().out and ph._saved == {}


def test_missing_readings_are_asked_for_once(monkeypatch, _clean):
    async def station(session, place):
        _clean.append(place)
        return [(T + h * 3600, 1025.0) for h in range(-2, 3)]
    monkeypatch.setattr(ph, "_history", station)
    away = [[T + i * 60, 30.2, -95.3, 3000, 100, 0, 0, "a"] for i in range(3)]
    home = (HOME["lat"], HOME["lon"])
    a = asyncio.run(ph.around(db, [final(), away], home))
    assert _clean == [KEY, (30.0, -95.0)]
    assert a.correction_ft(30.2, -95.3, T) == pytest.approx(ADD, abs=1)
    asyncio.run(ph.around(db, [final(), away], home))
    assert len(_clean) == 2                                         # they are in the database now


def test_a_weather_service_that_does_not_answer_is_left_alone_for_a_while(monkeypatch, _clean):
    async def down(session, place):
        _clean.append(place)
        raise TimeoutError()
    monkeypatch.setattr(ph, "_history", down)
    for _ in range(3):
        a = asyncio.run(ph.around(db, [final()], None))
        assert a.places == {}
    assert len(_clean) == 1


def test_the_nearest_stations_last_days(monkeypatch):
    monkeypatch.undo()
    now, asked = time.time(), []

    async def answer(session, params):
        asked.append(params)
        if "bbox" in params:
            return [{"icaoId": i, "lat": la, "lon": -97.2, "obsTime": now - 600, "altim": 1020} for i, la in
                    (("KFAR", 33.7), ("KDTO", 33.21), ("KBAD", None))]
        return [{"obsTime": now - 600, "altim": 1020.1}, {"obsTime": now - 4200, "altim": 1019}, {"obsTime": now, "altim": 0}, {}]
    monkeypatch.setattr(ph, "_json", answer)
    assert asyncio.run(ph._history(None, KEY)) == [(now - 600, 1020.1), (now - 4200, 1019.0)]
    assert asked[1]["ids"] == "KDTO"


# ── endpoints ────────────────────────────────────────────────────────────────

def _fly(minutes_ago=20):
    db.add(api.Aircraft(user_id=api.USER_ID, tail_number="N172AK", icao24=ICAO))
    db.commit()
    start = datetime.utcnow() - timedelta(minutes=minutes_ago)
    for i, nm in enumerate((10, 8, 6, 4)):
        fh.record(UID, ICAO, "N172AK", start + timedelta(seconds=60 * i), 33.2 + nm / 60, -97.2, 2500, 110, 180, False)
    fh.save(db, now=datetime.utcnow())
    return start


def test_list_and_replay_give_altitudes_above_sea_level():
    from models import FlightHistory
    start = _fly()
    pressure._reports[KEY] = pressure.Report(1025.0, ph._epoch(start))
    ph.save(_Keep)
    f = client.get("/api/aircraft/flights?tail=N172AK").json()["flights"][0]
    assert f["max_alt_ft"] == 2500 + ADD and f["alt_corrected"] is True
    one = client.get(f"/api/aircraft/flights/{f['id']}").json()
    assert {p[3] for p in one["points"]} == {2500 + ADD} and one["uncorrected"] == []
    assert one["max_alt_ft"] == f["max_alt_ft"] and "field_elevation_ft" in one
    assert {p[3] for p in db.query(FlightHistory).one().points} == {2500}   # recorded as it was heard


def test_flights_from_before_are_not_said_to_be_corrected():
    _fly()
    f = client.get("/api/aircraft/flights?tail=N172AK").json()["flights"][0]
    assert f["max_alt_ft"] == 2500 and f["alt_corrected"] is False
    one = client.get(f"/api/aircraft/flights/{f['id']}").json()
    (stretch,) = one["uncorrected"]
    assert stretch == [one["points"][0][0], one["points"][-1][0]]


def test_one_alert_sent_a_second_apart_is_listed_once():
    start = _fly()
    for s in (0, 1, 2, 200):
        # Whatever the clock said: 2 s apart is one alert, 200 s another.
        at = start.replace(second=0, microsecond=0) + timedelta(seconds=59 + s)
        db.add(api.NotificationLog(user_id=api.USER_ID, aircraft_tail="N172AK", alert_type="landing", message="x",
                                   integration_type=f"c{s}", status="sent", sent_at=at))
    db.commit()
    f = client.get("/api/aircraft/flights?tail=N172AK").json()["flights"][0]
    assert len(client.get(f"/api/aircraft/flights/{f['id']}").json()["alerts"]) == 2
