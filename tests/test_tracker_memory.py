"""A restart must not lose what is known about an aircraft."""
import asyncio
from dataclasses import replace
from datetime import datetime, timedelta

import pytest

import test_gs_and_adsb_together as g
from test_api_integration import _fresh_db  # noqa: F401  (autouse: clean database per test)

import tracker_memory as tm
from models import TrackerMemory

db, main, UID, ICAO = g.db, g.main, g.UID, g.ICAO


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setattr(tm, "_loaded", {})
    monkeypatch.setattr(tm, "_written", {})
    monkeypatch.setattr(tm, "_next_prune", None)


def ut():
    return main.tracker.user_trackers[UID]


def restart(away=timedelta(0)):
    """Save, forget everything, come back `away` later."""
    tm.save(db, main.tracker.user_trackers)
    if away:
        row = db.get(TrackerMemory, (UID, ICAO))
        old = tm._back(row.memory["state"]["fix"])
        row.memory = dict(row.memory, state=dict(row.memory["state"], fix=tm._plain(replace(old, at=old.at - away))))
        db.commit()
    main.tracker.user_trackers.clear()
    tm._written.clear()
    assert tm.load(db) == 1
    main.tracker._network_down_at = datetime.utcnow()
    asyncio.run(main.tracker.update_user_aircraft(UID, db))
    tm.loading_done()


def test_a_parked_aircraft_still_reports_its_takeoff_and_no_ring(monkeypatch):
    """N7231Q on 29 Dec: landed, a deploy, then no takeoff and a false 2 nm."""
    sent = g._setup(monkeypatch, rings=(10, 5, 2))
    g.adsb_at(1.5, alt=1500, gs=75); g.cycle()
    g.adsb_at(0.2, alt="ground", gs=20); g.cycle()
    assert sent == ["landing"]
    g.adsb_gone()
    restart()
    g.later(30)
    g.adsb_at(0.5, alt=1000, gs=70, track=0); g.cycle()
    g.adsb_at(2.6, alt=2400, gs=100, track=0); g.cycle()
    g.adsb_at(1.9, alt=2400, gs=100, track=180); g.cycle()
    assert sent == ["landing", "takeoff"]


def test_an_arrival_across_a_restart_gets_each_alert_once(monkeypatch):
    sent = g._setup(monkeypatch, rings=(10, 5, 2))
    for nm in (12, 9.8):
        g.adsb_at(nm); g.cycle(after=60)
    restart()
    for nm in (9.5, 5.5, 4.9):
        g.adsb_at(nm); g.cycle(after=60)
    restart()
    for nm in (4.6, 1.8):
        g.adsb_at(nm, alt=1500, gs=80); g.cycle(after=60)
    g.adsb_at(0.2, alt="ground", gs=40); g.cycle(after=60)
    assert sent == ["10nm", "5nm", "2nm", "landing"]


def test_a_ring_crossed_during_the_restart_still_fires(monkeypatch):
    sent = g._setup(monkeypatch, rings=(10, 5, 2))
    for nm in (12, 9.8, 5.6):
        g.adsb_at(nm); g.cycle(after=60)
    restart()
    g.adsb_at(4.8); g.cycle(after=60)
    assert sent == ["10nm", "5nm"]


def test_the_status_and_its_clock_survive_a_restart(monkeypatch):
    """Heading in for 30 s before the restart and 20 s after it is 50 s."""
    sent = g._setup(monkeypatch, rings=(10, 5, 2))
    g.adsb_at(11.5); g.cycle()
    g.adsb_at(10.6); g.cycle(after=30)
    assert ut().aircraft_state[ICAO]["status"] == "away"
    restart()
    g.adsb_at(10.1); g.cycle(after=20)
    assert ut().aircraft_state[ICAO]["status"] == "arriving" and sent == ["10nm"]


def test_on_final_at_the_restart_is_not_landed_for_the_downtime(monkeypatch):
    sent = g._setup(monkeypatch, rings=(10, 2))
    g.adsb_at(1.2, alt=1000, gs=75); g.cycle()
    g.adsb_gone()
    restart(away=timedelta(minutes=3))
    g.cycle(); g.cycle()
    assert sent == [], "nobody was listening: silence starts now"
    main.tracker._network_down_at = None
    g.last_heard(95); g.cycle()
    assert sent == ["landing"]


def test_landed_during_a_long_outage_is_known_but_not_announced(monkeypatch):
    sent = g._setup(monkeypatch, rings=(10, 2))
    g.adsb_at(1.2, alt=1000, gs=75); g.cycle()
    g.adsb_gone()
    restart(away=timedelta(hours=2))
    main.tracker._network_down_at = None
    g.cycle()
    assert sent == [] and ut().aircraft_state[ICAO]["on_ground"] is True
    g.adsb_at(0.4, alt=950, gs=70, track=0); g.cycle()
    assert sent == ["takeoff"]


def test_only_changes_are_written_and_the_untracked_are_dropped(monkeypatch):
    g._setup(monkeypatch)
    g.adsb_at(6); g.cycle()
    now = datetime.utcnow()
    assert tm.save(db, main.tracker.user_trackers, now) == 1
    assert tm.save(db, main.tracker.user_trackers, now) == 0
    g.adsb_at(5.6); g.cycle()
    assert tm.save(db, main.tracker.user_trackers, now) == 1
    db.add(TrackerMemory(owner="gone", icao24="ffffff", saved_at=now, memory={})); db.commit()
    tm.save(db, main.tracker.user_trackers, now + timedelta(hours=2))
    assert [r.owner for r in db.query(TrackerMemory)] == [UID]
    tm.save(db, {}, now + timedelta(days=3))
    assert db.query(TrackerMemory).count() == 1, "no trackers at all is not a reason to forget"


@pytest.mark.parametrize("memory", [{}, {"state": {}}, {"state": {"on_ground": True, "fix": {"fix": {"odd": 1}}}},
                                    {"state": {"on_ground": True, "last_update": {"time": "junk"}}}])
def test_a_damaged_row_is_skipped(monkeypatch, memory):
    g._setup(monkeypatch)
    main.tracker.user_trackers.clear()
    db.add(TrackerMemory(owner=UID, icao24=ICAO, saved_at=datetime.utcnow(), memory=memory)); db.commit()
    tm.load(db)
    asyncio.run(main.tracker.update_user_aircraft(UID, db))
    assert ut().aircraft_state == {}
    g.adsb_at(6); g.cycle()
    assert ut().aircraft_state[ICAO]["on_ground"] is False
