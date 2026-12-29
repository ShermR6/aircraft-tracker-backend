"""Landing and takeoff decisions: real recorded laps and the ways a position
can mislead. The clock is the tracker's own, moved by the tests."""
import asyncio
import time
from datetime import datetime, timedelta

import pytest

import test_api_integration as api  # noqa: F401  (stands in for the database)

import flight_phase as fp
import pressure
import tracker as tracker_mod

LAT0, LON0, ELEV = 33.201769, -97.197983, 643        # KDTO
T0 = datetime(2026, 12, 28, 18, 0, 0)

# N20381, 28 Dec 2026: (seconds, lat, lon, reported ft, kt, track). Lands and
# goes at about 150 s, unheard from 250 to 292 s on downwind and from 337 to
# 384 s on base, then lands. The old rules reported three extra landings and
# takeoffs in this. The pressure made altitudes read 280 ft low.
N20381 = [
    (8, 33.26162, -97.19951, 1500, 95, 180), (16, 33.25823, -97.19952, 1400, 94, 180),
    (25, 33.25433, -97.19962, 1400, 90, 182), (32, 33.251, -97.19968, 1300, 92, 181),
    (48, 33.24408, -97.20001, 1300, 93, 182), (54, 33.2416, -97.20009, 1200, 93, 182),
    (67, 33.23584, -97.20009, 1100, 91, 179), (74, 33.233, -97.2, 1000, 93, 180),
    (85, 33.2287, -97.19997, 900, 77, 179), (94, 33.22563, -97.19994, 900, 77, 179),
    (118, 33.21739, -97.20036, 700, 72, 181), (126, 33.21469, -97.20042, 600, 68, 181),
    (136, 33.21153, -97.20052, 500, 70, 181), (147, 33.2078, -97.20058, 400, 69, 182),
    (188, 33.1963, -97.2008, 500, 72, 182), (192, 33.1951, -97.20092, 600, 62, 182),
    (208, 33.19049, -97.20126, 800, 67, 185), (211, 33.18974, -97.20143, 800, 63, 196),
    (223, 33.18719, -97.20435, 900, 63, 279), (235, 33.18806, -97.20799, 1000, 67, 305),
    (247, 33.19263, -97.20896, 1100, 79, 2), (250, 33.19359, -97.20879, 1100, 83, 5),
    (292, 33.20974, -97.21301, 1200, 72, 358), (317, 33.21827, -97.21241, 1000, 68, 12),
    (322, 33.21954, -97.21219, 1000, 74, 27), (337, 33.22167, -97.20602, 800, 83, 90),
    (384, 33.20902, -97.20064, 500, 62, 183), (394, 33.20576, -97.20065, 400, 63, 180),
]


class _Clock(datetime):
    at = T0

    @classmethod
    def now(cls, tz=None):
        return cls.at

    @classmethod
    def utcnow(cls):
        return cls.at


@pytest.fixture
def fly(monkeypatch):
    """Runs positions through the alert logic a cycle at a time and returns
    [(seconds, alert)] for landings and takeoffs. A source repeats its last
    position for a minute, like FlyItalyADSB."""
    monkeypatch.setattr(tracker_mod, "datetime", _Clock)

    def run(points, correction=0.0, until=None, elevation=ELEV, repeats=60, kind=None, wind=None, at=(LAT0, LON0, "KDTO"),
            away=(), kinds=("landing", "takeoff"), full=False):
        monkeypatch.setattr(pressure, "correction_ft", lambda lat, lon: correction)
        monkeypatch.setattr(pressure, "_recent", lambda lat, lon: wind and pressure.Report(1013.25, 0, None, *wind))
        LAT0, LON0, code = at
        airspace = {"center_lat": LAT0, "center_lon": LON0, "field_elevation_ft_msl": elevation, "radius_nm": 10,
                    "floor_ft_agl": 0, "ceiling_ft_agl": 5000, "alert_distances_nm": [10.0, 5.0, 2.0]}
        ut = tracker_mod.UserTracker("u", {"airspace": airspace, "airport_code": code, "away_field_alerts": bool(away),
                                           "away_airports": set(away)},
                                     [{"icao24": "abc123", "tail_number": "N20381"}])
        out = []
        for s in range(10, (until or points[-1][0] + 200) + 1, 10):
            _Clock.at = T0 + timedelta(seconds=s)
            heard = [p for p in points if p[0] <= s - 1]
            notes = []
            if heard and s - heard[-1][0] <= repeats:
                t, lat, lon, alt, gs, track = heard[-1]
                ac = {"lat": lat, "lon": lon, "alt_baro": alt, "gs": gs, "track": track, "seen_pos": s - t,
                      **(kind or {})}
                notes += asyncio.run(ut.check_and_notify(tracker_mod._aircraft_from_adsb("abc123", "N20381", ac, airspace)))
            notes += ut.landed_unheard("abc123")
            out += [(s, n if full else n["type"]) for n in notes if n["type"] in kinds]
        return out
    return run


