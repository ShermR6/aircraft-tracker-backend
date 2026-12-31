"""
Database Models
SQLAlchemy ORM models for PostgreSQL
"""

from sqlalchemy import Column, String, Boolean, Integer, Float, Date, DateTime, ForeignKey, JSON, Text, BigInteger, UniqueConstraint, Index
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import relationship, deferred
import logging
import uuid
from datetime import datetime

from database import Base

logger = logging.getLogger("finalpingapp")


class User(Base):
    """User account"""
    __tablename__ = "users"
    
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    email = Column(String(255), unique=True, nullable=False, index=True)
    display_name = Column(String(255), nullable=True)
    license_id = Column(UUID(as_uuid=True), ForeignKey("licenses.id"))
    created_at = Column(DateTime, default=datetime.utcnow)
    ground_station_enabled = Column(Boolean, default=False)
    gs_device_key = Column(String(64), unique=True, nullable=True, index=True)
    gs_last_heartbeat = Column(DateTime, nullable=True)
    # Where the receiver physically is. Distinct from AirportConfig, which is
    # the field being watched -- an SDR at home monitoring a field 7 nm away
    # is the normal case, not an error.
    gs_lat = Column(Float, nullable=True)
    gs_lon = Column(Float, nullable=True)
    # Added for the web app. Deferred on purpose: they are left out of the
    # default SELECT, so a database where migrate_web_app.py has not run yet
    # cannot break every query that touches this table. Read them through
    # read_optional_column().
    #
    # routing: {"10nm": [integration_id, ...]} = integrations switched OFF for
    # that alert type. gs_stats: what the ground agent last reported.
    routing = deferred(Column(JSON, nullable=True))
    gs_stats = deferred(Column(JSON, nullable=True))
    # Minutes per UTC day this account's receiver was feeding adsb.lol, which
    # is what the free plan for feeders is worked out from. See feeder.py.
    gs_feed = deferred(Column(JSON, nullable=True))

    # Relationships
    license = relationship("License", back_populates="users")
    aircraft = relationship("Aircraft", back_populates="user", cascade="all, delete-orphan")
    alert_settings = relationship("AlertSetting", back_populates="user", cascade="all, delete-orphan")
    integrations = relationship("Integration", back_populates="user", cascade="all, delete-orphan")
    airport_config = relationship("AirportConfig", back_populates="user", uselist=False, cascade="all, delete-orphan")


class FeederDevice(Base):
    """A receiver that has earned feeding minutes, and the one account it
    earns them for. Two rows per receiver: the machine ("hw:...") and its
    adsb.lol feed ("feed:..."), each a hash the receiver reports. See feeder.py."""
    __tablename__ = "feeder_devices"

    id = Column(String(48), primary_key=True)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    model = Column(String(80), nullable=True)
    first_seen = Column(DateTime, default=datetime.utcnow)
    last_seen = Column(DateTime, default=datetime.utcnow)
    # The last other account that tried to earn with this receiver.
    refused_user_id = Column(UUID(as_uuid=True), nullable=True)
    refused_at = Column(DateTime, nullable=True)


class HeardAircraft(Base):
    """An aircraft a receiver (or, for tracked aircraft, adsb.lol) has heard,
    and what it broadcasts on. See heard.py."""
    __tablename__ = "heard_aircraft"

    owner = Column(String(64), primary_key=True)          # user id, or "network"
    icao24 = Column(String(8), primary_key=True)
    first_seen = Column(DateTime, nullable=False)
    last_seen = Column(DateTime, nullable=False, index=True)
    kinds = Column(JSON, nullable=True)                   # {decoder label: times seen}
    link = Column(String(8), nullable=True)               # 1090 / 978 / none / unknown
    registration = Column(String(10), nullable=True)
    callsign = Column(String(10), nullable=True)
    min_alt = Column(Integer, nullable=True)
    min_nm = Column(Float, nullable=True)
    ground = Column(Boolean, nullable=True)
    reports = Column(Integer, default=0)


