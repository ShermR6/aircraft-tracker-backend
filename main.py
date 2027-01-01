"""
FinalPing Cloud Backend
Main FastAPI application
"""

from fastapi import FastAPI, Depends, HTTPException, Request, Response, status, Header
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded
from sqlalchemy.orm import Session, undefer
from sqlalchemy import func, text
from sqlalchemy.exc import IntegrityError, OperationalError
from fastapi.responses import JSONResponse
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from pydantic import BaseModel
import jwt
import os
import hmac
import base64
import hashlib
import httpx
import secrets
import string
import logging
import uuid
from typing import List, Optional

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%S",
)
logger = logging.getLogger("finalpingapp")

import sentry_sdk
from sentry_sdk.integrations.fastapi import FastApiIntegration
from sentry_sdk.integrations.sqlalchemy import SqlalchemyIntegration

sentry_sdk.init(
    dsn=os.getenv("SENTRY_DSN", "https://671a1631ac770069f122a26298e33a6c@o4511365849874432.ingest.us.sentry.io/4511365869928448"),
    integrations=[FastApiIntegration(), SqlalchemyIntegration()],
    traces_sample_rate=0.2,
    send_default_pii=False,
    max_request_body_size="never",      # what people send holds phone numbers, codes and private calendar links
)

from database import get_db, engine, Base, SessionLocal
import activity
import flight_calendars
import flights
import flights_api
import quiet_hours
import runways
import schedule
import orgs
from models import User, License, Aircraft, AlertSetting, Integration, AirportConfig, SavedLocation, Team, TeamMember, TeamChannel, TeamAircraft, TeamAirportConfig, TeamAlertSetting, TeamInviteToken, TeamRole, AircraftClaim, TeamShift, TeamShiftMember, TeamDutyOverride, ExpectedArrival, EscalationConfig, AlertEscalation
from schemas import (
    LicenseActivation, LicenseResponse,
    UserLogin, UserResponse, TokenResponse,
    AircraftCreate, AircraftUpdate, AircraftResponse,
    AlertSettingCreate, AlertSettingResponse,
    IntegrationCreate, IntegrationResponse,
    LiveAircraftResponse,
    TeamChannelCreate, TeamChannelResponse, TeamMemberResponse,
    TeamResponse, TeamRoutingUpdate, TeamInviteRequest, TeamActivityResponse,
    TeamInviteCreate, TeamActivateInviteRequest, TeamRoleCreate, TeamRoleUpdate, AssignMemberRoleRequest
)
from tracker import CloudAircraftTracker
from airports import at_field, clean_idents
from alert_rules import (
    PLAN_CHANNELS, send_channels_for_tier, routed_integrations, clean_routing, prune_routing, switched_off, ring_types,
    clean_headings, reconcile_headings, clean_gs_stats,
)
from models import read_optional_column

# Create database tables
Base.metadata.create_all(bind=engine)

# Rate limiter
limiter = Limiter(key_func=get_remote_address)

# Initialize FastAPI app
_docs_enabled = os.getenv("ENABLE_DOCS", "").lower() == "true"
app = FastAPI(
    title="FinalPing Cloud API",
    description="Real-time aircraft tracking and notifications",
    version="1.0.6",
    docs_url="/docs" if _docs_enabled else None,
    redoc_url="/redoc" if _docs_enabled else None,
    openapi_url="/openapi.json" if _docs_enabled else None,
)
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)


@app.exception_handler(OperationalError)
async def _db_unavailable_handler(request: Request, exc: OperationalError):
    """Transient DB connectivity blips (e.g. a Railway Postgres restart) return a
    retryable 503 instead of surfacing as an unhandled 500 that pages Sentry.
    Covers both request-body commits and the auth-dependency lookups."""
    logger.warning("Database temporarily unavailable: %s", str(exc).splitlines()[0] if str(exc) else exc)
    return JSONResponse(
        status_code=503,
        content={"detail": "Service temporarily unavailable. Please retry shortly."},
    )

# CORS middleware (allow desktop app and web app to connect)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "https://finalpingapp.com",
        "https://www.finalpingapp.com",
        "http://localhost:3000",
        "http://localhost:3001",
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Security
security = HTTPBearer()
SECRET_KEY = os.getenv("JWT_SECRET_KEY")
if not SECRET_KEY:
    raise RuntimeError("JWT_SECRET_KEY environment variable is not set")
ALGORITHM = "HS256"
# Internal/admin API secret. Fail closed: require it to be set (no hardcoded
# default). Accept either env name so a deployment configured with the
# documented INTERNAL_API_SECRET still boots.
WEBHOOK_INTERNAL_SECRET = os.getenv("WEBHOOK_INTERNAL_SECRET") or os.getenv("INTERNAL_API_SECRET")
if not WEBHOOK_INTERNAL_SECRET:
    raise RuntimeError("WEBHOOK_INTERNAL_SECRET (or INTERNAL_API_SECRET) environment variable is not set")

# The desktop apps were retired on 2026-11-13. Signing in and every signed-in
# request are now served only when the website's server sent them: it adds the
# internal secret, which no desktop app has. Not affected: receivers (device
# key on /api/ground/*), and the website's own internal and billing calls.
DESKTOP_RETIRED_MESSAGE = os.getenv("DESKTOP_RETIRED_MESSAGE") or (
    'The FinalPing desktop app has been retired. FinalPing now runs in your browser: sign in at finalpingapp.com/app with the same account.'
)


def from_website(request: Request) -> bool:
    sent = request.headers.get("x-internal-secret") or ""
    return hmac.compare_digest(sent.encode(), WEBHOOK_INTERNAL_SECRET.encode())


def require_website(request: Request):
    """Refuse anything the website did not send: that is, the desktop apps."""
    if not from_website(request):
        raise HTTPException(status_code=410, detail=DESKTOP_RETIRED_MESSAGE)


def _valid_internal_secret(provided: str) -> bool:
    """Constant-time check of an internal/admin request secret."""
    if not provided:
        return False
    return hmac.compare_digest(provided, WEBHOOK_INTERNAL_SECRET)

# License duration
LICENSE_DURATION_DAYS = 30

# Grace period after expiry before blocking access — gives the Stripe renewal
# webhook time to arrive and extend the license before users go dark.
from plans import FEEDER_AIRCRAFT, LICENSE_GRACE_PERIOD, SMS_MONTHLY_LIMIT, tracked_aircraft_limit, live_license, member_limit, plan_tier, sms_limit, sms_over_limit, sms_sent_this_month  # noqa: E402
from feeder import (  # noqa: E402
    claim_devices, device_status, feeder_summary, is_feeder_license, record_feed_minute,
    sync_feeder_license,
)
import billing  # noqa: E402

import ground_state as _gs
import flight_trails
import flight_history
import flight_replay
import phone_verify
import pressure_history

# Website URL for syncing license status
WEBSITE_URL = os.getenv("WEBSITE_URL", "https://finalpingapp.com")

# Tier feature limits (None = unlimited)
TIER_LIMITS = {
    # "channels" is what a plan may connect. The lists live in alert_rules so
    # the tracker delivers to exactly what can be connected here.
    # No live licence: the account can sign in, but nothing can be set up or tracked.
    "free":         {"aircraft": 0,    "zones": 0,  "locations": 0,    "integrations": 0,    "channels": PLAN_CHANNELS["free"]},
    # The plan sold since 2026-12-16: 15 aircraft and nothing else capped. How
    # many people and texts each plan covers is in plans.py.
    "org":          {"aircraft": 15,   "zones": None, "locations": None, "integrations": None, "channels": PLAN_CHANNELS["org"]},
    # The single-person plan before it, under the three names it was sold as.
    # An unknown personal tier gets the same plan.
    "starter":      {"aircraft": 15,   "zones": None, "locations": None, "integrations": None, "channels": PLAN_CHANNELS["starter"]},
    "premium":      {"aircraft": 15,   "zones": None, "locations": None, "integrations": None, "channels": PLAN_CHANNELS["premium"]},
    "pro":          {"aircraft": 15,   "zones": None, "locations": None, "integrations": None, "channels": PLAN_CHANNELS["pro"]},
    # Free for feeding adsb.lol, capped for hobbyists (2026-11-19): 5 aircraft,
    # Discord, email and Slack, no texts. See plans.FEEDER_AIRCRAFT.
    "feeder":       {"aircraft": FEEDER_AIRCRAFT, "zones": None, "locations": None, "integrations": None, "channels": PLAN_CHANNELS["feeder"]},
    "team-starter": {"aircraft": 25,   "zones": 2,     "locations": 3,    "integrations": 3,    "channels": PLAN_CHANNELS["team-starter"]},
    "team-premium": {"aircraft": 75,   "zones": 5,     "locations": 10,   "integrations": 10,   "channels": PLAN_CHANNELS["team-premium"]},
    "team-pro":     {"aircraft": None, "zones": None,  "locations": None, "integrations": None, "channels": PLAN_CHANNELS["team-pro"]},
    # Internal, never sold. Every limit unlimited; paired with activations_max -1
    # so one key works on any machine.
    "owner":        {"aircraft": None, "zones": None,  "locations": None, "integrations": None, "channels": PLAN_CHANNELS["owner"]},
}


def get_user_tier(user: "User", db) -> str:
    """The account's plan, or "free" when it has no live licence."""
    return plan_tier(db, user)


def plan_refusal(tier: str, sentence: str) -> HTTPException:
    """Why a plan won't allow something: no plan at all (402), or its limit (403)."""
    if tier == "free":
        return HTTPException(status_code=402, detail="no_plan")
    return HTTPException(status_code=403, detail=sentence)


def gs_allowed(user, db) -> bool:
    """Whether this account's receiver data is used: Ground Station is part of
    the plan. The flag still covers accounts that were granted it by hand or
    bought the old add-on.

    Any account may connect a receiver (that is how the free plan for feeding
    is earned), so this no longer decides who can sign a receiver in. It
    decides whose aircraft the receiver is told to listen for and whose
    positions are kept."""
    return bool(getattr(user, 'ground_station_enabled', False)) or live_license(db, user) is not None


def get_tier_limit(tier: str, feature: str):
    """Get the limit for a feature on a given tier. Returns None for unlimited."""
    return TIER_LIMITS.get(tier, TIER_LIMITS["starter"]).get(feature, 1)


async def sync_license_to_website(license_key: str, activated_at: datetime, expires_at: datetime, tier: str = None, email: str = None):
    """Notify the website DB that a license has been activated. Fire-and-forget."""
    try:
        async with httpx.AsyncClient() as client:
            await client.post(
                f"{WEBSITE_URL}/api/licenses/sync",
                headers={"x-webhook-secret": WEBHOOK_INTERNAL_SECRET},
                json={
                    "license_key": license_key,
                    "activated_at": activated_at.isoformat(),
                    "expires_at": expires_at.isoformat(),
                    "tier": tier,
                    "email": email,
                },
                timeout=5.0
            )
    except Exception as e:
        logger.warning("Website license sync failed (non-critical): %s", e)

# Global tracker instance (runs 24/7)
tracker = CloudAircraftTracker()


# Schema for license provisioning
class LicenseProvision(BaseModel):
    license_key: str
    tier: str
    email: str
    stripe_subscription_id: str = None


# ============================================================================
# AUTHENTICATION & LICENSE MANAGEMENT
# ============================================================================

def create_access_token(user_id: str, expires_delta: timedelta = timedelta(days=30)):
    """Create JWT access token"""
    expire = datetime.utcnow() + expires_delta
    to_encode = {"sub": user_id, "exp": expire}
    encoded_jwt = jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)
    return encoded_jwt


def _looks_like_device_key(token: str) -> bool:
    return len(token) == 64 and all(c in '0123456789abcdef' for c in token.lower())


def _authenticate_device_key(token: str, db: Session) -> User:
    """Resolve a GS device key to its user. Assumes the token is device-key shaped."""
    user = db.query(User).filter(User.gs_device_key == token).first()
    if user is None:
        raise HTTPException(status_code=401, detail="Invalid device key")
    # No plan check: an account without a plan runs a receiver to earn one.
    return user


def _person_from_jwt(token: str, db: Session) -> User:
    """Decode a JWT and return the person who signed in."""
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        user_id: str = payload.get("sub")
        if user_id is None:
            raise HTTPException(status_code=401, detail="Invalid token")
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=401, detail="Token expired")
    except jwt.PyJWTError:
        raise HTTPException(status_code=401, detail="Invalid token")

    user = db.query(User).filter(User.id == user_id).first()
    if user is None:
        raise HTTPException(status_code=401, detail="User not found")
    return user


ADMINS_ONLY = "Only an admin of your organization can change this."


def _authenticate_jwt(token: str, db: Session, changes: bool = False) -> User:
    """The account the signed-in person works in: their own, or the owner's of
    the organization they were invited to (orgs.py). Enforces licence expiry.

    Every route that asks for get_current_user is scoped to this account. With
    `changes`, an organization's plain members are refused: the check is here
    rather than on each route so a new one cannot forget it."""
    ws = orgs.workspace(db, _person_from_jwt(token, db))
    if changes and ws.role == "member":
        raise HTTPException(status_code=403, detail=ADMINS_ONLY)
    account = ws.account

    # Check license expiry — free accounts (no license) are allowed through
    if account.license_id:
        license = db.query(License).filter(License.id == account.license_id).first()
        # A lapsed free plan for feeding is simply no plan: the account drops
        # to the preview and gets the plan back by feeding again.
        if (license and not is_feeder_license(license) and license.expires_at
                and license.expires_at + LICENSE_GRACE_PERIOD < datetime.utcnow()):
            raise HTTPException(status_code=401, detail="license_expired")

    return account


def _session_token(request: Request, credentials: HTTPAuthorizationCredentials) -> str:
    """The website session's token. Device keys are intentionally NOT accepted:
    they are scoped to /api/ground/* via get_ground_user, so a leaked device key
    cannot authenticate the full API (billing, integrations, account management)."""
    token = credentials.credentials
    if _looks_like_device_key(token):
        raise HTTPException(status_code=401, detail="Invalid token")
    require_website(request)
    return token


async def get_person(
    request: Request,
    credentials: HTTPAuthorizationCredentials = Depends(security),
    db: Session = Depends(get_db)
) -> User:
    """Who signed in, whichever organization's account they work in. Only for
    what is about the person: everything else wants get_current_user."""
    return _person_from_jwt(_session_token(request, credentials), db)


async def get_admin_user(
    request: Request,
    credentials: HTTPAuthorizationCredentials = Depends(security),
    db: Session = Depends(get_db)
) -> User:
    """get_current_user, refusing plain members even to read."""
    return _authenticate_jwt(_session_token(request, credentials), db, changes=True)


async def get_current_user(
    request: Request,
    credentials: HTTPAuthorizationCredentials = Depends(security),
    db: Session = Depends(get_db)
) -> User:
    """Verify a JWT and return the account it works in (see _authenticate_jwt).
    A plain member of an organization may read it, not change it."""
    return _authenticate_jwt(_session_token(request, credentials), db, changes=request.method not in ("GET", "HEAD"))


async def get_ground_user(
    request: Request,
    credentials: HTTPAuthorizationCredentials = Depends(security),
    db: Session = Depends(get_db)
) -> User:
    """Auth for /api/ground/* endpoints. Accepts either the ground station's
    GS device key (used by the Pi client) or a normal JWT sent by the website
    (so the web app can read ground-station status)."""
    token = credentials.credentials
    if _looks_like_device_key(token):
        return _authenticate_device_key(token, db)
    require_website(request)
    return _authenticate_jwt(token, db, changes=request.method not in ("GET", "HEAD"))


@app.post("/api/auth/refresh", dependencies=[Depends(require_website)])
@limiter.limit("20/minute")
async def refresh_token(
    request: Request,
    credentials: HTTPAuthorizationCredentials = Depends(security),
    db: Session = Depends(get_db)
):
    """Refresh an expired JWT token — allows tokens expired within the last 7 days"""
    try:
        token = credentials.credentials
        # Decode WITHOUT verifying expiration — we want to accept recently expired tokens
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM], options={"verify_exp": False})
        user_id: str = payload.get("sub")
        exp = payload.get("exp", 0)
        if user_id is None:
            raise HTTPException(status_code=401, detail="Invalid token")
        
        # Only allow refresh if token expired within the last 7 days
        expired_at = datetime.utcfromtimestamp(exp)
        if datetime.utcnow() - expired_at > timedelta(days=7):
            raise HTTPException(status_code=401, detail="Token too old to refresh — please log in again")
        
    except jwt.PyJWTError:
        raise HTTPException(status_code=401, detail="Invalid token")
    
    # Verify user still exists and license is valid
    user = db.query(User).filter(User.id == user_id).first()
    if user is None:
        raise HTTPException(status_code=401, detail="User not found")
    
    account = orgs.workspace(db, user).account
    if account.license_id:
        license = db.query(License).filter(License.id == account.license_id).first()
        if license and license.expires_at and license.expires_at + LICENSE_GRACE_PERIOD < datetime.utcnow():
            raise HTTPException(status_code=401, detail="license_expired")

    # Issue a fresh token
    new_token = create_access_token(str(user.id))
    return {"access_token": new_token, "token_type": "bearer"}


# ─── Entitlement ──────────────────────────────────────────────────────────────

# The website's answer per email, for a minute: /api/user/me asks on every
# app load, and every change the web app makes checks it first.
ENTITLEMENT_CACHE_SECONDS = 60
# After a failed lookup, nobody asks again for this long: a slow website
# costs one wait a minute, not one per request.
ENTITLEMENT_BACKOFF_SECONDS = 60
ENTITLEMENT_TIMEOUT_SECONDS = 4
_entitlement_cache: dict = {}        # email -> (monotonic time, entitlement)
_entitlement_down_until = 0.0


async def fetch_entitlement(email: str):
    """Ask the website what this account is entitled to. None on any failure,
    which callers treat as 'leave the current state alone'."""
    import aiohttp
    import os
    import time as _time
    global _entitlement_down_until
    now = _time.monotonic()
    hit = _entitlement_cache.get(email)
    if hit and now - hit[0] < ENTITLEMENT_CACHE_SECONDS:
        return hit[1]
    if now < _entitlement_down_until:
        return None
    website_url = os.environ.get("WEBSITE_URL", "https://finalpingapp.com")
    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(
                f"{website_url}/api/internal/entitlement",
                json={"email": email, "product": "personal"},
                headers={"x-internal-secret": WEBHOOK_INTERNAL_SECRET},
                timeout=aiohttp.ClientTimeout(total=ENTITLEMENT_TIMEOUT_SECONDS),
            ) as resp:
                if resp.status != 200:
                    if resp.status >= 500:
                        _entitlement_down_until = _time.monotonic() + ENTITLEMENT_BACKOFF_SECONDS
                    return None
                ent = (await resp.json()).get("entitlement")
    except Exception as e:
        _entitlement_down_until = _time.monotonic() + ENTITLEMENT_BACKOFF_SECONDS
        logger.warning("entitlement lookup failed (%s); not asking again for %d s",
                       type(e).__name__, ENTITLEMENT_BACKOFF_SECONDS)
        return None
    if len(_entitlement_cache) > 5000:
        _entitlement_cache.clear()
    _entitlement_cache[email] = (_time.monotonic(), ent)
    return ent


def forget_entitlement(email: str = None) -> None:
    """Drop the remembered answer (one email, or all), so the next lookup asks."""
    global _entitlement_down_until
    if email is None:
        _entitlement_cache.clear()
        _entitlement_down_until = 0.0
    else:
        _entitlement_cache.pop(email, None)


async def entitlement_without_holding_db(db, email: str):
    """fetch_entitlement, with this request's database connection handed back
    to the pool while it waits. Holding it through an 8 s website timeout is
    how 15 slow /api/user/me calls emptied the pool on 27 Nov."""
    db.commit()
    return await fetch_entitlement(email)


async def refresh_entitlement(db, user, ent):
    """adopt_entitlement, then start or stop tracking if the account just
    gained or lost its plan. Only on a change: reloading a tracked account
    would forget which alerts an inbound aircraft has already sent."""
    had_plan = live_license(db, user) is not None
    adopt_entitlement(db, user, ent)
    # With no paid plan, an account whose receiver feeds has the plan for free.
    try:
        sync_feeder_license(db, user, read_optional_column(db, user, "gs_feed"))
    except Exception as e:
        db.rollback()
        logger.warning("Could not update the feeder plan for %s: %s", user.id, e)
    if (live_license(db, user) is not None) != had_plan:
        try:
            await tracker.update_user_aircraft(str(user.id), db)
        except Exception as e:
            logger.error("Could not update tracking for %s after a plan change: %s", user.id, e)


async def plan_changed(db, users) -> None:
    """Start or stop tracking for accounts whose plan the website's Stripe
    webhook just changed (billing.py). What is remembered of the website's
    answer is from before the change, so it goes. Never fails the webhook: the
    plan itself is saved, and a retry would not find anything to do."""
    for user in users:
        forget_entitlement(user.email)
        try:
            await tracker.update_user_aircraft(str(user.id), db)
        except Exception as e:
            db.rollback()
            logger.error("Could not update tracking after a plan change: %s", type(e).__name__)


def adopt_entitlement(db, user, ent):
    """Mirror the website's entitlement onto this user's licence row.

    The website (Stripe + Prisma) is the source of truth for what an account has
    bought. Mirroring it here is what lets someone buy a plan and simply log in:
    no licence key to find, type or keep.

    `ent` of None means the lookup failed or the website is older than this
    feature — leave things alone rather than revoking on a network blip.
    """
    if not isinstance(ent, dict):
        return

    ent_tier = ent.get("tier") or "free"
    ent_key = ent.get("license_key")

    if ent_tier != "free" and ent_key:
        lic = db.query(License).filter(License.license_key == ent_key).first()
        if not lic:
            lic = License(
                license_key=ent_key,
                tier=ent_tier,
                status="active",
                activations_used=0,
                activations_max=-1,   # entitlement follows the account, not the device
                created_at=datetime.utcnow(),
            )
            db.add(lic)
            db.flush()
        else:
            lic.tier = ent_tier
            lic.status = "active"

        exp = ent.get("expires_at")
        if exp:
            try:
                lic.expires_at = datetime.fromisoformat(
                    exp.replace("Z", "+00:00")
                ).replace(tzinfo=None)
            except (ValueError, AttributeError):
                pass
        else:
            # The entitlement says no expiry. Clear any date already on the row
            # rather than leaving a stale one: moving from a dated plan to a
            # lifetime one must actually drop the old date.
            lic.expires_at = None

        if lic.activated_at is None:
            lic.activated_at = datetime.utcnow()
        if user.license_id != lic.id:
            user.license_id = lic.id
        db.commit()
        db.refresh(user)

    elif ent_tier == "free" and user.license_id:
        # Cancelled, refunded or lapsed — drop to free instead of leaving a paid
        # tier attached to the account forever. The free plan for feeding is
        # not the website's to take away: feeder.py attaches and removes it.
        attached = db.query(License).filter(License.id == user.license_id).first()
        if not is_feeder_license(attached):
            user.license_id = None
            db.commit()
            db.refresh(user)


@app.post("/api/auth/login", dependencies=[Depends(require_website)])
@limiter.limit("10/minute")
async def login(
    request: Request,
    credentials: UserLogin,
    db: Session = Depends(get_db)
):
    """
    Login with website email + password (+ optional 2FA code).

    Verifies credentials against Vercel/Prisma via internal API call. If the
    account has 2FA enabled, the first call (no code) returns requires_2fa and —
    for email/SMS — dispatches a one-time code; the client then re-submits with
    the code. A JWT is issued only after the second factor passes.
    """
    import aiohttp
    import os

    website_url = os.environ.get("WEBSITE_URL", "https://finalpingapp.com")
    internal_secret = WEBHOOK_INTERNAL_SECRET
    email = credentials.email.lower().strip()

    # Which app is asking. Personal and teams are separate services with
    # separate databases, so the website scopes the entitlement it returns.
    verify_body = {"email": email, "password": credentials.password,
                   "product": "personal"}
    if credentials.code:
        verify_body["code"] = credentials.code
        verify_body["method"] = credentials.method

    # Step 1 — Verify credentials (and 2FA code, if supplied) with Vercel
    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(
                f"{website_url}/api/auth/verify",
                json=verify_body,
                headers={"x-internal-secret": internal_secret},
                timeout=aiohttp.ClientTimeout(total=10)
            ) as resp:
                if resp.status not in (200, 401, 429):
                    raise HTTPException(status_code=502, detail="Could not verify credentials. Please try again.")
                try:
                    verified = await resp.json()
                except Exception:
                    verified = {}

            # Password correct but a second factor is required. Dispatch the code
            # for email/SMS (TOTP needs none) and ask the client to supply it.
            if verified.get("requires2FA"):
                methods = verified.get("methods") or []
                chosen = "totp" if "totp" in methods else (
                    "email" if "email" in methods else ("sms" if "sms" in methods else None))
                if chosen in ("email", "sms"):
                    try:
                        async with session.post(
                            f"{website_url}/api/auth/send-2fa-login",
                            json={"email": email, "password": credentials.password, "method": chosen},
                            timeout=aiohttp.ClientTimeout(total=10)
                        ) as _send:
                            pass
                    except aiohttp.ClientError:
                        pass
                return {"requires_2fa": True, "methods": methods, "method": chosen}
    except aiohttp.ClientError:
        raise HTTPException(status_code=502, detail="Could not reach verification service. Please check your connection.")

    if not verified.get("valid"):
        raise HTTPException(status_code=401, detail=verified.get("error") or "Invalid email or password")

    website_name = verified.get("name") or None

    # Step 2 — Find user in Railway DB by email
    user = db.query(User).filter(User.email == email).first()

    # If no Railway account exists, auto-create a free-tier account
    if not user:
        user = User(email=email, display_name=website_name)
        db.add(user)
        db.commit()
        db.refresh(user)
        logger.info("Auto-created free account for %s", email)
    elif website_name and user.display_name != website_name:
        user.display_name = website_name
        db.commit()

    # Step 2.5 — Adopt whatever the website reported alongside the
    # credential check, so a plan bought on the site applies immediately.
    await refresh_entitlement(db, user, verified.get("entitlement"))

    # Step 3 — Get license info (may not exist for free accounts)
    license = db.query(License).filter(License.id == user.license_id).first() if user.license_id else None

    # Determine tier — free if no license
    tier = "free"
    expires_at = None
    if license:
        if license.status == "expired" or (license.expires_at and license.expires_at + LICENSE_GRACE_PERIOD < datetime.utcnow()):
            raise HTTPException(status_code=401, detail="license_expired")
        tier = license.tier
        expires_at = license.expires_at

    # Step 4 — Issue JWT token
    access_token = create_access_token(str(user.id))

    return TokenResponse(
        access_token=access_token,
        token_type="bearer",
        user_id=str(user.id),
        email=user.email,
        display_name=user.display_name,
        license_tier=tier,
        expires_at=expires_at,
    )


@app.post("/api/auth/google-desktop", response_model=TokenResponse, dependencies=[Depends(require_website)])
@limiter.limit("120/minute")        # the website asks, for everybody: a first page load can take six
async def google_desktop_login(
    request: Request,
    db: Session = Depends(get_db)
):
    """
    Desktop Google OAuth login. Verifies the short-lived desktop token
    issued by the website OAuth callback, then issues a Railway JWT.
    """
    import aiohttp
    import os

    body = await request.json()
    token = body.get("token", "").strip()
    email = body.get("email", "").strip().lower()

    if not token or not email:
        raise HTTPException(status_code=400, detail="Missing token or email")

    website_url = os.environ.get("WEBSITE_URL", "https://finalpingapp.com")
    internal_secret = WEBHOOK_INTERNAL_SECRET

    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(
                f"{website_url}/api/auth/google/desktop-verify",
                json={"token": token, "email": email},
                headers={"x-internal-secret": internal_secret},
                timeout=aiohttp.ClientTimeout(total=10)
            ) as resp:
                if resp.status != 200:
                    raise HTTPException(status_code=401, detail="Invalid or expired OAuth token")
                verified = await resp.json()
    except aiohttp.ClientError:
        raise HTTPException(status_code=502, detail="Could not reach verification service.")

    if not verified.get("valid"):
        raise HTTPException(status_code=401, detail="Invalid or expired OAuth token")

    website_name = verified.get("name") or None

    user = db.query(User).filter(User.email == email).first()
    if not user:
        user = User(email=email, display_name=website_name)
        db.add(user)
        try:
            db.commit()
        except IntegrityError:      # another request of the same first page load got there first
            db.rollback()
            user = db.query(User).filter(User.email == email).first()
            if user is None:
                raise
        else:
            db.refresh(user)
            logger.info("Auto-created an account for a website sign-in")
    elif website_name and user.display_name != website_name:
        user.display_name = website_name
        db.commit()

    # Google sign-in has no password to verify, so ask the website directly.
    # Without this, signing in with Google never picked up a plan at all.
    await refresh_entitlement(db, user, await entitlement_without_holding_db(db, email))

    # In someone else's organization, it is that account's plan that counts. A
    # lapsed one is no reason to refuse the session: every route checks the plan
    # itself, and this person may be here to take an invite or leave.
    account = orgs.workspace(db, user).account
    license = live_license(db, account)
    tier = license.tier if license else "free"
    expires_at = license.expires_at if license else None

    access_token = create_access_token(str(user.id))
    return TokenResponse(
        access_token=access_token,
        token_type="bearer",
        user_id=str(user.id),
        email=user.email,
        display_name=user.display_name,
        license_tier=tier,
        expires_at=expires_at,
    )


