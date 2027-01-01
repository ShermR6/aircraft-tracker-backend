"""Which runway: corridors at Denton (parallel) and DFW (parallel and crossing),
real recorded flights, and what the alerts say."""
from datetime import timedelta
from math import cos, radians, sin

import pytest

import test_flight_phase as phase
from test_flight_phase import fly  # noqa: F401  (fixture)

import flight_history
import runways as rw
import tracker as tracker_mod

DTO, DFW = rw.at_airport("KDTO"), rw.at_airport("KDFW")


def end(ends, ident):
    return next(e for e in ends if e["ident"] == ident)


def at(e, along, across=0.0, alt=None, kt=90, turn=0.0, t=0.0, ground=0):
    """A position `along` nm past a runway end and `across` nm right of its
    centreline, on a normal 3 degree path unless `alt` is given."""
    x = e["x"] + along * e["ux"] + across * e["uy"]
    y = e["y"] + along * e["uy"] - across * e["ux"]
    if alt is None:
        alt = max(0.0, -along) * 318 + 30
    return [t, e["lat0"] + y / 60, e["lon0"] + x / e["wide"], None if ground else alt, kt, (e["track"] + turn) % 360, ground, "f"]


def final(e, start=4.0, to=0.1, every=10, kt=90, across=0.0, t0=0.0):
    out, d, t = [], -start, t0
    while d <= to:
        out.append(at(e, d, across, kt=kt, t=t))
        d, t = d + kt / 3600 * every, t + every
    return out


@pytest.mark.parametrize("ends", [DTO, DFW], ids=["KDTO", "KDFW"])
def test_every_runway_end_landing_and_taking_off(ends):
    assert len(ends) == (4 if ends is DTO else 14)
    for e in ends:
        for across in (-0.04, 0.0, 0.04):
            assert rw.used(final(e, across=across), ends, False) == e["ident"]
            assert rw.used(final(e, across=across, to=-0.4), ends, False) == e["ident"]     # last heard on final
        climb = [at(e, d, alt=max(0, d - 0.4) * 500, t=d * 40) for d in (0.2, 0.5, 0.8, 1.2, 1.6)]
        assert rw.used(climb, ends, True) == e["ident"]


@pytest.mark.parametrize("ends", [DTO, DFW], ids=["KDTO", "KDFW"])
def test_corridors_of_parallel_runways_never_overlap(ends):
    for e in ends:
        for across in (i * 0.005 for i in range(-60, 61)):
            for along in (-4.8, -2.0, 0.3):      # (staggered ends: their strips start apart)
                p = at(e, along, across)
                x, y = (p[2] - e["lon0"]) * e["wide"], (p[1] - e["lat0"]) * 60
                off = {o["ident"]: abs(rw._across(o, x, y)) for o in ends
                       if rw._turn(o["track"], e["track"]) < rw.PARALLEL_DEG}
                found = rw._match([o for o in ends if o["ident"] in off], p[1], p[2], p[5], -rw.FINAL_NM, rw.END_NM)
                # Only ever the closest centreline's.
                assert found is None or off[found[0]["ident"]] == min(off.values()), (e["ident"], across, along)


def test_both_ends_are_the_same_width():
    l, r = end(DTO, "18L"), end(DTO, "36R")
    assert l["left"] == r["right"] == rw.SIDE_NM and l["right"] == pytest.approx(r["left"])


def test_crossing_another_corridor_is_not_landing_there():
    # Down the diagonal at DFW, over the north-south corridors, and the other way round.
    for e in DFW:
        for d in range(-50, 10, 2):
            m = rw._match(DFW, *(at(e, d / 10)[i] for i in (1, 2, 5)), -rw.FINAL_NM, rw.END_NM)
            assert m is None or m[0]["ident"] == e["ident"]


def test_base_leg_downwind_and_passing_over_do_not_count():
    e = end(DTO, "18L")
    assert rw.used([at(e, -1.0, d, alt=700, turn=-90, t=i * 5) for i, d in enumerate((0.4, 0.1, 0.0, -0.1))], DTO, False) is None
    assert rw.used([at(e, d, -0.8, alt=1000, turn=180, t=i * 10) for i, d in enumerate((1.0, 0.5, 0.0, -0.5))], DTO, False) is None
    assert rw.used([at(e, d, alt=4500, t=i * 10) for i, d in enumerate((-3.0, -2.0, -1.0, 0.0))], DTO, False) is None