class FlightHistory(Base):
    """One recorded flight of a tracked aircraft, for replay. Kept 48 hours.
    points: [[unix s, lat, lon, alt ft or null, speed kt or null, track or
    null, on ground 0/1, source a/f/r/h]], oldest first. See flight_history.py.
    The altitude is as the transponder sent it, never corrected for pressure:
    flight_replay.py does that when a flight is shown."""
    __tablename__ = "flight_history"

    id = Column(Integer, primary_key=True, autoincrement=True)
    owner = Column(String(64), nullable=False, index=True)
    icao24 = Column(String(12), nullable=False)
    tail = Column(String(16), nullable=True)
    started_at = Column(DateTime, nullable=False)
    last_at = Column(DateTime, nullable=False, index=True)
    ended = Column(Boolean, default=False)
    n_points = Column(Integer, default=0)
    points = Column(JSON, nullable=True)


class PressureReading(Base):
    """The air pressure at a place (rounded to 0.1 degree) at one time, to
    correct recorded altitudes with. Kept a day longer than recorded flights.
    See pressure_history.py."""
    __tablename__ = "pressure_readings"
    __table_args__ = (UniqueConstraint("lat", "lon", "at"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    lat = Column(Float, nullable=False)
    lon = Column(Float, nullable=False)
    at = Column(DateTime, nullable=False, index=True)
    hpa = Column(Float, nullable=False)


class CoverageGap(Base):
    """A stretch when a tracked aircraft, airborne near its account's airport,
    was heard by no source the tracker uses. See coverage.py."""
    __tablename__ = "coverage_gaps"

    id = Column(Integer, primary_key=True, autoincrement=True)
    owner = Column(String(64), nullable=False, index=True)
    icao24 = Column(String(12), nullable=False)
    tail = Column(String(16), nullable=True)
    outcome = Column(String(16), nullable=False)          # back / not_seen_again
    started_at = Column(DateTime, nullable=False, index=True)
    ended_at = Column(DateTime, nullable=True)
    seconds = Column(Integer, nullable=False)
    start_lat = Column(Float, nullable=True)
    start_lon = Column(Float, nullable=True)
    start_nm = Column(Float, nullable=True)
    start_agl = Column(Integer, nullable=True)
    start_source = Column(String(16), nullable=True)
    end_lat = Column(Float, nullable=True)
    end_lon = Column(Float, nullable=True)
    end_nm = Column(Float, nullable=True)
    end_agl = Column(Integer, nullable=True)
    end_on_ground = Column(Boolean, nullable=True)
    end_source = Column(String(16), nullable=True)
    missed_cycles = Column(Integer, default=0)
    fetch_failures = Column(Integer, default=0)
    receiver = Column(String(8), nullable=True)            # up / part / down


class ArrivalEta(Base):
    """How long an arrival took against the ETA its ring alert gave, with the
    wind then. No tail number and no account. See eta.py."""
    __tablename__ = "arrival_etas"

    id = Column(Integer, primary_key=True, autoincrement=True)
    at = Column(DateTime, nullable=False, index=True)
    field = Column(String(8), nullable=True)
    ring = Column(String(8), nullable=False)
    nm = Column(Float, nullable=False)
    speed_kt = Column(Integer, nullable=True)
    category = Column(String(4), nullable=True)           # ADS-B emitter category, e.g. A1
    eta_min = Column(Float, nullable=False)
    actual_min = Column(Float, nullable=False)
    wind_dir = Column(Float, nullable=True)
    wind_kt = Column(Float, nullable=True)
    gust_kt = Column(Float, nullable=True)


class FlightTrailRow(Base):
    """One aircraft's flight path so far, saved so a restart does not lose
    it. The working copy is in memory: see flight_trails.py."""
    __tablename__ = "flight_trails"

    owner = Column(String(64), primary_key=True)
    icao24 = Column(String(12), primary_key=True)
    started = Column(DateTime, nullable=False)
    last_at = Column(DateTime, nullable=False, index=True)
    ground_since = Column(DateTime, nullable=True)
    points = Column(JSON, nullable=False)       # [[epoch_seconds, lat, lon], ...]


class TrackerMemory(Base):
    """What the tracker knows about one aircraft (on the ground or flying,
    ring alerts sent), so a restart does not lose it: see tracker_memory.py."""
    __tablename__ = "tracker_memory"

    owner = Column(String(64), primary_key=True)
    icao24 = Column(String(12), primary_key=True)
    saved_at = Column(DateTime, nullable=False)
    memory = Column(JSON, nullable=False)


class License(Base):
    """License keys"""
    __tablename__ = "licenses"
    
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    license_key = Column(String(24), unique=True, nullable=False, index=True)
    tier = Column(String(20), nullable=False)
    activations_used = Column(Integer, default=0)
    activations_max = Column(Integer, nullable=False)
    activated_at = Column(DateTime, nullable=True)
    expires_at = Column(DateTime, nullable=True)
    status = Column(String(20), default="inactive")
    stripe_subscription_id = Column(String(255), nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    
    # Relationships
    users = relationship("User", back_populates="license")


class Aircraft(Base):
    """Tracked aircraft"""
    __tablename__ = "aircraft"
    
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=False)
    tail_number = Column(String(10), nullable=False)
    icao24 = Column(String(10), nullable=True)
    friendly_name = Column(String(100), nullable=True)
    aircraft_type = Column(String(100), nullable=True)
    alert_distances = Column(JSON, nullable=True)
    # The colour the web app paints this aircraft's model and marker, like "#3B82F6".
    paint_color = Column(String(7), nullable=True)
    active = Column(Boolean, default=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    
    # Relationships
    user = relationship("User", back_populates="aircraft")


class AirportConfig(Base):
    """Airport configuration for each user"""
    __tablename__ = "airport_configs"
    
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=False, unique=True)
    
    # Airport details
    airport_code = Column(String(10), nullable=True)
    airport_name = Column(String(255), nullable=True)
    latitude = Column(String(20), nullable=False)
    longitude = Column(String(20), nullable=False)
    elevation_ft_msl = Column(Integer, nullable=False)
    
    # Airspace configuration
    radius_nm = Column(String(10), default="4.0")
    floor_ft_agl = Column(Integer, default=0)
    ceiling_ft_agl = Column(Integer, default=2500)
    
    # Detection settings
    query_radius_nm = Column(String(10), default="100.0")
    alert_distances_nm = Column(JSON, default=["10.0", "5.0", "2.0"])
    
    # SDR reception range (36 buckets, one per 10-degree bearing, in nm)
    sdr_range_nm = Column(JSON, nullable=True)
    sdr_range_updated_at = Column(DateTime, nullable=True)

    # Approach corridor
    runway_info = Column(JSON, nullable=True)          # [{ident, leHdg, heHdg, lengthFt}, ...]
    approach_corridor_enabled = Column(Boolean, default=False)
    approach_runway_heading = Column(Float, nullable=True)  # degrees true
    # Several accepted runway headings (web app). When set, it replaces the
    # single heading above. Deferred for the same reason as User.routing.
    approach_runway_headings = deferred(Column(JSON, nullable=True))
    # Landing and takeoff alerts at other airports too, named after them
    # (web app, Alerts page). Off: only within 15 nm of this field.
    away_field_alerts = deferred(Column(Boolean, nullable=True))
    # Which other airports those are: ["KGLE", "52F"].
    away_airports = deferred(Column(JSON, nullable=True))

    # Quiet hours
    quiet_hours_enabled = Column(Boolean, default=True)
    quiet_hours_start = Column(String(5), default="23:00")
    quiet_hours_end = Column(String(5), default="06:00")
    # The time zone those two are written in, like "America/Chicago". Empty:
    # the airport's own (quiet_hours.py).
    timezone = deferred(Column(String(64), nullable=True))

    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    
    # Relationships
    user = relationship("User", back_populates="airport_config")


class AlertSetting(Base):
    """Alert configuration"""
    __tablename__ = "alert_settings"
    
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=False)
    alert_type = Column(String(50), nullable=False)
    enabled = Column(Boolean, default=True)
    message_template = Column(Text, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)
    
    # Relationships
    user = relationship("User", back_populates="alert_settings")


class Integration(Base):
    """Third-party integrations (Discord, Slack, etc.)"""
    __tablename__ = "integrations"
    
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=False)
    type = Column(String(50), nullable=False)
    config = Column(JSON, nullable=False)
    enabled = Column(Boolean, default=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    
    # Relationships
    user = relationship("User", back_populates="integrations")


class NotificationLog(Base):
    """Log of sent notifications"""
    __tablename__ = "notification_logs"
    
    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=False)
    aircraft_tail = Column(String(10), nullable=False)
    alert_type = Column(String(50), nullable=False)
    message = Column(Text, nullable=False)
    integration_type = Column(String(50), nullable=False)
    status = Column(String(20), default="sent")
    sent_at = Column(DateTime, default=datetime.utcnow)
    # Whose own phone or email it went to. None: one of the shared channels.
    recipient = deferred(Column(String(120), nullable=True))
    # Who answered the alert (texted ACK) and when. The delivery status stays.
    acked_at = deferred(Column(DateTime, nullable=True))
    acked_by = deferred(Column(String(120), nullable=True))


