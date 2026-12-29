"""Is an aircraft on the ground? The rules behind landing and takeoff alerts.

Rewritten 29 Dec 2026 against two weeks of recorded flights. Before that, any
position over 30 s old within 3 nm and 500 ft of the field counted as landed,
so an aircraft on downwind or base that went unheard for half a minute
"landed", and "took off" again when it was next heard.

Pure functions: no clock, no database, no network. Distances from the field
are measured from its runways, whose size comes with the position (`half_nm`,
`reach_nm`), and "too slow to fly" is judged with the headwind added, so the
same rules hold for a grass strip and a hub. Aircraft that can hover
(`hovers`) are never on the ground just for being slow.

Heights are feet above the field, corrected for the air pressure when `trusted` is True (see
pressure.py); without the correction they can be off by 400 ft.
"""
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

# Within this of the field its elevation says something about the height of
# an aircraft; further out (another airport) it does not.
FIELD_NM = 3.0

# Runway size when it is not known: half its length, about 6,000 ft.
HALF_NM = 0.5

# Airborne -> on the ground.
RUNWAY_BEYOND_NM = 0.3       # past the runway ends: over the airfield itself...
RUNWAY_AGL_FT = 60           # ...at runway height, at any speed: a touch-and-go
SLOW_BEYOND_NM = 1.0
SLOW_KT, SLOW_AGL_FT = 50, 100
STOPPED_KT, STOPPED_AGL_FT = 30, 400    # too slow to fly, whatever the height says
HOVER_AGL_FT, HOVER_KT = 60, 15          # a helicopter: down only when this low and this slow
# A lone "ground" from the transponder, this fast, straight after a position
# this high, is a glitch until a second position agrees.
GLITCH_KT, GLITCH_AGL_FT, GLITCH_SECONDS = 60, 400, 45

# On the ground -> airborne. Well apart from the numbers above, so a rollout
# or a taxi never flips back and forth.
AIRBORNE_AGL_FT, AIRBORNE_KT = 150, 45
AIRBORNE_ANY_SPEED_AGL_FT = 500
AWAY_AIRBORNE_KT = 50
HOVER_AIRBORNE_KT = 30       # a helicopter, while its height cannot be trusted

# Not heard any more: landed below coverage?
SHORT_FINAL_BEYOND_NM, SHORT_FINAL_AGL_FT = 0.8, 300
TOUCHDOWN_SECONDS = 12
SHORT_FINAL_MIN_SECONDS = 25
LOST_BEYOND_NM = 1.5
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
    half_nm: float = HALF_NM       # field's centre to the end of its longest runway
    reach_nm: float = HALF_NM      # ...to the farthest end of any runway
    headwind: float = 0.0
    hovers: bool = False           # a helicopter or the like
    field: Optional[str] = None    # which field nm and agl are from; None: the account's

    @property
    def airspeed(self) -> Optional[float]:
        return None if self.gs is None else self.gs + self.headwind

    @property
    def near(self) -> bool:
        return self.nm <= max(FIELD_NM, self.reach_nm + LOST_BEYOND_NM)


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

    if not fix.near:
        # Another airport, of unknown elevation: speed decides.
        if gs is not None and gs < SLOW_KT and agl < 150 and not fix.hovers:
            return True
        return bool(was) and gs is not None and gs < AWAY_AIRBORNE_KT

    speed = fix.airspeed
    if speed is not None and fix.nm <= fix.reach_nm + SLOW_BEYOND_NM:
        if fix.hovers:
            if gs < HOVER_KT and agl <= HOVER_AGL_FT:
                return True
        elif (speed < STOPPED_KT and agl < STOPPED_AGL_FT) or (speed < SLOW_KT and agl <= SLOW_AGL_FT):
            return True
    if fix.trusted and fix.nm <= fix.reach_nm + RUNWAY_BEYOND_NM and agl <= RUNWAY_AGL_FT:
        return True
    if was:
        enough = (0 if fix.trusted else HOVER_AIRBORNE_KT) if fix.hovers else AIRBORNE_KT
        flying = agl >= AIRBORNE_AGL_FT and (speed is None or speed >= enough)
        if fix.hovers and not flying:
            return True
        return not (flying or agl >= AIRBORNE_ANY_SPEED_AGL_FT)
    return False


def has_landed_unheard(last: Optional[Fix], before: Optional[Fix], quiet_seconds: float) -> bool:
    """Whether an airborne aircraft last heard at `last` (and at `before` that)
    and not for `quiet_seconds` since must have landed below coverage. On short
    final that is as soon as it has had time to reach the runway; from a little
    further out, LOST_SECONDS. Never for one climbing away or heading out."""
    if last is None or last.agl is None or last.nm >= last.reach_nm + LOST_BEYOND_NM:
        return False
    if last.off_field_deg is not None and last.off_field_deg > OUTBOUND_DEG and last.nm > last.reach_nm:
        return False
    if before is not None and before.field == last.field and before.agl is not None and last.agl >= before.agl + CLIMB_FT:
        return False
    if last.trusted and last.nm <= last.reach_nm + SHORT_FINAL_BEYOND_NM and last.agl <= SHORT_FINAL_AGL_FT:
        to_go = max(0.0, last.nm - last.half_nm) / max(last.gs or 0.0, 45.0) * 3600
        return quiet_seconds >= max(SHORT_FINAL_MIN_SECONDS, to_go + TOUCHDOWN_SECONDS)
    limit = LOST_AGL_FT if last.trusted else LOST_AGL_FT_UNTRUSTED
    return last.agl <= limit and quiet_seconds >= LOST_SECONDS


def still_on_final(fix: Fix, last: Optional[Fix], seconds_since_called: float) -> bool:
    """A landing was called while it was unheard, and here it is, still on its
    way in: neither landed nor taking off."""
    return (seconds_since_called <= STILL_INBOUND_SECONDS
            and fix.field == (last.field if last is not None else None) and fix.nm > fix.half_nm
            and fix.off_field_deg is not None and fix.off_field_deg <= STILL_INBOUND_DEG
            and fix.agl is not None and last is not None and last.agl is not None
            and fix.agl <= last.agl + CLIMB_FT)