def final(*rows, track=180, at=(LAT0, LON0, ELEV)):
    LAT0, LON0, ELEV = at
    return _final(rows, track, LAT0, LON0, ELEV)


def _final(rows, track, LAT0, LON0, ELEV):
    """Positions north of the field: (seconds, nm, height above the field, kt[, track])."""
    return [(r[0], LAT0 + r[1] / 60.0, LON0, r[2] if r[2] == "ground" else ELEV + r[2], r[3], r[4] if len(r) > 4 else track)
            for r in rows]


def test_real_laps_report_each_landing_and_takeoff_once(fly):
    events = fly(N20381, correction=280)
    assert [e for _, e in events] == ["landing", "takeoff", "landing"]
    assert 130 <= events[0][0] <= 175 and 188 <= events[1][0] <= 210 and 384 <= events[2][0] <= 430


@pytest.mark.parametrize("miss", [-405, 0, 280, 444])
def test_the_same_whatever_the_air_pressure(fly, miss):
    """What the transponder reports shifts with the pressure; the alerts do not."""
    laps = [(t, la, lo, alt + 280 - miss, gs, tr) for t, la, lo, alt, gs, tr in N20381]
    assert [e for _, e in fly(laps, correction=miss)] == ["landing", "takeoff", "landing"]


def test_unheard_on_downwind_is_not_a_landing(fly):
    pattern = final((10, 0.9, 700, 85, 0), (20, 1.1, 750, 85, 0), (75, 2.0, 700, 85, 0), (95, 2.2, 600, 80, 90))
    assert fly(pattern, until=100) == []


def test_unheard_far_out_and_low_is_not_a_landing_after_30_s(fly):
    """N7231Q on 28 Dec: "landed" 2.5 nm out at 95 kt, "took off" 20 s later."""
    pts = final((10, 3.3, 760, 98), (30, 2.99, 660, 98), (50, 2.54, 460, 95), (100, 1.66, 500, 90), (104, 1.6, 480, 84),
                (125, 1.0, 200, 70))
    assert [e for _, e in fly(pts, until=130)] == []
    assert [e for _, e in fly(pts, until=300)] == ["landing"]


def test_a_departure_that_goes_unheard_has_not_landed(fly):
    pts = final((10, 0.1, "ground", 10, 0), (30, 0.4, 200, 70, 0), (40, 0.6, 320, 75, 0), (50, 0.8, 420, 80, 0))
    assert [e for _, e in fly(pts, until=400)] == ["takeoff"]


def test_rolling_and_taxiing_is_not_a_takeoff(fly):
    """Many trainers never say "ground"; 100 ft steps and gusts must not flip it."""
    pts = final((10, 1.0, 180, 65), (20, 0.8, 110, 62), (30, 0.5, 20, 58), (40, 0.3, 0, 52), (50, 0.2, 100, 48),
                (60, 0.1, 0, 25), (80, 0.1, 100, 12), (100, 0.15, 0, 18))
    assert [e for _, e in fly(pts)] == ["landing"]


def test_a_slow_final_into_a_strong_wind_has_not_landed(fly):
    """N584SF on 28 Dec: "landed" 1.3 nm out, 49 kt over the ground at 400 ft."""
    pts = final((10, 1.6, 700, 55), (20, 1.4, 500, 50), (30, 1.3, 400, 48), (40, 1.2, 380, 45), (50, 1.06, 300, 46))
    assert fly(pts, until=60) == []