class Organization(Base):
    """An account several people share: its owner's. See orgs.py."""
    __tablename__ = "organizations"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    owner_user_id = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, unique=True)
    name = Column(String(60), nullable=True)          # None: the owner's own name
    created_at = Column(DateTime, default=datetime.utcnow)
    # Alerts of people's own go only to whoever is on duty.
    # Deferred: read only where it is used, so a migration that did not run
    # breaks that feature, not every query that touches organizations.
    duty_only = deferred(Column(Boolean, nullable=False, default=False))


class OrgMember(Base):
    """Someone in an organization, and the alerts they get on their own phone
    or email. The owner has a row too."""
    __tablename__ = "org_members"
    __table_args__ = (UniqueConstraint("org_id", "user_id", name="uq_org_member"),)

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    org_id = Column(UUID(as_uuid=True), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    role = Column(String(10), nullable=False, default="member")   # owner, admin, member
    joined_at = Column(DateTime, default=datetime.utcnow)

    alert_email = Column(String(255), nullable=True)  # None: the address they sign in with
    alert_phone = Column(String(20), nullable=True, index=True)
    email_on = Column(Boolean, nullable=False, default=False)
    sms_on = Column(Boolean, nullable=False, default=False)
    muted = Column(Boolean, nullable=False, default=False)
    aircraft_ids = Column(JSON(none_as_null=True), nullable=True)  # None: every aircraft
    off_types = Column(JSON(none_as_null=True), nullable=True)     # alert types not wanted: ["10nm", "takeoff"]
    on_duty_until = deferred(Column(DateTime, nullable=True))  # on duty while this is in the future (deferred: see duty_only)


class PhoneVerification(Base):
    """A phone number for one use, and whether whoever typed it proved it is
    theirs by sending back a code (phone_verify.py)."""
    __tablename__ = "phone_verifications"
    __table_args__ = (UniqueConstraint("user_id", "shared", "phone", name="uq_phone_verification"),)

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    # Whose alerts go there: the person's own or, with `shared`, the account's text channel.
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    shared = Column(Boolean, nullable=False, default=False)
    phone = Column(String(20), nullable=False, index=True)
    code_hash = Column(String(64), nullable=True)     # keyed; None: no code that can still be used
    sent_at = Column(DateTime, nullable=True)
    expires_at = Column(DateTime, nullable=True)
    attempts = Column(Integer, nullable=False, default=0)
    verified_at = Column(DateTime, nullable=True)     # None: not verified
    verified_by = Column(UUID(as_uuid=True), nullable=True)   # who typed the code; None also once they left


class PhoneEvent(Base):
    """A code sent to a number (kept two days, for the limits), or a number
    that texted STOP (kept until it texts START). Numbers only as a keyed
    hash. Not tied to accounts: deleting one resets nothing."""
    __tablename__ = "phone_events"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    kind = Column(String(10), nullable=False)         # code, stop
    at = Column(DateTime, nullable=False, index=True)
    person_id = Column(UUID(as_uuid=True), nullable=True)
    phone_hash = Column(String(64), nullable=False, index=True)


class OrgClaim(Base):
    """Someone in an organization saying "I've got this one" about an aircraft.
    One open claim per aircraft; it ends when released or when it runs out."""
    __tablename__ = "org_claims"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    account_id = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    aircraft_id = Column(UUID(as_uuid=True), ForeignKey("aircraft.id", ondelete="CASCADE"), nullable=False, index=True)
    claimed_by = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    claimed_at = Column(DateTime, default=datetime.utcnow)
    expires_at = Column(DateTime, nullable=False)
    released_at = Column(DateTime, nullable=True)


class OrgActivity(Base):
    """One thing somebody in an organization did: see activity.py. Names are
    copies, and who_id is no foreign key, so history outlives membership."""
    __tablename__ = "org_activity"
    __table_args__ = (Index("ix_org_activity_org_at", "org_id", "at"),)

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    org_id = Column(UUID(as_uuid=True), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False)
    at = Column(DateTime, nullable=False, default=datetime.utcnow)
    kind = Column(String(20), nullable=False)
    who_id = Column(UUID(as_uuid=True), nullable=True, index=True)
    who = Column(String(255), nullable=True)       # None: a shared phone
    tail = Column(String(20), nullable=True)
    about = Column(String(300), nullable=True)


class OrgShift(Base):
    """A shift on the calendar: one date, or the same weekdays every week from
    `first` to `last` (no last: it keeps going). Dates and minutes after
    midnight are at the home airport, and an end at or before the start is the
    next day. See schedule.py."""
    # org_shifts and org_schedule_days held hours by weekday until 2026-12-30.
    __tablename__ = "org_calendar_shifts"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    org_id = Column(UUID(as_uuid=True), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True)
    member_id = Column(UUID(as_uuid=True), ForeignKey("org_members.id", ondelete="CASCADE"), nullable=False, index=True)
    first = Column(Date, nullable=False)
    last = Column(Date, nullable=True)                # the same as first for one date
    weekdays = Column(Integer, nullable=False, default=0)   # a bit for each, Monday is 1; 0 is one date
    start_min = Column(Integer, nullable=False)
    end_min = Column(Integer, nullable=False)
    skip = Column(JSON, nullable=False, default=list)       # dates left out, "YYYY-MM-DD"
    # For one date changed out of a repeating shift: that shift.
    changed_from = Column(UUID(as_uuid=True), nullable=True)


class OrgDutyOff(Base):
    """Someone who switched themselves off in the middle of a shift, until it ends."""
    __tablename__ = "org_duty_off"

    member_id = Column(UUID(as_uuid=True), ForeignKey("org_members.id", ondelete="CASCADE"), primary_key=True)
    org_id = Column(UUID(as_uuid=True), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True)
    until = Column(DateTime, nullable=False)


class OrgFlight(Base):
    """An aircraft booked for a while, and what was seen of it. Added in the
    app, or read from a linked calendar. Times are UTC. See flights.py."""
    __tablename__ = "org_flights"
    __table_args__ = (UniqueConstraint("source", "external_id", name="uq_org_flight_event"),
                      Index("ix_org_flights_org_start", "org_id", "starts_at"))

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    org_id = Column(UUID(as_uuid=True), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False)
    aircraft_id = Column(UUID(as_uuid=True), ForeignKey("aircraft.id", ondelete="CASCADE"), nullable=False, index=True)
    member_id = Column(UUID(as_uuid=True), ForeignKey("org_members.id", ondelete="SET NULL"), nullable=True, index=True)
    title = Column(String(120), nullable=True)        # who, when that is no member
    starts_at = Column(DateTime, nullable=False)
    ends_at = Column(DateTime, nullable=False, index=True)
    note = Column(String(200), nullable=True)
    source = Column(String(36), nullable=False, default="app")   # or the calendar's id
    external_id = Column(String(80), nullable=True)   # which event of that calendar
    cancelled_at = Column(DateTime, nullable=True)
    departed_at = Column(DateTime, nullable=True)
    returned_at = Column(DateTime, nullable=True)
    overdue_sent_at = Column(DateTime, nullable=True)
    back_sent_at = Column(DateTime, nullable=True)
    changed_at = Column(DateTime, nullable=False, default=datetime.utcnow)   # when its times were last set
    created_by = Column(UUID(as_uuid=True), nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)


class OrgCalendar(Base):
    """A calendar flights are read from. See flight_calendars.py."""
    __tablename__ = "org_calendars"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    org_id = Column(UUID(as_uuid=True), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True)
    name = Column(String(80), nullable=False)
    url = Column(Text, nullable=False)                # a private link: never sent out or logged
    # All its events are flights of this aircraft. None: found by tail number.
    aircraft_id = Column(UUID(as_uuid=True), ForeignKey("aircraft.id", ondelete="CASCADE"), nullable=True)
    added_by = Column(UUID(as_uuid=True), nullable=True)
    checked_at = Column(DateTime, nullable=True)      # last tried, whether or not it worked
    last_ok_at = Column(DateTime, nullable=True)
    last_error = Column(String(200), nullable=True)
    matched = Column(Integer, nullable=False, default=0)
    skipped = Column(Integer, nullable=False, default=0)
    created_at = Column(DateTime, default=datetime.utcnow)


class OrgFlightSettings(Base):
    """How long after the end of a flight its overdue alert goes out."""
    __tablename__ = "org_flight_settings"

    org_id = Column(UUID(as_uuid=True), ForeignKey("organizations.id", ondelete="CASCADE"), primary_key=True)
    overdue_after_min = Column(Integer, nullable=False, default=0)
    changed_at = Column(DateTime, nullable=True)


class OrgInvite(Base):
    """An emailed invite. Only a hash of the link's token is kept."""
    __tablename__ = "org_invites"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    org_id = Column(UUID(as_uuid=True), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True)
    email = Column(String(255), nullable=False)
    role = Column(String(10), nullable=False, default="member")
    token_hash = Column(String(64), nullable=False, unique=True, index=True)
    invited_by = Column(UUID(as_uuid=True), nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    sent_at = Column(DateTime, default=datetime.utcnow)
    expires_at = Column(DateTime, nullable=False)
    accepted_at = Column(DateTime, nullable=True)


class SavedLocation(Base):
    """Saved tracking locations (multiple per user)"""
    __tablename__ = "saved_locations"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=False)
    name = Column(String(100), nullable=False)           # e.g. "KDTO Home Base"
    airport_code = Column(String(10), nullable=True)
    latitude = Column(String(20), nullable=False)
    longitude = Column(String(20), nullable=False)
    elevation_ft_msl = Column(Integer, default=0)
    is_active = Column(Boolean, default=False)           # only one can be active
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow)