def test_a_sidestep_and_a_stray_position():
    l, r = end(DTO, "18L"), end(DTO, "18R")
    swap = final(l, 4, -2) + final(r, 1.5, -0.1, t0=100)
    assert rw.used(swap, DTO, False) == "18R"
    stray = final(l, 3, -0.6)
    stray.append(at(r, -0.2, t=stray[-1][0] + 5))
    assert rw.used(stray, DTO, False) == "18L"


def test_the_next_lap_is_judged_by_itself():
    l, r = end(DTO, "18L"), end(DTO, "18R")
    first = final(r, 1, 0.6, kt=65) + [at(r, 1.2, alt=300, t=100)]
    assert rw.used(first + final(l, 0.7, 0.2, kt=65, t0=150), DTO, False) == "18L"


def test_a_short_final_heard_once():
    e = end(DTO, "18L")
    assert rw.used([at(e, -0.4, 0.01)], DTO, False) == "18L"
    assert rw.used([at(e, -0.4, 0.065)], DTO, False) is None           # between the two: not a guess


def test_taxiing_beside_a_runway_and_no_data():
    e = end(DTO, "18L")
    assert rw.used([at(e, d / 10, 0.03, kt=18, t=d * 10, ground=1) for d in range(8)], DTO, False) is None
    assert rw.used([], DTO, False) is None
    assert rw.used(final(e), (), False) is None
    assert rw.at_airport("NOPE") == rw.at_airport(None) == rw.from_config(None) == ()


def test_runways_saved_with_the_airport():
    saved = [{"leIdent": "9", "leLat": 40.0, "leLon": -90.01, "heIdent": "27", "heLat": 40.0, "heLon": -89.99},
             {"leIdent": "4", "leHdg": 40, "heIdent": "22"}]           # no positions: not used
    assert [e["ident"] for e in rw.from_config(saved)] == ["9", "27"]


def test_recorded_laps_through_the_tracker(fly, monkeypatch):
    """N20381 on 28 Dec 2026: touch-and-go and landing, both on 18R."""
    points = phase.N20381
    monkeypatch.setattr(flight_history, "recent", lambda owner, icao, seconds: [
        [p[0], p[1], p[2], p[3], p[4], p[5], 0, "f"] for p in points
        if p[0] <= (phase._Clock.at - phase.T0).total_seconds() - 1])
    found = []
    real = tracker_mod.UserTracker.runway_used
    monkeypatch.setattr(tracker_mod.UserTracker, "runway_used",
                        lambda self, *a: found.append((a[2], real(self, *a))) or found[-1][1])
    fly(points, correction=280)
    assert [f for f in found if not f[0]] == [(False, "18R")] * 2
    assert (True, "18R") in found


def test_what_the_alerts_say():
    t = tracker_mod.CloudAircraftTracker()
    note = {"type": "landing", "tail": "N1", "airport": "KDTO", "altitude": 643}
    landing = t.get_default_template("landing")
    assert t.format_message(landing, dict(note, runway="18L")).endswith("landed at **KDTO** – Runway 18L")
    assert t.format_message(landing, note).endswith("landed at **KDTO**")
    takeoff = dict(note, type="takeoff", speed=70)
    assert "from **KDTO** – Runway 36R\nAlt 643ft" in t.format_message(t.get_default_template("takeoff"), dict(takeoff, runway="36R"))
    assert "from **KDTO**\nAlt 643ft" in t.format_message(t.get_default_template("takeoff"), takeoff)
    for theirs in ("{tail} landed on {runway}", "{tail} landed ({runway})", "{tail} landed, **{runway}**", "{tail} landed {runway}"):
        assert t.format_message(theirs, note) == "N1 landed"


def test_recent_positions_of_a_flight():
    flight_history._open[("u9", "abc")] = {"points": [[float(s)] for s in (0, 100, 150, 250)]}
    try:
        assert flight_history.recent("u9", "ABC", 120) == [[150.0], [250.0]]
        assert flight_history.recent("u9", "def", 120) == []
    finally:
        del flight_history._open[("u9", "abc")]


def test_outlines_for_the_map():
    assert [o["runway"] for o in rw.outlines(DTO)] == ["18L/36R", "18R/36L"]
    assert len(rw.outlines(DFW)) == 7 and rw.outlines(()) == []
    for o, e in zip(rw.outlines(DTO), DTO[::2]):
        xy = [((lon - e["lon0"]) * e["wide"], (lat - e["lat0"]) * 60) for lon, lat in o["outline"]]
        assert [round(rw._along(e, *p), 2) for p in xy] == [-5, -5, round(e["length"] + 5, 2), round(e["length"] + 5, 2)]
        assert [round(rw._across(e, *p), 2) for p in xy] == [round(x, 2) for x in (-e["left"], e["right"], e["right"], -e["left"])]
