"""Arriving, departing or away: which aircraft get ring alerts, on recorded
flights, made-up ones and the clock itself.

data/recorded_flights.json: positions from FlyItalyADSB (flyitalyadsb.com),
CC BY-SA 4.0, 22-29 Dec 2026, thinned to one every 8 s or so.
"""
import json
import math
import os

import pytest

import airports
import arrivals
from test_flight_phase import ELEV, LAT0, LON0, fly  # noqa: F401  (fly: fixture)

RINGS = ("10nm", "5nm", "2nm")
with open(os.path.join(os.path.dirname(__file__), "data", "recorded_flights.json"), encoding="utf-8") as f:
    RECORDED = json.load(f)


# ── recorded flights ─────────────────────────────────────────────────────────

@pytest.mark.parametrize("name, expected", [
    # N7231Q, 29 Dec: first heard after a restart, already flying south; turned
    # north past the field and "crossed 2 nm".
    ("south_departure_turns_north", []),
    ("departs_over_the_field", []),
    # Last heard 14.8 nm out, then 90 minutes later at the runway: "10nm", "5nm" and "2nm" in 9 s.
    ("heard_again_90_min_later_at_the_runway", []),
    # Took off, went out to 15.0 nm and came back: no 10 nm alert, which re-armed at 16.
    ("out_to_15_nm_and_back", ["10nm", "5nm", "2nm"]),
    ("circling_13_to_15_nm_out", []),
    ("airliner_passes_high_then_lands", ["10nm", "5nm", "2nm"]),
    ("business_jet_passes_over", []),
])
def test_recorded_flights(fly, name, expected):
    flight = RECORDED[name]
    code, lat, lon, elevation = flight["field"]
    points = [tuple(p) for p in flight["points"]]
    events = fly(points, correction=flight["correction"], elevation=elevation, at=(lat, lon, code),
                 kind={"category": flight.get("category", "A1")}, kinds=RINGS, until=points[-1][0] + 200)
    assert [e for _, e in events] == expected


# ── made-up flights ──────────────────────────────────────────────────────────

GROUND = ("ground", 120)