class Team(Base):
    """Team for multi-user (team tier) accounts"""
    __tablename__ = "teams"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    license_id = Column(UUID(as_uuid=True), ForeignKey("licenses.id"), unique=True, nullable=False)
    name = Column(String(255), nullable=True)
    routing = Column(JSON, default=dict)  # {"10nm": [disabled_channel_id, ...], ...}
    created_at = Column(DateTime, default=datetime.utcnow)

    members = relationship("TeamMember", back_populates="team", cascade="all, delete-orphan")
    channels = relationship("TeamChannel", back_populates="team", cascade="all, delete-orphan")
    aircraft = relationship("TeamAircraft", back_populates="team", cascade="all, delete-orphan")
    airport_config = relationship("TeamAirportConfig", back_populates="team", uselist=False, cascade="all, delete-orphan")
    alert_settings = relationship("TeamAlertSetting", back_populates="team", cascade="all, delete-orphan")
    invite_tokens = relationship("TeamInviteToken", back_populates="team", cascade="all, delete-orphan")
    roles = relationship("TeamRole", back_populates="team", cascade="all, delete-orphan")


class TeamMember(Base):
    """Member of a team"""
    __tablename__ = "team_members"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    team_id = Column(UUID(as_uuid=True), ForeignKey("teams.id"), nullable=False)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=False)
    role = Column(String(20), default="member")  # "owner", "admin", "member"
    custom_role_id = Column(UUID(as_uuid=True), ForeignKey("team_roles.id"), nullable=True)
    joined_at = Column(DateTime, default=datetime.utcnow)

    team = relationship("Team", back_populates="members")
    user = relationship("User")
    custom_role = relationship("TeamRole", foreign_keys=[custom_role_id])


