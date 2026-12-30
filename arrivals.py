"""Is an aircraft arriving, departing or neither? The rules behind the ring
("crossed 2 nm") alerts, which go out only for one that is arriving.

  arriving   pointed at the field and getting closer, for ARRIVING_SECONDS on
             end, and able to come down to it from where it is; inside
             HELD_NM it stays so, whichever way it points, until it lands,
             goes around or is out of there again
  departing  took off here, went around, or was first heard close in and not
             coming; until it is well away
  away       anything else
  ground     on the ground

Written 29 Dec 2026, when N7231Q took off to the south, turned back north and
"crossed 2 nm" on its way out. The numbers come from 8 days of flights at KDTO
and a day of 68 other aircraft (airliners, helicopters, trainers) at some 200
airports. ARRIVING_SECONDS: 45 lost no real alert, 60 did.

Pure functions: no clock, no database, no network. Times are seconds, heights
feet above the field, `off` how many degrees its track is off the field.
"""
from typing import List, Optional, Tuple

ARRIVING_SECONDS = 45

# Pointed at the field: up to this far off it, by distance. Close in, a
# downwind leg has the field abeam.
POINTED = ((3.0, 100.0), (8.0, 75.0), (12.0, 50.0), (float("inf"), 30.0))
# Further out than the largest ring, pointing at the field means little until
# it is this close to getting there.
MINUTES_OUT = 15
# Not getting closer: this much further than at the last position.
FURTHER_NM = 0.02

# Able to come down: at most this high for the distance left.
CIRCUIT_FT, FT_PER_NM = 500.0, 650.0
FAST_KT, FAST_BASE_FT, FAST_FT_PER_NM, FAST_FROM_NM = 150.0, 1000.0, 450.0, 1.5
UNTRUSTED_FT = 500.0         # more, while the height is not corrected for pressure
# This close, an arrival is coming down or already low: above this and level, it is passing.
NEAR_NM, LOW_FT = 3.0, 1200.0
DESCENT_FPM = 100.0
CLIMB_FPM, CLIMB_FT = 300.0, 150.0
TREND_SECONDS, TREND_MIN_SECONDS = 90, 20

# Departing is over this far out, or after this long outside NEAR_NM.
GONE_NM, GONE_SECONDS = 5.0, 300
OUTBOUND_DEG = 100.0
# Arriving is over once it has pointed elsewhere this long, or is this much
# further out than its closest.
TURNED_SECONDS, PASSED_NM = 60, 1.0
# Not this close in, though: joining the pattern means turning away for a
# minute or two. In 48 hours at KDTO (30 Dec 2026) all 10 arrivals that were
# called away in here were doing that, and landed or came straight back in.
# Out again is a little further, so skirting the line does not flip it.
HELD_NM, LET_GO_NM = 5.0, 6.0
GO_AROUND_FT = 1500.0

# A ring is armed again this far outside it, or a little outside it for a while.
REARM_OUTSIDE_NM, REARM_OUTSIDE_FACTOR = 3.0, 1.6
REARM_BEYOND_NM, REARM_SECONDS = 1.0, 300
# Unheard this long, what it did in between is anybody's guess.
GAP_SECONDS = 300

# What is kept for each aircraft between positions (see tracker_memory).
STATE_KEYS = ('status', 'inbound_since', 'turned_at', 'gone_since', 'closest', 'trend', 'outside', 'elsewhere_since')

Trend = List[Tuple[float, float]]       # (time, height), oldest first


def rearm_at(ring_nm: float) -> float:
    """How far out an aircraft must be seen before a ring can alert again:
    well outside it, so working an area near a ring, or a wide pattern,
    does not repeat its alert."""
    return max(ring_nm + REARM_OUTSIDE_NM, ring_nm * REARM_OUTSIDE_FACTOR)


def been_away(ring_nm: float, nm: float, outside_seconds: float) -> bool:
    return nm > rearm_at(ring_nm) or (nm > ring_nm + REARM_BEYOND_NM and outside_seconds >= REARM_SECONDS)


def note_height(state: dict, t: float, agl: Optional[float]) -> Trend:
    """Adds this height to the last TREND_SECONDS of them."""
    trend = [x for x in state.get('trend') or [] if 0 < t - x[0] <= TREND_SECONDS]
    if agl is not None:
        trend.append((t, agl))
    state['trend'] = trend
    return trend


def _change(trend: Trend) -> Optional[Tuple[float, float]]:
    """(feet, feet per minute) over the trend; None while it is too short."""
    if len(trend) < 2 or trend[-1][0] - trend[0][0] < TREND_MIN_SECONDS:
        return None
    feet = trend[-1][1] - trend[0][1]
    return feet, feet / (trend[-1][0] - trend[0][0]) * 60


def climbing(trend: Trend) -> bool:
    change = _change(trend)
    return change is not None and change[0] >= CLIMB_FT and change[1] >= CLIMB_FPM


def rate_fpm(trend: Trend) -> Optional[float]:
    change = _change(trend)
    return change and change[1]


def pointed_at(nm: float, off: float) -> bool:
    return off <= next(deg for within, deg in POINTED if nm <= within)


