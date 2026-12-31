"""
Pydantic Schemas
Request and response models for API validation
"""

from pydantic import BaseModel, EmailStr, Field
from typing import Optional, List, Dict, Any
from datetime import datetime


# ============================================================================
# LICENSE & AUTHENTICATION
# ============================================================================

class LicenseActivation(BaseModel):
    """License activation request"""
    license_key: str = Field(..., min_length=19, max_length=24)
    email: EmailStr


class LicenseResponse(BaseModel):
    """License information"""
    license_key: str
    tier: str
    activations_used: int
    activations_max: int
    expires_at: Optional[datetime]
    status: str


class TokenResponse(BaseModel):
    """JWT token response"""
    access_token: str
    token_type: str
    user_id: str
    email: str
    display_name: Optional[str] = None
    license_tier: str
    expires_at: Optional[datetime]


class UserLogin(BaseModel):
    """User login request. `code`/`method` carry the second factor when the
    account has 2FA enabled (supplied on the follow-up request)."""
    email: EmailStr
    password: str
    code: Optional[str] = None
    method: Optional[str] = None


class UserResponse(BaseModel):
    """User information"""
    id: str
    email: str
    display_name: Optional[str] = None
    license_tier: str
    # "feeder" when the plan is the free one for feeding adsb.lol.
    plan_source: Optional[str] = None
    # The organization this person works in, and as what: owner, admin, member.
    org_name: Optional[str] = None
    org_role: str = "owner"
    created_at: datetime
    activated_at: Optional[datetime] = None
    expires_at: Optional[datetime] = None
    has_team: bool = False
    team_id: Optional[str] = None
    team_name: Optional[str] = None
    team_role: Optional[str] = None
    team_license_valid: bool = False


# ============================================================================
# AIRCRAFT
# ============================================================================

class AircraftCreate(BaseModel):
    """Create aircraft request"""
    tail_number: str = Field(..., min_length=3, max_length=10)
    icao24: Optional[str] = Field(None, min_length=6, max_length=6)
    friendly_name: Optional[str] = None
    aircraft_type: Optional[str] = None
    alert_distances: Optional[List[float]] = None
    # "#RRGGBB", or "" to go back to the default colour.
    paint_color: Optional[str] = Field(None, pattern=r"^(#[0-9a-fA-F]{6})?$")


class AircraftUpdate(BaseModel):
    """Update aircraft request"""
    tail_number: Optional[str] = Field(None, min_length=3, max_length=10)
    icao24: Optional[str] = Field(None, min_length=6, max_length=6)
    friendly_name: Optional[str] = None
    aircraft_type: Optional[str] = None
    alert_distances: Optional[List[float]] = None
    # "#RRGGBB", or "" to go back to the default colour.
    paint_color: Optional[str] = Field(None, pattern=r"^(#[0-9a-fA-F]{6})?$")


class AircraftResponse(BaseModel):
    """Aircraft response"""
    id: str
    tail_number: str
    icao24: Optional[str]
    friendly_name: Optional[str]
    aircraft_type: Optional[str] = None
    alert_distances: Optional[List[float]] = None
    paint_color: Optional[str] = None
    # What it broadcasts on, once something has heard it: "1090", "978",
    # "not1090" (heard only by MLAT: likely 978) or "none" (no ADS-B out).
    # See heard.link_of. Only filled in by the list.
    link: Optional[str] = None
    # Over the plan's aircraft cap (the free feeder plan's 5): listed, not tracked.
    paused: bool = False
    active: bool
    created_at: datetime

    class Config:
        from_attributes = True


class LiveAircraftResponse(BaseModel):
    """Real-time aircraft data"""
    tail_number: str
    icao24: Optional[str]
    status: str  # 'in_airspace', 'outside', 'on_ground'
    on_ground: Optional[bool] = False
    distance_nm: float
    altitude_ft_agl: Optional[float]
    altitude_ft_msl: Optional[float]
    velocity_kts: Optional[float]
    heading: Optional[float] = None
    is_approaching: bool
    flight_status: Optional[str] = None  # while flying: 'arriving', 'departing' or 'away'
    last_seen: datetime
    latitude: Optional[float]
    longitude: Optional[float]
    source: Optional[str] = 'cloud'
    squawk: Optional[str] = None     # the code last heard, "1200"
    emergency: Optional[str] = None  # '7500', '7600' or '7700' while it squawks one, else None


# ============================================================================
# AIRPORT CONFIGURATION
# ============================================================================