class TeamChannel(Base):
    """A notification channel belonging to a team"""
    __tablename__ = "team_channels"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    team_id = Column(UUID(as_uuid=True), ForeignKey("teams.id"), nullable=False)
    integration_type = Column(String(50), nullable=False)  # "sms", "discord", "slack", "email"
    label = Column(String(100), nullable=False)
    config = Column(JSON, nullable=False)  # {"to_phone": ...} / {"webhook_url": ...} / {"to_email": ...}
    enabled = Column(Boolean, default=True)
    created_at = Column(DateTime, default=datetime.utcnow)

    team = relationship("Team", back_populates="channels")


class TeamAircraft(Base):
    """Aircraft tracked by a team (separate from personal user aircraft)"""
    __tablename__ = "team_aircraft"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    team_id = Column(UUID(as_uuid=True), ForeignKey("teams.id"), nullable=False)
    tail_number = Column(String(10), nullable=False)
    icao24 = Column(String(10), nullable=True)
    friendly_name = Column(String(100), nullable=True)
    aircraft_type = Column(String(100), nullable=True)
    alert_distances = Column(JSON, nullable=True)
    active = Column(Boolean, default=True)
    created_at = Column(DateTime, default=datetime.utcnow)

    team = relationship("Team", back_populates="aircraft")