def can_land(nm: float, agl: Optional[float], trusted: bool, gs: Optional[float], trend: Trend) -> bool:
    """Whether it could come down to the field from here, and is not climbing."""
    if climbing(trend):
        return False
    if agl is None:
        return True
    slack = 0 if trusted else UNTRUSTED_FT
    if agl > CIRCUIT_FT + FT_PER_NM * nm + slack:
        return False
    if (gs or 0) >= FAST_KT and nm > FAST_FROM_NM and agl > FAST_BASE_FT + FAST_FT_PER_NM * nm + slack:
        return False
    rate = rate_fpm(trend)
    return not (nm <= NEAR_NM and agl > LOW_FT + slack and rate is not None and rate > -DESCENT_FPM)


def update(state: dict, t: float, nm: float, prev_nm: Optional[float], off: Optional[float], agl: Optional[float],
           trusted: bool, gs: Optional[float], trend: Trend, *, new: bool = False, took_off: bool = False,
           older: bool = False, elsewhere: bool = False, largest_nm: float = 10.0) -> bool:
    """Work out what the aircraft is doing now (state['status']) from what it
    was doing, and return whether a ring alert may go out for it.

    prev_nm    its distance at the last position, None when first heard
    new        heard again after GAP_SECONDS or more
    older      this position is not newer than the last one (two sources)
    elsewhere  it is on its way down to another airport, or low beside one
    """
    was = state.get('status')
    slack = 0 if trusted else UNTRUSTED_FT
    up = climbing(trend)
    rate = rate_fpm(trend)
    down = rate is not None and rate <= -DESCENT_FPM
    closer = prev_nm is not None and nm < prev_nm
    pointed = pointed_at(nm, off) if off is not None else closer
    able = not elsewhere and can_land(nm, agl, trusted, gs, trend)

    # The clock: pointed at the field and getting closer, without a break.
    if new or took_off or was == 'ground' or not pointed or (
            prev_nm is not None and nm > prev_nm + FURTHER_NM and not older):
        state.pop('inbound_since', None)
    if pointed and (closer or prev_nm is None or new):
        state.setdefault('inbound_since', t)
    inbound = 'inbound_since' in state and t - state['inbound_since'] >= ARRIVING_SECONDS

    in_range = nm <= largest_nm + 1 or bool(gs) and nm / gs * 60 <= MINUTES_OUT
    now = 'arriving' if inbound and pointed and closer and able and in_range else 'away'

    if took_off:
        now = 'departing'
    elif new or was in (None, 'ground'):
        heading_out = off is not None and off > OUTBOUND_DEG and not down and nm <= GONE_NM \
            and agl is not None and agl <= CIRCUIT_FT + 600 * nm
        if nm <= NEAR_NM or (now == 'away' and heading_out):
            now = 'departing'       # its takeoff was not heard
    elif was == 'departing':
        if nm > NEAR_NM:
            state.setdefault('gone_since', t)
        else:
            state.pop('gone_since', None)
        if nm > GONE_NM or t - state.get('gone_since', t) >= GONE_SECONDS:
            now = 'away'
        else:                       # round the circuit and coming in again?
            final = inbound and down and nm <= NEAR_NM and off is not None and off <= 30 \
                and agl is not None and agl <= min(1000, 300 + 350 * nm) + slack
            now = 'arriving' if final else 'departing'
    elif was == 'arriving':
        now = 'arriving'
        closest = state['closest'] = min(state.get('closest', nm), nm)
        if pointed and not elsewhere:
            state.pop('turned_at', None)
        else:
            state.setdefault('turned_at', t)
        if elsewhere:
            state.setdefault('elsewhere_since', t)
        else:
            state.pop('elsewhere_since', None)
        if nm > (LET_GO_NM if closest <= HELD_NM else HELD_NM):
            if (up or t - state.get('turned_at', t) >= TURNED_SECONDS
                    or (not pointed and nm > closest + PASSED_NM)):
                now = 'away'
        elif t - state.get('elsewhere_since', t) >= TURNED_SECONDS:
            now = 'away'            # landing at the airport next door
        elif nm <= NEAR_NM and up and agl is not None and agl < GO_AROUND_FT + slack:
            now = 'departing'       # went around, or a touch-and-go

    if now != was:
        for k in ('closest', 'gone_since', 'turned_at', 'elsewhere_since'):
            state.pop(k, None)
    state['status'] = now
    return now == 'arriving' and pointed and able


def on_ground(state: dict) -> None:
    state['status'] = 'ground'
    state.pop('inbound_since', None)


def quiet_rings(rings, nm: float, prev_nm: Optional[float], gap: bool, at_field_nm: float) -> list:
    """Rings (largest first, sizes with the crossing buffer added) that stay
    quiet for an aircraft first heard at `nm`, or heard again after a long
    `gap`. First heard: those it is already inside. After a gap one position
    can cross several at once: only the closest says anything, and none if it
    is at the field already."""
    inside = [r for r in rings if nm <= r]
    if prev_nm is None:
        return inside
    if not gap:
        return []
    return [r for r in (inside if nm <= at_field_nm else inside[:-1]) if prev_nm > r]