@app.post("/api/ground/ingest")
async def ground_ingest(
    request: Request,
    current_user: User = Depends(get_ground_user),
    db: Session = Depends(get_db)
):
    """
    Receives alert data from a user's local FinalPing Ground Station.
    Processes the alert through their configured notification integrations
    and logs it — exactly like the cloud tracker does.
    """
    from models import NotificationLog, Integration, AlertSetting

    # Check ground station access
    if not gs_allowed(current_user, db):
        raise HTTPException(status_code=403, detail="ground_station_not_enabled")

    body = await request.json()
    alert_type = body.get("type")
    tail = body.get("tail", "Unknown")
    distance = body.get("distance", 0)
    altitude = body.get("altitude", 0)
    eta = body.get("eta", 0)
    speed = body.get("speed", 0)

    if not alert_type:
        raise HTTPException(status_code=400, detail="Missing alert type")

    allowed_channels = send_channels_for_tier(get_user_tier(current_user, db))
    integrations = [
        i for i in db.query(Integration).filter(
            Integration.user_id == current_user.id,
            Integration.enabled == True
        ).all()
        if i.type in allowed_channels
    ]

    tier = get_user_tier(current_user, db)
    people = orgs.load_people(db, current_user.id, tier)
    proved = phone_verify.shared_numbers(db, current_user.id)
    if not integrations and not people.members:
        return {"message": "No integrations configured", "alerts_sent": 0}

    # Per-event routing: skip the integrations switched off for this alert type.
    routing = read_optional_column(db, current_user, "routing")
    off_for_all = switched_off(integrations, routing, alert_type)
    integrations = routed_integrations(integrations, routing, alert_type)

    alert_settings = {
        s.alert_type: s.message_template
        for s in db.query(AlertSetting).filter(AlertSetting.user_id == current_user.id).all()
    }

    default_templates = {
        "landing": "🛬 **{tail} has landed** — Ground station confirmed touchdown",
        "takeoff": "🛫 **{tail} is airborne** — Departed at {speed}kts",
        "10nm":    "✈️ **{tail} - 10nm out** ETA ~{eta}min, Alt {altitude}ft MSL",
        "5nm":     "⚠️ **{tail} - 5nm out** ETA ~{eta}min, Alt {altitude}ft MSL",
        "2nm":     "🔴 **{tail} - 2nm out** ETA ~{eta}min, Alt {altitude}ft MSL",
    }
    template = alert_settings.get(alert_type, default_templates.get(alert_type, "✈️ **{tail}** — {type} alert"))
    airport_cfg = db.query(AirportConfig).filter(AirportConfig.user_id == current_user.id).first()
    airport_code = airport_cfg.airport_code if airport_cfg else ""
    tail_number = tail
    try:
        message = template.format(
            tail=tail, tail_number=tail_number,
            distance=f"{float(distance):.1f}",
            altitude=f"{float(altitude):.0f}", eta=eta,
            speed=f"{float(speed):.0f}", type=alert_type,
            time=datetime.utcnow().strftime('%H:%M'),
            airport=airport_code,
        )
    except Exception:
        message = f"✈️ {tail} — {alert_type} (Ground Station)"

    alerts_sent = 0
    for integration in integrations:
        try:
            capped = integration.type == "sms" and sms_over_limit(db, current_user.id, tier=tier)
            unverified = phone_verify.blocks(integration, proved)
            success = False if capped or unverified else await tracker.send_via_integration(integration, message)
            log_entry = NotificationLog(
                user_id=current_user.id,
                aircraft_tail=tail,
                alert_type=alert_type,
                message=message,
                integration_type=integration.type,
                status="unverified" if unverified else "limit" if capped else ("sent" if success else "failed"),
                sent_at=datetime.utcnow(),
            )
            db.add(log_entry)
            if success:
                alerts_sent += 1
        except Exception as e:
            logger.error("Ground ingest send error: %s", e)
    if not off_for_all:
        alerts_sent += await tracker.send_to_members(db, current_user.id, tier, people, tail, alert_type, message,
                                                     [i for i in integrations if not phone_verify.blocks(i, proved)])

    db.commit()

    _gs.ground_last_seen[str(current_user.id)] = datetime.utcnow()

    return {
        "message": f"Alert processed — {alerts_sent} notifications sent",
        "alert_type": alert_type,
        "tail": tail,
        "alerts_sent": alerts_sent,
    }


@app.post("/api/ground/validate")
async def ground_validate(
    current_user: User = Depends(get_ground_user),
    db: Session = Depends(get_db)
):
    """
    Called by FinalPing Ground Station on startup.
    Returns whether this account has ground station access enabled.
    """
    return {
        "enabled": True,
        # Whether the account has a plan. Without one the receiver still runs
        # and feeds; it is just not given any aircraft to listen for.
        "plan": gs_allowed(current_user, db),
        "email": current_user.email,
        "message": "Ground station access confirmed",
    }


@app.get("/api/ground/config")
async def ground_config(
    current_user: User = Depends(get_ground_user),
    db: Session = Depends(get_db)
):
    """
    Returns the user's location and tracked aircraft for the ground station.
    Called on startup so credentials + config are never baked into the script.
    """
    from models import AirportConfig, Aircraft

    airport = db.query(AirportConfig).filter(AirportConfig.user_id == current_user.id).first()
    if not airport:
        raise HTTPException(
            status_code=404,
            detail="No location configured. Set up your airport location in the FinalPing app first."
        )

    # Without a plan nothing is tracked, so the receiver is given no aircraft
    # and sends no positions.
    aircraft = db.query(Aircraft).filter(
        Aircraft.user_id == current_user.id,
        Aircraft.active == True
    ).order_by(Aircraft.created_at, Aircraft.id).all() if gs_allowed(current_user, db) else []
    cap = tracked_aircraft_limit(get_user_tier(current_user, db))
    if cap is not None:
        aircraft = aircraft[:cap]

    return {
        "lat": float(airport.latitude),
        "lon": float(airport.longitude),
        "elevation_ft": airport.elevation_ft_msl,
        "aircraft": [
            {"tail": a.tail_number, "icao24": a.icao24 or ""}
            for a in aircraft
        ],
    }


@app.post("/api/ground/heartbeat")
async def ground_heartbeat(request: Request, current_user: User = Depends(get_ground_user), db: Session = Depends(get_db)):
    """Called by the ground station every minute to signal it is online.

    Agents from 3.7 on also report a few stats in the body. Older agents send
    an empty body, which leaves whatever is stored untouched.

    Agents from 3.9 on say whether adsb.lol can see their feed. Each heartbeat
    that says yes counts a minute towards the free plan for feeding, provided
    the receiver also says which machine it is (4.0 on) and that machine is
    not already earning for another account.
    """
    now = datetime.utcnow()
    _gs.ground_last_seen[str(current_user.id)] = now
    current_user.gs_last_heartbeat = now
    db.commit()

    # Stats are saved separately, after the heartbeat itself is safely
    # recorded, so nothing about them can make a station look offline.
    try:
        stats = clean_gs_stats(await request.json())
    except Exception:
        stats = None
    if stats is not None:
        try:
            current_user.gs_stats = stats
            db.commit()
        except Exception as e:
            db.rollback()
            logger.warning("Could not store ground station stats: %s", e)

    # Feeding minutes, and the plan they earn. Also after the heartbeat is
    # recorded, and never able to fail it.
    if stats is not None and stats.get("feeding") is True:
        try:
            if claim_devices(db, current_user, stats.get("hw"), stats.get("feed_id"), stats.get("hw_model"), now):
                feed = record_feed_minute(read_optional_column(db, current_user, "gs_feed"), now)
                current_user.gs_feed = feed
                db.commit()
                if sync_feeder_license(db, current_user, feed, now):
                    await tracker.update_user_aircraft(str(current_user.id), db)
        except Exception as e:
            db.rollback()
            logger.warning("Could not record feeding for %s: %s", current_user.id, e)
    return {"ok": True}


@app.get("/api/ground/status")
async def ground_status(current_user: User = Depends(get_ground_user), db: Session = Depends(get_db)):
    """Returns whether this user's ground station is currently online.

    Every account can ask, with or without a plan: a receiver that feeds is
    how an account without one gets one, and the page has to show its progress.
    """
    # The in-memory map is the fast path, but it lives in this process and is
    # empty after every redeploy, crash or container move — which made a
    # perfectly healthy ground station report Offline until its next heartbeat,
    # indistinguishable from unplugged hardware. The same heartbeat already
    # writes gs_last_heartbeat, which survives restarts, so trust whichever of
    # the two is newer.
    mem_seen = _gs.ground_last_seen.get(str(current_user.id))
    db_seen = getattr(current_user, 'gs_last_heartbeat', None)
    last_seen = max([t for t in (mem_seen, db_seen) if t is not None], default=None)
    age = (datetime.utcnow() - last_seen).total_seconds() if last_seen else None
    online = age is not None and age < _gs.GROUND_STATION_TIMEOUT_SECONDS
    return {
        "online": online,
        "last_seen": last_seen.isoformat() if last_seen else None,
        # Lets the app say "last seen 3 days ago" rather than a bare Offline,
        # which is the difference between "it just restarted" and "this has
        # been dead for a week and nobody noticed".
        "last_seen_seconds": int(age) if age is not None else None,
        # Only the last four characters: the key itself is sent by
        # /api/ground/key when the person asks to see or copy it.
        "gs_key_hint": _key_hint(getattr(current_user, 'gs_device_key', None)),
        # Reported by agents 3.7+ with each heartbeat; None for older agents.
        # The receiver's ids stay on the server: the page has no use for them.
        "stats": _shown_stats(read_optional_column(db, current_user, "gs_stats")),
        # Where the account stands on the free plan for feeding adsb.lol.
        "feeder": _feeder_status(db, current_user),
    }


def _shown_stats(stats):
    if not isinstance(stats, dict):
        return stats
    return {k: v for k, v in stats.items() if k not in ("hw", "feed_id")}


def _feeder_status(db, user) -> dict:
    now = datetime.utcnow()
    out = feeder_summary(read_optional_column(db, user, "gs_feed"), now)
    lic = live_license(db, user)
    # "feeder": the plan is the free one. "paid": a paid plan, which wins.
    out["plan"] = "feeder" if is_feeder_license(lic) else ("paid" if lic is not None else "none")
    # The receiver last heard from: its model, and whether it can earn for
    # this account (False when it is already earning for another).
    out["device"] = device_status(db, user, read_optional_column(db, user, "gs_stats"), now)
    return out


@app.post("/api/ground/range")
async def ground_range_post(
    request: Request,
    current_user: User = Depends(get_ground_user),
    db: Session = Depends(get_db),
):
    """Receives SDR reception range data (36 buckets, one per 10-degree bearing)."""
    body = await request.json()
    range_nm = body.get("range_nm", [])
    if not isinstance(range_nm, list) or len(range_nm) != 36:
        raise HTTPException(status_code=400, detail="range_nm must be a list of 36 floats")
    updated_at = datetime.utcnow()

    # The receiver reports where it actually is. Range is measured from the
    # antenna, not from the airport being watched, and those are routinely
    # different places.
    try:
        r_lat = body.get("receiver_lat")
        r_lon = body.get("receiver_lon")
        if r_lat is not None and r_lon is not None:
            r_lat, r_lon = float(r_lat), float(r_lon)
            if -90 <= r_lat <= 90 and -180 <= r_lon <= 180:
                if current_user.gs_lat != r_lat or current_user.gs_lon != r_lon:
                    current_user.gs_lat = r_lat
                    current_user.gs_lon = r_lon
                    db.commit()
    except (TypeError, ValueError):
        pass

    _gs.ground_range[str(current_user.id)] = {
        "range_nm": range_nm,
        "updated_at": updated_at.isoformat(),
        "receiver_lat": current_user.gs_lat,
        "receiver_lon": current_user.gs_lon,
    }
    try:
        airport_cfg = db.query(AirportConfig).filter(AirportConfig.user_id == current_user.id).first()
        if airport_cfg:
            airport_cfg.sdr_range_nm = range_nm
            airport_cfg.sdr_range_updated_at = updated_at
            db.commit()
    except Exception as e:
        logger.warning("Failed to persist range to DB: %s", e)
        db.rollback()
    return {"ok": True}


def _key_hint(key):
    """The last four characters of a device key, so a person can tell which key
    a receiver has without the key itself going over the wire."""
    return key[-4:] if key else None


def _new_device_key(db: Session) -> str:
    """A fresh device key no other account has."""
    while True:
        key = secrets.token_hex(32)
        if not db.query(User).filter(User.gs_device_key == key).first():
            return key


@app.get("/api/ground/key")
@limiter.limit("30/minute")
async def ground_key(
    request: Request,
    reveal: bool = False,
    current_user: User = Depends(get_admin_user),
    db: Session = Depends(get_db),
):
    """The account's Ground Station device key, treated like an API key.

    Any signed-in account gets one, with or without a plan: someone setting up
    a receiver to feed needs the key before they have a plan. The key is made
    the first time it is asked for. Without ?reveal=1 only its last four
    characters are returned, so the page can show which key it is without
    the key being sent.

    Website sessions only (get_current_user): a device key cannot read or
    replace itself.
    """
    if not current_user.gs_device_key:
        current_user.gs_device_key = _new_device_key(db)
        db.commit()
    key = current_user.gs_device_key
    return {
        "hint": _key_hint(key),
        "key": key if reveal else None,
        "ground_station_enabled": gs_allowed(current_user, db),
    }


@app.post("/api/ground/key/rotate")
@limiter.limit("5/minute")
async def ground_key_rotate(
    request: Request,
    current_user: User = Depends(get_admin_user),
    db: Session = Depends(get_db),
):
    """Replace the device key, for when the old one may have been seen.

    The old key stops working at once: any receiver still using it is refused
    until it is given the new one. Returns the new key, revealed, so the page
    can show it for copying.
    """
    current_user.gs_device_key = _new_device_key(db)
    db.commit()
    key = current_user.gs_device_key
    return {
        "hint": _key_hint(key),
        "key": key,
        "ground_station_enabled": gs_allowed(current_user, db),
    }


@app.get("/api/ground/range")
async def ground_range_get(
    current_user: User = Depends(get_ground_user),
    db: Session = Depends(get_db),
):
    """Returns the latest SDR reception range polygon for this user."""
    data = _gs.ground_range.get(str(current_user.id))
    if not data:
        # Fall back to DB (survives backend restarts)
        airport_cfg = db.query(AirportConfig).filter(AirportConfig.user_id == current_user.id).first()
        if airport_cfg and airport_cfg.sdr_range_nm:
            data = {
                "range_nm": airport_cfg.sdr_range_nm,
                "updated_at": airport_cfg.sdr_range_updated_at.isoformat() if airport_cfg.sdr_range_updated_at else None,
            }
            _gs.ground_range[str(current_user.id)] = data
    if not data:
        return {"range_nm": None, "updated_at": None,
                "receiver_lat": current_user.gs_lat, "receiver_lon": current_user.gs_lon}
    # Answer with the live receiver position even for a cached polygon, so the
    # app never draws the outline around the wrong point.
    data = dict(data)
    data["receiver_lat"] = current_user.gs_lat
    data["receiver_lon"] = current_user.gs_lon
    return data


@app.post("/api/ground/positions")
async def ground_positions_post(
    request: Request,
    current_user: User = Depends(get_ground_user),
    db: Session = Depends(get_db),
):
    """Receives live aircraft positions from the ground station for the live map."""
    if not gs_allowed(current_user, db):
        # Nothing is tracked without a plan. Answered as a success so a
        # receiver whose plan has just lapsed does not log an error a second.
        return {"ok": True}
    body = await request.json()
    positions = body.get("positions", {})
    if isinstance(positions, dict):
        positions = _gs.clean_positions(positions)
        now = datetime.utcnow()
        _gs.ground_positions[str(current_user.id)] = positions
        _gs.ground_positions_at[str(current_user.id)] = now
        _gs.remember_fixes(str(current_user.id), positions, now)
        # The flight so far, for the Live Map's trail: tracked aircraft only.
        mine = tracker.user_trackers.get(str(current_user.id))
        tracked = getattr(mine, "aircraft_to_track", {})
        airspace = (getattr(mine, "config", None) or {}).get("airspace")
        for icao, fix in positions.items():
            if isinstance(fix, dict) and isinstance(icao, str) and (icao in tracked or icao.lower() in tracked):
                heard_at = _gs.fix_time(fix, now)
                flight_trails.record(
                    str(current_user.id), icao, fix.get("lat"), fix.get("lon"), fix.get("on_ground"),
                    heard_at,
                )
                try:
                    alt, speed, track, grounded = flight_replay.receiver_fix(fix, airspace)
                except Exception as e:
                    logger.warning("Receiver position not recorded: %s", type(e).__name__)
                    continue
                flight_history.record(
                    str(current_user.id), icao, tracked.get(icao) or tracked.get(icao.lower()), heard_at,
                    fix.get("lat"), fix.get("lon"), alt, speed, track, grounded, "receiver")
    return {"ok": True}


@app.post("/api/ground/census")
@limiter.limit("60/hour")
async def ground_census(
    request: Request,
    current_user: User = Depends(get_ground_user),
    db: Session = Depends(get_db),
):
    """Every aircraft the receiver heard in the last few minutes and how its
    decoder labelled it (receiver 4.2+). Kept whatever the plan: it is a
    record of local traffic, not tracking. See heard.py."""
    import heard
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Expected JSON")
    report = body.get("aircraft") if isinstance(body, dict) else None
    if not isinstance(report, dict):
        raise HTTPException(status_code=400, detail="Expected an aircraft object")
    return {"ok": True, "aircraft": heard.record(db, str(current_user.id), report)}


@app.post("/api/ground/claim")
@limiter.limit("10/minute")
async def ground_claim(request: Request):
    """Retired. Kits used to call this on first boot with the buyer's email
    and were given the account's device key, which meant anyone who knew an
    email could get that key. A receiver is now set up with the key itself:
    the install command on the Ground Station page."""
    raise HTTPException(
        status_code=410,
        detail="This setup method has been retired. Use the install command on finalpingapp.com/app/ground-station",
    )


@app.post("/api/admin/grant-ground-station")
async def grant_ground_station(
    request: Request,
    db: Session = Depends(get_db)
):
    """Admin endpoint to manually grant ground station access to a user"""
    secret = request.headers.get("x-internal-secret")
    if not _valid_internal_secret(secret):
        raise HTTPException(status_code=403, detail="Forbidden")

    body = await request.json()
    email = body.get("email", "").lower().strip()
    enabled = body.get("enabled", True)

    user = db.query(User).filter(User.email == email).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    user.ground_station_enabled = enabled

    # Generate a permanent device key when enabling GS for the first time
    if enabled and not user.gs_device_key:
        import secrets
        user.gs_device_key = secrets.token_hex(32)

    db.commit()

    return {
        "email": email,
        "ground_station_enabled": enabled,
        "gs_device_key": user.gs_device_key if enabled else None,
        "message": f"Ground station {'enabled' if enabled else 'disabled'} for {email}",
    }


@app.post("/api/activate", response_model=TokenResponse, dependencies=[Depends(require_website)])
@limiter.limit("10/minute")
async def activate_license(
    request: Request,
    activation: LicenseActivation,
    db: Session = Depends(get_db)
):
    """
    Activate a license key.
    - First activation starts the 30-day timer.
    - Subsequent activations (same key) just log in if not expired.
    """
    # Normalize email to lowercase to prevent duplicate accounts
    activation.email = activation.email.lower().strip()

    # Find license
    license = db.query(License).filter(
        License.license_key == activation.license_key
    ).first()
    
    if not license:
        raise HTTPException(status_code=404, detail="Invalid license key")

    # Enforce key prefix matches license tier
    key_upper = activation.license_key.upper()
    is_team_key = key_upper.startswith("FPT-")
    is_team_tier = license.tier.startswith("team-")
    if is_team_key and not is_team_tier:
        raise HTTPException(status_code=400, detail="This is a Teams license key. Please use FinalPing for Teams.")
    if not is_team_key and is_team_tier and (key_upper.startswith("FP-") or not key_upper[0].isalpha()):
        raise HTTPException(status_code=400, detail="This is a personal license key. Please use the personal FinalPing app.")

    # Check if expired
    if license.status == "expired":
        raise HTTPException(status_code=403, detail="License has expired")
    
    if license.expires_at and license.expires_at + LICENSE_GRACE_PERIOD < datetime.utcnow():
        license.status = "expired"
        db.commit()
        raise HTTPException(status_code=403, detail="License has expired")
    
    # If this is the first activation, start the 30-day timer
    if not license.activated_at:
        license.activated_at = datetime.utcnow()
        license.expires_at = datetime.utcnow() + timedelta(days=LICENSE_DURATION_DAYS)
        license.status = "active"
        license.activations_used += 1
        db.commit()
        db.refresh(license)

        # Unpause the Stripe subscription and use its current_period_end as
        # the authoritative expiry date. We fetch raw JSON via httpx to avoid
        # stripe-python SDK attribute issues with newer API versions.
        if license.stripe_subscription_id:
            try:
                import stripe as stripe_lib
                stripe_key = os.getenv("STRIPE_SECRET_KEY")
                if stripe_key:
                    stripe_lib.api_key = stripe_key
                    # Unpause via SDK
                    stripe_lib.Subscription.modify(
                        license.stripe_subscription_id,
                        pause_collection="",
                    )
                    # Fetch raw subscription JSON using a stable API version
                    async with httpx.AsyncClient() as client:
                        r = await client.get(
                            f"https://api.stripe.com/v1/subscriptions/{license.stripe_subscription_id}",
                            headers={
                                "Authorization": f"Bearer {stripe_key}",
                                "Stripe-Version": "2023-10-16",
                            },
                        )
                        sub_data = r.json()
                    logger.debug("Stripe sub keys: %s", list(sub_data.keys()))
                    period_end = sub_data.get("current_period_end")
                    logger.debug("Stripe raw period_end: %s", period_end)
                    if period_end and period_end > datetime.utcnow().timestamp():
                        license.expires_at = datetime.utcfromtimestamp(period_end)
                        db.commit()
                        db.refresh(license)
                        logger.info("expires_at set to %s from Stripe", license.expires_at)
                    else:
                        logger.warning("Stripe period_end unusable (%s), keeping +30 days fallback", period_end)
            except Exception as e:
                logger.error("Stripe error during activation: %s", e)
    elif not license.expires_at:
        # Already activated but expires_at is missing — always set to at least now+30d
        from_activated = license.activated_at + timedelta(days=LICENSE_DURATION_DAYS)
        license.expires_at = max(from_activated, datetime.utcnow() + timedelta(days=LICENSE_DURATION_DAYS))
        license.status = "active"
        db.commit()
        db.refresh(license)
    elif license.status != "active":
        # Was provisioned but not yet marked active — also renew if expiry is stale
        if license.expires_at < datetime.utcnow() + timedelta(days=1):
            license.expires_at = datetime.utcnow() + timedelta(days=LICENSE_DURATION_DAYS)
        license.status = "active"
        db.commit()
    
    # Check activation limit (for re-activations on different devices)
    if license.activations_max != -1:  # -1 = unlimited
        if license.activations_used > license.activations_max:
            raise HTTPException(
                status_code=403,
                detail=f"Maximum activations ({license.activations_max}) reached"
            )
    
    # Always sync license status to website DB (non-critical, fire-and-forget)
    await sync_license_to_website(license.license_key, license.activated_at, license.expires_at, tier=license.tier, email=activation.email)

    # Find or create user
    user = db.query(User).filter(User.email == activation.email).first()

    if not user:
        user = User(
            email=activation.email,
            license_id=license.id,
            created_at=datetime.utcnow()
        )
        db.add(user)
        db.commit()
        db.refresh(user)
    elif license.tier.startswith("team-"):
        # For team licenses: only set license_id if user has no existing personal license.
        # Team access is managed via TeamMember — we don't want to overwrite a personal
        # license with the team license, as that would corrupt the personal app's tier display.
        existing_license = db.query(License).filter(License.id == user.license_id).first() if user.license_id else None
        if not existing_license or existing_license.tier.startswith("team-"):
            # No personal license (or already has a team license) — safe to link team license
            if user.license_id != license.id:
                user.license_id = license.id
                db.commit()
                db.refresh(user)
        # If user has a personal license, leave user.license_id alone — team access via TeamMember
    elif user.license_id != license.id:
        user.license_id = license.id
        db.commit()
        db.refresh(user)
    
    # For team tiers: create or join the team linked to this license
    if license.tier.startswith("team-"):
        team = db.query(Team).filter(Team.license_id == license.id).first()
        if not team:
            team = Team(license_id=license.id)
            db.add(team)
            db.commit()
            db.refresh(team)
            db.add(TeamMember(team_id=team.id, user_id=user.id, role="owner"))
            db.commit()
        else:
            existing = db.query(TeamMember).filter(
                TeamMember.team_id == team.id,
                TeamMember.user_id == user.id
            ).first()
            if not existing:
                db.add(TeamMember(team_id=team.id, user_id=user.id, role="member"))
                db.commit()

    # Auto-enable Ground Station for Pro license holders
    if license.tier == "pro":
        if not getattr(user, 'ground_station_enabled', False):
            user.ground_station_enabled = True
        if not user.gs_device_key:
            import secrets
            user.gs_device_key = secrets.token_hex(32)
        db.commit()

    # Create access token
    access_token = create_access_token(str(user.id))

    return TokenResponse(
        access_token=access_token,
        token_type="bearer",
        user_id=str(user.id),
        email=user.email,
        license_tier=license.tier,
        expires_at=license.expires_at
    )


@app.get("/api/user/me", response_model=UserResponse)
async def get_current_user_info(
    current_user: User = Depends(get_current_user),
    person: User = Depends(get_person),
    db: Session = Depends(get_db)
):
    """Who is signed in, and the plan of the account they work in."""
    from sqlalchemy import desc

    # Refresh the entitlement from the website before reporting a tier. Without
    # this, a plan change only took effect at the next password login: someone
    # who upgraded, cancelled or signed in with Google kept seeing whatever was
    # last written to their row. A failed lookup returns None and changes
    # nothing, so a website blip never revokes anyone.
    await refresh_entitlement(db, current_user, await entitlement_without_holding_db(db, current_user.email))

    # Find the most recently activated personal (non-team) license for this user.
    # Team licenses are excluded here — team access is via TeamMember, and the personal
    # app should display the user's personal tier, not the team tier.
    from sqlalchemy import desc

    user_license_ids = [u.license_id for u in db.query(User).filter(
        User.email == current_user.email
    ).all() if u.license_id]

    # Prefer personal (non-team) licenses
    license = db.query(License).filter(
        License.id.in_(user_license_ids),
        License.status == "active",
        License.activated_at.isnot(None),
        ~License.tier.startswith("team-")
    ).order_by(desc(License.activated_at)).first()

    # Fallback: directly linked license (could be team tier)
    if not license and current_user.license_id:
        license = db.query(License).filter(
            License.id == current_user.license_id
        ).first()

    # If the only license we found is a team license, report the tier as "starter"
    # so the personal app renders correct personal-tier limits. No licence at
    # all is "free": the app then asks the account to start a trial or subscribe.
    display_tier = "free"
    if license:
        if license.tier.startswith("team-"):
            display_tier = "starter"
        else:
            display_tier = license.tier

    # Team membership info — independent of personal license
    team_membership = db.query(TeamMember).filter(TeamMember.user_id == current_user.id).first()
    has_team = team_membership is not None
    team_id = None
    team_name = None
    team_role = None
    team_license_valid = False
    if team_membership:
        team_obj = db.query(Team).filter(Team.id == team_membership.team_id).first()
        if team_obj:
            team_id = str(team_obj.id)
            team_name = team_obj.name
            team_role = team_membership.role
            if display_tier == "owner":
                # Matches the bypass in _get_user_team, so the app is not told
                # the license is invalid while every endpoint still answers.
                team_license_valid = True
            elif team_obj.license_id:
                tl = db.query(License).filter(License.id == team_obj.license_id).first()
                if tl and (not tl.expires_at or tl.expires_at + LICENSE_GRACE_PERIOD > datetime.utcnow()):
                    team_license_valid = True

    ws = orgs.workspace(db, person)

    return UserResponse(
        id=str(person.id),
        email=person.email,
        display_name=person.display_name,
        org_name=orgs.org_name(ws.org, ws.account),
        org_role=ws.role,
        license_tier=display_tier,
        plan_source="feeder" if is_feeder_license(license) else None,
        activated_at=license.activated_at if license else None,
        # The free plan for feeding has no end date to show: it runs while
        # the receiver keeps feeding.
        expires_at=license.expires_at if license and not license.tier.startswith("team-") and not is_feeder_license(license) else None,
        created_at=person.created_at,
        has_team=has_team,
        team_id=team_id,
        team_name=team_name,
        team_role=team_role,
        team_license_valid=team_license_valid,
    )


# ============================================================================
# LICENSE PROVISIONING (called by website Stripe webhook)
# ============================================================================