class TeamAirportConfig(Base):
    """Airport/location config for a team (separate from personal user config)"""
    __tablename__ = "team_airport_configs"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    team_id = Column(UUID(as_uuid=True), ForeignKey("teams.id"), nullable=False, unique=True)
    airport_code = Column(String(10), nullable=True)
    airport_name = Column(String(255), nullable=True)
    latitude = Column(String(20), nullable=False)
    longitude = Column(String(20), nullable=False)
    elevation_ft_msl = Column(Integer, nullable=False)
    radius_nm = Column(String(10), default="4.0")
    floor_ft_agl = Column(Integer, default=0)
    ceiling_ft_agl = Column(Integer, default=2500)
    query_radius_nm = Column(String(10), default="100.0")
    alert_distances_nm = Column(JSON, default=["10.0", "5.0", "2.0"])
    runway_info = Column(JSON, nullable=True)
    approach_corridor_enabled = Column(Boolean, default=False)
    approach_runway_heading = Column(Float, nullable=True)
    quiet_hours_enabled = Column(Boolean, default=True)
    quiet_hours_start = Column(String(5), default="23:00")
    quiet_hours_end = Column(String(5), default="06:00")
    is_active = Column(Boolean, default=False)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    team = relationship("Team", back_populates="airport_config")


class TeamAlertSetting(Base):
    """Alert setting for a team (separate from personal user alert settings)"""
    __tablename__ = "team_alert_settings"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    team_id = Column(UUID(as_uuid=True), ForeignKey("teams.id"), nullable=False)
    alert_type = Column(String(50), nullable=False)
    enabled = Column(Boolean, default=True)
    message_template = Column(Text, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)

    team = relationship("Team", back_populates="alert_settings")