def test_an_older_position_after_a_newer_one_is_ignored(fly, monkeypatch):
    fly(final((10, 5, 1500, 90)))
    airspace = {"center_lat": LAT0, "center_lon": LON0, "field_elevation_ft_msl": ELEV, "radius_nm": 10,
                "floor_ft_agl": 0, "ceiling_ft_agl": 5000, "alert_distances_nm": [2.0]}
    ut = tracker_mod.UserTracker("u", {"airspace": airspace, "airport_code": "KDTO"}, [{"icao24": "abc123", "tail_number": "N1"}])

    def see(at, nm, alt, gs, age):
        _Clock.at = T0 + timedelta(seconds=at)
        ac = {"lat": LAT0 + nm / 60, "lon": LON0, "alt_baro": alt, "gs": gs, "track": 180, "seen_pos": age}
        return [n["type"] for n in asyncio.run(ut.check_and_notify(
            tracker_mod._aircraft_from_adsb("abc123", "N1", ac, airspace)))]
    see(100, 1.0, ELEV + 250, 70, 1)
    assert see(140, 0.2, "ground", 40, 1) == ["landing"]         # adsb.lol: on the runway
    assert see(150, 0.7, ELEV + 200, 70, 30) == []               # FlyItalyADSB, 20 s behind: on final


def test_called_early_then_still_on_final_is_one_landing_and_no_takeoff(fly):
    pts = final((10, 1.6, 400, 70), (20, 1.3, 290, 70), (95, 1.0, 280, 60), (105, 0.9, 200, 60), (120, 0.6, 20, 55),
                (130, 0.4, 0, 50))
    assert [e for _, e in fly(pts)] == ["landing"]


def test_one_glitch_of_ground_in_the_air_is_not_a_landing(fly):
    pts = final((10, 2.0, 1000, 90), (20, 1.8, "ground", 90), (30, 1.6, 950, 90), (40, 1.4, 940, 90))
    assert fly(pts, until=50) == []
    twice = final((10, 2.0, 1000, 90), (20, 1.0, "ground", 90), (30, 0.8, "ground", 80))
    assert [e for _, e in fly(twice, until=40)] == ["landing"]


def test_without_a_pressure_report_laps_still_count(fly):
    laps = [(t, la, lo, alt + 280, gs, tr) for t, la, lo, alt, gs, tr in N20381]
    laps += [(150, LAT0, LON0, "ground", 45, 182), (400, LAT0, LON0, "ground", 30, 182)]
    assert [e for _, e in fly(sorted(laps), correction=None)] == ["landing", "takeoff", "landing"]


def test_a_long_silence_never_blocks_the_next_landing(fly):
    """No alert waits on another: with the takeoff unseen, the next arrival
    still reports."""
    pts = final((10, 1.0, 200, 65), (20, 0.8, 100, 62), (30, 0.4, 0, 50), (2000, 4, 1200, 90), (2030, 1.0, 200, 65),
                (2050, 0.5, 0, 55))
    assert [e for _, e in fly(pts)].count("landing") == 2


# ── any aircraft, any airport ────────────────────────────────────────────────

HELICOPTER = {"category": "A7", "t": "R44"}
KASE, KGLE, KDFW = (39.2232, -106.869, 7820), (33.6514, -97.197, 845), (32.8968, -97.038, 607)


def test_a_helicopter_hovering_or_working_slowly_has_not_landed(fly):
    pts = final((10, 1.0, 500, 60), (20, 0.8, 300, 20), (30, 0.8, 300, 5), (40, 0.8, 280, 8), (50, 0.6, 150, 25))
    assert fly(pts, until=60, kind=HELICOPTER) == []
    assert fly(pts, until=60, kind={"t": "R44"}) == [], "known by its type when it sends no category"


def test_a_helicopter_lands_and_lifts_off_slowly(fly):
    pts = final((10, 0.8, 300, 40), (20, 0.4, 120, 25), (30, 0.2, 40, 8), (60, 0.2, 0, 0), (200, 0.2, 200, 5, 0),
                (210, 0.3, 400, 30, 0))
    assert [e for _, e in fly(pts, until=220, kind=HELICOPTER)] == ["landing", "takeoff"]