@app.post("/api/licenses/provision")
async def provision_license(
    data: LicenseProvision,
    request: Request,
    db: Session = Depends(get_db)
):
    """
    Called by the website's Stripe webhook to create a license in the backend
    database and start the buyer's plan. Safe to repeat (billing.py).
    """
    # Verify internal secret
    secret = request.headers.get("X-Webhook-Secret")
    if not _valid_internal_secret(secret):
        raise HTTPException(status_code=403, detail="Unauthorized")

    # Check if license already exists
    existing = db.query(License).filter(License.license_key == data.license_key).first()
    forget_entitlement(billing.clean_email(data.email))
    if existing:
        await plan_changed(db, billing.start_again(db, existing, data.email, data.stripe_subscription_id))
        return {"message": "License already exists", "license_key": data.license_key}

    # Determine max activations based on tier
    tier_limits = {
        "starter": 100,
        "premium": 100,
        "pro": -1,
        "org": -1,
        "team-starter": 100,
        "team-premium": 100,
        "team-pro": -1,
        "owner": -1,
    }

    # There is nothing to activate: the plan runs from the moment it is bought.
    license = License(
        license_key=data.license_key,
        tier=data.tier,
        status="active",
        activations_max=tier_limits.get(data.tier, 100),
        activations_used=0,
        stripe_subscription_id=data.stripe_subscription_id,
        created_at=datetime.utcnow(),
        activated_at=datetime.utcnow(),
        # expires_at stays empty until Stripe gives a date: the first renewal, or a cancellation.
    )
    db.add(license)
    db.flush()

    # Attach it to the buyer straight away, using the email the webhook already
    # sends: buy, sign in, done.
    linked_email = billing.clean_email(data.email)
    await plan_changed(db, billing.start(db, license, linked_email))
    logger.info("License provisioned: %s", data.license_key)

    return {
        "message": "License provisioned successfully",
        "license_key": data.license_key,
        "tier": data.tier,
        "linked_to": linked_email or None,
    }


@app.post("/api/licenses/renew")
async def renew_license(
    request: Request,
    db: Session = Depends(get_db)
):
    """
    Called by the website's Stripe webhook when a subscription renews.
    Updates expires_at on the existing active license.
    """
    secret = request.headers.get("X-Webhook-Secret")
    if not _valid_internal_secret(secret):
        raise HTTPException(status_code=403, detail="Unauthorized")

    body = await request.json()
    license_key = body.get("license_key")
    expires_at_str = body.get("expires_at")

    if not license_key or not expires_at_str:
        raise HTTPException(status_code=400, detail="Missing license_key or expires_at")

    license = db.query(License).filter(License.license_key == license_key).first()
    if not license:
        raise HTTPException(status_code=404, detail="License not found")

    new_expires_at = datetime.fromisoformat(expires_at_str.replace("Z", "+00:00")).replace(tzinfo=None)
    for u in db.query(User).filter(User.license_id == license.id).all():
        forget_entitlement(u.email)

    if license.status == billing.ENDED:
        logger.warning("Renewal ignored, the subscription has ended: %s", license_key)
        return {"message": "Renewal ignored (ended)", "license_key": license_key}

    # Out-of-order webhook protection — never shorten an existing expiry
    if license.expires_at and new_expires_at <= license.expires_at:
        logger.warning("Renewal ignored (out-of-order): %s new=%s existing=%s", license_key, new_expires_at, license.expires_at)
        return {"message": "Renewal ignored (out-of-order)", "license_key": license_key}

    await plan_changed(db, billing.paid_through(db, license, new_expires_at))

    logger.info("License renewed: %s until %s", license_key, expires_at_str)
    return {"message": "License renewed", "license_key": license_key, "expires_at": expires_at_str}


# ============================================================================
# AIRCRAFT MANAGEMENT
# ============================================================================