class TeamInviteToken(Base):
    """One-time-use invite token for joining a team"""
    __tablename__ = "team_invite_tokens"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    team_id = Column(UUID(as_uuid=True), ForeignKey("teams.id"), nullable=False)
    token = Column(String(36), unique=True, nullable=False, index=True)
    created_by = Column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=False)
    note = Column(String(100), nullable=True)
    expires_at = Column(DateTime, nullable=False)
    used_at = Column(DateTime, nullable=True)
    used_by_user_id = Column(UUID(as_uuid=True), nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)

    team = relationship("Team", back_populates="invite_tokens")


class TeamRole(Base):
    """Custom role defined by team owner"""
    __tablename__ = "team_roles"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    team_id = Column(UUID(as_uuid=True), ForeignKey("teams.id"), nullable=False)
    name = Column(String(50), nullable=False)
    permissions = Column(JSON, default=list)
    color = Column(String(7), nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)

    team = relationship("Team", back_populates="roles")


class AircraftClaim(Base):
    """A team member's claim on an incoming aircraft"""
    __tablename__ = "aircraft_claims"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    team_id = Column(UUID(as_uuid=True), ForeignKey("teams.id"), nullable=False)
    icao24 = Column(String(10), nullable=False)
    tail_number = Column(String(10), nullable=True)
    claimed_by_user_id = Column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=False)
    claimed_at = Column(DateTime, default=datetime.utcnow)
    expires_at = Column(DateTime, nullable=False)
    released_at = Column(DateTime, nullable=True)
    flight_note = Column(Text, nullable=True)

    team = relationship("Team")
    claimed_by = relationship("User")