def test_a_jet_lands_and_departs(fly):
    pts = final((10, 6, 1900, 190), (30, 5, 1500, 160), (60, 3.7, 1100, 140), (90, 2.5, 700, 135), (110, 1.7, 400, 132),
                (125, 1.1, 180, 130), (135, 0.75, 60, 128), (150, 0.2, 0, 90), (180, 0.2, "ground", 20),
                (900, 0.1, "ground", 60, 0), (925, 0.7, 350, 160, 0), (935, 1.2, 900, 180, 0))
    events = fly(pts, until=940, kind={"category": "A3"})
    assert [e for _, e in events] == ["landing", "takeoff"] and 130 <= events[0][0] <= 150


def test_a_light_aircraft_nearly_standing_still_in_a_gale_has_not_landed(fly):
    pts = final((10, 1.4, 450, 34), (20, 1.3, 390, 28), (30, 1.2, 350, 27), (40, 1.1, 330, 26))
    assert fly(pts, until=45, wind=(180.0, 35.0, 45.0)) == []
    assert [e for _, e in fly(pts, until=45)] == ["landing"], "with no wind, 28 kt is not flying"


def test_a_high_airport_and_a_wrong_saved_elevation(fly):
    at = (KASE[0], KASE[1], "KASE")
    pts = final((10, 1.4, 260, 80), (20, 1.1, 150, 75), (30, 0.8, 40, 70), (40, 0.4, 0, 55), (300, 0.1, 0, 40, 0),
                (320, 0.6, 250, 75, 0), at=KASE)
    for saved in (7820, 0, 782):
        assert [e for _, e in fly(pts, until=330, at=at, elevation=saved)] == ["landing", "takeoff"], saved


def test_lost_on_final_at_a_chosen_airport_uses_its_own_elevation(fly):
    """KGLE is 202 ft higher than KDTO: measured from KDTO this was 380 ft up."""
    pts = final((10, 1.6, 420, 75), (20, 1.4, 300, 72), (30, 1.1, 180, 70), at=KGLE)
    got = fly(pts, until=200, away=["KGLE"], full=True)
    assert [(n["type"], n["airport"]) for _, n in got] == [("landing", "KGLE")] and got[0][0] <= 100
    assert fly(pts, until=200) == [], "not a chosen airport"


def test_a_long_runway_far_from_the_centre_of_a_hub(fly):
    pts = final((10, 4.0, 700, 140), (30, 3.2, 450, 138), (50, 2.45, 200, 135), (60, 2.1, 30, 130), at=KDFW)
    # event_field places it: within 3 nm and nearest to KDFW
    assert [e for _, e in fly(pts, until=80, at=(KDFW[0], KDFW[1], "KDFW"), elevation=607, kind={"category": "A5"})] == ["landing"]


def test_airports_know_their_elevation_and_runways():
    import airports
    a = airports.details("kdto")
    assert a["elevation_ft"] == 643 and 0.5 < a["half_nm"] < 0.65
    assert airports.details("nowhere") is None and airports.at_field(None, None) is None
    assert airports.at_field(33.0516, -97.2321, "52F")["elevation_ft"] == 643      # a small strip, by its FAA name
    assert airports.at_field(LAT0, LON0, "MYSTRIP")["named"] is False
    assert airports.at_field(LAT0, LON0, "KASE")["ident"] == "KDTO", "the name is not where the field is"
    strip = {"center_lat": LAT0, "center_lon": LON0, "field_elevation_ft_msl": 700,
             "airport": airports.at_field(LAT0, LON0, "MYSTRIP")}
    assert tracker_mod._field_elevation(strip) == 700, "a custom field keeps what its owner saved"


# ── ETA ──────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("nm,kt,low,high", [(10, 95, 7, 8), (5, 95, 4, 5), (2, 80, 1, 2), (10, 220, 3, 5), (20, 250, 5, 7),
                                            (5, 60, 6, 7), (3, None, 2, 3), (1, 5, 1, 3), (0, 90, 1, 1)])
def test_the_eta_follows_the_aircrafts_own_speed(nm, kt, low, high):
    import eta
    assert low <= eta.shown(nm, kt) <= high


