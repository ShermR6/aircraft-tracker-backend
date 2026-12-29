"""Is an aircraft on the ground? The rules behind landing and takeoff alerts.

Rewritten 29 Dec 2026 against two weeks of recorded flights. Before that, any
position over 30 s old within 3 nm and 500 ft of the field counted as landed,
so an aircraft on downwind or base that went unheard for half a minute
"landed", and "took off" again when it was next heard.

Pure functions: no clock, no database, no network. Heights are feet above the
account's field, corrected for the air pressure when `trusted` is True (see
pressure.py); without the correction they can be off by 400 ft.
"""
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

# Within this of the field its elevation says something about the height of
# an aircraft; further out (another airport) it does not.
FIELD_NM = 3.0

# Airborne -> on the ground.
RUNWAY_NM = 0.8              # over the airfield itself...
RUNWAY_AGL_FT = 60           # ...at runway height, at any speed: a touch-and-go
SLOW_NM = 1.5
SLOW_KT, SLOW_AGL_FT = 50, 100
STOPPED_KT, STOPPED_AGL_FT = 30, 400    # too slow to fly, whatever the height says
# A lone "ground" from the transponder, this fast, straight after a position
# this high, is a glitch until a second position agrees.
GLITCH_KT, GLITCH_AGL_FT, GLITCH_SECONDS = 60, 400, 45

# On the ground -> airborne. Well apart from the numbers above, so a rollout
# or a taxi never flips back and forth.
AIRBORNE_AGL_FT, AIRBORNE_KT = 150, 45
AIRBORNE_ANY_SPEED_AGL_FT = 500
AWAY_AIRBORNE_KT = 50

# Not heard any more: landed below coverage?
SHORT_FINAL_NM, SHORT_FINAL_AGL_FT = 1.3, 300
THRESHOLD_NM = 0.5           # roughly where a runway starts, from the field's centre
TOUCHDOWN_SECONDS = 12
SHORT_FINAL_MIN_SECONDS = 25
LOST_NM = 2.0
LOST_AGL_FT, LOST_AGL_FT_UNTRUSTED = 600, 800
LOST_SECONDS = 90
OUTBOUND_DEG = 100.0
CLIMB_FT = 50

# A landing called for an aircraft that then turns up still on final was early.
STILL_INBOUND_SECONDS = 120
STILL_INBOUND_DEG = 60.0
SAME_LANDING_SECONDS = 150


@dataclass
class Fix:
    at: Optional[datetime]         # when it was heard (UTC)
    nm: float                      # from the field's centre
    says_ground: bool = False      # the transponder's own air/ground bit
    agl: Optional[float] = None
    gs: Optional[float] = None
    off_field_deg: Optional[float] = None    # track against the bearing to the field
    trusted: bool = False          # height corrected for pressure


def is_on_ground(fix: Fix, was: Optional[bool] = None, last: Optional[Fix] = None,
                 ground_pending: Optional[datetime] = None) -> bool:
    """Whether this position is on the ground, given what the aircraft was
    doing before (`was`, None when unknown) and its last position."""
    agl, gs = fix.agl, fix.gs
    if fix.says_ground:
        if was is not False or last is None or last.agl is None or last.at is None or fix.at is None:
            return True
        sudden = (last.agl > GLITCH_AGL_FT and (gs is None or gs >= GLITCH_KT)
                  and (fix.at - last.at).total_seconds() < GLITCH_SECONDS)
        return not sudden or (ground_pending is not None and fix.at > ground_pending)
    if agl is None:
        return bool(was)

    if fix.nm > FIELD_NM:
        # Another airport, of unknown elevation: speed decides.
        if gs is not None and gs < SLOW_KT and agl < 150:
            return True
        return bool(was) and gs is not None and gs < AWAY_AIRBORNE_KT

    if gs is not None and fix.nm <= SLOW_NM:
        if gs < STOPPED_KT and agl < STOPPED_AGL_FT:
            return True
        if gs < SLOW_KT and agl <= SLOW_AGL_FT:
            return True
    if fix.trusted and fix.nm <= RUNWAY_NM and agl <= RUNWAY_AGL_FT:
        return True
    if was:
        flying = agl >= AIRBORNE_AGL_FT and (gs is None or gs >= AIRBORNE_KT)
        return not (flying or agl >= AIRBORNE_ANY_SPEED_AGL_FT)
    return False


def has_landed_unheard(last: Optional[Fix], before: Optional[Fix], quiet_seconds: float) -> bool:
    """Whether an airborne aircraft last heard at `last` (and at `before` that)
    and not for `quiet_seconds` since must have landed below coverage. On short
    final that is as soon as it has had time to reach the runway; from a little
    further out, LOST_SECONDS. Never for one climbing away or heading out."""
    if last is None or last.agl is None or last.nm >= LOST_NM:
        return False
    if last.off_field_deg is not None and last.off_field_deg > OUTBOUND_DEG and last.nm > THRESHOLD_NM:
        return False
    if before is not None and before.agl is not None and last.agl >= before.agl + CLIMB_FT:
        return False
    if last.trusted and last.nm <= SHORT_FINAL_NM and last.agl <= SHORT_FINAL_AGL_FT:
        to_go = max(0.0, last.nm - THRESHOLD_NM) / max(last.gs or 0.0, 45.0) * 3600
        return quiet_seconds >= max(SHORT_FINAL_MIN_SECONDS, to_go + TOUCHDOWN_SECONDS)
    limit = LOST_AGL_FT if last.trusted else LOST_AGL_FT_UNTRUSTED
    return last.agl <= limit and quiet_seconds >= LOST_SECONDS


def still_on_final(fix: Fix, last: Optional[Fix], seconds_since_called: float) -> bool:
    """A landing was called while it was unheard, and here it is, still on its
    way in: neither landed nor taking off."""
    return (seconds_since_called <= STILL_INBOUND_SECONDS
            and fix.nm > THRESHOLD_NM
            and fix.off_field_deg is not None and fix.off_field_deg <= STILL_INBOUND_DEG
            and fix.agl is not None and last is not None and last.agl is not None
            and fix.agl <= last.agl + CLIMB_FT)