class TeamShift(Base):
    """A recurring shift definition for a team"""
    __tablename__ = "team_shifts"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    team_id = Column(UUID(as_uuid=True), ForeignKey("teams.id"), nullable=False)
    name = Column(String(100), nullable=False)
    days_of_week = Column(JSON, nullable=False)  # [0,1,2,3,4] = Mon-Fri
    start_time = Column(String(5), nullable=False)  # "06:00"
    end_time = Column(String(5), nullable=False)    # "14:00"
    timezone = Column(String(50), default="UTC")
    color = Column(String(7), default="#22d3a3")
    created_at = Column(DateTime, default=datetime.utcnow)

    team = relationship("Team")
    shift_members = relationship("TeamShiftMember", back_populates="shift", cascade="all, delete-orphan")


class TeamShiftMember(Base):
    """Assignment of a user to a shift"""
    __tablename__ = "team_shift_members"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    shift_id = Column(UUID(as_uuid=True), ForeignKey("team_shifts.id"), nullable=False)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=False)

    shift = relationship("TeamShift", back_populates="shift_members")
    user = relationship("User")


class TeamDutyOverride(Base):
    """Manual on/off duty override for a team member"""
    __tablename__ = "team_duty_overrides"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    team_id = Column(UUID(as_uuid=True), ForeignKey("teams.id"), nullable=False)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=False)
    on_duty = Column(Boolean, nullable=False)
    override_until = Column(DateTime, nullable=True)  # None = indefinite
    created_at = Column(DateTime, default=datetime.utcnow)

    team = relationship("Team")
    user = relationship("User")


class ExpectedArrival(Base):
    """A pre-logged expected aircraft arrival"""
    __tablename__ = "expected_arrivals"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    team_id = Column(UUID(as_uuid=True), ForeignKey("teams.id"), nullable=False)
    tail_number = Column(String(10), nullable=False)
    icao24 = Column(String(10), nullable=True)
    expected_at = Column(DateTime, nullable=False)
    notes = Column(Text, nullable=True)
    reminder_minutes = Column(Integer, default=30)
    status = Column(String(20), default="pending")  # pending/arrived/cancelled/late
    linked_icao24 = Column(String(10), nullable=True)  # set when ADS-B match found
    reminder_sent = Column(Boolean, default=False)
    created_by_user_id = Column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)

    team = relationship("Team")
    created_by = relationship("User")


class EscalationConfig(Base):
    """Escalation settings for a team"""
    __tablename__ = "escalation_configs"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    team_id = Column(UUID(as_uuid=True), ForeignKey("teams.id"), unique=True, nullable=False)
    enabled = Column(Boolean, default=False)
    first_escalation_minutes = Column(Integer, default=5)
    first_escalation_target = Column(String(20), default="all_admins")  # all_admins/owner/all_members
    second_escalation_minutes = Column(Integer, default=10)
    second_escalation_target = Column(String(20), default="owner")

    team = relationship("Team")


class AlertEscalation(Base):
    """Record of a fired escalation"""
    __tablename__ = "alert_escalations"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    team_id = Column(UUID(as_uuid=True), ForeignKey("teams.id"), nullable=False)
    aircraft_tail = Column(String(10), nullable=False)
    alert_type = Column(String(50), nullable=False)
    original_fired_at = Column(DateTime, nullable=False)
    escalation_level = Column(Integer, nullable=False)  # 1 or 2
    escalated_at = Column(DateTime, default=datetime.utcnow)
    acked_by_user_id = Column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=True)
    acked_at = Column(DateTime, nullable=True)

    team = relationship("Team")


def read_optional_column(db, obj, name):
    """Read a deferred column that an un-migrated database may not have.

    Loading it issues its own SELECT. If that fails, the session is rolled
    back (PostgreSQL refuses further statements in a failed transaction) and
    None is returned, which every caller treats as "feature not in use".
    """
    if obj is None:
        return None
    try:
        return getattr(obj, name)
    except Exception as e:
        logger.warning("Optional column %s unavailable: %s", name, e)
        try:
            db.rollback()
        except Exception:
            pass
        return None


class BadgeCounter(Base):
    """A public view counter, like the one on the owner's GitHub profile.
    Only names listed in main.BADGE_COUNTERS are counted."""
    __tablename__ = "badge_counters"

    name = Column(String(32), primary_key=True)
    count = Column(Integer, nullable=False, default=0)
    updated_at = Column(DateTime, default=datetime.utcnow)