def test_an_arrival_is_noted_with_the_wind_and_nothing_about_whose(fly, monkeypatch):
    import eta
    from models import ArrivalEta
    monkeypatch.setattr(eta, "_pending", [])
    monkeypatch.setattr(eta, "_last_prune", None)
    pts = final((10, 8.2, 1800, 95), (50, 7.2, 1700, 95), (90, 6, 1500, 95), (110, 5.1, 1400, 95), (200, 2.6, 800, 90),
                (220, 2.1, 600, 85), (250, 1.3, 280, 75), (270, 0.8, 40, 68))
    fly(pts, until=280, wind=(180.0, 12.0, 18.0), kind={"category": "A1"})
    api._db_mod.Base.metadata.create_all(api._engine)
    api._shared.query(ArrivalEta).delete(); api._shared.commit()
    eta.flush(api._SessionLocal)
    rows = api._shared.query(ArrivalEta).order_by(ArrivalEta.nm.desc()).all()
    assert [r.ring for r in rows] == ["5nm", "2nm"] and eta._pending == []
    assert (rows[0].field, rows[0].category, rows[0].wind_dir, rows[0].wind_kt, rows[0].gust_kt) == ("KDTO", "A1", 180, 12, 18)
    assert 2 <= rows[0].actual_min <= 3
    assert not {"tail", "owner", "user_id", "icao24"} & set(ArrivalEta.__table__.columns.keys())


def test_one_bad_record_does_not_hold_up_the_others(monkeypatch):
    import eta
    from models import ArrivalEta
    good = dict(at=T0, field="KDTO", ring="5nm", nm=5.0, speed_kt=95, eta_min=4.4, actual_min=4.6)
    monkeypatch.setattr(eta, "_pending", [dict(good), dict(good, ring=None), dict(good, nm=2.0)])
    monkeypatch.setattr(eta, "_last_prune", None)
    api._db_mod.Base.metadata.create_all(api._engine)
    api._shared.query(ArrivalEta).delete(); api._shared.commit()
    eta.flush(api._SessionLocal)
    assert sorted(r.nm for r in api._shared.query(ArrivalEta)) == [2.0, 5.0] and eta._pending == []


@pytest.mark.parametrize("speed", [float("nan"), float("inf"), -5, 10 ** 400, "fast", True, [1]])
def test_a_nonsense_speed_is_no_speed(speed):
    import eta
    import ground_state
    assert eta.shown(5, speed) == eta.shown(5, None)
    state = {}
    eta.note(state, T0, "KDTO", "5nm", 5.0, speed, 4.0, None, (None, float("nan"), None))
    assert state["eta_notes"][0]["speed_kt"] is None and state["eta_notes"][0]["wind_kt"] is None
    fix = ground_state.clean_positions({"abc123": {"lat": 33.2, "lon": "-97.2", "speed": speed, "heading": 180}, "x": 5})
    assert fix == {"abc123": {"lat": 33.2, "lon": -97.2, "speed": None, "heading": 180}}


# ── the receiver ─────────────────────────────────────────────────────────────

def test_a_receiver_calling_a_slow_final_ground_is_not_believed(monkeypatch):
    monkeypatch.setattr(pressure, "correction_ft", lambda lat, lon: 0.0)
    airspace = {"center_lat": LAT0, "center_lon": LON0, "field_elevation_ft_msl": ELEV}
    base = {"lat": LAT0 + 1.2 / 60, "lon": LON0, "speed": 46, "heading": 180, "on_ground": True, "altitude": ELEV}
    slow = tracker_mod._aircraft_from_ground("a", "N1", dict(base, alt_baro=1050), airspace)
    assert fp.is_on_ground(tracker_mod._fix(slow, airspace), False) is False
    flagged = tracker_mod._aircraft_from_ground("a", "N1", dict(base, alt_baro=None), airspace)
    assert fp.is_on_ground(tracker_mod._fix(flagged, airspace), False) is True