def path(start, *legs):
    """Straight legs, a position every 5 s. Points are (nm east, nm north, feet
    above the field); each leg adds the speed to get there."""
    x, y, h = start
    t, out = 5, []

    def at(x, y):
        return LAT0 + y / 60, LON0 + x / 60 / math.cos(math.radians(LAT0))
    for leg in legs:
        if leg[0] == "ground":
            for _ in range(leg[1] // 5):
                out.append((t, *at(x, y), "ground", 5, 0))
                t += 5
            continue
        X, Y, H, kt = leg
        steps = max(1, round(math.hypot(X - x, Y - y) / kt * 720))
        track = math.degrees(math.atan2(X - x, Y - y)) % 360
        for i in range(1, steps + 1):
            f = i / steps
            out.append((t, *at(x + (X - x) * f, y + (Y - y) * f), ELEV + h + (H - h) * f, kt, track))
            t += 5
        x, y, h = X, Y, H
    return out


LAND = ((0, -.3, 0, 80), GROUND)
ALL = ["10nm", "5nm", "2nm"]


@pytest.mark.parametrize("points, expected", [
    # The upwind goes past 2 nm south, then crosswind, downwind and away north.
    (path((0, 0, 0), GROUND, (0, -2.7, 1200, 90), (1, -2.7, 1500, 90), (1, 12, 2500, 100)), []),
    (path((0, -.8, 500), (0, -2.7, 1000, 90), (1, -2.7, 1000, 90), (1, 12, 1000, 100)), []),
    (path((0, -3.2, 700), (0, -3.9, 1100, 90), (1, -3.9, 1100, 90), (1, 14, 1100, 100)), []),
    (path((0, 0, 0), GROUND, (0, -7, 1500, 95), (.8, -7, 1500, 95), (.8, 14, 1500, 100)), []),
    # Round the circuit, wide.
    (path((0, 0, 0), GROUND, (0, -2.7, 1000, 90), (1, -2.7, 1000, 90), (1, 1.5, 1000, 90), (0, 1.5, 500, 80), (0, .3, 0, 65),
          GROUND), []),
    # 4 nm out for 20 minutes, then home.
    (path((0, 0, 0), GROUND, (0, -4, 2500, 95), *[(1, -4, 2500, 95), (0, -4, 2500, 95)] * 15, *LAND), ["2nm"]),
    (path((0, -16, 3000), *LAND), ALL),
    (path((12, 8, 3000), (1, 1.2, 1000, 100), (1, -1, 1000, 85), (0, -1, 500, 75), (0, -.2, 0, 65), GROUND), ALL),
    (path((-6, -18, 5000), (0, -11, 3200, 200), (0, -.5, 0, 145), GROUND), ALL),
    # Overhead at 2,000 ft, then down into the circuit.
    (path((0, -14, 2500), (0, 0, 2000, 95), (-1, .5, 1000, 85), (-.8, -1, 1000, 85), (0, -1, 500, 75), (0, -.2, 0, 65), GROUND),
     ALL),
    # Went around: the same arrival.
    (path((0, -16, 3000), (0, -.3, 150, 95), (0, 2.6, 1100, 85), (1, 2.6, 1100, 90), (1, -1.3, 1000, 90), (0, -1.3, 500, 75),
          *LAND), ALL),
    (path((-20, 1, 9000), (20, 1, 9000, 300)), []),
    (path((-20, 8, 2500), (20, 8, 2500, 120)), []),
], ids=["south then north", "takeoff unheard", "first heard 3 nm out", "back past the field", "wide circuit", "practice area",
        "straight in", "joins downwind", "airliner", "overhead join", "go-around", "airliner overhead", "passes 8 nm away"])
def test_made_up_flights(fly, points, expected):
    assert [e for _, e in fly(points, kinds=RINGS, wind=(None, None, None), until=points[-1][0] + 100)] == expected


# ── the clock ────────────────────────────────────────────────────────────────

class Plane:
    """Positions 10 s apart unless told otherwise; 1,000 ft up, 100 kt."""
    def __init__(self):
        self.state, self.t, self.nm = {}, 0, None

    def at(self, nm, off=0, after=10, agl=1000.0, **k):
        self.t += after
        ok = arrivals.update(self.state, self.t, nm, self.nm, off, agl, True, 100.0,
                             arrivals.note_height(self.state, self.t, agl), **k)
        self.nm = nm
        return self.state["status"], ok


def heading_in(seconds, start=9.0):
    p = Plane()
    for i in range(seconds // 10 + 1):
        last = p.at(start - i * 0.28)
    return p, last


def test_arriving_only_after_heading_in_for_45_s():
    assert heading_in(40)[1] == ("away", False)
    assert heading_in(50)[1] == ("arriving", True)


@pytest.mark.parametrize("nm, off", [(7.8, 120), (8.2, 0)], ids=["points elsewhere", "gets further away"])
def test_a_break_starts_the_clock_again(nm, off):
    p, _ = heading_in(40)                               # at 7.88 nm
    assert p.at(nm, off) == ("away", False)
    for i in range(1, 5):
        assert p.at(nm - i * 0.28)[0] == "away"
    assert p.at(nm - 5 * 0.28)[0] == "away" or off == 0
    assert p.at(nm - 6 * 0.28) == ("arriving", True)


def test_a_position_that_is_not_newer_is_no_break():
    """The second source is up to 5 s behind."""
    p, _ = heading_in(30)
    p.at(8.3, after=-4, older=True)
    p.at(7.8, after=14)
    assert p.at(7.5)[0] == "arriving"


def test_a_short_turn_holds_the_alert_and_a_long_one_ends_the_arrival():
    p, _ = heading_in(60)
    assert p.at(7.2, 120) == ("arriving", False)
    assert p.at(7.0, 10) == ("arriving", True)          # back within a minute
    for _ in range(7):
        last = p.at(7.0, 120)
    assert last == ("away", False)
    assert p.at(6.8, 0) == ("away", False)              # and the 45 s again


def held(nm=3.4):
    """Arriving, and in as far as this."""
    p, _ = heading_in(60, start=nm + 1.68)
    assert p.at(nm) == ("arriving", True)
    return p


def test_joining_the_pattern_is_still_arriving():
    """N20381, 30 Dec 2026: turned north 3.4 nm out to join a wide final, and
    was "away" for 90 s until it was on it."""
    p = held()
    for i in range(12):                                 # two minutes, pointing elsewhere
        assert p.at(3.4 + i * 0.1, 110) == ("arriving", False)      # and no ring alert meanwhile
    assert p.at(4.3, 0) == ("arriving", True)


def test_inside_5_nm_it_arrives_until_it_leaves():
    p = held()
    for nm in (3.8, 4.4, 5.0, 5.4, 5.9):
        assert p.at(nm, 170, after=30) == ("arriving", False)
    assert p.at(6.1, 170) == ("away", False)


def test_inside_5_nm_a_landing_next_door_is_not_an_arrival():
    p = held(4.0)
    assert p.at(4.1, 90, elsewhere=True)[0] == "arriving"
    assert p.at(4.2, 90, after=61, elsewhere=True)[0] == "away"


def test_going_around_is_departing():
    p = held()
    assert p.at(1.0, after=80, agl=300.0)[0] == "arriving"
    for agl in (500.0, 750.0, 1000.0):
        last = p.at(1.0, 170, after=30, agl=agl)
    assert last == ("departing", False)


def test_landing_elsewhere_stops_the_clock():
    p, _ = heading_in(60)
    arrivals.on_ground(p.state)
    assert p.at(7.0, 0, after=600) == ("away", False)


def test_going_to_another_airport():
    """DFW and Dallas Love are 10 nm apart."""
    dfw, dal = airports.details("KDFW"), airports.details("KDAL")
    lat, lon = dfw["lat"] + 6 / 60, dfw["lon"]          # 6 nm north of DFW, southbound, descending
    going = dict(alt_ft=dfw["elevation_ft"] + 1900, rate_fpm=-700)
    assert airports.heading_to_another(lat, lon, 180.0, going["alt_ft"], going["rate_fpm"], dal["lat"], dal["lon"], "KDAL")
    assert not airports.heading_to_another(lat, lon, 180.0, going["alt_ft"], going["rate_fpm"], dfw["lat"], dfw["lon"], "KDFW")
    # Pointed at Love Field instead.
    assert not airports.heading_to_another(lat, lon, 134.0, going["alt_ft"], going["rate_fpm"], dal["lat"], dal["lon"], "KDAL")
    assert not airports.heading_to_another(lat, lon, 180.0, None, None, dal["lat"], dal["lon"], "KDAL")