@app.get("/api/aircraft", response_model=List[AircraftResponse])
async def get_aircraft(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Get all aircraft for current user"""
    aircraft = db.query(Aircraft).filter(
        Aircraft.user_id == current_user.id,
        Aircraft.active == True
    ).order_by(Aircraft.created_at, Aircraft.id).all()
    # On the feeder plan, aircraft beyond its cap stay listed but are paused.
    cap = tracked_aircraft_limit(get_user_tier(current_user, db))

    # 1090 or 978: never allowed to break the list.
    try:
        import heard
        links = heard.links_for(db, [a.icao24 for a in aircraft])
    except Exception as e:
        print(f"Aircraft links not read: {type(e).__name__}: {e}")
        db.rollback()
        links = {}

    return [
        AircraftResponse(
            id=str(a.id),
            tail_number=a.tail_number,
            icao24=a.icao24,
            friendly_name=a.friendly_name,
            aircraft_type=a.aircraft_type,
            alert_distances=a.alert_distances,
            paint_color=a.paint_color,
            link=links.get((a.icao24 or "").lower()),
            paused=cap is not None and i >= cap,
            active=a.active,
            created_at=a.created_at
        )
        for i, a in enumerate(aircraft)
    ]


@app.post("/api/aircraft", response_model=AircraftResponse)
async def add_aircraft(
    aircraft_data: AircraftCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Add new aircraft to track"""
    tier = get_user_tier(current_user, db)
    limit = get_tier_limit(tier, "aircraft")
    if limit is not None:
        count = db.query(Aircraft).filter(Aircraft.user_id == current_user.id, Aircraft.active == True).count()
        if count >= limit:
            if tier == "feeder":
                raise plan_refusal(tier, f"The free feeder plan covers {limit} aircraft. Remove one to add another, or upgrade to the paid plan for 15.")
            raise plan_refusal(tier, f"Your plan covers up to {limit} aircraft. Remove one to add another.")

    existing = db.query(Aircraft).filter(
        Aircraft.user_id == current_user.id,
        Aircraft.tail_number == aircraft_data.tail_number,
        Aircraft.active == True
    ).first()

    if existing:
        raise HTTPException(status_code=400, detail="Aircraft already exists")

    aircraft = Aircraft(
        user_id=current_user.id,
        tail_number=aircraft_data.tail_number,
        icao24=aircraft_data.icao24,
        friendly_name=aircraft_data.friendly_name,
        aircraft_type=aircraft_data.aircraft_type,
        alert_distances=aircraft_data.alert_distances,
        paint_color=aircraft_data.paint_color or None,
        active=True,
        created_at=datetime.utcnow()
    )

    db.add(aircraft)
    db.commit()
    db.refresh(aircraft)

    await tracker.update_user_aircraft(str(current_user.id), db)

    return AircraftResponse(
        id=str(aircraft.id),
        tail_number=aircraft.tail_number,
        icao24=aircraft.icao24,
        friendly_name=aircraft.friendly_name,
        aircraft_type=aircraft.aircraft_type,
        alert_distances=aircraft.alert_distances,
        paint_color=aircraft.paint_color,
        active=aircraft.active,
        created_at=aircraft.created_at
    )


@app.put("/api/aircraft/{aircraft_id}", response_model=AircraftResponse)
async def update_aircraft(
    aircraft_id: str,
    aircraft_data: AircraftUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Update an existing aircraft"""
    aircraft = db.query(Aircraft).filter(
        Aircraft.id == aircraft_id,
        Aircraft.user_id == current_user.id,
        Aircraft.active == True
    ).first()

    if not aircraft:
        raise HTTPException(status_code=404, detail="Aircraft not found")

    if aircraft_data.tail_number is not None:
        aircraft.tail_number = aircraft_data.tail_number
    if aircraft_data.icao24 is not None:
        aircraft.icao24 = aircraft_data.icao24
    if aircraft_data.friendly_name is not None:
        aircraft.friendly_name = aircraft_data.friendly_name
    if aircraft_data.aircraft_type is not None:
        aircraft.aircraft_type = aircraft_data.aircraft_type
    if aircraft_data.alert_distances is not None:
        aircraft.alert_distances = aircraft_data.alert_distances
    if aircraft_data.paint_color is not None:
        aircraft.paint_color = aircraft_data.paint_color or None

    db.commit()
    db.refresh(aircraft)

    # A new colour alone changes nothing the tracker watches.
    if set(aircraft_data.model_dump(exclude_unset=True)) - {"paint_color"}:
        await tracker.update_user_aircraft(str(current_user.id), db)

    return AircraftResponse(
        id=str(aircraft.id),
        tail_number=aircraft.tail_number,
        icao24=aircraft.icao24,
        friendly_name=aircraft.friendly_name,
        aircraft_type=aircraft.aircraft_type,
        alert_distances=aircraft.alert_distances,
        paint_color=aircraft.paint_color,
        active=aircraft.active,
        created_at=aircraft.created_at
    )


@app.delete("/api/aircraft/{aircraft_id}")
async def delete_aircraft(
    aircraft_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Delete aircraft"""
    aircraft = db.query(Aircraft).filter(
        Aircraft.id == aircraft_id,
        Aircraft.user_id == current_user.id
    ).first()
    
    if not aircraft:
        raise HTTPException(status_code=404, detail="Aircraft not found")
    
    flights.forget_aircraft(db, aircraft.id)
    db.delete(aircraft)
    db.commit()
    
    await tracker.update_user_aircraft(str(current_user.id), db)
    
    return {"message": "Aircraft deleted"}


@app.get("/api/aircraft/trail")
async def get_aircraft_trail(
    tail: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Where one of the account's aircraft has flown on its current flight,
    oldest position first: points are [latitude, longitude, unix seconds].
    Empty when it has not been heard on this flight (or since a restart)."""
    row = db.query(Aircraft).filter(
        Aircraft.user_id == current_user.id,
        Aircraft.tail_number == tail.strip().upper(),
    ).first()
    if not row:
        raise HTTPException(status_code=404, detail="Aircraft not found")
    trail = flight_trails.get(str(current_user.id), row.icao24 or "") if row.icao24 else None
    points = trail["points"] if trail else []
    filled = False
    if len(points) > 1:
        # Away from the receiver we only have a position every poll (30 s, about
        # a mile at pattern speed), which draws turns as corners. FlyItalyADSB's
        # track has one every few seconds: fill it in between, as replay does.
        start = datetime.utcfromtimestamp(points[0][2])
        end = datetime.utcfromtimestamp(points[-1][2])
        days = sorted({start.strftime("%Y-%m-%d"), end.strftime("%Y-%m-%d")})
        traces = [t for t in [await _flyitaly_trace(row.icao24.lower(), d, max_age_s=60, timeout_s=4.0) for d in days] if t]
        if traces:
            as_history = [[p[2], p[0], p[1]] for p in points]
            merged = flight_history.fill_from_history(as_history, traces, pad_s=0.0)
            filled = len(merged) > len(as_history)
            points = [[round(p[1], 5), round(p[2], 5), int(p[0])] for p in merged]
    return {
        "tail": row.tail_number,
        "started_at": trail["started_at"].isoformat() if trail else None,
        "points": points,
        "filled_from_history": filled,
    }


# ============================================================================
# FLIGHT REPLAY: recorded flights of the last 48 hours (flight_history.py)
# ============================================================================

_history_cache: dict = {}          # (icao24, "YYYY-MM-DD") -> (fetched_at, trace or None)


async def _flyitaly_trace(icao24: str, day: str, max_age_s: float = 300.0, timeout_s: float = 10.0):
    """FlyItalyADSB's track for one aircraft and UTC day, cached `max_age_s`
    (5 minutes for replay, 1 for the live line; a day that has ended for an
    hour, until it is evicted). The cache is shared, so everyone watching one
    aircraft costs one request. None when there is no key, no track, the
    request fails, or FlyItalyADSB has asked us to wait (429)."""
    import asyncio
    import tracker as _tr
    if not _tr.FLYITALY_API_KEY:
        return None
    key = (icao24, day)
    hit = _history_cache.get(key)
    now = datetime.utcnow()
    ended = day < (now - timedelta(hours=1)).strftime("%Y-%m-%d")
    if hit and (ended or (now - hit[0]).total_seconds() < max_age_s):
        return hit[1]
    if asyncio.get_running_loop().time() < getattr(tracker, "_flyitaly_pause_until", 0.0):
        return hit[1] if hit else None
    trace = None
    try:
        async with httpx.AsyncClient(timeout=timeout_s) as client:
            r = await client.get(f"https://api.flyitalyadsb.com/v2/history/{icao24}/{day}",
                                 headers={"X-Api-Key": _tr.FLYITALY_API_KEY})
        if r.status_code == 200:
            trace = r.json()
    except Exception as e:
        logger.warning("FlyItalyADSB history %s %s failed: %s", icao24, day, type(e).__name__)
    if len(_history_cache) > 500:
        _history_cache.clear()
    _history_cache[key] = (now, trace)
    return trace


def _replay_home(current_user, db) -> Optional[dict]:
    """{lat, lon, elevation_ft} of the account's field, the elevation the
    alerts use. None without one."""
    import airports
    import tracker as _tr
    cfg = db.query(AirportConfig).filter(AirportConfig.user_id == current_user.id).first()
    try:
        lat, lon = float(cfg.latitude), float(cfg.longitude)
    except (AttributeError, TypeError, ValueError):
        return None
    elevation = _tr._field_elevation({
        "airport": airports.at_field(lat, lon, cfg.airport_code),
        "field_elevation_ft_msl": cfg.elevation_ft_msl, "center_lat": lat, "center_lon": lon})
    return {"lat": lat, "lon": lon, "elevation_ft": elevation or None}


def _flight_summary(r, points: list, uncorrected: list) -> dict:
    """One flight in numbers, from its points as flight_replay.prepare()
    leaves them. `alt_corrected`: altitudes are above sea level throughout;
    if false, some are as the transponder sent them."""
    epoch = datetime(1970, 1, 1)
    start = epoch + timedelta(seconds=points[0][0]) if points else r.started_at
    end = epoch + timedelta(seconds=points[-1][0]) if points else r.last_at
    return {
        "id": r.id, "tail": r.tail, "icao24": r.icao24,
        "started_at": start.isoformat(), "last_at": end.isoformat(),
        "in_progress": not r.ended,
        "minutes": round((end - start).total_seconds() / 60),
        "max_alt_ft": flight_replay.highest_ft(points),
        "alt_corrected": not uncorrected,
        "points": len(points),
    }


_summaries: dict = {}              # flight id -> (points and field it was made from, summary); ended flights only


@app.get("/api/aircraft/flights")
async def list_recorded_flights(
    tail: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """One aircraft's recorded flights of the last 48 hours, newest first."""
    from models import FlightHistory
    row = db.query(Aircraft).filter(
        Aircraft.user_id == current_user.id,
        Aircraft.tail_number == tail.strip().upper(),
    ).first()
    if not row:
        raise HTTPException(status_code=404, detail="Aircraft not found")
    if not row.icao24:
        return {"tail": row.tail_number, "keep_hours": flight_history.KEEP_HOURS, "flights": []}
    since = datetime.utcnow() - timedelta(hours=flight_history.KEEP_HOURS)
    rows = (db.query(FlightHistory)
            .filter(FlightHistory.owner == str(current_user.id),
                    FlightHistory.icao24 == row.icao24.lower(),
                    FlightHistory.last_at >= since)
            .order_by(FlightHistory.started_at.desc()).limit(50).all())
    home = _replay_home(current_user, db)
    known, todo = {}, []
    for r in rows:
        made_from, summary = _summaries.get(r.id, (None, None))
        if made_from == (r.n_points, r.last_at, home):
            known[r.id] = summary
        else:
            todo.append((r, (r.n_points, r.last_at, home), list(r.points or [])))
    if todo:
        air = await pressure_history.around(db, [pts for _, _, pts in todo], home and (home["lat"], home["lon"]))
        if len(_summaries) > 5000:
            _summaries.clear()
        for r, made_from, pts in todo:
            known[r.id] = _flight_summary(r, *flight_replay.prepare(pts, air, home))
            if r.ended and known[r.id]["alt_corrected"]:
                _summaries[r.id] = (made_from, known[r.id])
    return {"tail": row.tail_number, "keep_hours": flight_history.KEEP_HOURS,
            "flights": [known[r.id] for r in rows]}


@app.get("/api/aircraft/flights/{flight_id}")
async def get_recorded_flight(
    flight_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """One recorded flight, every point, for replay: our own positions with
    FlyItalyADSB's track filled in between, and the alerts sent during it.
    Altitudes are above sea level, except in the `uncorrected` stretches
    [[from, to]], where the air pressure is not known (flight_replay.py)."""
    from models import FlightHistory, NotificationLog
    r = db.get(FlightHistory, flight_id)
    if r is None or r.owner != str(current_user.id):
        raise HTTPException(status_code=404, detail="Flight not found")
    points = list(r.points or [])
    days = sorted({r.started_at.strftime("%Y-%m-%d"), r.last_at.strftime("%Y-%m-%d")})
    traces = [t for t in [await _flyitaly_trace(r.icao24, d) for d in days] if t]
    if traces:
        points = flight_history.fill_from_history(
            points, traces, apart_s=3.0, lag_s=flight_history.clock_lag_s(points, traces))
    home = _replay_home(current_user, db)
    air = await pressure_history.around(db, [points], home and (home["lat"], home["lon"]))
    points, uncorrected = flight_replay.prepare(points, air, home)

    logs = (db.query(NotificationLog)
            .filter(NotificationLog.user_id == current_user.id,
                    NotificationLog.aircraft_tail == r.tail,
                    NotificationLog.sent_at >= r.started_at - timedelta(minutes=2),
                    NotificationLog.sent_at <= r.last_at + timedelta(minutes=2))
            .order_by(NotificationLog.sent_at).all())
    alerts, seen = [], {}
    for n in logs:
        # One alert fans out to every channel: one entry per alert.
        before, seen[n.alert_type] = seen.get(n.alert_type), n.sent_at
        if before is not None and n.sent_at - before < timedelta(seconds=60):
            continue
        alerts.append({"type": n.alert_type, "at": n.sent_at.isoformat()})
    return dict(_flight_summary(r, points, uncorrected), points=points, alerts=alerts,
                uncorrected=uncorrected, field_elevation_ft=home and home["elevation_ft"],
                filled_from_history=any(p[7] == "h" for p in points))


@app.get("/api/aircraft/live", response_model=List[LiveAircraftResponse])
async def get_live_aircraft(
    current_user: User = Depends(get_current_user)
):
    """Get real-time aircraft data for current user"""
    aircraft_data = await tracker.get_live_aircraft(str(current_user.id))
    return aircraft_data


# ============================================================================
# ALERT SETTINGS
# ============================================================================

@app.get("/api/settings/alerts", response_model=List[AlertSettingResponse])
async def get_alert_settings(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Get all alert settings"""
    settings = db.query(AlertSetting).filter(
        AlertSetting.user_id == current_user.id
    ).all()
    
    return [
        AlertSettingResponse(
            id=str(s.id),
            alert_type=s.alert_type,
            enabled=s.enabled,
            message_template=s.message_template,
            created_at=s.created_at
        )
        for s in settings
    ]


@app.post("/api/settings/alerts", response_model=AlertSettingResponse)
async def create_alert_setting(
    setting_data: AlertSettingCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Create or update alert setting"""
    existing = db.query(AlertSetting).filter(
        AlertSetting.user_id == current_user.id,
        AlertSetting.alert_type == setting_data.alert_type
    ).first()
    
    if existing:
        existing.enabled = setting_data.enabled
        existing.message_template = setting_data.message_template
        db.commit()
        db.refresh(existing)
        setting = existing
    else:
        setting = AlertSetting(
            user_id=current_user.id,
            alert_type=setting_data.alert_type,
            enabled=setting_data.enabled,
            message_template=setting_data.message_template,
            created_at=datetime.utcnow()
        )
        db.add(setting)
        db.commit()
        db.refresh(setting)
    
    return AlertSettingResponse(
        id=str(setting.id),
        alert_type=setting.alert_type,
        enabled=setting.enabled,
        message_template=setting.message_template,
        created_at=setting.created_at
    )

class RoutingUpdate(BaseModel):
    routing: dict


@app.get("/api/settings/routing")
async def get_routing(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Per-event channel routing: integrations switched OFF per alert type."""
    return {"routing": read_optional_column(db, current_user, "routing") or {}}


@app.put("/api/settings/routing")
async def update_routing(
    body: RoutingUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Replace the caller's routing. Unknown alert types and integration ids
    that are not the caller's own are dropped."""
    own_ids = [str(i.id) for i in db.query(Integration).filter(Integration.user_id == current_user.id).all()]
    cleaned = clean_routing(body.routing, own_ids)
    current_user.routing = cleaned or None
    db.commit()
    return {"routing": cleaned}


# ============================================================================
# AIRPORT CONFIGURATION
# ============================================================================

@app.get("/api/airport/config")
async def get_airport_config(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Get airport configuration for current user"""
    config = db.query(AirportConfig).filter(
        AirportConfig.user_id == current_user.id
    ).first()
    
    if not config:
        raise HTTPException(status_code=404, detail="No airport configuration found")

    return {
        # Several accepted runway headings (web app); None when only the single
        # approach_runway_heading below is in use.
        "approach_runway_headings": read_optional_column(db, config, "approach_runway_headings"),
        # Landing/takeoff alerts at other airports too.
        "away_field_alerts": bool(read_optional_column(db, config, "away_field_alerts")),
        "away_airports": clean_idents(read_optional_column(db, config, "away_airports")),
        # The zone quiet_hours_start and _end are written in, and the airport's.
        "quiet_hours_timezone": quiet_hours.zone_of(
            read_optional_column(db, config, "timezone"), config.latitude, config.longitude),
        "airport_timezone": quiet_hours.airport_zone(config.latitude, config.longitude),
        "id": str(config.id),
        "airport_code": config.airport_code,
        "airport_name": config.airport_name,
        "latitude": config.latitude,
        "longitude": config.longitude,
        "elevation_ft_msl": config.elevation_ft_msl,
        "radius_nm": config.radius_nm,
        "floor_ft_agl": config.floor_ft_agl,
        "ceiling_ft_agl": config.ceiling_ft_agl,
        "query_radius_nm": config.query_radius_nm,
        "detection_radius_nm": config.query_radius_nm,
        "polling_interval_seconds": config.radius_nm or "10",
        "alert_distances_nm": config.alert_distances_nm,
        "runway_info": config.runway_info,
        # The strips that decide which runway an alert names, for the Live Map.
        "runway_corridors": runways.outlines(runways.of_field(
            (at_field(config.latitude, config.longitude, config.airport_code) or {}).get("ident"), config.runway_info)),
        "approach_corridor_enabled": config.approach_corridor_enabled,
        "approach_runway_heading": config.approach_runway_heading,
        "quiet_hours_enabled": config.quiet_hours_enabled,
        "quiet_hours_start": config.quiet_hours_start,
        "quiet_hours_end": config.quiet_hours_end,
        "quiet_now": tracker.quiet_now(str(current_user.id)),
        "created_at": config.created_at,
        "updated_at": config.updated_at
    }


@app.post("/api/airport/config")
async def save_airport_config(
    config_data: dict,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Create or update airport configuration"""
    # Enforce approach zone limit
    if "alert_distances_nm" in config_data:
        tier = get_user_tier(current_user, db)
        zone_limit = get_tier_limit(tier, "zones")
        if zone_limit is not None and len(config_data["alert_distances_nm"]) > zone_limit:
            raise plan_refusal(tier, f"Your plan covers up to {zone_limit} alert distances.")

    # Auto-lookup elevation from coordinates if not provided
    lat = config_data.get("latitude")
    lon = config_data.get("longitude")
    elevation = config_data.get("elevation_ft_msl")

    if lat and lon and (not elevation or elevation == 0):
        try:
            import httpx
            resp = httpx.get(f"https://api.open-meteo.com/v1/elevation?latitude={lat}&longitude={lon}", timeout=5)
            if resp.status_code == 200:
                elev_meters = resp.json().get("elevation", [0])[0]
                elevation = int(elev_meters * 3.28084)  # convert meters to feet
                logger.info("Auto-detected elevation: %dft MSL for %s,%s", elevation, lat, lon)
        except Exception as e:
            logger.warning("Failed to auto-detect elevation: %s", e)
            elevation = config_data.get("elevation_ft_msl", 0)

    config = db.query(AirportConfig).filter(
        AirportConfig.user_id == current_user.id
    ).first()

    # Read this before changing anything. On a database without the column the
    # read rolls the session back, which would silently discard every change
    # already made to `config` below.
    _current_headings = read_optional_column(db, config, "approach_runway_headings")
    _current_away = read_optional_column(db, config, "away_field_alerts")
    _current_away_airports = clean_idents(read_optional_column(db, config, "away_airports"))
    _current_zone = read_optional_column(db, config, "timezone")

    if config:
        quiet_hours.keep_zone(config, _current_zone, config_data)      # before anything below changes
        if "away_airports" in config_data and clean_idents(config_data["away_airports"]) != _current_away_airports:
            config.away_airports = clean_idents(config_data["away_airports"])
        if "away_field_alerts" in config_data and bool(config_data["away_field_alerts"]) != bool(_current_away):
            config.away_field_alerts = bool(config_data["away_field_alerts"])
        config.airport_code = config_data.get("airport_code", config.airport_code)
        config.latitude = str(config_data.get("latitude", config.latitude))
        config.longitude = str(config_data.get("longitude", config.longitude))
        if elevation:
            config.elevation_ft_msl = elevation
        config.query_radius_nm = str(config_data.get("detection_radius_nm", config.query_radius_nm))
        config.radius_nm = str(config_data.get("polling_interval_seconds", config.radius_nm))
        config.quiet_hours_enabled = config_data.get("quiet_hours_enabled", config.quiet_hours_enabled)
        config.quiet_hours_start = config_data.get("quiet_hours_start", config.quiet_hours_start)
        config.quiet_hours_end = config_data.get("quiet_hours_end", config.quiet_hours_end)
        if "alert_distances_nm" in config_data:
            config.alert_distances_nm = [str(d) for d in config_data["alert_distances_nm"]]
        if "runway_info" in config_data:
            config.runway_info = config_data["runway_info"]
        if "approach_corridor_enabled" in config_data:
            config.approach_corridor_enabled = config_data["approach_corridor_enabled"]
        if "approach_runway_heading" in config_data:
            config.approach_runway_heading = config_data["approach_runway_heading"]
        # Only written when it actually changes, so a save from the desktop app
        # (which never sends the list) touches this column only to clear a list
        # the web app set.
        if "approach_runway_headings" in config_data or "approach_runway_heading" in config_data:
            _new_headings = reconcile_headings(config_data, _current_headings)
            if _new_headings != _current_headings:
                config.approach_runway_headings = _new_headings
        config.airport_name = config_data.get("airport_name", config.airport_name)
        config.updated_at = datetime.utcnow()
    else:
        config = AirportConfig(
            user_id=current_user.id,
            airport_code=config_data.get("airport_code", "KDTO"),
            airport_name=config_data.get("airport_name", ""),
            latitude=str(config_data.get("latitude", "33.2001")),
            longitude=str(config_data.get("longitude", "-97.1998")),
            elevation_ft_msl=elevation or config_data.get("elevation_ft_msl", 0),
            query_radius_nm=str(config_data.get("detection_radius_nm", "100.0")),
            radius_nm=str(config_data.get("polling_interval_seconds", "10")),
            alert_distances_nm=[str(d) for d in config_data.get("alert_distances_nm", [10.0, 5.0, 2.0])],
            runway_info=config_data.get("runway_info", []),
            approach_corridor_enabled=config_data.get("approach_corridor_enabled", False),
            approach_runway_heading=config_data.get("approach_runway_heading"),
            quiet_hours_enabled=config_data.get("quiet_hours_enabled", False),
            quiet_hours_start=config_data.get("quiet_hours_start", "23:00"),
            quiet_hours_end=config_data.get("quiet_hours_end", "06:00"),
            created_at=datetime.utcnow(),
            updated_at=datetime.utcnow()
        )
        db.add(config)
        # Set only when there is a list, so creating a config never writes the
        # column otherwise.
        _new_headings = clean_headings(config_data.get("approach_runway_headings"))
        if _new_headings:
            config.approach_runway_headings = _new_headings
        if quiet_hours.known(config_data.get("quiet_hours_timezone")) and "quiet_hours_start" in config_data:
            config.timezone = config_data["quiet_hours_timezone"]
        if config_data.get("away_field_alerts"):
            config.away_field_alerts = True
        if clean_idents(config_data.get("away_airports")):
            config.away_airports = clean_idents(config_data.get("away_airports"))

    db.commit()
    db.refresh(config)

    # Clean up orphaned alert settings for distances that were removed
    if "alert_distances_nm" in config_data:
        try:
            valid_types = {f"{int(float(d))}nm" if float(d) == int(float(d)) else f"{float(d)}nm"
                          for d in config_data["alert_distances_nm"]}
            valid_types.add("landing")  # never delete landing alerts
            # Takeoff was missing here, so a custom takeoff message was deleted
            # every time the rings were saved.
            valid_types.add("takeoff")
            valid_types.add("emergency")
            # Rings one aircraft has of its own are still in use.
            for (own,) in db.query(Aircraft.alert_distances).filter(Aircraft.user_id == current_user.id).all():
                valid_types |= ring_types(own)
            # A removed ring takes its switches with it: added again later, it
            # starts on in every channel like any new one.
            _routing = read_optional_column(db, current_user, "routing") or {}
            _in_use = valid_types | {k for k in _routing if not k.endswith("nm")}
            _pruned = prune_routing(_routing, valid_alert_types=_in_use)
            if _pruned != _routing:
                current_user.routing = _pruned or None
            existing_settings = db.query(AlertSetting).filter(
                AlertSetting.user_id == current_user.id
            ).all()
            for setting in existing_settings:
                if setting.alert_type not in valid_types:
                    db.delete(setting)
            db.commit()
        except Exception as e:
            logger.warning("Failed to clean up orphaned alert settings: %s", e)

    # Reload the user's tracker so it picks up new distances immediately
    try:
        await tracker.update_user_aircraft(str(current_user.id), db)
    except Exception as e:
        logger.error("Failed to reload tracker after config update: %s", e)

    return {"message": "Configuration saved successfully", "id": str(config.id)}


@app.delete("/api/airport/config")
async def delete_airport_config(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Delete airport configuration for current user"""
    config = db.query(AirportConfig).filter(
        AirportConfig.user_id == current_user.id
    ).first()

    if not config:
        raise HTTPException(status_code=404, detail="No airport configuration found")

    db.delete(config)
    db.commit()
    return {"message": "Airport configuration deleted"}

# ============================================================================
# INTEGRATIONS (Discord, Slack, etc.)
# ============================================================================

def _number_verified(integration, proved: set) -> Optional[bool]:
    """For a text channel, whether its number was proved. None for the others."""
    return not phone_verify.blocks(integration, proved) if integration.type in phone_verify.TEXT_CHANNELS else None


@app.get("/api/integrations", response_model=List[IntegrationResponse])
async def get_integrations(
    current_user: User = Depends(get_current_user),
    person: User = Depends(get_person),
    db: Session = Depends(get_db)
):
    """Get all integrations. A plain member of an organization sees which
    channels there are, not the webhook addresses and numbers behind them."""
    hidden = orgs.workspace(db, person).role == "member"
    integrations = db.query(Integration).filter(
        Integration.user_id == current_user.id
    ).all()
    proved = phone_verify.shared_numbers(db, current_user.id)

    return [
        IntegrationResponse(
            id=str(i.id),
            type=i.type,
            config={} if hidden else i.config,
            enabled=i.enabled,
            created_at=i.created_at,
            verified=_number_verified(i, proved)
        )
        for i in integrations
    ]


@app.get("/api/integrations/sms-usage")
async def get_sms_usage(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Text messages sent this calendar month (UTC) against the monthly limit."""
    now = datetime.utcnow()
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    resets = (month_start + timedelta(days=32)).replace(day=1)
    return {
        "sent": sms_sent_this_month(db, current_user.id, now),
        "limit": sms_limit(get_user_tier(current_user, db)),
        "resets_at": resets.isoformat(),
    }


@app.post("/api/integrations", response_model=IntegrationResponse)
async def create_integration(
    integration_data: IntegrationCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Create or update integration"""
    existing = db.query(Integration).filter(
        Integration.user_id == current_user.id,
        Integration.type == integration_data.type
    ).first()

    if not existing:
        tier = get_user_tier(current_user, db)
        allowed_channels = TIER_LIMITS.get(tier, TIER_LIMITS["starter"])["channels"]
        if integration_data.type not in allowed_channels:
            if tier == "feeder":
                raise plan_refusal(tier, "The free feeder plan sends alerts to Discord, email and Slack. Upgrade to the paid plan for every channel.")
            raise plan_refusal(tier, f"Your plan does not include {integration_data.type} notifications.")
        limit = get_tier_limit(tier, "integrations")
        if limit is not None:
            count = db.query(Integration).filter(Integration.user_id == current_user.id).count()
            if count >= limit:
                raise plan_refusal(tier, f"Your plan covers up to {limit} integrations.")

    if existing:
        existing.config = integration_data.config
        existing.enabled = integration_data.enabled
        db.commit()
        db.refresh(existing)
        integration = existing
    else:
        integration = Integration(
            user_id=current_user.id,
            type=integration_data.type,
            config=integration_data.config,
            enabled=integration_data.enabled,
            created_at=datetime.utcnow()
        )
        db.add(integration)
        db.commit()
        db.refresh(integration)
    
    return IntegrationResponse(
        id=str(integration.id),
        type=integration.type,
        config=integration.config,
        enabled=integration.enabled,
        created_at=integration.created_at,
        verified=_number_verified(integration, phone_verify.shared_numbers(db, current_user.id))
    )


def _needs_texts(db, account) -> None:
    """No codes on a plan that has no texts to send afterwards."""
    tier = get_user_tier(account, db)
    if "sms" not in send_channels_for_tier(tier):
        raise plan_refusal(tier, "Your plan does not include text messages.")


async def _connect_texts(phone: str, account, db):
    """The account's shared text channel now goes to this number."""
    await create_integration(IntegrationCreate(type="sms", config={"to_phone": phone_verify.normal(phone)}), account, db)


@app.post("/api/integrations/phone/code")
async def send_channel_code(body: dict, current_user: User = Depends(get_current_user),
                            person: User = Depends(get_person), db: Session = Depends(get_db)):
    """Text a code to the number the shared text channel should go to. The
    channel changes only once the code comes back. `verified`: none was
    needed, and it goes there now."""
    _needs_texts(db, current_user)
    try:
        done = await phone_verify.send_code(db, person.id, current_user.id, body.get("phone"), shared=True)
    except phone_verify.PhoneError as e:
        raise _org_error(e)
    if done:
        await _connect_texts(body.get("phone"), current_user, db)
    return {"verified": done, "resend_in": phone_verify.RESEND_SECONDS}


@app.post("/api/integrations/phone/verify")
async def verify_channel_phone(body: dict, current_user: User = Depends(get_current_user),
                               person: User = Depends(get_person), db: Session = Depends(get_db)):
    _needs_texts(db, current_user)
    try:
        phone = phone_verify.check_code(db, person.id, current_user.id, body.get("phone"), body.get("code"), shared=True)
    except phone_verify.PhoneError as e:
        raise _org_error(e)
    await _connect_texts(phone, current_user, db)
    return {"verified": True}


@app.post("/api/integrations/{integration_id}/test")
@limiter.limit("5/minute")
async def test_integration(
    integration_id: str,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Test an integration (send test notification)"""
    integration = db.query(Integration).filter(
        Integration.id == integration_id,
        Integration.user_id == current_user.id
    ).first()
    
    if not integration:
        raise HTTPException(status_code=404, detail="Integration not found")
    if phone_verify.blocks(integration, phone_verify.shared_numbers(db, current_user.id)):
        raise HTTPException(status_code=409, detail=phone_verify.NOT_VERIFIED)

    success = await tracker.send_test_notification(integration)
    
    if success:
        return {"message": "Test notification sent successfully"}
    else:
        raise HTTPException(status_code=500, detail="Failed to send test notification")


@app.delete("/api/integrations/{integration_id}")
async def delete_integration(
    integration_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Delete an integration"""
    integration = db.query(Integration).filter(
        Integration.id == integration_id,
        Integration.user_id == current_user.id
    ).first()
    if not integration:
        raise HTTPException(status_code=404, detail="Integration not found")
    # Take the integration out of the per-event routing as well.
    _routing = read_optional_column(db, current_user, "routing")
    db.delete(integration)
    if _routing:
        _pruned = prune_routing(_routing, remove_integration_id=integration_id)
        if _pruned != _routing:
            current_user.routing = _pruned or None
    db.commit()
    return {"message": "Integration deleted"}


@app.put("/api/integrations/{integration_id}", response_model=IntegrationResponse)
async def update_integration(
    integration_id: str,
    integration_data: dict,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Update an integration"""
    integration = db.query(Integration).filter(
        Integration.id == integration_id,
        Integration.user_id == current_user.id
    ).first()
    if not integration:
        raise HTTPException(status_code=404, detail="Integration not found")
    config = integration_data.get("config", integration.config)
    if not isinstance(config, dict):
        raise HTTPException(status_code=400, detail="config must be an object")
    integration.config = config
    integration.enabled = integration_data.get("enabled", integration.enabled)
    db.commit()
    db.refresh(integration)
    return IntegrationResponse(
        id=str(integration.id),
        type=integration.type,
        config=integration.config,
        enabled=integration.enabled,
        created_at=integration.created_at,
        verified=_number_verified(integration, phone_verify.shared_numbers(db, current_user.id))
    )


# ============================================================================
# ORGANIZATION: the people who share this account (orgs.py)
# ============================================================================

def _org_error(e: "orgs.OrgError") -> HTTPException:
    return HTTPException(status_code=e.status, detail=e.detail)


def _org_admin(db, person):
    ws = orgs.workspace(db, person)
    if ws.role == "member":
        raise HTTPException(status_code=403, detail=ADMINS_ONLY)
    return ws


def _invite_json(i) -> dict:
    return {"id": str(i.id), "email": i.email, "role": i.role,
            "sent_at": i.sent_at.isoformat(), "expires_at": i.expires_at.isoformat()}


@app.get("/api/org")
async def get_org(person: User = Depends(get_person), db: Session = Depends(get_db)):
    """The organization this person works in and who is in it."""
    ws = orgs.workspace(db, person)
    org = ws.org or orgs.ensure_org(db, ws.account)
    invites = orgs.pending_invites(db, org) if ws.role != "member" else []
    now = datetime.utcnow()
    hours = schedule.load(db, org, now)
    people = [(m, u, schedule.status(hours, m.id, now)) for m, u in orgs.members_of(db, org)]
    proved = phone_verify.own_numbers(db, [u.id for _, u, _ in people])
    return {
        "name": orgs.org_name(org, ws.account),
        "named": bool(org.name),
        "has_schedule": schedule.has_any(db, org, hours),
        "timezone": hours.zone,
        "role": ws.role,
        "member_limit": member_limit(get_user_tier(ws.account, db)),
        "duty_only": bool(org.duty_only),
        "members": [
            {
                "id": str(m.id),
                "name": orgs.person_name(u),
                "email": u.email,
                "role": m.role,
                "you": u.id == person.id,
                # Which of their own alerts are on, not where they go.
                "email_on": m.email_on and not m.muted,
                "sms_on": m.sms_on and not m.muted and (str(u.id), m.alert_phone) in proved,
                "joined_at": m.joined_at.isoformat() if m.joined_at else None,
                "on_duty_until": working.until.isoformat() if working.on else None,
                "working": working.json(),
            }
            for m, u, working in people
        ],
        "invites": [_invite_json(i) for i in invites],
    }


@app.put("/api/org")
async def change_org(body: dict, person: User = Depends(get_person), db: Session = Depends(get_db)):
    """Rename it, or choose whether people's own alerts go only to whoever is
    on duty. Changes only what `body` mentions."""
    ws = _org_admin(db, person)
    org = orgs.ensure_org(db, ws.account)
    if "name" in body:
        try:
            name = orgs.clean_name(body.get("name"))
        except orgs.OrgError as e:
            raise _org_error(e)
        if name != org.name:
            org.name = name
            activity.record(db, org.id, "renamed", person, about=orgs.org_name(org, ws.account))
    if "duty_only" in body:
        org.duty_only = body["duty_only"] is True
    db.commit()
    return {"name": orgs.org_name(org, ws.account), "duty_only": bool(org.duty_only)}


def _switch_duty(db, org, person, member, on: bool, now: datetime = None):
    """orgs.set_duty, noted in the organization's activity if it changed anything."""
    now = now or datetime.utcnow()
    was = schedule.status(schedule.load(db, org, now), member.id, now).on
    working = orgs.set_duty(db, org, member, on, now)
    if working.on != was:
        activity.note(db, org.id, "duty_on" if working.on else "duty_off", person)
    return working


@app.put("/api/org/my-duty")
async def set_my_duty(body: dict, person: User = Depends(get_person), db: Session = Depends(get_db)):
    """Go on or off duty. On duty ends by itself: with the shift they are in,
    or after orgs.DUTY_HOURS."""
    ws, member = _own_membership(db, person)
    working = _switch_duty(db, orgs.org_of(db, ws.account), person, member, body.get("on") is True)
    return {"on_duty_until": working.until.isoformat() if working.on else None, "working": working.json()}


@app.get("/api/org/shifts")
async def get_shifts(start: str, end: str, person: User = Depends(get_person), db: Session = Depends(get_db)):
    """The schedule: everybody's shifts from one date to another."""
    ws = orgs.workspace(db, person)
    org = ws.org or orgs.ensure_org(db, ws.account)
    try:
        first, last = schedule.read_date(start), schedule.read_date(end)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if not 0 <= (last - first).days <= schedule.MAX_DAYS_SHOWN:
        raise HTTPException(status_code=400, detail="Ask for up to two months at a time.")
    hours = schedule.load(db, org, first=first, last=last)
    people = orgs.members_of(db, org)
    here = {str(m.id) for m, _ in people}
    return {
        "timezone": hours.zone,
        "today": hours.today.isoformat(),
        "start": first.isoformat(),
        "end": last.isoformat(),
        "can_edit": ws.role != "member",
        "members": [{"id": str(m.id), "name": orgs.person_name(u), "you": u.id == person.id} for m, u in people],
        "shifts": [s for s in schedule.calendar_json(hours, first, last) if s["member_id"] in here],
    }


def _schedule_to_change(db, person):
    """(org, today, {member id: (member, name)}) for an admin about to change
    the schedule, which stays theirs until the commit."""
    ws = _org_admin(db, person)
    org = ws.org or orgs.ensure_org(db, ws.account)
    schedule.lock(db, org)
    people = {str(m.id): (m, orgs.person_name(u)) for m, u in orgs.members_of(db, org)}
    return org, schedule.today(db, ws.account.id), people


def _shift_member(people: dict, member_id):
    found = people.get(member_id) if isinstance(member_id, str) else None
    if found is None:
        raise HTTPException(status_code=404, detail="They are no longer in your organization.")
    return found


def _shift_error(db, e: ValueError, name: str = "") -> HTTPException:
    """Undo what was tried and say why. A clash starts with who it is about."""
    db.rollback()
    text = str(e)
    return HTTPException(status_code=400, detail=f"{name} {text}." if text.startswith("already works") else text)


def _shift_on(db, org, today, shift_id: str, on, scope):
    """(shift, date, whether later ones too) for a change to a shift already there."""
    if scope not in ("one", "later"):
        raise HTTPException(status_code=400, detail="Choose this date, or this and later.")
    try:
        day = schedule.in_reach(schedule.read_date(on), today)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    shift = schedule.find(db, org, shift_id, day)
    if shift is None:
        raise HTTPException(status_code=404, detail="That shift has already been changed or deleted. Reload the page.")
    return shift, day, scope == "later"


def _saved_schedule(db, org_id, person, names) -> dict:
    db.commit()
    for name in names:
        activity.note_schedule(db, org_id, person, name)
    return {"ok": True}


@app.post("/api/org/shifts")
async def add_shift(body: dict, person: User = Depends(get_person), db: Session = Depends(get_db)):
    """Give one or more people a shift, on one date or every week."""
    org, today, people = _schedule_to_change(db, person)
    wanted = body.get("member_ids")
    if not isinstance(wanted, list) or not wanted or len(wanted) > 200:
        raise HTTPException(status_code=400, detail="Choose who works this shift.")
    chosen = {m.id: (m, name) for m, name in (_shift_member(people, i) for i in wanted)}
    name = ""
    org_id = org.id
    try:
        new = schedule.read_shift(body, today)
        for member, name in chosen.values():
            schedule.add(db, member, new)
    except ValueError as e:
        raise _shift_error(db, e, name)
    return _saved_schedule(db, org_id, person, [n for _, n in chosen.values()])


@app.put("/api/org/shifts/{shift_id}")
async def change_shift(shift_id: str, body: dict, person: User = Depends(get_person), db: Session = Depends(get_db)):
    """Change a shift on the date `on`, or (scope "later") from then on."""
    org, today, people = _schedule_to_change(db, person)
    shift, on, later = _shift_on(db, org, today, shift_id, body.get("on"), body.get("scope"))
    before = people.get(str(shift.member_id))
    member, name = _shift_member(people, body.get("member_id"))
    org_id = org.id
    try:
        schedule.change(db, shift, on, later, member, schedule.read_shift(body, today))
    except ValueError as e:
        raise _shift_error(db, e, name)
    return _saved_schedule(db, org_id, person, dict.fromkeys([before[1], name] if before else [name]))


@app.delete("/api/org/shifts/{shift_id}")
async def delete_shift(shift_id: str, on: Optional[str] = None, scope: str = "one", person: User = Depends(get_person), db: Session = Depends(get_db)):
    """Take a shift off the date `on`, or (scope "later") off every date from then on."""
    org, today, people = _schedule_to_change(db, person)
    shift, day, later = _shift_on(db, org, today, shift_id, on, scope)
    who = people.get(str(shift.member_id))
    schedule.remove(db, shift, day, later)
    return _saved_schedule(db, org.id, person, [who[1]] if who else [])


@app.delete("/api/org/members/{member_id}/shifts")
async def clear_shifts(member_id: str, person: User = Depends(get_person), db: Session = Depends(get_db)):
    """Delete someone's whole schedule."""
    org, _, people = _schedule_to_change(db, person)
    member, name = _shift_member(people, member_id)
    schedule.clear(db, member)
    return _saved_schedule(db, org.id, person, [name])


flights_api.add_routes(app, get_person, get_db, limiter)


def _claim_json(c, aircraft, who, person) -> dict:
    return {"id": str(c.id), "aircraft_id": str(aircraft.id), "tail_number": aircraft.tail_number,
            "by": orgs.person_name(who), "yours": who.id == person.id,
            "claimed_at": c.claimed_at.isoformat(), "expires_at": c.expires_at.isoformat()}


@app.get("/api/org/claims")
async def get_claims(person: User = Depends(get_person), db: Session = Depends(get_db)):
    """Who has claimed which aircraft, for everyone in the organization.
    `people`: how many share the account, since claiming means nothing alone."""
    ws = orgs.workspace(db, person)
    return {"claims": [_claim_json(c, a, u, person) for c, a, u in orgs.live_claims(db, ws.account.id)],
            "people": len(orgs.members_of(db, ws.org)) if ws.org else 1}


@app.post("/api/org/claims")
async def claim_aircraft(body: dict, person: User = Depends(get_person), db: Session = Depends(get_db)):
    """Claim an aircraft: anyone in the organization, members too."""
    ws = orgs.workspace(db, person)
    try:
        c = orgs.claim(db, ws, aircraft_id=body.get("aircraft_id"))
    except orgs.OrgError as e:
        raise _org_error(e)
    aircraft = db.query(Aircraft).filter(Aircraft.id == c.aircraft_id).first()
    return _claim_json(c, aircraft, person, person)


@app.delete("/api/org/claims/{claim_id}")
async def release_claim(claim_id: str, person: User = Depends(get_person), db: Session = Depends(get_db)):
    try:
        orgs.release(db, orgs.workspace(db, person), claim_id)
    except orgs.OrgError as e:
        raise _org_error(e)
    return {"message": "Released"}


@app.get("/api/org/activity")
async def get_org_activity(limit: int = 30, before: Optional[str] = None,
                           person: User = Depends(get_person), db: Session = Depends(get_db)):
    """What people in the organization did, newest first. `before`: the time
    of the last one already shown, for the next page."""
    ws = orgs.workspace(db, person)
    if ws.org is None:
        return {"items": [], "more": False}
    try:
        until = datetime.fromisoformat(before) if before else None
        if until is not None and until.tzinfo is not None:
            until = until.astimezone(timezone.utc).replace(tzinfo=None)
    except (ValueError, OverflowError):
        raise HTTPException(status_code=400, detail="That isn't a time.")
    return activity.page(db, ws.org.id, person, ws.role != "member", limit, until)


@app.post("/api/org/invites")
async def invite_to_org(body: dict, person: User = Depends(get_person), db: Session = Depends(get_db)):
    """Make an invite. The website emails the link: `token` is in this answer
    and nowhere else."""
    ws = _org_admin(db, person)
    try:
        invite, token = orgs.create_invite(db, ws, body.get("email"), body.get("role") or "member")
    except orgs.OrgError as e:
        raise _org_error(e)
    return {**_invite_json(invite), "token": token,
            "org_name": orgs.org_name(orgs.org_of(db, ws.account), ws.account), "inviter": orgs.person_name(person)}


def _own_invite(db, ws, invite_id: str):
    org = orgs.org_of(db, ws.account)
    try:
        wanted = uuid.UUID(invite_id)
    except ValueError:
        wanted = None
    invite = next((i for i in orgs.pending_invites(db, org) if i.id == wanted), None) if org else None
    if invite is None:
        raise HTTPException(status_code=404, detail="That invite is no longer open.")
    if invite.role == "admin" and ws.role != "owner":
        raise HTTPException(status_code=403, detail="Only the owner can change an admin's invite.")
    return org, invite


@app.post("/api/org/invites/{invite_id}/resend")
async def resend_invite(invite_id: str, person: User = Depends(get_person), db: Session = Depends(get_db)):
    ws = _org_admin(db, person)
    org, invite = _own_invite(db, ws, invite_id)
    try:
        token = orgs.renew_invite(db, ws, invite)
    except orgs.OrgError as e:
        raise _org_error(e)
    return {**_invite_json(invite), "token": token, "org_name": orgs.org_name(org, ws.account), "inviter": orgs.person_name(person)}


@app.delete("/api/org/invites/{invite_id}")
async def cancel_invite(invite_id: str, person: User = Depends(get_person), db: Session = Depends(get_db)):
    _, invite = _own_invite(db, _org_admin(db, person), invite_id)
    db.delete(invite)
    db.commit()
    return {"message": "Invite cancelled"}


@app.get("/api/org/join")
async def look_at_invite(token: str, person: User = Depends(get_person), db: Session = Depends(get_db)):
    """What accepting this link would do, shown before it is accepted."""
    invite = orgs.find_invite(db, token)
    if invite is None:
        raise HTTPException(status_code=404, detail="This invite has expired or was already used. Ask for a new one.")
    org = db.query(orgs.Organization).filter(orgs.Organization.id == invite.org_id).first()
    account = db.query(User).filter(User.id == org.owner_user_id).first()
    own = orgs.workspace(db, person).role == "owner"
    return {
        "org_name": orgs.org_name(org, account),
        "role": invite.role,
        "problem": orgs.why_not_join(db, person, invite),
        # Their own account stays as it is, but out of sight while they are in.
        "own_aircraft": db.query(Aircraft).filter(Aircraft.user_id == person.id, Aircraft.active == True).count() if own else 0,
    }


@app.post("/api/org/join")
async def join_org(body: dict, person: User = Depends(get_person), db: Session = Depends(get_db)):
    invite = orgs.find_invite(db, body.get("token"))
    if invite is None:
        raise HTTPException(status_code=404, detail="This invite has expired or was already used. Ask for a new one.")
    try:
        org = orgs.accept_invite(db, person, invite)
    except orgs.OrgError as e:
        raise _org_error(e)
    account = db.query(User).filter(User.id == org.owner_user_id).first()
    return {"org_name": orgs.org_name(org, account)}


@app.post("/api/org/leave")
async def leave_org(person: User = Depends(get_person), db: Session = Depends(get_db)):
    ws = orgs.workspace(db, person)
    if ws.role == "owner":
        raise HTTPException(status_code=400, detail="You own this organization, so you can't leave it.")
    _, member = _own_membership(db, person)
    schedule.forget(db, ws.org.id, member.id)
    flights.forget_member(db, member, orgs.person_name(person))
    orgs.drop_claims(db, ws.account.id, person.id)
    phone_verify.forget_member(db, person.id)
    db.delete(member)
    activity.record(db, ws.org.id, "left", person)
    db.commit()
    return {"message": "You have left the organization"}


def _other_member(db, ws, member_id: str):
    org = orgs.org_of(db, ws.account)
    row = next((r for r in orgs.members_of(db, org) if str(r[0].id) == member_id), None) if org else None
    if row is None:
        raise HTTPException(status_code=404, detail="They are no longer in your organization.")
    if row[0].role == "owner":
        raise HTTPException(status_code=400, detail="The owner can't be changed or removed.")
    return row[0]


@app.put("/api/org/members/{member_id}")
async def change_member_role(member_id: str, body: dict, person: User = Depends(get_person), db: Session = Depends(get_db)):
    ws = _org_admin(db, person)
    if ws.role != "owner":
        raise HTTPException(status_code=403, detail="Only the owner can choose who is an admin.")
    member = _other_member(db, ws, member_id)
    if body.get("role") not in ("admin", "member"):
        raise HTTPException(status_code=400, detail="Choose member or admin.")
    if member.role != body["role"]:
        member.role = body["role"]
        them = db.query(User).filter(User.id == member.user_id).first()
        activity.record(db, member.org_id, "role_changed", person, about=f"{orgs.person_name(them)}: {member.role}")
    db.commit()
    return {"id": member_id, "role": member.role}


@app.delete("/api/org/members/{member_id}")
async def remove_member(member_id: str, person: User = Depends(get_person), db: Session = Depends(get_db)):
    ws = _org_admin(db, person)
    member = _other_member(db, ws, member_id)
    if member.role == "admin" and ws.role != "owner":
        raise HTTPException(status_code=403, detail="Only the owner can remove an admin.")
    them = db.query(User).filter(User.id == member.user_id).first()
    activity.record(db, member.org_id, "removed", person, about=orgs.person_name(them))
    schedule.forget(db, member.org_id, member.id)
    flights.forget_member(db, member, orgs.person_name(them))
    orgs.drop_claims(db, ws.account.id, member.user_id)
    phone_verify.forget_member(db, member.user_id)
    db.delete(member)
    db.commit()
    return {"message": "Removed"}


def _own_membership(db, person):
    ws = orgs.workspace(db, person)
    org = ws.org or orgs.ensure_org(db, ws.account)
    member = db.query(orgs.OrgMember).filter(orgs.OrgMember.org_id == org.id, orgs.OrgMember.user_id == person.id).first()
    return ws, member


def _my_alerts_json(db, ws, member) -> dict:
    tier = get_user_tier(ws.account, db)
    return {**orgs.prefs_of(member, ws.person), "channels": [c for c in ("email", "sms") if c in send_channels_for_tier(tier)],
            # Until it is, nothing is texted to it.
            "phone_verified": phone_verify.is_verified(db, ws.person.id, member.alert_phone)}


@app.get("/api/org/my-alerts")
async def get_my_alerts(person: User = Depends(get_person), db: Session = Depends(get_db)):
    """The alerts this person gets on their own phone and email."""
    return _my_alerts_json(db, *_own_membership(db, person))


@app.put("/api/org/my-alerts")
async def save_my_alerts(body: dict, person: User = Depends(get_person), db: Session = Depends(get_db)):
    ws, member = _own_membership(db, person)
    try:
        orgs.save_prefs(db, member, ws.account, body)
    except orgs.OrgError as e:
        db.rollback()
        raise _org_error(e)
    return _my_alerts_json(db, ws, member)


def _text_me(db, member, phone: str) -> None:
    """This person proved the number: their own alert texts go to it from now on."""
    member.alert_phone, member.sms_on = phone_verify.normal(phone), True
    db.commit()


@app.post("/api/org/my-alerts/phone/code")
async def send_my_phone_code(body: dict, person: User = Depends(get_person), db: Session = Depends(get_db)):
    """Text this person a code, to prove the number they typed is theirs.
    Their alerts move to it only once the code comes back. `verified`: they
    proved it before, so none was needed and they go there now."""
    ws, member = _own_membership(db, person)
    _needs_texts(db, ws.account)
    try:
        done = await phone_verify.send_code(db, person.id, person.id, body.get("phone"))
    except phone_verify.PhoneError as e:
        raise _org_error(e)
    if done:
        _text_me(db, member, body.get("phone"))
    return {"verified": done, "resend_in": phone_verify.RESEND_SECONDS}


@app.post("/api/org/my-alerts/phone/verify")
async def verify_my_phone(body: dict, person: User = Depends(get_person), db: Session = Depends(get_db)):
    ws, member = _own_membership(db, person)
    _needs_texts(db, ws.account)
    try:
        phone = phone_verify.check_code(db, person.id, person.id, body.get("phone"), body.get("code"))
    except phone_verify.PhoneError as e:
        raise _org_error(e)
    _text_me(db, member, phone)
    return {"verified": True}


@app.post("/api/org/my-alerts/test")
@limiter.limit("5/minute")
async def test_my_alerts(request: Request, body: dict, person: User = Depends(get_person), db: Session = Depends(get_db)):
    """Send this person a test on their own phone or email."""
    ws, member = _own_membership(db, person)
    prefs = _my_alerts_json(db, ws, member)
    kind = body.get("channel")
    if kind not in prefs["channels"]:
        raise plan_refusal(get_user_tier(ws.account, db), "Your plan does not include that channel.")
    to = {"email": ("to_email", prefs["email"]), "sms": ("to_phone", prefs["phone"])}[kind]
    if not to[1]:
        raise HTTPException(status_code=400, detail="Add your mobile number first.")
    if kind == "sms" and not prefs["phone_verified"]:
        raise HTTPException(status_code=409, detail=phone_verify.NOT_VERIFIED)
    if not await tracker.send_test_notification(Integration(type=kind, config={to[0]: to[1]})):
        raise HTTPException(status_code=502, detail="The test didn't go through. Check the address or number.")
    return {"message": "Test sent"}


# ============================================================================
# NOTIFICATION LOGS
# ============================================================================

@app.get("/api/notifications/recent")
async def get_recent_notifications(
    limit: int = 10,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Get recent notification logs for current user"""
    from models import NotificationLog
    logs = db.query(NotificationLog).filter(
        NotificationLog.user_id == current_user.id
    ).order_by(NotificationLog.sent_at.desc()).limit(limit).all()

    return [
        {
            "id": str(log.id),
            "aircraft_tail": log.aircraft_tail,
            "alert_type": log.alert_type,
            "message": log.message,
            "integration_type": log.integration_type,
            "status": log.status,
            "sent_at": log.sent_at.isoformat(),
        }
        for log in logs
    ]


@app.get("/api/notifications/stats")
async def get_notification_stats(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Get notification counts for today and this week"""
    from models import NotificationLog
    from datetime import date, timedelta

    today_start = datetime.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    week_start = today_start - timedelta(days=today_start.weekday())

    today_count = db.query(NotificationLog).filter(
        NotificationLog.user_id == current_user.id,
        NotificationLog.sent_at >= today_start
    ).count()

    week_count = db.query(NotificationLog).filter(
        NotificationLog.user_id == current_user.id,
        NotificationLog.sent_at >= week_start
    ).count()

    total_count = db.query(NotificationLog).filter(
        NotificationLog.user_id == current_user.id
    ).count()

    # Every kind ever sent, to filter by: one switched off or a ring removed
    # since is still in the history.
    types = [t for (t,) in db.query(NotificationLog.alert_type).filter(NotificationLog.user_id == current_user.id).distinct()]

    return {
        "today": today_count,
        "this_week": week_count,
        "total": total_count,
        "types": sorted(types),
    }


@app.get("/api/notifications/logs")
async def get_notification_logs(
    page: int = 1,
    limit: int = 25,
    aircraft: str = None,
    alert_type: str = None,
    integration: str = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Get paginated notification logs with filters"""
    from models import NotificationLog

    query = db.query(NotificationLog).filter(
        NotificationLog.user_id == current_user.id
    )

    # Each filter takes one value or several, comma-separated (the Logs page's
    # multi-select, 2026-11-25): any of them matches.
    def _many(v):
        return [x.strip() for x in (v or "").split(",") if x.strip()][:50]
    if _many(aircraft):
        query = query.filter(NotificationLog.aircraft_tail.in_(_many(aircraft)))
    if _many(alert_type):
        query = query.filter(NotificationLog.alert_type.in_(_many(alert_type)))
    if _many(integration):
        query = query.filter(NotificationLog.integration_type.in_(_many(integration)))

    total = query.count()
    pages = max(1, (total + limit - 1) // limit)
    offset = (page - 1) * limit

    # `recipient` is a deferred column: read with the rows, not once for each.
    logs = query.options(
        undefer(NotificationLog.recipient), undefer(NotificationLog.acked_at), undefer(NotificationLog.acked_by),
    ).order_by(NotificationLog.sent_at.desc()).offset(offset).limit(limit).all()

    return {
        "logs": [
            {
                "id": str(log.id),
                "aircraft_tail": log.aircraft_tail,
                "alert_type": log.alert_type,
                "message": log.message,
                "integration_type": log.integration_type,
                "status": log.status,
                "recipient": log.recipient,
                "sent_at": log.sent_at.isoformat(),
                "acked_at": log.acked_at.isoformat() if log.acked_at else None,
                "acked_by": log.acked_by,
            }
            for log in logs
        ],
        "total": total,
        "page": page,
        "pages": pages,
    }


@app.get("/api/internal/notifications")
async def get_notifications_for_website(
    email: str,
    limit: int = 50,
    x_internal_secret: str = Header(None),
    db: Session = Depends(get_db)
):
    """Fetch notification logs for a user by email — for website use only"""
    if not _valid_internal_secret(x_internal_secret):
        raise HTTPException(status_code=403, detail="Forbidden")

    from models import NotificationLog
    user = db.query(User).filter(User.email == email.lower().strip()).first()
    if not user:
        return []
    user = orgs.workspace(db, user).account

    logs = db.query(NotificationLog).filter(
        NotificationLog.user_id == user.id
    ).order_by(NotificationLog.sent_at.desc()).limit(limit).all()

    return [
        {
            "id": str(log.id),
            "aircraft_tail": log.aircraft_tail,
            "alert_type": log.alert_type,
            "message": log.message,
            "integration_type": log.integration_type,
            "status": log.status,
            "sent_at": log.sent_at.isoformat(),
        }
        for log in logs
    ]


# ============================================================================
# SAVED LOCATIONS
# ============================================================================

def _is_home(loc, config) -> bool:
    """Whether a saved location is the account's current home airport: the
    same airport code, or (for a custom spot) the same place to ~100 m. The
    stored is_active flag used to be trusted and drifted: the first location
    saved was marked active even when the home airport was another one, and
    changing the home airport never cleared it (2026-11-25)."""
    if config is None:
        return False
    a, b = (loc.airport_code or "").strip().upper(), (config.airport_code or "").strip().upper()
    if a and b:
        return a == b
    try:
        return (abs(float(loc.latitude) - float(config.latitude)) < 0.001
                and abs(float(loc.longitude) - float(config.longitude)) < 0.001)
    except (TypeError, ValueError):
        return False


@app.get("/api/locations")
async def get_locations(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    locations = db.query(SavedLocation).filter(
        SavedLocation.user_id == current_user.id
    ).order_by(SavedLocation.created_at).all()
    config = db.query(AirportConfig).filter(AirportConfig.user_id == current_user.id).first()
    return [
        {
            "id": str(loc.id),
            "name": loc.name,
            "airport_code": loc.airport_code,
            "latitude": loc.latitude,
            "longitude": loc.longitude,
            "elevation_ft_msl": loc.elevation_ft_msl,
            "is_active": _is_home(loc, config),
            "created_at": loc.created_at.isoformat(),
        }
        for loc in locations
    ]


@app.post("/api/locations")
async def create_location(
    data: dict,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    # Enforce tier limits
    tier = get_user_tier(current_user, db)
    limit = get_tier_limit(tier, "locations")
    if limit is not None:
        count = db.query(SavedLocation).filter(SavedLocation.user_id == current_user.id).count()
        if count >= limit:
            raise plan_refusal(tier, f"Your plan covers up to {limit} saved location(s).")

    # The same airport saved twice would list it twice: hand back the one there is.
    code = (data.get("airport_code") or "").strip().upper()
    if code:
        same = db.query(SavedLocation).filter(
            SavedLocation.user_id == current_user.id,
            func.upper(SavedLocation.airport_code) == code,
        ).first()
        if same:
            return {"id": str(same.id), "name": same.name, "is_active": same.is_active}
    # Active means "is the home airport" (see _is_home); the flag is kept in step.
    config = db.query(AirportConfig).filter(AirportConfig.user_id == current_user.id).first()

    loc = SavedLocation(
        user_id=current_user.id,
        name=data.get("name", "My Location"),
        airport_code=data.get("airport_code"),
        latitude=str(data["latitude"]),
        longitude=str(data["longitude"]),
        elevation_ft_msl=data.get("elevation_ft_msl", 0),
        is_active=False,
    )
    loc.is_active = _is_home(loc, config)
    db.add(loc)
    db.commit()
    db.refresh(loc)
    return {"id": str(loc.id), "name": loc.name, "is_active": loc.is_active}


@app.put("/api/locations/{location_id}")
async def update_location(
    location_id: str,
    data: dict,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    loc = db.query(SavedLocation).filter(
        SavedLocation.id == location_id,
        SavedLocation.user_id == current_user.id
    ).first()
    if not loc:
        raise HTTPException(status_code=404, detail="Location not found")
    for field in ["name", "airport_code", "latitude", "longitude", "elevation_ft_msl"]:
        if field in data:
            setattr(loc, field, str(data[field]) if field in ["latitude", "longitude"] else data[field])
    loc.updated_at = datetime.utcnow()
    db.commit()
    return {"message": "Updated"}


@app.post("/api/locations/{location_id}/activate")
async def activate_location(
    location_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    # Read first: on a database without the column this rolls the session back.
    config = db.query(AirportConfig).filter(AirportConfig.user_id == current_user.id).first()
    quiet_zone = read_optional_column(db, config, "timezone")
    # Deactivate all locations for this user
    db.query(SavedLocation).filter(
        SavedLocation.user_id == current_user.id
    ).update({"is_active": False})
    # Activate the selected one
    loc = db.query(SavedLocation).filter(
        SavedLocation.id == location_id,
        SavedLocation.user_id == current_user.id
    ).first()
    if not loc:
        raise HTTPException(status_code=404, detail="Location not found")
    loc.is_active = True

    # Also sync to AirportConfig so tracker uses it
    if config:
        # The quiet hours stay where they are when the airport moves.
        quiet_hours.keep_zone(config, quiet_zone, {"latitude": loc.latitude, "longitude": loc.longitude})
        config.airport_name = loc.name
        config.airport_code = loc.airport_code
        config.latitude = loc.latitude
        config.longitude = loc.longitude
        config.elevation_ft_msl = loc.elevation_ft_msl or 0
        config.updated_at = datetime.utcnow()

    db.commit()
    return {"message": f"{loc.name} is now active"}


@app.delete("/api/locations/{location_id}")
async def delete_location(
    location_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    loc = db.query(SavedLocation).filter(
        SavedLocation.id == location_id,
        SavedLocation.user_id == current_user.id
    ).first()
    if not loc:
        raise HTTPException(status_code=404, detail="Location not found")
    was_active = loc.is_active
    db.delete(loc)
    db.commit()
    # If deleted location was active, activate the next one
    if was_active:
        next_loc = db.query(SavedLocation).filter(
            SavedLocation.user_id == current_user.id
        ).first()
        if next_loc:
            next_loc.is_active = True
            db.commit()
    return {"message": "Deleted"}


# ============================================================================
# STRIPE BILLING PORTAL
# ============================================================================

@app.post("/api/billing/portal")
async def create_billing_portal(
    current_user: User = Depends(get_person),
    db: Session = Depends(get_db)
):
    """Create a Stripe billing portal session for the current user"""
    stripe_secret = os.getenv("STRIPE_SECRET_KEY")
    if not stripe_secret:
        raise HTTPException(status_code=500, detail="Stripe not configured")

    return_url = os.getenv("WEBSITE_URL", "https://finalpingapp.com") + "/dashboard"

    async with httpx.AsyncClient() as client:
        # Look up customer by email
        search_resp = await client.get(
            "https://api.stripe.com/v1/customers/search",
            params={"query": f"email:'{current_user.email}'"},
            auth=(stripe_secret, ""),
        )
        if search_resp.status_code != 200:
            raise HTTPException(status_code=500, detail="Failed to look up Stripe customer")

        customers = search_resp.json().get("data", [])
        if not customers:
            raise HTTPException(status_code=404, detail="No Stripe customer found for this account. Please purchase a plan first.")

        customer_id = customers[0]["id"]

        # Create portal session
        portal_resp = await client.post(
            "https://api.stripe.com/v1/billing_portal/sessions",
            data={"customer": customer_id, "return_url": return_url},
            auth=(stripe_secret, ""),
        )
        if portal_resp.status_code != 200:
            raise HTTPException(status_code=500, detail="Failed to create billing portal session")

        return {"url": portal_resp.json()["url"]}


# ============================================================================
# APP VERSION CHECK
# ============================================================================

LATEST_APP_VERSION = "1.0.8"

@app.get("/api/app/version", dependencies=[Depends(require_website)])
async def get_app_version():
    """Returns the latest desktop app version for update checking"""
    return {
        "latest_version": LATEST_APP_VERSION,
        "download_url": "https://finalpingapp.com/download",
    }


# ============================================================================
# HEALTH & STATUS
# ============================================================================

@app.get("/api/debug/licenses")
async def debug_licenses(
    current_user: User = Depends(get_person),
    db: Session = Depends(get_db)
):
    """Debug endpoint to see all license data for current user"""
    licenses = db.query(License).filter(
        License.id == current_user.license_id
    ).all()
    user = db.query(User).filter(User.id == current_user.id).first()
    return {
        "user_id": str(current_user.id),
        "user_email": current_user.email,
        "user_license_id": str(user.license_id) if user.license_id else None,
        "licenses": [
            {
                "id": str(l.id),
                "license_key": l.license_key,
                "tier": l.tier,
                "status": l.status,
                "activated_at": l.activated_at.isoformat() if l.activated_at else None,
                "expires_at": l.expires_at.isoformat() if l.expires_at else None,
            }
            for l in licenses
        ]
    }


@app.post("/api/admin/user-logs")
async def admin_get_user_logs(
    request: Request,
    db: Session = Depends(get_db)
):
    """Return all notification logs for a user by email — used by website dashboard"""
    secret = request.headers.get("x-internal-secret")
    if not _valid_internal_secret(secret):
        raise HTTPException(status_code=403, detail="Forbidden")

    body = await request.json()
    email = body.get("email", "").lower().strip()

    user = db.query(User).filter(User.email == email).first()
    if not user:
        return []

    from models import NotificationLog
    logs = db.query(NotificationLog).filter(
        NotificationLog.user_id == user.id
    ).order_by(NotificationLog.sent_at.desc()).limit(500).all()

    return [{
        "id": str(l.id),
        "aircraft_tail": l.aircraft_tail,
        "alert_type": l.alert_type,
        "message": l.message,
        "integration_type": l.integration_type,
        "status": l.status,
        "sent_at": l.sent_at.isoformat(),
    } for l in logs]


@app.post("/api/admin/user-aircraft")
async def admin_get_user_aircraft(
    request: Request,
    db: Session = Depends(get_db)
):
    """Return all aircraft for a user by email — used by website dashboard filters"""
    secret = request.headers.get("x-internal-secret")
    if not _valid_internal_secret(secret):
        raise HTTPException(status_code=403, detail="Forbidden")

    body = await request.json()
    email = body.get("email", "").lower().strip()

    user = db.query(User).filter(User.email == email).first()
    if not user:
        return []

    aircraft = db.query(Aircraft).filter(Aircraft.user_id == user.id, Aircraft.active == True).all()
    return [{"id": str(a.id), "tail_number": a.tail_number, "icao24": a.icao24, "friendly_name": a.friendly_name} for a in aircraft]


@app.post("/api/admin/user-integrations")
async def admin_get_user_integrations(
    request: Request,
    db: Session = Depends(get_db)
):
    """Return all integrations for a user by email — used by website dashboard filters"""
    secret = request.headers.get("x-internal-secret")
    if not _valid_internal_secret(secret):
        raise HTTPException(status_code=403, detail="Forbidden")

    body = await request.json()
    email = body.get("email", "").lower().strip()

    user = db.query(User).filter(User.email == email).first()
    if not user:
        return []

    integrations = db.query(Integration).filter(Integration.user_id == user.id).all()
    return [{"id": str(i.id), "type": i.type, "enabled": i.enabled} for i in integrations]


@app.post("/api/licenses/{license_key}/expire")
async def expire_license(
    license_key: str,
    request: Request,
    db: Session = Depends(get_db)
):
    """Deactivate a license — called when a Stripe subscription is cancelled or a trial ends."""
    secret = request.headers.get("x-internal-secret")
    if not _valid_internal_secret(secret):
        raise HTTPException(status_code=403, detail="Forbidden")

    license = db.query(License).filter(License.license_key == license_key).first()
    if not license:
        raise HTTPException(status_code=404, detail="License not found")

    await plan_changed(db, billing.end(db, license))

    return {"message": "License expired", "license_key": license_key}


@app.put("/api/licenses/{license_key}/tier")
async def update_license_tier(
    license_key: str,
    request: Request,
    db: Session = Depends(get_db)
):
    """Update a license's tier — called by the web dashboard after a plan upgrade."""
    secret = request.headers.get("x-internal-secret")
    if not _valid_internal_secret(secret):
        raise HTTPException(status_code=403, detail="Forbidden")

    body = await request.json()
    new_tier = body.get("tier")
    if not new_tier or new_tier not in TIER_LIMITS:
        raise HTTPException(status_code=400, detail="Invalid tier")

    license = db.query(License).filter(License.license_key == license_key).first()
    if not license:
        raise HTTPException(status_code=404, detail="License not found")

    old_tier = license.tier
    license.tier = new_tier
    db.commit()

    # Sync GS access with tier change
    try:
        user = db.query(User).filter(User.license_id == license.id).first()
        if user:
            if new_tier == "pro" and not getattr(user, 'ground_station_enabled', False):
                user.ground_station_enabled = True
                if not user.gs_device_key:
                    import secrets
                    user.gs_device_key = secrets.token_hex(32)
                db.commit()
            elif old_tier == "pro" and new_tier != "pro":
                user.ground_station_enabled = False
                db.commit()
    except Exception as e:
        logger.error("Failed to sync GS access on tier change %s: %s", license_key, e)

    return {"message": "Tier updated", "tier": new_tier}


@app.post("/api/admin/generate-license")
async def generate_license(
    request: Request,
    db: Session = Depends(get_db)
):
    """Admin endpoint to generate a license key for any tier"""
    secret = request.headers.get("x-internal-secret")
    if not _valid_internal_secret(secret):
        raise HTTPException(status_code=403, detail="Forbidden")

    body = await request.json()
    tier = body.get("tier", "starter")
    email = body.get("email", "").lower().strip()
    activations_max = body.get("activations_max", 1)
    duration_days = body.get("duration_days", LICENSE_DURATION_DAYS)
    activate_immediately = body.get("activate_immediately", False)

    if tier not in ["org", "starter", "premium", "pro", "team-starter", "team-premium", "team-pro", "owner"]:
        raise HTTPException(status_code=400, detail="Invalid tier")

    # Generate prefixed license key: FPT-XXXX-XXXX-XXXX-XXXX for teams, FP-XXXX-XXXX-XXXX-XXXX for personal
    chars = string.ascii_uppercase + string.digits
    segments = ["".join(secrets.choice(chars) for _ in range(4)) for _ in range(4)]
    prefix = "FPT" if tier.startswith("team-") else "FP"
    license_key = f"{prefix}-{'-'.join(segments)}"

    # Calculate expiry based on duration_days (supports fractions for short test keys)
    now = datetime.utcnow()
    expires_at = now + timedelta(days=float(duration_days)) if activate_immediately else None
    activated_at = now if activate_immediately else None
    status = "active" if activate_immediately else "inactive"

    # Create in backend DB
    license = License(
        license_key=license_key,
        tier=tier,
        status=status,
        activations_used=1 if activate_immediately else 0,
        activations_max=activations_max,
        activated_at=activated_at,
        expires_at=expires_at,
        created_at=now,
    )
    db.add(license)
    db.commit()
    db.refresh(license)

    # Provision on website DB via existing webhook
    try:
        async with httpx.AsyncClient() as client:
            await client.post(
                f"{WEBSITE_URL}/api/licenses/provision",
                headers={
                    "Content-Type": "application/json",
                    "X-Webhook-Secret": WEBHOOK_INTERNAL_SECRET,
                },
                json={
                    "license_key": license_key,
                    "tier": tier,
                    "email": email,
                },
                timeout=10.0
            )
    except Exception as e:
        logger.warning("Website provision failed (non-critical): %s", e)

    return {
        "license_key": license_key,
        "tier": tier,
        "email": email,
        "status": status,
        "duration_days": duration_days,
        "expires_at": expires_at.isoformat() if expires_at else None,
        "activate_immediately": activate_immediately,
        "message": f"License created successfully. {'Active immediately, expires ' + expires_at.strftime('%Y-%m-%d %H:%M:%S UTC') if activate_immediately else 'Share the key with the user to activate.'}"
    }


@app.post("/api/admin/merge-accounts")
async def merge_accounts(
    request: Request,
    db: Session = Depends(get_db)
):
    """Merge two user accounts into one — admin only"""
    secret = request.headers.get("x-internal-secret")
    if not _valid_internal_secret(secret):
        raise HTTPException(status_code=403, detail="Forbidden")

    body = await request.json()
    keep_email = body.get("keep_email", "").lower().strip()
    merge_email = body.get("merge_email", "").lower().strip()

    keep_user = db.query(User).filter(User.email == keep_email).first()
    merge_user = db.query(User).filter(User.email == merge_email).first()

    if not keep_user:
        raise HTTPException(status_code=404, detail=f"User not found: {keep_email}")
    if not merge_user:
        raise HTTPException(status_code=404, detail=f"User not found: {merge_email}")

    # Move all aircraft from merge_user to keep_user
    db.query(Aircraft).filter(Aircraft.user_id == merge_user.id).update({"user_id": keep_user.id})

    # Move all integrations
    db.query(Integration).filter(Integration.user_id == merge_user.id).update({"user_id": keep_user.id})

    # Move all alert settings
    db.query(AlertSetting).filter(AlertSetting.user_id == merge_user.id).update({"user_id": keep_user.id})

    # Move airport config if keep_user doesn't have one
    keep_config = db.query(AirportConfig).filter(AirportConfig.user_id == keep_user.id).first()
    if not keep_config:
        db.query(AirportConfig).filter(AirportConfig.user_id == merge_user.id).update({"user_id": keep_user.id})

    # Update keep_user license to the best active license from either account
    from sqlalchemy import desc
    best_license = db.query(License).filter(
        License.id.in_([keep_user.license_id, merge_user.license_id]),
        License.status == "active"
    ).order_by(desc(License.activated_at)).first()

    if best_license:
        keep_user.license_id = best_license.id

    # Move notification logs to keep_user
    from models import NotificationLog
    db.query(NotificationLog).filter(NotificationLog.user_id == merge_user.id).update({"user_id": keep_user.id})

    # Move saved locations
    db.query(SavedLocation).filter(SavedLocation.user_id == merge_user.id).update({"user_id": keep_user.id})

    # Delete merge_user
    orgs.forget_user(db, merge_user)
    db.delete(merge_user)
    db.commit()

    return {
        "message": f"Merged {merge_email} into {keep_email} successfully",
        "keep_user_id": str(keep_user.id),
        "license_id": str(keep_user.license_id) if keep_user.license_id else None,
    }


@app.get("/api/internal/ground-devices")
async def list_ground_devices(request: Request, db: Session = Depends(get_db)):
    """Returns all users with ground station enabled — for admin panel."""
    secret = request.headers.get("x-internal-secret")
    if not _valid_internal_secret(secret):
        raise HTTPException(status_code=403, detail="Forbidden")

    users = db.query(User).filter(User.ground_station_enabled == True).all()
    now = datetime.utcnow()
    result = []
    for u in users:
        last_seen_mem = _gs.ground_last_seen.get(str(u.id))
        last_seen_db = getattr(u, 'gs_last_heartbeat', None)
        last_seen = last_seen_mem or last_seen_db
        online = last_seen is not None and (now - last_seen).total_seconds() < 90
        result.append({
            "email": u.email,
            "gs_device_key": u.gs_device_key,
            "online": online,
            "last_seen": last_seen.isoformat() if last_seen else None,
        })

    return {"devices": result}


@app.get("/api/internal/heard")
async def heard_report(request: Request, days: int = 30, db: Session = Depends(get_db)):
    """Every aircraft heard in the period and what it broadcasts on, per
    receiver and for the tracked aircraft adsb.lol has. For the admin panel."""
    if not _valid_internal_secret(request.headers.get("x-internal-secret")):
        raise HTTPException(status_code=403, detail="Forbidden")
    import heard
    from models import HeardAircraft

    days = max(1, min(days, heard.KEEP_DAYS))
    since = datetime.utcnow() - timedelta(days=days)
    rows = (db.query(HeardAircraft).filter(HeardAircraft.last_seen >= since)
            .order_by(HeardAircraft.last_seen.desc()).limit(20000).all())

    ids = []
    for o in {r.owner for r in rows}:
        try:
            ids.append(uuid.UUID(o))
        except ValueError:
            pass
    emails = {str(u.id): u.email for u in db.query(User).filter(User.id.in_(ids)).all()} if ids else {}

    # Tails tracked by any account, to mark them in the lists.
    tracked = {a.icao24.lower(): a.tail_number for a in db.query(Aircraft).all() if a.icao24}

    groups = {}
    for r in rows:
        g = groups.setdefault(r.owner, {
            "owner": "network" if r.owner == heard.NETWORK else "receiver",
            "name": "Tracked aircraft, from adsb.lol" if r.owner == heard.NETWORK else emails.get(r.owner, "(deleted account)"),
            "counts": {k: 0 for k in heard.LINK_NAMES},
            "aircraft": [],
        })
        # Worked out again on read, so rows saved under an older rule follow the current one.
        link = heard.link_of(r.kinds or {})
        g["counts"][link] = g["counts"].get(link, 0) + 1
        if len(g["aircraft"]) < 2000:
            g["aircraft"].append({
                "icao24": r.icao24, "registration": r.registration, "callsign": r.callsign,
                "tracked_as": tracked.get(r.icao24), "link": link, "kinds": r.kinds or {},
                "first_seen": r.first_seen.isoformat(), "last_seen": r.last_seen.isoformat(),
                "reports": r.reports or 0, "min_alt": r.min_alt, "min_nm": r.min_nm, "ground": bool(r.ground),
            })

    order = sorted(groups.values(), key=lambda g: (g["owner"] != "network", g["name"]))
    return {"days": days, "link_names": heard.LINK_NAMES, "groups": order}


@app.get("/api/internal/coverage")
async def coverage_report(request: Request, days: int = 7, db: Session = Depends(get_db)):
    """Where tracked aircraft went unheard near their airports, and how the
    adsb.lol requests went, for the admin panel. See coverage.py."""
    if not _valid_internal_secret(request.headers.get("x-internal-secret")):
        raise HTTPException(status_code=403, detail="Forbidden")
    import coverage
    from models import CoverageGap

    days = max(1, min(days, coverage.KEEP_DAYS))
    since = datetime.utcnow() - timedelta(days=days)
    gaps = (db.query(CoverageGap).filter(CoverageGap.started_at >= since)
            .order_by(CoverageGap.started_at.desc()).limit(5000).all())

    owners = {g.owner for g in gaps}
    emails = {}
    ids = []
    for o in owners:
        try:
            ids.append(uuid.UUID(o))
        except ValueError:
            emails[o] = o                       # a team key
    if ids:
        for u in db.query(User).filter(User.id.in_(ids)).all():
            emails[str(u.id)] = u.email

    def tally(key):
        out = {}
        for g in gaps:
            k = key(g)
            row = out.setdefault(k, {"gaps": 0, "minutes": 0.0})
            row["gaps"] += 1
            row["minutes"] += g.seconds / 60
        return {k: {"gaps": v["gaps"], "minutes": round(v["minutes"], 1)} for k, v in out.items()}

    nm_edges, nm_labels = coverage.NM_BANDS
    agl_edges, agl_labels = coverage.AGL_BANDS

    def cause(g):
        if g.fetch_failures and g.fetch_failures >= max(1, (g.missed_cycles or 0) // 2):
            return "our adsb.lol request failed"
        if g.outcome == "not_seen_again":
            return "never heard again"
        if g.end_on_ground:
            return "landed unheard"
        return "network lost it"

    return {
        "days": days,
        "fetch": coverage.fetch_summary(24),
        "fetch_sources": {name: coverage.fetch_summary(24, source=name) for name in ("adsb.lol", "FlyItalyADSB")},
        "total": {"gaps": len(gaps), "minutes": round(sum(g.seconds for g in gaps) / 60, 1)},
        "by_cause": tally(cause),
        "by_distance": tally(lambda g: coverage.band(g.start_nm, nm_edges, nm_labels)),
        "by_height": tally(lambda g: coverage.band(g.start_agl, agl_edges, agl_labels)),
        "by_receiver": tally(lambda g: {"up": "receiver online", "part": "receiver online part of it",
                                         "down": "no receiver online"}.get(g.receiver or "", "unknown")),
        "by_source_before": tally(lambda g: g.start_source or "unknown"),
        "by_source_after": tally(lambda g: g.end_source or "not heard again"),
        "by_tail": tally(lambda g: g.tail or g.icao24),
        "by_account": tally(lambda g: emails.get(g.owner, "(deleted account)")),
        # Every gap in the period with a position, for the map: where it went
        # quiet and where it was heard again.
        "points": [{
            "lat": g.start_lat, "lon": g.start_lon, "end_lat": g.end_lat, "end_lon": g.end_lon,
            "seconds": g.seconds, "agl": g.start_agl, "nm": g.start_nm, "cause": cause(g),
            "tail": g.tail or g.icao24, "at": g.started_at.isoformat(), "outcome": g.outcome,
        } for g in gaps if g.start_lat is not None and g.start_lon is not None],
        "recent": [{
            "account": emails.get(g.owner, "(deleted account)"), "tail": g.tail, "icao24": g.icao24,
            "outcome": g.outcome, "cause": cause(g),
            "started_at": g.started_at.isoformat(), "ended_at": g.ended_at.isoformat() if g.ended_at else None,
            "seconds": g.seconds, "start_nm": g.start_nm, "start_agl": g.start_agl, "start_source": g.start_source,
            "start_lat": g.start_lat, "start_lon": g.start_lon,
            "end_nm": g.end_nm, "end_agl": g.end_agl, "end_on_ground": g.end_on_ground, "end_source": g.end_source,
            "receiver": g.receiver, "fetch_failures": g.fetch_failures, "missed_cycles": g.missed_cycles,
        } for g in gaps[:300]],
    }


@app.get("/api/internal/feeders")
async def list_feeders(request: Request, db: Session = Depends(get_db)):
    """Every account with a receiver that has fed adsb.lol, for the admin
    panel: where each stands on the free plan, which receivers it earns with,
    and any other account that tried to earn with the same receiver."""
    if not _valid_internal_secret(request.headers.get("x-internal-secret")):
        raise HTTPException(status_code=403, detail="Forbidden")
    from models import FeederDevice

    now = datetime.utcnow()
    devices = db.query(FeederDevice).all()
    by_user = {}
    for d in devices:
        by_user.setdefault(d.user_id, []).append(d)
    wanted = set(by_user) | {d.refused_user_id for d in devices if d.refused_user_id}
    users = {u.id: u for u in db.query(User).filter(User.id.in_(wanted)).all()} if wanted else {}

    feeders = []
    for user_id, rows in by_user.items():
        u = users.get(user_id)
        if u is None:
            continue
        summary = feeder_summary(read_optional_column(db, u, "gs_feed"), now)
        stats = read_optional_column(db, u, "gs_stats") or {}
        lic = live_license(db, u)
        last_seen = _gs.ground_last_seen.get(str(u.id)) or getattr(u, "gs_last_heartbeat", None)
        feeders.append({
            "email": u.email,
            "plan": "feeder" if is_feeder_license(lic) else ("paid" if lic is not None else "none"),
            "qualifies": summary["qualifies"],
            "days_counted": summary["days_counted"],
            "days_needed": summary["days_needed"],
            "window_days": summary["window_days"],
            "minutes_today": summary["minutes_today"],
            "since": summary["since"],
            "valid_until": summary["valid_until"],
            "online": last_seen is not None and (now - last_seen).total_seconds() < 90,
            "last_seen": last_seen.isoformat() if last_seen else None,
            "version": stats.get("version"),
            "feeding": stats.get("feeding"),
            "model": next((r.model for r in rows if r.model), None),
            "devices": sorted(
                ({"kind": r.id.split(":", 1)[0], "id": r.id.split(":", 1)[1][:10],
                  "first_seen": r.first_seen.isoformat() if r.first_seen else None,
                  "last_seen": r.last_seen.isoformat() if r.last_seen else None} for r in rows),
                key=lambda x: x["kind"], reverse=True),
            # Another account that tried to earn with one of these receivers.
            "refused": [
                {"email": users[r.refused_user_id].email if r.refused_user_id in users else "(deleted account)",
                 "kind": r.id.split(":", 1)[0], "at": r.refused_at.isoformat() if r.refused_at else None}
                for r in rows if r.refused_user_id
            ],
        })
    feeders.sort(key=lambda f: (f["plan"] != "feeder", f["email"]))
    return {"feeders": feeders}


@app.post("/api/internal/push-display-name", status_code=204)
async def push_display_name(request: Request, db: Session = Depends(get_db)):
    """Called by the website when a user changes their display name."""
    secret = request.headers.get("X-Internal-Secret", "")
    if not _valid_internal_secret(secret):
        raise HTTPException(status_code=403, detail="Forbidden")
    body = await request.json()
    email = (body.get("email") or "").lower().strip()
    new_name = body.get("display_name")
    if not email:
        raise HTTPException(status_code=400, detail="email required")
    user = db.query(User).filter(User.email == email).first()
    if user:
        user.display_name = new_name or None
        db.commit()


@app.post("/api/internal/membership")
async def membership(request: Request, db: Session = Depends(get_db)):
    """Whose organization this person works in, for the website's checkout: a
    plan bought by someone who is in another person's organization would run on
    an account they are not using."""
    if not _valid_internal_secret(request.headers.get("x-internal-secret")):
        raise HTTPException(status_code=403, detail="Forbidden")
    email = billing.clean_email((await request.json()).get("email"))
    person = db.query(User).filter(User.email == email).first() if email else None
    ws = orgs.workspace(db, person) if person else None
    if ws is None or ws.role == "owner":
        return {"member_of": None}
    return {"member_of": orgs.org_name(ws.org, ws.account)}


@app.delete("/api/internal/user")
async def delete_user_account(
    request: Request,
    db: Session = Depends(get_db)
):
    """Delete a user account and all associated data — called by web dashboard on account deletion"""
    secret = request.headers.get("x-internal-secret")
    if not _valid_internal_secret(secret):
        raise HTTPException(status_code=403, detail="Forbidden")

    body = await request.json()
    email = body.get("email", "").lower().strip()
    if not email:
        raise HTTPException(status_code=400, detail="email required")

    user = db.query(User).filter(User.email == email).first()
    if not user:
        return {"message": "User not found — already deleted or never existed"}

    # Stop active tracker if running
    tracker.remove_user(str(user.id))

    from models import NotificationLog, SavedLocation, TeamMember, TeamInviteToken, Team

    # Delete notification logs and saved locations
    db.query(NotificationLog).filter(NotificationLog.user_id == user.id).delete()
    db.query(SavedLocation).filter(SavedLocation.user_id == user.id).delete()

    # Out of any organization; one this account owns goes with it
    orgs.forget_user(db, user)

    # Remove user from any teams they were a member of
    db.query(TeamMember).filter(TeamMember.user_id == user.id).delete()
    db.query(TeamInviteToken).filter(TeamInviteToken.created_by == user.id).delete()

    # Null out user's license_id first so the license can be deleted independently
    license_id = user.license_id
    user.license_id = None
    db.flush()

    # Delete the license — must delete any team referencing it first to avoid FK violation.
    # Query by license_id directly rather than relying on TeamMember ownership records.
    if license_id:
        for team in db.query(Team).filter(Team.license_id == license_id).all():
            db.delete(team)  # cascades: channels, aircraft, airport_config, alert_settings, invite_tokens, roles, members
        db.flush()

        license = db.query(License).filter(License.id == license_id).first()
        if license:
            db.delete(license)

    # Delete user — cascades: personal aircraft, alert_settings, integrations, airport_config
    db.delete(user)
    db.commit()

    return {"message": f"User {email} and all associated data deleted"}


# Public view counters, drawn as an aircraft transponder. Each load counts one
# view. Only these names are counted, so the table can't be filled by guessing.
BADGE_COUNTERS = {"shermr6"}


def transponder_svg(count: int) -> str:
    """A transponder head with the count in its squawk window and a blinking reply light."""
    code = f"{count:04d}"
    w = 300 + max(0, len(code) - 4) * 30
    win = w - 125
    return f"""<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="76" viewBox="0 0 {w} 76" role="img" aria-label="Profile views: {count}">
<title>Profile views: {count}</title>
<style>@keyframes reply{{0%,82%{{opacity:.18}}85%,95%{{opacity:1}}100%{{opacity:.18}}}}.r{{animation:reply 2.6s infinite}}@media (prefers-reduced-motion:reduce){{.r{{animation:none}}}}
.m{{font-family:"Geist Mono","SFMono-Regular",Consolas,"Liberation Mono",Menlo,monospace}}</style>
<rect x="1" y="1" width="{w - 2}" height="74" rx="12" fill="#141414" stroke="#2A2A2A"/>
<text x="23" y="30" class="m" font-size="10" letter-spacing="1.5" fill="#8B949E">XPDR</text>
<text x="23" y="47" class="m" font-size="10" letter-spacing="1.5" fill="#38BDF8">ALT</text>
<text x="23" y="62" class="m" font-size="7.5" letter-spacing="1" fill="#4A4A4A">VIEWS</text>
<rect x="72" y="14" width="{win}" height="48" rx="4" fill="#000" stroke="#222"/>
<text x="{72 + win / 2}" y="51" text-anchor="middle" class="m" font-weight="500" font-size="32" letter-spacing="6" fill="#FAFAFA">{code}</text>
<circle class="r" cx="{w - 29}" cy="38" r="7" fill="#38BDF8"/>
<text x="{w - 29}" y="64" text-anchor="middle" class="m" font-size="7.5" fill="#8B949E">R</text>
</svg>"""


@app.get("/badge/{name}/xpdr.svg")
async def badge_transponder(name: str, db: Session = Depends(get_db)):
    """Count one view and return the transponder. Never cached, so every view counts."""
    from models import BadgeCounter
    key = name.lower()
    if key not in BADGE_COUNTERS:
        raise HTTPException(status_code=404, detail="Not found")
    row = db.query(BadgeCounter).filter(BadgeCounter.name == key).with_for_update().first()
    if row is None:
        row = BadgeCounter(name=key, count=0)
        db.add(row)
    row.count = (row.count or 0) + 1
    row.updated_at = datetime.utcnow()
    db.commit()
    return Response(
        content=transponder_svg(row.count),
        media_type="image/svg+xml",
        headers={"Cache-Control": "max-age=0, no-cache, no-store, must-revalidate", "Expires": "0"},
    )


@app.api_route("/health", methods=["GET", "HEAD"])
async def health_check():
    """Health check endpoint"""
    return {
        "status": "healthy",
        "timestamp": datetime.utcnow().isoformat(),
        "version": "1.0.0"
    }


@app.get("/")
async def root():
    """Root endpoint"""
    return {
        "message": "FinalPing Cloud API",
        "version": "1.0.0",
        "docs": "/docs"
    }


# ── Twilio SMS webhook — STOP + command handler ───────────────────────────────

TWILIO_STOP_WORDS = {"stop", "stopall", "unsubscribe", "cancel", "end", "quit"}
TWILIO_START_WORDS = {"start", "unstop", "yes"}

def _twiml_reply(msg: str) -> Response:
    safe = msg.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return Response(
        content=f'<?xml version="1.0" encoding="UTF-8"?><Response><Message>{safe}</Message></Response>',
        media_type="application/xml",
    )

def _twiml_empty() -> Response:
    return Response(content='<?xml version="1.0" encoding="UTF-8"?><Response></Response>', media_type="application/xml")

def _twilio_request_url(request: Request) -> str:
    """Reconstruct the public URL Twilio signed against (honours the proxy)."""
    proto = request.headers.get("x-forwarded-proto", request.url.scheme)
    host = request.headers.get("host") or request.url.netloc
    url = f"{proto}://{host}{request.url.path}"
    if request.url.query:
        url += f"?{request.url.query}"
    return url

def _verify_twilio_signature(request: Request, form) -> bool:
    """Validate the X-Twilio-Signature HMAC so only genuine Twilio requests are
    processed. Implements Twilio's documented algorithm with stdlib (no SDK)."""
    auth_token = os.environ.get("TWILIO_AUTH_TOKEN")
    if not auth_token:
        return False
    signature = request.headers.get("X-Twilio-Signature", "")
    if not signature:
        return False
    data = _twilio_request_url(request)
    for key in sorted(form.keys()):
        data += key + str(form.get(key))
    digest = hmac.new(auth_token.encode("utf-8"), data.encode("utf-8"), hashlib.sha1).digest()
    expected = base64.b64encode(digest).decode("utf-8")
    return hmac.compare_digest(expected, signature)

def _phone_norm(p) -> str:
    return "".join(c for c in str(p or "") if c.isdigit() or c == "+")


def _config_phone(config) -> str:
    """The number on a text channel, normalised. A saved config that is not
    the expected shape is no number, never an error: one bad row must not
    break the texted commands of every account."""
    return _phone_norm(config.get("to_phone") if isinstance(config, dict) else None)

def _find_user_by_phone(phone: str, db: Session):
    """Find a user whose personal SMS integration matches this phone. Only
    where the number was verified: typing it in gives nobody a say."""
    norm = _phone_norm(phone)
    proved = phone_verify.holders(db, norm, shared=True)
    integrations = db.query(Integration).filter(Integration.type == "sms", Integration.enabled == True).all()
    for intg in integrations:
        if _config_phone(intg.config) == norm and str(intg.user_id) in proved:
            return db.query(User).filter(User.id == intg.user_id).first()
    # A member's own number: the account they get alerts about.
    return orgs.account_by_phone(db, norm)

def _find_team_by_phone(phone: str, db: Session):
    """Find the team whose SMS channel matches this phone."""
    from models import TeamChannel as TC
    norm = _phone_norm(phone)
    channels = db.query(TC).filter(TC.integration_type == "sms", TC.enabled == True).all()
    for ch in channels:
        if _config_phone(ch.config) == norm:
            return db.query(Team).filter(Team.id == ch.team_id).first(), ch
    return None, None

SMS_HELP = (
    "FinalPing commands:\n"
    "STATUS: your aircraft now\n"
    "ACK: answer the last alert\n"
    "CLAIM: say you've got the last alert's aircraft (or CLAIM N123AB)\n"
    "UNCLAIM: let go of your claims\n"
    "DUTY ON / DUTY OFF\n"
    "WHOSON: who is on duty\n"
    "STOP: no more texts"
)
# ACK and a bare CLAIM are about the latest alert this recent.
SMS_ANSWER_WINDOW = timedelta(hours=6)


SMS_AMBIGUOUS = ("This number is set up in more than one FinalPing account, so a command from it can't be "
                 "matched to one. Remove it from all but one.")
SHARED_PHONE = "Shared phone"


def _sms_sender(from_number: str, db: Session):
    """Who texted, and the account they work in. A person's own number (from
    Organization) is that person. The number on an account's shared text
    channel is nobody in particular (person None): it may answer alerts and
    ask, not claim or go on duty in anyone's name. Only verified numbers
    count (phone_verify.py), and a number is one person's at a time. It is
    SMS_AMBIGUOUS when that person proved it for two accounts: their own
    alerts in one and the shared channel of another."""
    norm = _phone_norm(from_number)
    found = orgs.members_by_phone(db, norm)
    proved = phone_verify.holders(db, norm, shared=True)
    shared = {
        str(intg.user_id) for intg in db.query(Integration).filter(Integration.type == "sms", Integration.enabled == True).all()  # noqa: E712
        if _config_phone(intg.config) == norm and str(intg.user_id) in proved
    }
    accounts = {str(account.id) for _, _, account in found} | shared
    if len(accounts) > 1:
        return SMS_AMBIGUOUS
    if not accounts:
        return None
    account = found[0][2] if found else db.query(User).filter(User.id == uuid.UUID(accounts.pop())).first()
    if account is None:
        return None
    if len({str(person.id) for _, person, _ in found}) == 1:
        member, person, _ = found[0]
        ws = orgs.workspace(db, person)
        return SimpleNamespace(person=person, account=account, org=ws.org, role=ws.role, member=member)
    # Only the shared channel has it.
    return SimpleNamespace(person=None, account=account, org=orgs.org_of(db, account), role="channel", member=None)


def _last_alert(db: Session, account, now: datetime):
    from models import NotificationLog
    return (
        db.query(NotificationLog).options(undefer(NotificationLog.acked_at), undefer(NotificationLog.acked_by))
        .filter(NotificationLog.user_id == account.id, NotificationLog.sent_at > now - SMS_ANSWER_WINDOW)
        .order_by(NotificationLog.sent_at.desc()).first()
    )


def _ack(db: Session, account, person, now: datetime) -> str:
    """Mark the latest alert answered, on every channel it went to. Its
    delivery status is left as it was. `person` is None for a shared phone."""
    from models import NotificationLog
    name = orgs.person_name(person) if person else SHARED_PHONE
    last = _last_alert(db, account, now)
    if last is None:
        return "No recent alerts to acknowledge."
    what = f"{last.aircraft_tail} {last.alert_type}"
    if last.acked_at is not None:
        return f"{what} was already acknowledged by {last.acked_by or 'someone'}."
    db.query(NotificationLog).filter(
        NotificationLog.user_id == account.id,
        NotificationLog.aircraft_tail == last.aircraft_tail,
        NotificationLog.alert_type == last.alert_type,
        NotificationLog.sent_at.between(last.sent_at - timedelta(minutes=2), last.sent_at + timedelta(minutes=2)),
        NotificationLog.acked_at.is_(None),
    ).update({"acked_at": now, "acked_by": name[:120]}, synchronize_session=False)
    org = orgs.org_of(db, account)
    activity.record(db, org.id if org else None, "acked", person, tail=last.aircraft_tail, about=last.alert_type)
    db.commit()
    return f"Acknowledged: {what}."


async def _sms_status(key: str) -> str:
    live = await tracker.get_live_aircraft(key) or []
    if not live:
        return "No aircraft tracked right now."
    lines = [f"{a.get('tail_number','?')} {a.get('status','?')} {a.get('distance_nm',0):.1f}nm" for a in live[:5]]
    return "Your aircraft:\n" + "\n".join(lines)


async def _org_sms_command(raw_body: str, s, db: Session):
    """A command texted by someone in an account (see SMS_HELP)."""
    parts = raw_body.split()
    cmd = parts[0].upper() if parts else ""
    args = parts[1:]
    now = datetime.utcnow()

    if cmd == "HELP":
        return _twiml_reply(SMS_HELP)
    if cmd == "STATUS":
        return _twiml_reply(await _sms_status(str(s.account.id)))
    if cmd == "ACK":
        return _twiml_reply(_ack(db, s.account, s.person, now))
    if cmd in ("CLAIM", "UNCLAIM", "DUTY") and s.person is None:
        return _twiml_reply("This is the account's shared number. To claim aircraft or go on duty, text from your own "
                            "number: add it under Organization, My alerts, in the web app.")
    if cmd == "CLAIM":
        tail = args[0] if args else None
        if tail is None:
            last = _last_alert(db, s.account, now)
            if last is None:
                return _twiml_reply("Reply CLAIM and the tail number, like CLAIM N123AB.")
            tail = last.aircraft_tail
        try:
            orgs.claim(db, s, tail=tail, now=now)
        except orgs.OrgError as e:
            return _twiml_reply(e.detail)
        return _twiml_reply(f"You've claimed {tail.upper()}. The claim ends {orgs.CLAIM_AFTER_LANDING_MINUTES} minutes after "
                            f"it lands for good, or in {orgs.CLAIM_HOURS} hours. Reply UNCLAIM to let it go.")
    if cmd == "UNCLAIM":
        n = orgs.release_mine(db, s, now)
        return _twiml_reply(f"Released {n} claim{'s' if n != 1 else ''}." if n else "You have no claims open.")
    if cmd == "DUTY":
        toggle = args[0].upper() if args else ""
        if toggle not in ("ON", "OFF"):
            return _twiml_reply("Reply DUTY ON or DUTY OFF.")
        member = s.member
        org = s.org or orgs.ensure_org(db, s.account)
        if member is None:
            member = db.query(orgs.OrgMember).filter(orgs.OrgMember.org_id == org.id, orgs.OrgMember.user_id == s.person.id).first()
        if member is None:
            return _twiml_reply("Can't find you in an organization.")
        hours = schedule.load(db, org, now)
        shift_ends = schedule.shift_now(hours, member.id, now)
        ends = schedule.local_clock(shift_ends, hours.tz) if shift_ends else None
        _switch_duty(db, org, s.person, member, toggle == "ON", now)
        if toggle == "ON":
            return _twiml_reply((f"You're on duty until your shift ends at {ends}." if ends else
                                 f"You're on duty for the next {orgs.DUTY_HOURS} hours.") + " Reply DUTY OFF when you finish.")
        return _twiml_reply(f"You're off duty for the rest of this shift, until {ends}." if ends else "You're off duty.")
    if cmd == "WHOSON":
        org = s.org or orgs.org_of(db, s.account)
        names = orgs.on_duty_names(db, org, now) if org else []
        return _twiml_reply("On duty: " + ", ".join(names) if names else "Nobody is on duty right now.")
    return _twiml_reply(f"Unknown command '{cmd}'. Reply HELP for commands.")

@app.post("/api/webhooks/twilio/sms")
async def twilio_sms_webhook(request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    # Reject anything not signed by Twilio — the From/Body fields drive
    # integration STOP and team commands, so they must be authenticated.
    if not _verify_twilio_signature(request, form):
        raise HTTPException(status_code=403, detail="Invalid Twilio signature")
    from_number = (form.get("From") or "").strip()
    raw_body = (form.get("Body") or "").strip()
    body_lower = raw_body.lower()

    if not from_number:
        return _twiml_empty()

    # Handle carrier STOP words first — disable integrations, no reply needed
    if body_lower in TWILIO_STOP_WORDS:
        integrations = db.query(Integration).filter(Integration.type == "sms", Integration.enabled == True).all()
        disabled = 0
        norm = _phone_norm(from_number)
        for integration in integrations:
            if _config_phone(integration.config) == norm:
                integration.enabled = False
                disabled += 1
        disabled += orgs.stop_texts(db, norm)
        # Verified or not: it is not verified from now on, and gets no codes either.
        phone_verify.stopped(db, norm)
        db.commit()
        if disabled:
            logger.info(f"Disabled {disabled} SMS integration(s) via STOP")
        return _twiml_empty()

    # Twilio answers these itself. The number may be sent a code again.
    if body_lower in TWILIO_START_WORDS:
        phone_verify.started(db, _phone_norm(from_number))
        db.commit()
        return _twiml_empty()

    sender = _sms_sender(from_number, db)
    if sender == SMS_AMBIGUOUS:
        return _twiml_reply(SMS_AMBIGUOUS)
    if sender is not None:
        return await _org_sms_command(raw_body, sender, db)

    # Below: the retired Teams app's channels only.
    user = _find_user_by_phone(from_number, db)
    team, team_channel = _find_team_by_phone(from_number, db)

    if not user and not team:
        return _twiml_reply("Number not linked to a FinalPing account.")

    parts = raw_body.strip().split()
    cmd = parts[0].upper() if parts else ""
    args = parts[1:] if len(parts) > 1 else []

    # --- Personal commands (work regardless of team context) ---
    if cmd == "HELP":
        return _twiml_reply(SMS_HELP)

    if cmd == "STATUS":
        # Return aircraft currently in airspace for this user or team
        if team:
            live = await tracker.get_live_aircraft(f"team:{team.id}") or []
            if not live:
                return _twiml_reply("No aircraft tracked for your team right now.")
            lines = [f"{a.get('tail_number','?')} {a.get('status','?')} {a.get('distance_nm',0):.1f}nm" for a in live[:5]]
            return _twiml_reply("Team aircraft:\n" + "\n".join(lines))
        if user:
            live = await tracker.get_live_aircraft(str(user.id)) or []
            if not live:
                return _twiml_reply("No aircraft tracked right now.")
            lines = [f"{a.get('tail_number','?')} {a.get('status','?')} {a.get('distance_nm',0):.1f}nm" for a in live[:5]]
            return _twiml_reply("Your aircraft:\n" + "\n".join(lines))

    if cmd == "ACK" and user:
        from models import NotificationLog
        logs = (
            db.query(NotificationLog)
            .filter(NotificationLog.user_id == user.id)
            .order_by(NotificationLog.sent_at.desc())
            .limit(1)
            .all()
        )
        if logs:
            logs[0].status = f"acked_sms"
            db.commit()
            return _twiml_reply("Alert acknowledged.")
        return _twiml_reply("No recent alerts to acknowledge.")

    # --- Team commands ---
    if not team:
        return _twiml_reply(f"Unknown command '{cmd}'. Reply HELP for commands.")

    # Find the member record
    member = None
    if user:
        member = db.query(TeamMember).filter(TeamMember.user_id == user.id, TeamMember.team_id == team.id).first()

    if cmd == "WHOSON":
        on_duty_members = []
        for m in team.members:
            if _is_member_on_duty(team.id, m.user_id, db):
                u = db.query(User).filter(User.id == m.user_id).first()
                on_duty_members.append(u.email.split("@")[0] if u else "?")
        if not on_duty_members:
            return _twiml_reply("Nobody is currently on duty.")
        return _twiml_reply("On duty: " + ", ".join(on_duty_members))

    if cmd == "ARRIVALS":
        now = datetime.utcnow()
        arrivals = db.query(ExpectedArrival).filter(
            ExpectedArrival.team_id == team.id,
            ExpectedArrival.status == "pending",
            ExpectedArrival.expected_at >= now,
        ).order_by(ExpectedArrival.expected_at.asc()).limit(5).all()
        if not arrivals:
            return _twiml_reply("No upcoming expected arrivals.")
        lines = []
        for a in arrivals:
            diff = a.expected_at - now
            mins = int(diff.total_seconds() / 60)
            lines.append(f"{a.tail_number} in {mins}min" + (f" — {a.notes}" if a.notes else ""))
        return _twiml_reply("Arrivals:\n" + "\n".join(lines))

    if cmd in ("DUTY",) and args:
        toggle = args[0].upper()
        if toggle == "ON":
            on_duty = True
        elif toggle == "OFF":
            on_duty = False
        else:
            return _twiml_reply("Usage: DUTY ON or DUTY OFF")
        if not user or not member:
            return _twiml_reply("Cannot find your team membership.")
        override = TeamDutyOverride(team_id=team.id, user_id=user.id, on_duty=on_duty, override_until=None)
        db.add(override)
        db.commit()
        return _twiml_reply(f"Duty status set to {'ON' if on_duty else 'OFF'}.")

    if cmd == "CLAIM":
        if not args:
            return _twiml_reply("Usage: CLAIM [tail number]")
        if not user or not member:
            return _twiml_reply("Cannot find your team membership.")
        tail = args[0].upper()
        now = datetime.utcnow()
        existing = db.query(AircraftClaim).filter(
            AircraftClaim.team_id == team.id,
            AircraftClaim.tail_number == tail,
            AircraftClaim.released_at.is_(None),
            AircraftClaim.expires_at > now,
        ).first()
        if existing and str(existing.claimed_by_user_id) != str(user.id):
            claimer = db.query(User).filter(User.id == existing.claimed_by_user_id).first()
            return _twiml_reply(f"{tail} already claimed by {claimer.email.split('@')[0] if claimer else '?'}.")
        claim = AircraftClaim(
            team_id=team.id,
            icao24="unknown",
            tail_number=tail,
            claimed_by_user_id=user.id,
            expires_at=now + timedelta(hours=2),
        )
        db.add(claim)
        db.commit()
        return _twiml_reply(f"You claimed {tail} for 2 hours.")

    if cmd == "UNCLAIM":
        if not user or not member:
            return _twiml_reply("Cannot find your team membership.")
        now = datetime.utcnow()
        claims = db.query(AircraftClaim).filter(
            AircraftClaim.team_id == team.id,
            AircraftClaim.claimed_by_user_id == user.id,
            AircraftClaim.released_at.is_(None),
            AircraftClaim.expires_at > now,
        ).all()
        for c in claims:
            c.released_at = now
        db.commit()
        if claims:
            return _twiml_reply(f"Released {len(claims)} claim(s).")
        return _twiml_reply("No active claims to release.")

    return _twiml_reply(f"Unknown command '{cmd}'. Reply HELP for commands.")


# ============================================================================
# STARTUP EVENT
# ============================================================================

@app.on_event("startup")
async def startup_event():
    """Start the global aircraft tracker on startup"""
    logger.info("Starting FinalPing Cloud Backend...")

    # Auto-migrate: add SDR range columns if missing
    try:
        with engine.connect() as conn:
            conn.execute(text("""
                ALTER TABLE airport_configs
                ADD COLUMN IF NOT EXISTS sdr_range_nm JSONB,
                ADD COLUMN IF NOT EXISTS sdr_range_updated_at TIMESTAMP;
            """))
            conn.commit()
    except Exception as e:
        logger.warning("SDR range migration skipped: %s", e)

    # Organizations: on duty, and who answered an alert. Before the tracker
    # starts, because it reads these with every batch of alerts.
    try:
        with engine.connect() as conn:
            # The old deploy is still serving while this one starts: never queue
            # behind its locks and stall everything that reads these tables.
            conn.execute(text("SET lock_timeout = '5s'"))
            for sql in (
                "ALTER TABLE organizations ADD COLUMN IF NOT EXISTS duty_only BOOLEAN NOT NULL DEFAULT FALSE",
                "ALTER TABLE org_members ADD COLUMN IF NOT EXISTS on_duty_until TIMESTAMP",
                "ALTER TABLE notification_logs ADD COLUMN IF NOT EXISTS acked_at TIMESTAMP",
                "ALTER TABLE notification_logs ADD COLUMN IF NOT EXISTS acked_by VARCHAR(120)",
            ):
                conn.execute(text(sql))
            conn.commit()
    except Exception as e:
        logger.warning("Organization duty/ack migration skipped: %s", e)

    # Recorded flights still in progress, for replay.
    try:
        _hist_db = SessionLocal()
        try:
            logger.info("Loaded %d open recorded flights", flight_history.load(_hist_db))
        finally:
            _hist_db.close()
    except Exception as e:
        logger.warning("Recorded flights not loaded: %s", e)

    # Flight paths for the Live Map, as they were before the restart.
    try:
        _trail_db = SessionLocal()
        try:
            logger.info("Loaded %d flight trails", flight_trails.load(_trail_db))
        finally:
            _trail_db.close()
    except Exception as e:
        logger.warning("Flight trails not loaded: %s", e)

    logger.info("Initializing global aircraft tracker...")
    # Which aircraft were on the ground or flying before the restart. Read
    # before tracking starts; each account's part is used as it is loaded.
    try:
        import tracker_memory
        _mem_db = SessionLocal()
        try:
            logger.info("Remembered %d aircraft from before the restart", tracker_memory.load(_mem_db))
        finally:
            _mem_db.close()
    except Exception as e:
        logger.warning("Tracker memory not loaded: %s", e)

    await tracker.start()

    # Load all existing users into the tracker
    db = SessionLocal()
    try:
        # `text` is the module's import. Importing it again here made it a
        # local name for all of startup_event, so every migration above this
        # line failed with "cannot access local variable 'text'" (2026-12-26).

        # Schema migrations — ADD COLUMN IF NOT EXISTS is idempotent on PostgreSQL
        migrations = [
            # Licenses
            "ALTER TABLE licenses ADD COLUMN IF NOT EXISTS stripe_subscription_id VARCHAR(255)",
            # Widen stripe_subscription_id if it was created as VARCHAR(20) in older schema
            "ALTER TABLE licenses ALTER COLUMN stripe_subscription_id TYPE VARCHAR(255)",
            # Aircraft — added v1.0.6
            "ALTER TABLE aircraft ADD COLUMN IF NOT EXISTS aircraft_type VARCHAR(100)",
            "ALTER TABLE aircraft ADD COLUMN IF NOT EXISTS alert_distances JSON",
            # AirportConfig — added v1.0.6
            "ALTER TABLE airport_configs ADD COLUMN IF NOT EXISTS runway_info JSON",
            "ALTER TABLE airport_configs ADD COLUMN IF NOT EXISTS approach_corridor_enabled BOOLEAN DEFAULT FALSE",
            "ALTER TABLE airport_configs ADD COLUMN IF NOT EXISTS approach_runway_heading FLOAT",
            # AirportConfig — SDR range persistence
            "ALTER TABLE airport_configs ADD COLUMN IF NOT EXISTS sdr_range_nm JSONB",
            "ALTER TABLE airport_configs ADD COLUMN IF NOT EXISTS sdr_range_updated_at TIMESTAMP",
            # TeamMember — added for custom roles
            "ALTER TABLE team_members ADD COLUMN IF NOT EXISTS custom_role_id UUID REFERENCES team_roles(id) ON DELETE SET NULL",
            # Users — ground station columns
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS gs_last_heartbeat TIMESTAMP",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS gs_device_key VARCHAR(64)",
            # Users — display name synced from website
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS display_name VARCHAR(255)",
            # TeamAirportConfig — multi-airport support
            "ALTER TABLE team_airport_configs ADD COLUMN IF NOT EXISTS is_active BOOLEAN DEFAULT FALSE",
            # Web app — per-event routing, receiver stats, multi-runway approach filter
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS routing JSON",
            # Web app: each aircraft's paint colour, the same on every device
            "ALTER TABLE aircraft ADD COLUMN IF NOT EXISTS paint_color VARCHAR(7)",
            # The free plan for feeding became its own capped plan (2026-11-19).
            "UPDATE licenses SET tier = 'feeder' WHERE license_key LIKE 'FP-FEEDER-%' AND tier <> 'feeder'",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS gs_stats JSON",
            # Organizations: whose own phone or email an alert went to.
            "ALTER TABLE notification_logs ADD COLUMN IF NOT EXISTS recipient VARCHAR(120)",
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS gs_feed JSON",
            "ALTER TABLE airport_configs ADD COLUMN IF NOT EXISTS approach_runway_headings JSON",
            "ALTER TABLE airport_configs ADD COLUMN IF NOT EXISTS away_field_alerts BOOLEAN DEFAULT FALSE",
            "ALTER TABLE airport_configs ADD COLUMN IF NOT EXISTS away_airports JSON",
            # New tables for teams v2
            """CREATE TABLE IF NOT EXISTS aircraft_claims (
                id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                team_id UUID NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
                icao24 VARCHAR(10) NOT NULL,
                tail_number VARCHAR(10),
                claimed_by_user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                claimed_at TIMESTAMP DEFAULT NOW(),
                expires_at TIMESTAMP NOT NULL,
                released_at TIMESTAMP,
                flight_note TEXT
            )""",
            """CREATE TABLE IF NOT EXISTS team_shifts (
                id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                team_id UUID NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
                name VARCHAR(100) NOT NULL,
                days_of_week JSON NOT NULL,
                start_time VARCHAR(5) NOT NULL,
                end_time VARCHAR(5) NOT NULL,
                timezone VARCHAR(50) DEFAULT 'UTC',
                color VARCHAR(7) DEFAULT '#22d3a3',
                created_at TIMESTAMP DEFAULT NOW()
            )""",
            """CREATE TABLE IF NOT EXISTS team_shift_members (
                id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                shift_id UUID NOT NULL REFERENCES team_shifts(id) ON DELETE CASCADE,
                user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE
            )""",
            """CREATE TABLE IF NOT EXISTS team_duty_overrides (
                id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                team_id UUID NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
                user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                on_duty BOOLEAN NOT NULL,
                override_until TIMESTAMP,
                created_at TIMESTAMP DEFAULT NOW()
            )""",
            """CREATE TABLE IF NOT EXISTS expected_arrivals (
                id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                team_id UUID NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
                tail_number VARCHAR(10) NOT NULL,
                icao24 VARCHAR(10),
                expected_at TIMESTAMP NOT NULL,
                notes TEXT,
                reminder_minutes INTEGER DEFAULT 30,
                status VARCHAR(20) DEFAULT 'pending',
                linked_icao24 VARCHAR(10),
                reminder_sent BOOLEAN DEFAULT FALSE,
                created_by_user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                created_at TIMESTAMP DEFAULT NOW()
            )""",
            """CREATE TABLE IF NOT EXISTS escalation_configs (
                id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                team_id UUID UNIQUE NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
                enabled BOOLEAN DEFAULT FALSE,
                first_escalation_minutes INTEGER DEFAULT 5,
                first_escalation_target VARCHAR(20) DEFAULT 'all_admins',
                second_escalation_minutes INTEGER DEFAULT 10,
                second_escalation_target VARCHAR(20) DEFAULT 'owner'
            )""",
            """CREATE TABLE IF NOT EXISTS alert_escalations (
                id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                team_id UUID NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
                aircraft_tail VARCHAR(10) NOT NULL,
                alert_type VARCHAR(50) NOT NULL,
                original_fired_at TIMESTAMP NOT NULL,
                escalation_level INTEGER NOT NULL,
                escalated_at TIMESTAMP DEFAULT NOW(),
                acked_by_user_id UUID REFERENCES users(id),
                acked_at TIMESTAMP
            )""",
            # ── Performance indexes on hot foreign keys (B10) — Postgres does
            # not auto-index FKs; these back the per-user / per-team queries.
            "CREATE INDEX IF NOT EXISTS idx_notiflog_user_sent ON notification_logs(user_id, sent_at DESC)",
            "CREATE INDEX IF NOT EXISTS idx_notiflog_sent ON notification_logs(sent_at)",
            "CREATE INDEX IF NOT EXISTS idx_aircraft_user ON aircraft(user_id)",
            "CREATE INDEX IF NOT EXISTS idx_integrations_user ON integrations(user_id)",
            "CREATE INDEX IF NOT EXISTS idx_alert_settings_user ON alert_settings(user_id)",
            "CREATE INDEX IF NOT EXISTS idx_airport_configs_user ON airport_configs(user_id)",
            "CREATE INDEX IF NOT EXISTS idx_saved_locations_user ON saved_locations(user_id)",
            "CREATE INDEX IF NOT EXISTS idx_team_members_team ON team_members(team_id)",
            "CREATE INDEX IF NOT EXISTS idx_team_members_user ON team_members(user_id)",
            "CREATE INDEX IF NOT EXISTS idx_team_channels_team ON team_channels(team_id)",
            "CREATE INDEX IF NOT EXISTS idx_team_aircraft_team ON team_aircraft(team_id)",
            "CREATE INDEX IF NOT EXISTS idx_team_alert_settings_team ON team_alert_settings(team_id)",
            "CREATE INDEX IF NOT EXISTS idx_aircraft_claims_team_icao ON aircraft_claims(team_id, icao24)",
            "CREATE INDEX IF NOT EXISTS idx_expected_arrivals_team ON expected_arrivals(team_id)",
            "CREATE INDEX IF NOT EXISTS idx_alert_escalations_team ON alert_escalations(team_id)",
            # ── Quiet-hours timezone (B9) — per-location IANA tz name when known.
            "ALTER TABLE airport_configs ADD COLUMN IF NOT EXISTS timezone VARCHAR(64)",
            # ── Retention (B12): prune notification logs older than 90 days so
            # the hottest table stays bounded.
            "DELETE FROM notification_logs WHERE sent_at < NOW() - INTERVAL '90 days'",
        ]
        for sql in migrations:
            try:
                db.execute(text(sql))
                db.commit()
            except Exception as mig_err:
                db.rollback()
                logger.warning("Migration skipped (%s): %s", sql[:60], mig_err)

        # Normalize legacy alert type labels
        db.execute(text("UPDATE notification_logs SET alert_type = '2nm' WHERE alert_type = '2.0nm'"))
        db.execute(text("UPDATE notification_logs SET alert_type = '5nm' WHERE alert_type = '5.0nm'"))
        db.execute(text("UPDATE notification_logs SET alert_type = '10nm' WHERE alert_type = '10.0nm'"))
        db.execute(text("UPDATE notification_logs SET alert_type = '15nm' WHERE alert_type = '15.0nm'"))
        db.execute(text("DELETE FROM alert_settings WHERE alert_type IN ('2.0nm', '5.0nm', '10.0nm', '15.0nm')"))
        db.commit()
        logger.info("Schema migrations complete")

        users = db.query(User).all()
        for user in users:
            try:
                await tracker.update_user_aircraft(str(user.id), db)
            except Exception as e:
                logger.error("Failed to load tracker for user %s: %s", user.id, e)
        logger.info("Loaded %d users into tracker", len(users))

        # Load team trackers
        from models import Team as TeamModel
        teams = db.query(TeamModel).all()
        for team in teams:
            try:
                await tracker.update_team_aircraft(str(team.id), db)
            except Exception as e:
                logger.error("Failed to load tracker for team %s: %s", team.id, e)
        logger.info("Loaded %d teams into tracker", len(teams))
        import tracker_memory
        tracker_memory.loading_done()
    except Exception as e:
        logger.error("Error loading users on startup: %s", e)
    finally:
        db.close()
    flight_calendars.start(tracker, SessionLocal)

    logger.info("FinalPing Cloud Backend ready!")


# ============================================================================
# TEAM HELPERS
# ============================================================================

def _channel_value(integration_type: str, config: dict) -> str:
    if integration_type == "sms":
        return config.get("to_phone", "")
    elif integration_type == "email":
        return config.get("to_email", "")
    elif integration_type == "telegram":
        return config.get("value", "")
    return config.get("webhook_url", "")


def _channel_config(integration_type: str, value: str) -> dict:
    if integration_type == "sms":
        return {"to_phone": value}
    elif integration_type == "email":
        return {"to_email": value}
    elif integration_type == "telegram":
        return {"value": value}
    return {"webhook_url": value}


def _user_is_owner(user: User, db: Session) -> bool:
    """Is this the internal owner tier?

    Tier lives on License, not User, and an account can own several License
    rows across duplicate User rows sharing one email, so check them all.
    """
    license_ids = [u.license_id for u in db.query(User).filter(
        User.email == user.email
    ).all() if u.license_id]
    if not license_ids:
        return False
    return db.query(License).filter(
        License.id.in_(license_ids),
        License.tier == "owner",
    ).first() is not None


def _get_user_team(user: User, db: Session) -> Team:
    # Use TeamMember as the source of truth — removing a member immediately revokes access
    member = db.query(TeamMember).filter(TeamMember.user_id == user.id).first()
    if not member:
        raise HTTPException(status_code=403, detail="Not a member of any team")
    team = db.query(Team).filter(Team.id == member.team_id).first()
    if not team:
        raise HTTPException(status_code=404, detail="Team not found")
    # Validate the team's license hasn't expired. The owner tier is internal and
    # never sold, so there is no subscription behind its team and nothing to
    # expire -- enforcing it here 403'd the owner out of every team endpoint.
    if not _user_is_owner(user, db):
        team_license = db.query(License).filter(License.id == team.license_id).first()
        if team_license and team_license.expires_at and team_license.expires_at + LICENSE_GRACE_PERIOD < datetime.utcnow():
            raise HTTPException(status_code=403, detail="team_license_expired")
    return team


def _build_team_response(team: Team, db: Session) -> dict:
    members = []
    for m in team.members:
        user = db.query(User).filter(User.id == m.user_id).first()
        custom_role = db.query(TeamRole).filter(TeamRole.id == m.custom_role_id).first() if m.custom_role_id else None
        members.append({
            "id": str(m.id),
            "user_id": str(m.user_id),
            "email": user.email if user else "",
            "role": m.role,
            "custom_role_id": str(m.custom_role_id) if m.custom_role_id else None,
            "custom_role_name": custom_role.name if custom_role else None,
            "custom_role_color": custom_role.color if custom_role else None,
            "joined_at": m.joined_at,
        })
    channels = [
        {
            "id": str(c.id),
            "integration_type": c.integration_type,
            "label": c.label,
            "value": _channel_value(c.integration_type, c.config),
            "enabled": c.enabled,
            "created_at": c.created_at,
        }
        for c in team.channels
    ]
    now = datetime.utcnow()
    pending_invites = [
        {
            "id": str(i.id),
            "token": i.token,
            "note": i.note,
            "expires_at": i.expires_at,
            "created_at": i.created_at,
        }
        for i in team.invite_tokens
        if i.used_at is None and i.expires_at > now
    ]
    roles = [
        {"id": str(r.id), "name": r.name, "permissions": r.permissions or [], "color": r.color}
        for r in team.roles
    ]
    license = db.query(License).filter(License.id == team.license_id).first()
    return {
        "id": str(team.id),
        "name": team.name,
        "license_tier": license.tier if license else "team-starter",
        "license_expires_at": license.expires_at.isoformat() if license and license.expires_at else None,
        "members": members,
        "channels": channels,
        "routing": team.routing or {},
        "pending_invites": pending_invites,
        "roles": roles,
        "created_at": team.created_at,
    }


# ============================================================================
# TEAM ENDPOINTS
# ============================================================================

@app.get("/api/teams/me")
async def get_my_team(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    team = _get_user_team(current_user, db)
    return _build_team_response(team, db)


@app.post("/api/teams/channels", status_code=201)
async def add_team_channel(
    body: TeamChannelCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    team = _get_user_team(current_user, db)
    _require_team_permission(current_user, team, db, "manage_channels")
    channel = TeamChannel(
        team_id=team.id,
        integration_type=body.integration_type,
        label=body.label,
        config=_channel_config(body.integration_type, body.value),
    )
    db.add(channel)
    db.commit()
    db.refresh(channel)
    return {
        "id": str(channel.id),
        "integration_type": channel.integration_type,
        "label": channel.label,
        "value": body.value,
        "enabled": channel.enabled,
        "created_at": channel.created_at,
    }


@app.delete("/api/teams/channels/{channel_id}", status_code=204)
async def remove_team_channel(
    channel_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    team = _get_user_team(current_user, db)
    _require_team_permission(current_user, team, db, "manage_channels")
    channel = db.query(TeamChannel).filter(
        TeamChannel.id == channel_id,
        TeamChannel.team_id == team.id
    ).first()
    if not channel:
        raise HTTPException(status_code=404, detail="Channel not found")
    # Remove channel from routing rules
    routing = dict(team.routing or {})
    for dist in routing:
        routing[dist] = [cid for cid in routing[dist] if cid != channel_id]
    team.routing = routing
    db.delete(channel)
    db.commit()
    return None


@app.put("/api/teams/routing")
async def update_team_routing(
    body: TeamRoutingUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    team = _get_user_team(current_user, db)
    _require_team_permission(current_user, team, db, "manage_routing")
    team.routing = body.routing
    db.commit()
    return {"routing": team.routing}


@app.post("/api/teams/invite")
async def invite_team_member(
    body: TeamInviteRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    team = _get_user_team(current_user, db)
    license = db.query(License).filter(License.id == team.license_id).first()
    if not license:
        raise HTTPException(status_code=500, detail="Team license not found")

    resend_key = os.getenv("RESEND_API_KEY")
    if resend_key:
        html = f"""
        <div style="font-family:Arial,sans-serif;max-width:520px;margin:0 auto;">
          <div style="background:#0f1117;padding:32px;border-radius:12px;">
            <h2 style="color:#0ea5e9;margin:0 0 8px">You've been invited to FinalPing for Teams</h2>
            <p style="color:#9ca3af;margin:0 0 24px;font-size:14px;line-height:1.6">
              {current_user.email} has invited you to join their team on FinalPing for Teams —
              real-time aircraft proximity alerts for your whole crew.
            </p>
            <div style="background:#1a2030;border:1px solid #2d3748;border-radius:8px;padding:16px;margin-bottom:24px;">
              <div style="font-size:11px;color:#4b5563;text-transform:uppercase;letter-spacing:.08em;margin-bottom:6px">Your Team License Key</div>
              <div style="font-size:18px;font-weight:700;color:#f9fafb;letter-spacing:.05em">{license.license_key}</div>
            </div>
            <p style="color:#9ca3af;font-size:13px;line-height:1.6;margin:0 0 20px">
              1. Download <strong style="color:#f9fafb">FinalPing for Teams</strong> at finalpingapp.com/download<br>
              2. Open the app and click <strong style="color:#f9fafb">Activate License</strong><br>
              3. Enter the key above and your email address to join the team
            </p>
            <hr style="border-color:#2d3748;margin:20px 0">
            <p style="color:#4b5563;font-size:12px;margin:0">
              Sent by <a href="https://finalpingapp.com" style="color:#0ea5e9">FinalPing</a>
            </p>
          </div>
        </div>
        """
        try:
            async with httpx.AsyncClient() as client:
                await client.post(
                    "https://api.resend.com/emails",
                    headers={"Authorization": f"Bearer {resend_key}", "Content-Type": "application/json"},
                    json={
                        "from": "FinalPing <noreply@finalpingapp.com>",
                        "to": [body.email],
                        "subject": f"You've been invited to join FinalPing for Teams",
                        "html": html,
                    },
                    timeout=10.0,
                )
        except Exception as e:
            logger.warning("Invite email failed (non-critical): %s", e)

    logger.info("Team invite sent to %s by %s", body.email, current_user.email)
    return {"message": f"Invite sent to {body.email}"}


@app.delete("/api/teams/members/{member_id}", status_code=204)
async def remove_team_member(
    member_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    team = _get_user_team(current_user, db)
    caller = db.query(TeamMember).filter(
        TeamMember.team_id == team.id,
        TeamMember.user_id == current_user.id
    ).first()
    if not caller or caller.role not in ("owner", "admin"):
        raise HTTPException(status_code=403, detail="Only owners and admins can remove members")
    member = db.query(TeamMember).filter(
        TeamMember.id == member_id,
        TeamMember.team_id == team.id
    ).first()
    if not member:
        raise HTTPException(status_code=404, detail="Member not found")
    if member.role == "owner":
        raise HTTPException(status_code=403, detail="Cannot remove the team owner")
    db.delete(member)
    db.commit()
    return None


@app.post("/api/teams/invites", status_code=201)
async def generate_team_invite(
    body: TeamInviteCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    import secrets
    team = _get_user_team(current_user, db)
    caller = db.query(TeamMember).filter(TeamMember.team_id == team.id, TeamMember.user_id == current_user.id).first()
    if not caller or caller.role not in ("owner", "admin"):
        raise HTTPException(status_code=403, detail="Only owners and admins can generate invite codes")
    raw = secrets.token_hex(6).upper()
    token = f"FPTI-{raw[0:4]}-{raw[4:8]}-{raw[8:12]}"
    invite = TeamInviteToken(
        team_id=team.id,
        token=token,
        created_by=current_user.id,
        note=body.note,
        expires_at=datetime.utcnow() + timedelta(hours=48),
    )
    db.add(invite)
    db.commit()
    db.refresh(invite)
    return {"id": str(invite.id), "token": invite.token, "note": invite.note, "expires_at": invite.expires_at, "created_at": invite.created_at}


@app.get("/api/teams/invites")
async def list_team_invites(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    team = _get_user_team(current_user, db)
    now = datetime.utcnow()
    invites = db.query(TeamInviteToken).filter(
        TeamInviteToken.team_id == team.id,
        TeamInviteToken.used_at.is_(None),
        TeamInviteToken.expires_at > now,
    ).order_by(TeamInviteToken.created_at.desc()).all()
    return [{"id": str(i.id), "token": i.token, "note": i.note, "expires_at": i.expires_at, "created_at": i.created_at} for i in invites]


@app.delete("/api/teams/invites/{invite_id}", status_code=204)
async def revoke_team_invite(
    invite_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    team = _get_user_team(current_user, db)
    caller = db.query(TeamMember).filter(TeamMember.team_id == team.id, TeamMember.user_id == current_user.id).first()
    if not caller or caller.role not in ("owner", "admin"):
        raise HTTPException(status_code=403, detail="Only owners and admins can revoke invites")
    invite = db.query(TeamInviteToken).filter(TeamInviteToken.id == invite_id, TeamInviteToken.team_id == team.id).first()
    if not invite:
        raise HTTPException(status_code=404, detail="Invite not found")
    db.delete(invite)
    db.commit()
    return None


@app.post("/api/teams/activate-invite", response_model=TokenResponse, dependencies=[Depends(require_website)])
@limiter.limit("10/minute")
async def activate_team_invite(
    request: Request,
    body: TeamActivateInviteRequest,
    db: Session = Depends(get_db)
):
    body.email = body.email.lower().strip()
    now = datetime.utcnow()
    invite = db.query(TeamInviteToken).filter(
        TeamInviteToken.token == body.token.upper().strip(),
        TeamInviteToken.used_at.is_(None),
        TeamInviteToken.expires_at > now,
    ).first()
    if not invite:
        raise HTTPException(status_code=404, detail="Invalid or expired invite code")
    team = db.query(Team).filter(Team.id == invite.team_id).first()
    if not team:
        raise HTTPException(status_code=404, detail="Team not found")
    license = db.query(License).filter(License.id == team.license_id).first()
    if not license:
        raise HTTPException(status_code=404, detail="Team license not found")
    user = db.query(User).filter(User.email == body.email).first()
    if not user:
        user = User(email=body.email, license_id=license.id, created_at=datetime.utcnow())
        db.add(user)
        db.commit()
        db.refresh(user)
    elif user.license_id != license.id:
        user.license_id = license.id
        db.commit()
    existing = db.query(TeamMember).filter(TeamMember.team_id == team.id, TeamMember.user_id == user.id).first()
    if not existing:
        db.add(TeamMember(team_id=team.id, user_id=user.id, role="member"))
        db.commit()
    invite.used_at = now
    invite.used_by_user_id = user.id
    db.commit()
    access_token = create_access_token(str(user.id))
    return TokenResponse(access_token=access_token, token_type="bearer", user_id=str(user.id), email=user.email, license_tier=license.tier, expires_at=license.expires_at)


@app.get("/api/teams/roles")
async def get_team_roles(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    team = _get_user_team(current_user, db)
    roles = db.query(TeamRole).filter(TeamRole.team_id == team.id).all()
    return [{"id": str(r.id), "name": r.name, "permissions": r.permissions or [], "color": r.color} for r in roles]


@app.post("/api/teams/roles", status_code=201)
async def create_team_role(
    body: TeamRoleCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    team = _get_user_team(current_user, db)
    caller = db.query(TeamMember).filter(TeamMember.team_id == team.id, TeamMember.user_id == current_user.id).first()
    if not caller or caller.role != "owner":
        raise HTTPException(status_code=403, detail="Only the owner can create roles")
    role = TeamRole(team_id=team.id, name=body.name, permissions=body.permissions, color=body.color)
    db.add(role)
    db.commit()
    db.refresh(role)
    return {"id": str(role.id), "name": role.name, "permissions": role.permissions or [], "color": role.color}


@app.put("/api/teams/roles/{role_id}")
async def update_team_role(
    role_id: str,
    body: TeamRoleUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    team = _get_user_team(current_user, db)
    caller = db.query(TeamMember).filter(TeamMember.team_id == team.id, TeamMember.user_id == current_user.id).first()
    if not caller or caller.role != "owner":
        raise HTTPException(status_code=403, detail="Only the owner can edit roles")
    role = db.query(TeamRole).filter(TeamRole.id == role_id, TeamRole.team_id == team.id).first()
    if not role:
        raise HTTPException(status_code=404, detail="Role not found")
    if body.name is not None:
        role.name = body.name
    if body.permissions is not None:
        role.permissions = body.permissions
    if body.color is not None:
        role.color = body.color
    db.commit()
    db.refresh(role)
    return {"id": str(role.id), "name": role.name, "permissions": role.permissions or [], "color": role.color}


@app.delete("/api/teams/roles/{role_id}", status_code=204)
async def delete_team_role(
    role_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    team = _get_user_team(current_user, db)
    caller = db.query(TeamMember).filter(TeamMember.team_id == team.id, TeamMember.user_id == current_user.id).first()
    if not caller or caller.role != "owner":
        raise HTTPException(status_code=403, detail="Only the owner can delete roles")
    role = db.query(TeamRole).filter(TeamRole.id == role_id, TeamRole.team_id == team.id).first()
    if not role:
        raise HTTPException(status_code=404, detail="Role not found")
    db.query(TeamMember).filter(TeamMember.custom_role_id == role.id).update({"custom_role_id": None})
    db.delete(role)
    db.commit()
    return None


@app.put("/api/teams/members/{member_id}/role")
async def update_member_role(
    member_id: str,
    body: AssignMemberRoleRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    team = _get_user_team(current_user, db)
    caller = db.query(TeamMember).filter(TeamMember.team_id == team.id, TeamMember.user_id == current_user.id).first()
    if not caller or caller.role not in ("owner", "admin"):
        raise HTTPException(status_code=403, detail="Only owners and admins can assign roles")
    member = db.query(TeamMember).filter(TeamMember.id == member_id, TeamMember.team_id == team.id).first()
    if not member:
        raise HTTPException(status_code=404, detail="Member not found")
    if member.role == "owner":
        raise HTTPException(status_code=403, detail="Cannot change the owner's role")
    if body.role:
        if body.role not in ("admin", "member"):
            raise HTTPException(status_code=400, detail="Use 'admin' or 'member'")
        member.role = body.role
        member.custom_role_id = None
    elif body.custom_role_id:
        custom_role = db.query(TeamRole).filter(TeamRole.id == body.custom_role_id, TeamRole.team_id == team.id).first()
        if not custom_role:
            raise HTTPException(status_code=404, detail="Custom role not found")
        member.custom_role_id = custom_role.id
    db.commit()
    user = db.query(User).filter(User.id == member.user_id).first()
    custom_role = db.query(TeamRole).filter(TeamRole.id == member.custom_role_id).first() if member.custom_role_id else None
    return {
        "id": str(member.id), "user_id": str(member.user_id), "email": user.email if user else "",
        "role": member.role, "custom_role_id": str(member.custom_role_id) if member.custom_role_id else None,
        "custom_role_name": custom_role.name if custom_role else None, "custom_role_color": custom_role.color if custom_role else None,
        "joined_at": member.joined_at,
    }


@app.get("/api/teams/activity")
async def get_team_activity(
    limit: int = 50,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    from models import NotificationLog
    team = _get_user_team(current_user, db)
    member_user_ids = [m.user_id for m in team.members]
    logs = (
        db.query(NotificationLog)
        .filter(NotificationLog.user_id.in_(member_user_ids))
        .order_by(NotificationLog.sent_at.desc())
        .limit(limit)
        .all()
    )
    return [
        {
            "id": str(l.id),
            "aircraft_tail": l.aircraft_tail,
            "alert_type": l.alert_type,
            "message": l.message,
            "integration_type": l.integration_type,
            "status": l.status,
            "sent_at": l.sent_at,
        }
        for l in logs
    ]


# ============================================================================
# TEAM-SCOPED AIRCRAFT (isolated from personal user aircraft)
# ============================================================================

@app.get("/api/teams/aircraft", response_model=List[AircraftResponse])
async def get_team_aircraft(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    team = _get_user_team(current_user, db)
    aircraft = db.query(TeamAircraft).filter(
        TeamAircraft.team_id == team.id,
        TeamAircraft.active == True
    ).all()
    return [
        AircraftResponse(
            id=str(a.id), tail_number=a.tail_number, icao24=a.icao24,
            friendly_name=a.friendly_name, aircraft_type=a.aircraft_type,
            alert_distances=a.alert_distances, active=a.active, created_at=a.created_at
        )
        for a in aircraft
    ]


@app.post("/api/teams/aircraft", response_model=AircraftResponse, status_code=201)
async def add_team_aircraft(
    aircraft_data: AircraftCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    team = _get_user_team(current_user, db)
    _require_team_permission(current_user, team, db, "manage_aircraft")
    tier = get_user_tier(current_user, db)
    limit = get_tier_limit(tier, "aircraft")
    if limit is not None:
        count = db.query(TeamAircraft).filter(TeamAircraft.team_id == team.id, TeamAircraft.active == True).count()
        if count >= limit:
            raise HTTPException(status_code=403, detail=f"Your {tier} plan allows up to {limit} aircraft.")
    existing = db.query(TeamAircraft).filter(
        TeamAircraft.team_id == team.id,
        TeamAircraft.tail_number == aircraft_data.tail_number,
        TeamAircraft.active == True
    ).first()
    if existing:
        raise HTTPException(status_code=400, detail="Aircraft already exists")
    aircraft = TeamAircraft(
        team_id=team.id,
        tail_number=aircraft_data.tail_number,
        icao24=aircraft_data.icao24,
        friendly_name=aircraft_data.friendly_name,
        aircraft_type=aircraft_data.aircraft_type,
        alert_distances=aircraft_data.alert_distances,
        active=True,
        created_at=datetime.utcnow()
    )
    db.add(aircraft)
    db.commit()
    db.refresh(aircraft)
    await tracker.update_team_aircraft(str(team.id), db)
    return AircraftResponse(
        id=str(aircraft.id), tail_number=aircraft.tail_number, icao24=aircraft.icao24,
        friendly_name=aircraft.friendly_name, aircraft_type=aircraft.aircraft_type,
        alert_distances=aircraft.alert_distances, active=aircraft.active, created_at=aircraft.created_at
    )


@app.put("/api/teams/aircraft/{aircraft_id}", response_model=AircraftResponse)
async def update_team_aircraft(
    aircraft_id: str,
    aircraft_data: AircraftUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    team = _get_user_team(current_user, db)
    _require_team_permission(current_user, team, db, "manage_aircraft")
    aircraft = db.query(TeamAircraft).filter(
        TeamAircraft.id == aircraft_id,
        TeamAircraft.team_id == team.id,
        TeamAircraft.active == True
    ).first()
    if not aircraft:
        raise HTTPException(status_code=404, detail="Aircraft not found")
    if aircraft_data.tail_number is not None:
        aircraft.tail_number = aircraft_data.tail_number
    if aircraft_data.icao24 is not None:
        aircraft.icao24 = aircraft_data.icao24
    if aircraft_data.friendly_name is not None:
        aircraft.friendly_name = aircraft_data.friendly_name
    if aircraft_data.aircraft_type is not None:
        aircraft.aircraft_type = aircraft_data.aircraft_type
    if aircraft_data.alert_distances is not None:
        aircraft.alert_distances = aircraft_data.alert_distances
    db.commit()
    db.refresh(aircraft)
    await tracker.update_team_aircraft(str(team.id), db)
    return AircraftResponse(
        id=str(aircraft.id), tail_number=aircraft.tail_number, icao24=aircraft.icao24,
        friendly_name=aircraft.friendly_name, aircraft_type=aircraft.aircraft_type,
        alert_distances=aircraft.alert_distances, active=aircraft.active, created_at=aircraft.created_at
    )


@app.delete("/api/teams/aircraft/{aircraft_id}")
async def delete_team_aircraft(
    aircraft_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    team = _get_user_team(current_user, db)
    _require_team_permission(current_user, team, db, "manage_aircraft")
    aircraft = db.query(TeamAircraft).filter(
        TeamAircraft.id == aircraft_id,
        TeamAircraft.team_id == team.id
    ).first()
    if not aircraft:
        raise HTTPException(status_code=404, detail="Aircraft not found")
    db.delete(aircraft)
    db.commit()
    await tracker.update_team_aircraft(str(team.id), db)
    return {"message": "Aircraft deleted"}


@app.get("/api/teams/aircraft/live", response_model=List[LiveAircraftResponse])
async def get_team_live_aircraft(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    team = _get_user_team(current_user, db)
    aircraft_data = await tracker.get_live_aircraft(f"team:{team.id}")
    return aircraft_data


# ============================================================================
# TEAM-SCOPED AIRPORT CONFIG (isolated from personal user airport config)
# ============================================================================

@app.get("/api/teams/airport/config")
async def get_team_airport_config(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    team = _get_user_team(current_user, db)
    config = db.query(TeamAirportConfig).filter(TeamAirportConfig.team_id == team.id).first()
    if not config:
        raise HTTPException(status_code=404, detail="No airport configuration found")
    return {
        "id": str(config.id),
        "airport_code": config.airport_code,
        "airport_name": config.airport_name,
        "latitude": config.latitude,
        "longitude": config.longitude,
        "elevation_ft_msl": config.elevation_ft_msl,
        "radius_nm": config.radius_nm,
        "floor_ft_agl": config.floor_ft_agl,
        "ceiling_ft_agl": config.ceiling_ft_agl,
        "query_radius_nm": config.query_radius_nm,
        "detection_radius_nm": config.query_radius_nm,
        "polling_interval_seconds": config.radius_nm or "10",
        "alert_distances_nm": config.alert_distances_nm,
        "runway_info": config.runway_info,
        "approach_corridor_enabled": config.approach_corridor_enabled,
        "approach_runway_heading": config.approach_runway_heading,
        "quiet_hours_enabled": config.quiet_hours_enabled,
        "quiet_hours_start": config.quiet_hours_start,
        "quiet_hours_end": config.quiet_hours_end,
        "created_at": config.created_at,
        "updated_at": config.updated_at,
    }


@app.post("/api/teams/airport/config")
async def save_team_airport_config(
    config_data: dict,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    team = _get_user_team(current_user, db)
    lat = config_data.get("latitude")
    lon = config_data.get("longitude")
    elevation = config_data.get("elevation_ft_msl")
    if lat and lon and (not elevation or elevation == 0):
        try:
            import httpx
            resp = httpx.get(f"https://api.open-meteo.com/v1/elevation?latitude={lat}&longitude={lon}", timeout=5)
            if resp.status_code == 200:
                elev_meters = resp.json().get("elevation", [0])[0]
                elevation = int(elev_meters * 3.28084)
        except Exception as e:
            logger.warning("Failed to auto-detect elevation for team config: %s", e)
            elevation = config_data.get("elevation_ft_msl", 0)
    config = db.query(TeamAirportConfig).filter(TeamAirportConfig.team_id == team.id).first()
    if config:
        config.airport_code = config_data.get("airport_code", config.airport_code)
        config.airport_name = config_data.get("airport_name", config.airport_name)
        config.latitude = str(config_data.get("latitude", config.latitude))
        config.longitude = str(config_data.get("longitude", config.longitude))
        if elevation:
            config.elevation_ft_msl = elevation
        config.query_radius_nm = str(config_data.get("detection_radius_nm", config.query_radius_nm))
        config.radius_nm = str(config_data.get("polling_interval_seconds", config.radius_nm))
        config.quiet_hours_enabled = config_data.get("quiet_hours_enabled", config.quiet_hours_enabled)
        config.quiet_hours_start = config_data.get("quiet_hours_start", config.quiet_hours_start)
        config.quiet_hours_end = config_data.get("quiet_hours_end", config.quiet_hours_end)
        if "alert_distances_nm" in config_data:
            config.alert_distances_nm = [str(d) for d in config_data["alert_distances_nm"]]
        if "runway_info" in config_data:
            config.runway_info = config_data["runway_info"]
        if "approach_corridor_enabled" in config_data:
            config.approach_corridor_enabled = config_data["approach_corridor_enabled"]
        if "approach_runway_heading" in config_data:
            config.approach_runway_heading = config_data["approach_runway_heading"]
        config.updated_at = datetime.utcnow()
    else:
        config = TeamAirportConfig(
            team_id=team.id,
            airport_code=config_data.get("airport_code", ""),
            airport_name=config_data.get("airport_name", ""),
            latitude=str(config_data.get("latitude", "0")),
            longitude=str(config_data.get("longitude", "0")),
            elevation_ft_msl=elevation or config_data.get("elevation_ft_msl", 0),
            query_radius_nm=str(config_data.get("detection_radius_nm", "100.0")),
            radius_nm=str(config_data.get("polling_interval_seconds", "10")),
            alert_distances_nm=[str(d) for d in config_data.get("alert_distances_nm", [10.0, 5.0, 2.0])],
            runway_info=config_data.get("runway_info", []),
            approach_corridor_enabled=config_data.get("approach_corridor_enabled", False),
            approach_runway_heading=config_data.get("approach_runway_heading"),
            quiet_hours_enabled=config_data.get("quiet_hours_enabled", False),
            quiet_hours_start=config_data.get("quiet_hours_start", "23:00"),
            quiet_hours_end=config_data.get("quiet_hours_end", "06:00"),
            created_at=datetime.utcnow(),
            updated_at=datetime.utcnow()
        )
        db.add(config)
    db.commit()
    db.refresh(config)

    # Clean up team alert settings for distances that were removed
    if "alert_distances_nm" in config_data:
        try:
            valid_types = {f"{int(float(d))}nm" if float(d) == int(float(d)) else f"{float(d)}nm"
                          for d in config_data["alert_distances_nm"]}
            valid_types.add("landing")
            for setting in list(team.alert_settings):
                if setting.alert_type not in valid_types:
                    db.delete(setting)
            db.commit()
        except Exception as e:
            logger.warning("Failed to clean up orphaned team alert settings: %s", e)

    await tracker.update_team_aircraft(str(team.id), db)
    return {"message": "Configuration saved successfully", "id": str(config.id)}


@app.delete("/api/teams/airport/config")
async def delete_team_airport_config(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    team = _get_user_team(current_user, db)
    config = db.query(TeamAirportConfig).filter(TeamAirportConfig.team_id == team.id).first()
    if not config:
        raise HTTPException(status_code=404, detail="No airport configuration found")
    db.delete(config)
    db.commit()
    return {"message": "Airport configuration deleted"}


# ============================================================================
# TEAM-SCOPED ALERT SETTINGS (isolated from personal user alert settings)
# ============================================================================

@app.get("/api/teams/alert-settings", response_model=List[AlertSettingResponse])
async def get_team_alert_settings(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    team = _get_user_team(current_user, db)
    settings = db.query(TeamAlertSetting).filter(TeamAlertSetting.team_id == team.id).all()
    return [
        AlertSettingResponse(
            id=str(s.id), alert_type=s.alert_type, enabled=s.enabled,
            message_template=s.message_template, created_at=s.created_at
        )
        for s in settings
    ]


@app.post("/api/teams/alert-settings", response_model=AlertSettingResponse)
async def save_team_alert_setting(
    setting_data: AlertSettingCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    team = _get_user_team(current_user, db)
    _require_team_permission(current_user, team, db, "manage_alerts")
    existing = db.query(TeamAlertSetting).filter(
        TeamAlertSetting.team_id == team.id,
        TeamAlertSetting.alert_type == setting_data.alert_type
    ).first()
    if existing:
        existing.enabled = setting_data.enabled
        existing.message_template = setting_data.message_template
        db.commit()
        db.refresh(existing)
        setting = existing
    else:
        setting = TeamAlertSetting(
            team_id=team.id,
            alert_type=setting_data.alert_type,
            enabled=setting_data.enabled,
            message_template=setting_data.message_template,
            created_at=datetime.utcnow()
        )
        db.add(setting)
        db.commit()
        db.refresh(setting)
    return AlertSettingResponse(
        id=str(setting.id), alert_type=setting.alert_type, enabled=setting.enabled,
        message_template=setting.message_template, created_at=setting.created_at
    )


# ============================================================================
# TEAM MULTI-AIRPORT
# ============================================================================

@app.get("/api/teams/airports")
async def get_team_airports(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    team = _get_user_team(current_user, db)
    configs = db.query(TeamAirportConfig).filter(TeamAirportConfig.team_id == team.id).all()
    return [_serialize_team_airport(c) for c in configs]


@app.post("/api/teams/airports", status_code=201)
async def add_team_airport(request: Request, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    team = _get_user_team(current_user, db)
    _require_team_permission(current_user, team, db, "manage_airport")
    body = await request.json()
    existing_count = db.query(TeamAirportConfig).filter(TeamAirportConfig.team_id == team.id).count()
    config = TeamAirportConfig(
        team_id=team.id,
        airport_code=body.get("airport_code"),
        airport_name=body.get("airport_name"),
        latitude=str(body.get("latitude", "0")),
        longitude=str(body.get("longitude", "0")),
        elevation_ft_msl=int(body.get("elevation_ft_msl", 0)),
        radius_nm=str(body.get("radius_nm", "4.0")),
        floor_ft_agl=int(body.get("floor_ft_agl", 0)),
        ceiling_ft_agl=int(body.get("ceiling_ft_agl", 2500)),
        query_radius_nm=str(body.get("query_radius_nm", "100.0")),
        alert_distances_nm=body.get("alert_distances_nm", ["10.0", "5.0", "2.0"]),
        quiet_hours_enabled=body.get("quiet_hours_enabled", True),
        quiet_hours_start=body.get("quiet_hours_start", "23:00"),
        quiet_hours_end=body.get("quiet_hours_end", "06:00"),
        is_active=existing_count == 0,  # first airport auto-activates
    )
    db.add(config)
    db.commit()
    db.refresh(config)
    return _serialize_team_airport(config)


@app.put("/api/teams/airports/{airport_id}")
async def update_team_airport(airport_id: str, request: Request, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    team = _get_user_team(current_user, db)
    _require_team_permission(current_user, team, db, "manage_airport")
    config = db.query(TeamAirportConfig).filter(TeamAirportConfig.id == airport_id, TeamAirportConfig.team_id == team.id).first()
    if not config:
        raise HTTPException(status_code=404, detail="Airport not found")
    body = await request.json()
    for field in ["airport_code", "airport_name", "latitude", "longitude", "elevation_ft_msl",
                  "radius_nm", "floor_ft_agl", "ceiling_ft_agl", "query_radius_nm",
                  "alert_distances_nm", "quiet_hours_enabled", "quiet_hours_start", "quiet_hours_end"]:
        if field in body:
            setattr(config, field, body[field])
    db.commit()
    db.refresh(config)
    return _serialize_team_airport(config)


@app.put("/api/teams/airports/{airport_id}/active", status_code=204)
async def set_active_team_airport(airport_id: str, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    team = _get_user_team(current_user, db)
    _require_team_permission(current_user, team, db, "manage_airport")
    configs = db.query(TeamAirportConfig).filter(TeamAirportConfig.team_id == team.id).all()
    for c in configs:
        c.is_active = (str(c.id) == airport_id)
    db.commit()
    await tracker.update_team_aircraft(str(team.id), db)


@app.delete("/api/teams/airports/{airport_id}", status_code=204)
async def delete_team_airport(airport_id: str, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    team = _get_user_team(current_user, db)
    _require_team_permission(current_user, team, db, "manage_airport")
    config = db.query(TeamAirportConfig).filter(TeamAirportConfig.id == airport_id, TeamAirportConfig.team_id == team.id).first()
    if not config:
        raise HTTPException(status_code=404, detail="Airport not found")
    db.delete(config)
    db.commit()


def _serialize_team_airport(c: TeamAirportConfig) -> dict:
    return {
        "id": str(c.id),
        "airport_code": c.airport_code,
        "airport_name": c.airport_name,
        "latitude": c.latitude,
        "longitude": c.longitude,
        "elevation_ft_msl": c.elevation_ft_msl,
        "radius_nm": c.radius_nm,
        "floor_ft_agl": c.floor_ft_agl,
        "ceiling_ft_agl": c.ceiling_ft_agl,
        "query_radius_nm": c.query_radius_nm,
        "alert_distances_nm": c.alert_distances_nm or ["10.0", "5.0", "2.0"],
        "quiet_hours_enabled": c.quiet_hours_enabled,
        "quiet_hours_start": c.quiet_hours_start,
        "quiet_hours_end": c.quiet_hours_end,
        "is_active": c.is_active or False,
        "created_at": c.created_at,
    }


def _require_team_permission(user: User, team: Team, db: Session, permission: str):
    member = db.query(TeamMember).filter(TeamMember.user_id == user.id, TeamMember.team_id == team.id).first()
    if not member:
        raise HTTPException(status_code=403, detail="Not a team member")
    if member.role == "owner":
        return  # owners always have all permissions
    # Check custom role permissions
    if member.custom_role_id:
        role = db.query(TeamRole).filter(TeamRole.id == member.custom_role_id).first()
        if role and permission in (role.permissions or []):
            return
    # Default admin permissions
    admin_permissions = ["manage_channels", "manage_routing", "manage_aircraft", "manage_airport",
                         "manage_alerts", "manage_shifts", "claim_aircraft", "ack_alerts",
                         "view_activity", "manage_arrivals"]
    if member.role == "admin" and permission in admin_permissions:
        return
    # Default member permissions
    member_permissions = ["claim_aircraft", "ack_alerts", "view_activity", "manage_arrivals"]
    if member.role == "member" and permission in member_permissions:
        return
    raise HTTPException(status_code=403, detail=f"Missing permission: {permission}")


# ============================================================================
# TEAM CLAIMS
# ============================================================================

@app.get("/api/teams/claims")
async def get_team_claims(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    team = _get_user_team(current_user, db)
    now = datetime.utcnow()
    claims = db.query(AircraftClaim).filter(
        AircraftClaim.team_id == team.id,
        AircraftClaim.released_at.is_(None),
        AircraftClaim.expires_at > now,
    ).all()
    result = []
    for c in claims:
        user = db.query(User).filter(User.id == c.claimed_by_user_id).first()
        result.append({
            "id": str(c.id),
            "icao24": c.icao24,
            "tail_number": c.tail_number,
            "claimed_by_user_id": str(c.claimed_by_user_id),
            "claimed_by_email": user.email if user else "",
            "claimed_at": c.claimed_at,
            "expires_at": c.expires_at,
            "flight_note": c.flight_note,
        })
    return result


@app.post("/api/teams/claims", status_code=201)
async def claim_aircraft(request: Request, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    team = _get_user_team(current_user, db)
    _require_team_permission(current_user, team, db, "claim_aircraft")
    body = await request.json()
    icao24 = body.get("icao24", "").lower().strip()
    if not icao24:
        raise HTTPException(status_code=400, detail="icao24 required")
    # Release any existing claim on this aircraft from this team
    now = datetime.utcnow()
    existing = db.query(AircraftClaim).filter(
        AircraftClaim.team_id == team.id,
        AircraftClaim.icao24 == icao24,
        AircraftClaim.released_at.is_(None),
        AircraftClaim.expires_at > now,
    ).first()
    if existing:
        if str(existing.claimed_by_user_id) != str(current_user.id):
            user = db.query(User).filter(User.id == existing.claimed_by_user_id).first()
            raise HTTPException(status_code=409, detail=f"Already claimed by {user.email if user else 'another member'}")
        return {"message": "Already claimed by you"}
    claim = AircraftClaim(
        team_id=team.id,
        icao24=icao24,
        tail_number=body.get("tail_number"),
        claimed_by_user_id=current_user.id,
        expires_at=now + timedelta(hours=2),
        flight_note=body.get("note"),
    )
    db.add(claim)
    db.commit()
    db.refresh(claim)
    return {"id": str(claim.id), "icao24": icao24, "claimed_at": claim.claimed_at, "expires_at": claim.expires_at}


@app.delete("/api/teams/claims/{icao24}", status_code=204)
async def release_claim(icao24: str, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    team = _get_user_team(current_user, db)
    now = datetime.utcnow()
    claim = db.query(AircraftClaim).filter(
        AircraftClaim.team_id == team.id,
        AircraftClaim.icao24 == icao24.lower(),
        AircraftClaim.released_at.is_(None),
        AircraftClaim.expires_at > now,
    ).first()
    if claim:
        claim.released_at = now
        db.commit()


# ============================================================================
# TEAM SHIFTS & ON-DUTY
# ============================================================================

def _is_member_on_duty(team_id, user_id: str, db: Session) -> bool:
    now = datetime.utcnow()
    # Check manual override first (most recent wins)
    override = db.query(TeamDutyOverride).filter(
        TeamDutyOverride.team_id == team_id,
        TeamDutyOverride.user_id == user_id,
    ).order_by(TeamDutyOverride.created_at.desc()).first()
    if override:
        if override.override_until is None or override.override_until > now:
            return override.on_duty
    # Check shift schedule
    import pytz
    weekday = now.weekday()  # 0=Mon
    shifts = db.query(TeamShift).filter(TeamShift.team_id == team_id).all()
    for shift in shifts:
        if weekday not in (shift.days_of_week or []):
            continue
        try:
            tz = pytz.timezone(shift.timezone or "UTC")
            local_now = now.replace(tzinfo=pytz.utc).astimezone(tz)
            local_time = local_now.strftime("%H:%M")
            if shift.start_time <= local_time <= shift.end_time:
                assigned = db.query(TeamShiftMember).filter(
                    TeamShiftMember.shift_id == shift.id,
                    TeamShiftMember.user_id == user_id,
                ).first()
                if assigned:
                    return True
        except Exception:
            pass
    return False


@app.get("/api/teams/on-duty")
async def get_on_duty_members(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    team = _get_user_team(current_user, db)
    result = []
    for m in team.members:
        on_duty = _is_member_on_duty(team.id, m.user_id, db)
        user = db.query(User).filter(User.id == m.user_id).first()
        result.append({
            "member_id": str(m.id),
            "user_id": str(m.user_id),
            "email": user.email if user else "",
            "role": m.role,
            "on_duty": on_duty,
        })
    return result


@app.put("/api/teams/members/{member_id}/duty", status_code=204)
async def set_member_duty(member_id: str, request: Request, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    team = _get_user_team(current_user, db)
    member = db.query(TeamMember).filter(TeamMember.id == member_id, TeamMember.team_id == team.id).first()
    if not member:
        raise HTTPException(status_code=404, detail="Member not found")
    # Members can only toggle themselves; admins/owners can toggle anyone
    cm = db.query(TeamMember).filter(TeamMember.user_id == current_user.id, TeamMember.team_id == team.id).first()
    if str(member.user_id) != str(current_user.id) and cm and cm.role not in ("owner", "admin"):
        raise HTTPException(status_code=403, detail="Cannot change duty status for other members")
    body = await request.json()
    on_duty = body.get("on_duty", True)
    until_str = body.get("until")
    until = datetime.fromisoformat(until_str) if until_str else None
    override = TeamDutyOverride(
        team_id=team.id,
        user_id=member.user_id,
        on_duty=on_duty,
        override_until=until,
    )
    db.add(override)
    db.commit()


@app.get("/api/teams/shifts")
async def get_team_shifts(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    team = _get_user_team(current_user, db)
    shifts = db.query(TeamShift).filter(TeamShift.team_id == team.id).all()
    result = []
    for s in shifts:
        members = db.query(TeamShiftMember).filter(TeamShiftMember.shift_id == s.id).all()
        member_info = []
        for sm in members:
            user = db.query(User).filter(User.id == sm.user_id).first()
            member_info.append({"user_id": str(sm.user_id), "email": user.email if user else ""})
        result.append({
            "id": str(s.id),
            "name": s.name,
            "days_of_week": s.days_of_week,
            "start_time": s.start_time,
            "end_time": s.end_time,
            "timezone": s.timezone,
            "color": s.color,
            "members": member_info,
            "created_at": s.created_at,
        })
    return result


@app.post("/api/teams/shifts", status_code=201)
async def create_team_shift(request: Request, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    team = _get_user_team(current_user, db)
    _require_team_permission(current_user, team, db, "manage_shifts")
    body = await request.json()
    shift = TeamShift(
        team_id=team.id,
        name=body["name"],
        days_of_week=body.get("days_of_week", [0, 1, 2, 3, 4]),
        start_time=body.get("start_time", "08:00"),
        end_time=body.get("end_time", "17:00"),
        timezone=body.get("timezone", "UTC"),
        color=body.get("color", "#22d3a3"),
    )
    db.add(shift)
    db.flush()
    for uid in body.get("user_ids", []):
        db.add(TeamShiftMember(shift_id=shift.id, user_id=uid))
    db.commit()
    db.refresh(shift)
    return {"id": str(shift.id), "name": shift.name, "days_of_week": shift.days_of_week,
            "start_time": shift.start_time, "end_time": shift.end_time,
            "timezone": shift.timezone, "color": shift.color}


@app.put("/api/teams/shifts/{shift_id}")
async def update_team_shift(shift_id: str, request: Request, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    team = _get_user_team(current_user, db)
    _require_team_permission(current_user, team, db, "manage_shifts")
    shift = db.query(TeamShift).filter(TeamShift.id == shift_id, TeamShift.team_id == team.id).first()
    if not shift:
        raise HTTPException(status_code=404, detail="Shift not found")
    body = await request.json()
    for field in ["name", "days_of_week", "start_time", "end_time", "timezone", "color"]:
        if field in body:
            setattr(shift, field, body[field])
    db.commit()
    return {"id": str(shift.id)}


@app.put("/api/teams/shifts/{shift_id}/members", status_code=204)
async def set_shift_members(shift_id: str, request: Request, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    team = _get_user_team(current_user, db)
    _require_team_permission(current_user, team, db, "manage_shifts")
    shift = db.query(TeamShift).filter(TeamShift.id == shift_id, TeamShift.team_id == team.id).first()
    if not shift:
        raise HTTPException(status_code=404, detail="Shift not found")
    body = await request.json()
    db.query(TeamShiftMember).filter(TeamShiftMember.shift_id == shift.id).delete()
    for uid in body.get("user_ids", []):
        db.add(TeamShiftMember(shift_id=shift.id, user_id=uid))
    db.commit()


@app.delete("/api/teams/shifts/{shift_id}", status_code=204)
async def delete_team_shift(shift_id: str, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    team = _get_user_team(current_user, db)
    _require_team_permission(current_user, team, db, "manage_shifts")
    shift = db.query(TeamShift).filter(TeamShift.id == shift_id, TeamShift.team_id == team.id).first()
    if shift:
        db.delete(shift)
        db.commit()


# ============================================================================
# EXPECTED ARRIVALS
# ============================================================================

@app.get("/api/teams/arrivals")
async def get_expected_arrivals(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    team = _get_user_team(current_user, db)
    now = datetime.utcnow()
    cutoff = now - timedelta(hours=24)
    arrivals = db.query(ExpectedArrival).filter(
        ExpectedArrival.team_id == team.id,
        ExpectedArrival.status != "cancelled",
        ExpectedArrival.expected_at >= cutoff,
    ).order_by(ExpectedArrival.expected_at.asc()).all()
    result = []
    for a in arrivals:
        # Auto-mark late
        if a.status == "pending" and a.expected_at < now - timedelta(minutes=15):
            a.status = "late"
        result.append({
            "id": str(a.id),
            "tail_number": a.tail_number,
            "icao24": a.icao24,
            "expected_at": a.expected_at,
            "notes": a.notes,
            "reminder_minutes": a.reminder_minutes,
            "status": a.status,
            "linked_icao24": a.linked_icao24,
            "created_at": a.created_at,
        })
    db.commit()
    return result


@app.post("/api/teams/arrivals", status_code=201)
async def create_expected_arrival(request: Request, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    team = _get_user_team(current_user, db)
    _require_team_permission(current_user, team, db, "manage_arrivals")
    body = await request.json()
    arrival = ExpectedArrival(
        team_id=team.id,
        tail_number=body["tail_number"].upper().strip(),
        icao24=body.get("icao24", "").lower().strip() or None,
        expected_at=datetime.fromisoformat(body["expected_at"]),
        notes=body.get("notes"),
        reminder_minutes=int(body.get("reminder_minutes", 30)),
        created_by_user_id=current_user.id,
    )
    db.add(arrival)
    db.commit()
    db.refresh(arrival)
    return {"id": str(arrival.id), "tail_number": arrival.tail_number, "expected_at": arrival.expected_at}


@app.put("/api/teams/arrivals/{arrival_id}")
async def update_expected_arrival(arrival_id: str, request: Request, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    team = _get_user_team(current_user, db)
    _require_team_permission(current_user, team, db, "manage_arrivals")
    arrival = db.query(ExpectedArrival).filter(ExpectedArrival.id == arrival_id, ExpectedArrival.team_id == team.id).first()
    if not arrival:
        raise HTTPException(status_code=404, detail="Arrival not found")
    body = await request.json()
    for field in ["tail_number", "icao24", "notes", "reminder_minutes", "status"]:
        if field in body:
            setattr(arrival, field, body[field])
    if "expected_at" in body:
        arrival.expected_at = datetime.fromisoformat(body["expected_at"])
    db.commit()
    return {"id": str(arrival.id)}


@app.delete("/api/teams/arrivals/{arrival_id}", status_code=204)
async def delete_expected_arrival(arrival_id: str, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    team = _get_user_team(current_user, db)
    arrival = db.query(ExpectedArrival).filter(ExpectedArrival.id == arrival_id, ExpectedArrival.team_id == team.id).first()
    if arrival:
        arrival.status = "cancelled"
        db.commit()


# ============================================================================
# ESCALATION CONFIG
# ============================================================================

@app.get("/api/teams/escalation-config")
async def get_escalation_config(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    team = _get_user_team(current_user, db)
    config = db.query(EscalationConfig).filter(EscalationConfig.team_id == team.id).first()
    if not config:
        return {"enabled": False, "first_escalation_minutes": 5, "first_escalation_target": "all_admins",
                "second_escalation_minutes": 10, "second_escalation_target": "owner"}
    return {
        "id": str(config.id),
        "enabled": config.enabled,
        "first_escalation_minutes": config.first_escalation_minutes,
        "first_escalation_target": config.first_escalation_target,
        "second_escalation_minutes": config.second_escalation_minutes,
        "second_escalation_target": config.second_escalation_target,
    }


@app.put("/api/teams/escalation-config")
async def update_escalation_config(request: Request, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    team = _get_user_team(current_user, db)
    _require_team_permission(current_user, team, db, "manage_routing")
    body = await request.json()
    config = db.query(EscalationConfig).filter(EscalationConfig.team_id == team.id).first()
    if not config:
        config = EscalationConfig(team_id=team.id)
        db.add(config)
    for field in ["enabled", "first_escalation_minutes", "first_escalation_target",
                  "second_escalation_minutes", "second_escalation_target"]:
        if field in body:
            setattr(config, field, body[field])
    db.commit()
    return {"message": "Escalation config updated"}


# ============================================================================
# ACTIVITY ACK
# ============================================================================

@app.post("/api/teams/activity/{log_id}/ack", status_code=204)
async def ack_activity(log_id: str, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    from models import NotificationLog
    team = _get_user_team(current_user, db)
    _require_team_permission(current_user, team, db, "ack_alerts")
    log = db.query(NotificationLog).filter(NotificationLog.id == log_id).first()
    if not log:
        raise HTTPException(status_code=404, detail="Log not found")
    log.status = f"acked_by_{current_user.email}"
    db.commit()
    # Also ack any pending escalation for this alert
    escalation = db.query(AlertEscalation).filter(
        AlertEscalation.team_id == team.id,
        AlertEscalation.acked_at.is_(None),
    ).order_by(AlertEscalation.escalated_at.desc()).first()
    if escalation:
        escalation.acked_by_user_id = current_user.id
        escalation.acked_at = datetime.utcnow()
        db.commit()


@app.on_event("shutdown")
async def shutdown_event():
    """Cleanup on shutdown"""
    logger.info("Shutting down FinalPing Cloud Backend...")
    try:
        _trail_db = SessionLocal()
        try:
            flight_trails.save(_trail_db)
        finally:
            _trail_db.close()
    except Exception as e:
        logger.warning("Flight trails not saved at shutdown: %s", e)
    await tracker.stop()
    from tracker import save_memory
    save_memory(tracker.user_trackers)
    await flight_calendars.stop()
    await flights.finish(tracker)
    logger.info("Shutdown complete")