def test_a_receiver_clock_running_fast_does_not_silence_the_network():
    airspace = {"center_lat": LAT0, "center_lon": LON0, "field_elevation_ft_msl": ELEV}
    now = datetime.utcnow()
    base = {"lat": LAT0, "lon": LON0, "speed": 80, "heading": 180, "on_ground": False, "altitude": 1500}
    for stamp in ((now + timedelta(days=400)).isoformat(), (now + timedelta(hours=1)).isoformat() + "Z", "9999-12-31T23:59:59",
                  "0001-01-01T00:00:00+14:00", "junk", None):
        at = tracker_mod._aircraft_from_ground("a", "N1", dict(base, updated_at=stamp), airspace)["fix_at"]
        assert at.tzinfo is None and at <= datetime.utcnow(), stamp
    ahead = (now + timedelta(hours=5)).isoformat() + "+06:00"         # an hour ago, told in local time
    at = tracker_mod._receiver_time(ahead)
    assert abs((now - at).total_seconds() - 3600) < 5
    assert tracker_mod._fresh_ground_fix(dict(base, updated_at="junk")) is None


# ── air pressure ─────────────────────────────────────────────────────────────

def _station(lat, lon, altim, age=600, **more):
    return dict({"lat": lat, "lon": lon, "altim": altim, "obsTime": time.time() - age}, **more)


def test_the_nearest_recent_station_is_used():
    rows = [_station(33.6, -97.2, 1001), _station(33.21, -97.2, 1024.5, elev=199), _station(33.2, -97.2, 990, age=5 * 3600),
            _station(33.2, -97.2, None), {"nonsense": 1}]
    found = pressure.nearest_report(rows, LAT0, LON0, time.time())
    assert found.hpa == 1024.5 and round(found.elevation_ft) == 653
    assert pressure.nearest_report([], LAT0, LON0, time.time()) is None
    assert pressure.nearest_report({"error": "x"}, LAT0, LON0, time.time()) is None


def test_correction_and_its_age(monkeypatch):
    key = pressure._key(LAT0, LON0)
    monkeypatch.setitem(pressure._reports, key, pressure.Report(1023.25, time.time(), 653.0))
    assert pressure.correction_ft(LAT0, LON0) == pytest.approx(273)
    monkeypatch.setitem(pressure._reports, key, pressure.Report(1023.25, time.time() - 4 * 3600, 653.0))
    assert pressure.correction_ft(LAT0, LON0) is None
    assert pressure.correction_ft(0, 0) is None


def test_an_elevation_never_filled_in_comes_from_the_station(monkeypatch):
    monkeypatch.setitem(pressure._reports, pressure._key(LAT0, LON0), pressure.Report(1013.25, time.time(), 653.0))
    at = {"center_lat": LAT0, "center_lon": LON0}
    assert tracker_mod._field_elevation(dict(at, field_elevation_ft_msl=0)) == 653
    assert tracker_mod._field_elevation(dict(at, field_elevation_ft_msl=643)) == 643
    assert tracker_mod._field_elevation({"center_lat": 0, "center_lon": 0, "field_elevation_ft_msl": None}) == 0


def test_a_failed_weather_request_is_quiet(monkeypatch):
    class Broken:
        async def __aenter__(self): raise OSError("no network")
        async def __aexit__(self, *a): return False
    monkeypatch.setattr(pressure.aiohttp, "ClientSession", Broken)
    monkeypatch.setattr(pressure, "_asked", {})
    asyncio.run(pressure.refresh([(LAT0, LON0), (None, None)]))


def test_wind_from_a_report():
    get = lambda **w: pressure.nearest_report([_station(LAT0, LON0, 1013, **w)], LAT0, LON0, time.time())
    assert get(wdir=210, wspd=12, wgst=20)[3:] == (210, 12, 20)
    assert get(wdir="VRB", wspd=4)[3:] == (None, 4, None)
    assert get(wdir=0, wspd=0)[3:] == (None, 0, None)
    assert get()[3:] == (None, None, None)


def test_only_a_headwind_counts(monkeypatch):
    monkeypatch.setitem(pressure._reports, pressure._key(LAT0, LON0), pressure.Report(1013, time.time(), None, 180.0, 20.0))
    assert pressure.headwind_kt(LAT0, LON0, 180) == pytest.approx(20)
    assert pressure.headwind_kt(LAT0, LON0, 90) == pytest.approx(0, abs=1e-6)
    assert pressure.headwind_kt(LAT0, LON0, 0) == 0 and pressure.headwind_kt(LAT0, LON0, None) == 0
    assert pressure.headwind_kt(0, 0, 180) == 0