class AirportConfigCreate(BaseModel):
    """Create airport configuration"""
    airport_code: Optional[str] = None
    airport_name: Optional[str] = None
    latitude: str
    longitude: str
    elevation_ft_msl: int
    radius_nm: str = "4.0"
    floor_ft_agl: int = 0
    ceiling_ft_agl: int = 2500
    query_radius_nm: str = "100.0"
    alert_distances_nm: List[str] = ["10.0", "5.0", "2.0"]
    quiet_hours_enabled: bool = True
    quiet_hours_start: str = "23:00"
    quiet_hours_end: str = "06:00"


class AirportConfigResponse(BaseModel):
    """Airport configuration response"""
    id: str
    airport_code: Optional[str]
    airport_name: Optional[str]
    latitude: str
    longitude: str
    elevation_ft_msl: int
    radius_nm: str
    floor_ft_agl: int
    ceiling_ft_agl: int
    query_radius_nm: str
    alert_distances_nm: List[str]
    quiet_hours_enabled: bool
    quiet_hours_start: str
    quiet_hours_end: str
    created_at: datetime
    updated_at: datetime


# ============================================================================
# ALERT SETTINGS
# ============================================================================

class AlertSettingCreate(BaseModel):
    """Create alert setting"""
    alert_type: str = Field(..., pattern=r"^(\d+nm|landing|takeoff|emergency)$")
    enabled: bool = True
    message_template: str


class AlertSettingResponse(BaseModel):
    """Alert setting response"""
    id: str
    alert_type: str
    enabled: bool
    message_template: str
    created_at: datetime


# ============================================================================
# INTEGRATIONS
# ============================================================================

class IntegrationCreate(BaseModel):
    """Create integration"""
    # Every type the tracker can deliver to. google_chat, telegram and webhook
    # were missing, so the plans that include them (alert_rules.PLAN_CHANNELS)
    # got a validation error when trying to connect one. Which plan may use
    # which type is decided in the endpoint, not here.
    type: str = Field(..., pattern="^(discord|slack|teams|email|sms|whatsapp|google_chat|telegram|webhook)$")
    config: Dict[str, Any]
    enabled: bool = True


class IntegrationResponse(BaseModel):
    """Integration response"""
    id: str
    type: str
    config: Dict[str, Any]
    enabled: bool
    created_at: datetime
    # Text channels only: whether the number was proved. Until then it gets nothing.
    verified: Optional[bool] = None


# ============================================================================
# NOTIFICATIONS
# ============================================================================

class NotificationCreate(BaseModel):
    """Create notification"""
    aircraft_tail: str
    alert_type: str
    message: str


class NotificationResponse(BaseModel):
    """Notification response"""
    id: str
    aircraft_tail: str
    alert_type: str
    message: str
    integration_type: str
    status: str
    sent_at: datetime


# ============================================================================
# TEAMS
# ============================================================================

class TeamMemberResponse(BaseModel):
    id: str
    user_id: str
    email: str
    role: str
    custom_role_id: Optional[str] = None
    custom_role_name: Optional[str] = None
    custom_role_color: Optional[str] = None
    joined_at: datetime


class TeamChannelCreate(BaseModel):
    integration_type: str = Field(..., pattern="^(sms|discord|slack|email|teams|google_chat|telegram|webhook)$")
    label: str = Field(..., min_length=1, max_length=100)
    value: str = Field(..., min_length=1)


class TeamChannelResponse(BaseModel):
    id: str
    integration_type: str
    label: str
    value: str
    enabled: bool
    created_at: datetime


class TeamResponse(BaseModel):
    id: str
    name: Optional[str]
    members: List[TeamMemberResponse]
    channels: List[TeamChannelResponse]
    routing: Dict[str, List[str]]
    created_at: datetime


class TeamRoutingUpdate(BaseModel):
    routing: Dict[str, List[str]]


class TeamInviteRequest(BaseModel):
    email: EmailStr


class TeamActivityResponse(BaseModel):
    id: str
    aircraft_tail: str
    alert_type: str
    message: str
    integration_type: str
    status: str
    sent_at: datetime


class TeamInviteCreate(BaseModel):
    note: Optional[str] = Field(None, max_length=100)


class TeamActivateInviteRequest(BaseModel):
    token: str
    email: EmailStr


class TeamRoleCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=50)
    permissions: List[str] = []
    color: Optional[str] = Field(None, pattern="^#[0-9a-fA-F]{6}$")


class TeamRoleUpdate(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=50)
    permissions: Optional[List[str]] = None
    color: Optional[str] = Field(None, pattern="^#[0-9a-fA-F]{6}$")


class AssignMemberRoleRequest(BaseModel):
    role: Optional[str] = None
    custom_role_id: Optional[str] = None
