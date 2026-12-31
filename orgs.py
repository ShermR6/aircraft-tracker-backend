"""Organizations: several people sharing one FinalPing account.

An organization is its owner's account plus the people invited to it. The
fleet, field, channels, logs, receiver and plan all still belong to the
owner's account, under the owner's user id, exactly as before: nothing was
re-keyed, and the tracker still follows accounts. What is new is who may act
on an account:

    owner    the account itself. Billing, and who is an admin.
    admin    changes the fleet, field, channels and members.
    member   sees everything, changes only their own alerts.

`workspace()` turns the person who signed in into the account they work in.
main.get_current_user returns that account, so every route that filters on
current_user.id is scoped to the organization without knowing about it.

An account nobody was invited to has no organization row at all until its
owner opens the Organization page or sets up alerts of their own.

Everyone (the owner too) can have alerts of their own, sent to their phone
or email on top of the account's shared channels: see OrgMember.
"""

import hashlib
import re
import secrets
import uuid
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import List, Optional

from sqlalchemy.exc import IntegrityError

import activity
import flights
import phone_verify
import schedule
from alert_rules import ALWAYS_SEND, _ALERT_TYPE_RE, normalize_alert_type, send_channels_for_tier
from models import Aircraft, OrgClaim, OrgInvite, OrgMember, Organization, User
from phone_verify import PHONE_RE
from plans import member_limit, plan_tier

INVITE_DAYS = 7
# On duty by hand ends by itself, so nobody stays on for days after forgetting.
DUTY_HOURS = 12
# A claim covers one arrival or departure, not the whole day.
CLAIM_HOURS = 3
# Once the aircraft lands, time to put it away. Flying again (a touch-and-go, a
# taxi-back) gives the claim its full time back: see claims_follow_flight.
CLAIM_AFTER_LANDING_MINUTES = 15
# An organization can have this many invites out, and send this many in a day:
# each one is an email to an address somebody typed in.
MAX_PENDING_INVITES = 50
MAX_INVITES_PER_DAY = 60

ROLES = ("owner", "admin", "member")
EMAIL_RE = re.compile(r"^[^\s@<>\"',;]+@[^\s@<>\"',;]+\.[^\s@<>\"',;]+$")


class OrgError(Exception):
    """A refusal, with the HTTP status and the sentence to show."""

    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status, self.detail = status, detail


# ── Who is working in which account ──────────────────────────────────────────

def workspace(db, person) -> SimpleNamespace:
    """The account this person works in and their role there.

    Someone invited to an organization works in it until they leave or are
    removed; everyone else works in their own account, as its owner."""
    row = (
        db.query(OrgMember, Organization)
        .join(Organization, Organization.id == OrgMember.org_id)
        .filter(OrgMember.user_id == person.id, OrgMember.role != "owner")
        .order_by(OrgMember.joined_at, OrgMember.id)
        .first()
    )
    if row:
        member, org = row
        account = db.query(User).filter(User.id == org.owner_user_id).first()
        if account is not None:
            return SimpleNamespace(person=person, account=account, org=org, role=member.role)
    return SimpleNamespace(person=person, account=person, org=org_of(db, person), role="owner")


def org_of(db, account) -> Optional[Organization]:
    return db.query(Organization).filter(Organization.owner_user_id == account.id).first()


def ensure_org(db, account) -> Organization:
    """The account's organization, created the first time it is needed."""
    org = org_of(db, account)
    if org is None:
        org = Organization(owner_user_id=account.id)
        db.add(org)
        try:
            db.flush()
            db.add(OrgMember(org_id=org.id, user_id=account.id, role="owner"))
            db.commit()
        except IntegrityError:      # another tab got there first
            db.rollback()
            org = org_of(db, account)
    return org


def person_name(user) -> str:
    return (user.display_name or "").strip() or user.email.split("@")[0]


# A name put in an alert goes to Discord, Slack, email and texts: nothing in it
# may ping a whole channel, format the message or work as a link. So only
# letters, digits, spaces, apostrophes and hyphens are kept. No periods at
# all: any run of them between words can make a domain ("evil..example").
def message_name(user) -> str:
    return message_text(person_name(user)) or "a member"


def message_text(text: str) -> str:
    kept = "".join(c for c in text if c.isprintable() and (c.isalnum() or c in " '-"))
    return " ".join(kept.split())[:40].strip()


def org_name(org, account) -> str:
    return (org.name if org else None) or person_name(account)


def clean_name(value) -> Optional[str]:
    """An organization name, or None to go back to the owner's own name. It is
    put in the subject of invite emails, so it cannot carry a link."""
    name = " ".join(str(value or "").split())
    if not name:
        return None
    if len(name) > 60:
        raise OrgError(400, "Keep the name to 60 characters.")
    if not name.isprintable() or re.search(r"[<>]|://|www\.", name, re.I):
        raise OrgError(400, "That name can't be used. Use letters, numbers and spaces.")
    return name


def members_of(db, org) -> list:
    """(OrgMember, User) for everyone in it, the owner first."""
    rows = (
        db.query(OrgMember, User).join(User, User.id == OrgMember.user_id)
        .filter(OrgMember.org_id == org.id)
        .order_by(OrgMember.joined_at, OrgMember.id).all()
    )
    return sorted(rows, key=lambda r: r[0].role != "owner")


# ── Invites ──────────────────────────────────────────────────────────────────

def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def pending_invites(db, org, now: datetime = None) -> list:
    return (
        db.query(OrgInvite)
        .filter(OrgInvite.org_id == org.id, OrgInvite.accepted_at.is_(None),
                OrgInvite.expires_at > (now or datetime.utcnow()))
        .order_by(OrgInvite.created_at).all()
    )


def _room_for(db, account, taken: int):
    tier = plan_tier(db, account)
    if tier == "free":
        raise OrgError(402, "no_plan")
    limit = member_limit(tier)
    if limit is not None and taken >= limit:
        raise OrgError(403, f"Your plan covers {limit} people, counting invites not accepted yet.")


def _sent_today(db, org, now: datetime) -> int:
    return db.query(OrgInvite).filter(OrgInvite.org_id == org.id, OrgInvite.sent_at > now - timedelta(days=1)).count()


def create_invite(db, ws, email: str, role: str, now: datetime = None):
    """(invite, token). Only the token's hash is stored, so the link exists
    only in the email and in this answer."""
    now = now or datetime.utcnow()
    email = str(email or "").strip().lower()
    if len(email) > 255 or not EMAIL_RE.match(email):
        raise OrgError(400, "Enter one email address.")
    if role not in ("admin", "member"):
        raise OrgError(400, "Choose member or admin.")
    if role == "admin" and ws.role != "owner":
        raise OrgError(403, "Only the owner can invite an admin.")
    org = ensure_org(db, ws.account)
    people = members_of(db, org)
    if any(u.email == email for _, u in people):
        raise OrgError(409, "They are already in your organization.")
    pending = pending_invites(db, org, now)
    if any(i.email == email for i in pending):
        raise OrgError(409, "They already have an invite. You can send it again from the list.")
    _room_for(db, ws.account, len(people) + len(pending))
    if len(pending) >= MAX_PENDING_INVITES or _sent_today(db, org, now) >= MAX_INVITES_PER_DAY:
        raise OrgError(429, "That's a lot of invites at once. Try again tomorrow.")
    # An old, expired invite to the same address has no more use.
    db.query(OrgInvite).filter(OrgInvite.org_id == org.id, OrgInvite.email == email,
                               OrgInvite.accepted_at.is_(None)).delete()
    token = secrets.token_urlsafe(32)
    invite = OrgInvite(org_id=org.id, email=email, role=role, token_hash=_hash(token), invited_by=ws.person.id,
                       created_at=now, sent_at=now, expires_at=now + timedelta(days=INVITE_DAYS))
    db.add(invite)
    activity.record(db, org.id, "invited", ws.person, about=email)
    db.commit()
    return invite, token


def renew_invite(db, ws, invite, now: datetime = None) -> str:
    """A fresh link for an invite; the one sent before stops working."""
    now = now or datetime.utcnow()
    if invite.sent_at and now - invite.sent_at < timedelta(minutes=1):
        raise OrgError(429, "It was sent less than a minute ago.")
    token = secrets.token_urlsafe(32)
    invite.token_hash = _hash(token)
    invite.sent_at = now
    invite.expires_at = now + timedelta(days=INVITE_DAYS)
    db.commit()
    return token


def find_invite(db, token: str, now: datetime = None) -> Optional[OrgInvite]:
    """The live invite this link belongs to, or None."""
    if not isinstance(token, str) or not 20 <= len(token) <= 100:
        return None
    return db.query(OrgInvite).filter(
        OrgInvite.token_hash == _hash(token), OrgInvite.accepted_at.is_(None),
        OrgInvite.expires_at > (now or datetime.utcnow()),
    ).first()


def why_not_join(db, person, invite) -> Optional[str]:
    """What stops this person taking the invite, as a sentence, or None."""
    if person.email.lower() != invite.email:
        return f"This invite was sent to {invite.email}. Sign in with that address to accept it."
    current = workspace(db, person)
    if current.role != "owner":
        if current.org.id == invite.org_id:
            return None
        return f"You are in {org_name(current.org, current.account)}. Leave it first, under Organization."
    if current.org is not None:
        if current.org.id == invite.org_id:
            return "This is your own organization."
        if len(members_of(db, current.org)) > 1:
            return "You own an organization with other people in it. Remove them before joining another."
    return None


def accept_invite(db, person, invite, now: datetime = None) -> Organization:
    now = now or datetime.utcnow()
    refusal = why_not_join(db, person, invite)
    if refusal:
        raise OrgError(409, refusal)
    org = db.query(Organization).filter(Organization.id == invite.org_id).first()
    account = db.query(User).filter(User.id == org.owner_user_id).first()
    people = members_of(db, org)
    if any(u.id == person.id for _, u in people):
        invite.accepted_at = now
        db.commit()
        return org
    try:
        _room_for(db, account, len(people))
    except OrgError:
        raise OrgError(403, f"{org_name(org, account)} has no room for another person on its plan. Ask its owner.")
    # Claimed in one statement, so a double click cannot use it twice.
    claimed = db.query(OrgInvite).filter(OrgInvite.id == invite.id, OrgInvite.accepted_at.is_(None)).update(
        {"accepted_at": now}, synchronize_session=False)
    if not claimed:
        db.rollback()
        raise OrgError(409, "This invite has already been used.")
    db.add(OrgMember(org_id=org.id, user_id=person.id, role=invite.role, joined_at=now))
    activity.record(db, org.id, "joined", person)
    # Nobody should be able to join an organization its owner has just walked out of.
    own = org_of(db, person)
    if own is not None:
        db.query(OrgInvite).filter(OrgInvite.org_id == own.id, OrgInvite.accepted_at.is_(None)).delete()
    db.commit()
    return org


def forget_user(db, user) -> None:
    """Take an account that is being deleted out of every organization. One it
    owns goes with it: its members are back in their own accounts."""
    for member in db.query(OrgMember).filter(OrgMember.user_id == user.id).all():
        schedule.forget(db, member.org_id, member.id)
        flights.forget_member(db, member, "Former member")
    db.query(OrgMember).filter(OrgMember.user_id == user.id).delete()
    org = org_of(db, user)
    activity.forget_user(db, user, org)
    phone_verify.forget_user(db, user.id)
    if org is not None:
        schedule.forget(db, org.id)
        for (left,) in db.query(OrgMember.user_id).filter(OrgMember.org_id == org.id).all():
            phone_verify.forget_member(db, left)
        flights.forget_org(db, org.id)
        db.query(OrgInvite).filter(OrgInvite.org_id == org.id).delete()
        db.query(OrgMember).filter(OrgMember.org_id == org.id).delete()
        db.delete(org)
    db.flush()


# ── Alerts of one's own ──────────────────────────────────────────────────────

def prefs_of(member, user) -> dict:
    return {
        "email": member.alert_email or user.email,
        "email_on": bool(member.email_on),
        "phone": member.alert_phone,
        "sms_on": bool(member.sms_on),
        "muted": bool(member.muted),
        "aircraft_ids": member.aircraft_ids,      # None: all of them
        "off_types": member.off_types or [],
    }


def save_prefs(db, member, account, body: dict) -> None:
    """Update what `body` mentions and leave the rest."""
    if "email" in body:
        email = str(body["email"] or "").strip().lower()
        if email and (len(email) > 255 or not EMAIL_RE.match(email)):
            raise OrgError(400, "Enter one email address.")
        member.alert_email = email or None
    if "phone" in body:
        phone = re.sub(r"[\s().-]", "", str(body["phone"] or ""))
        if phone and not PHONE_RE.match(phone):
            raise OrgError(400, "Enter the number with its country code, like +19405551234.")
        member.alert_phone = phone or None
    for key in ("email_on", "sms_on", "muted"):
        if key in body:
            setattr(member, key, body[key] is True)
    if member.sms_on and not member.alert_phone:
        if "sms_on" in body and body["sms_on"] is True:
            raise OrgError(400, "Add your mobile number first.")
        member.sms_on = False
    if "aircraft_ids" in body:
        ids = body["aircraft_ids"]
        if ids is None:
            member.aircraft_ids = None
        elif isinstance(ids, list):
            own = {str(i) for (i,) in db.query(Aircraft.id).filter(Aircraft.user_id == account.id).all()}
            member.aircraft_ids = [i for i in dict.fromkeys(str(x) for x in ids) if i in own]
        else:
            raise OrgError(400, "Choose aircraft from the list.")
    if "off_types" in body:
        types = body["off_types"] if isinstance(body["off_types"], list) else []
        kept = [normalize_alert_type(t) for t in types if isinstance(t, str) and _ALERT_TYPE_RE.match(t)]
        member.off_types = list(dict.fromkeys(kept))[:40] or None
    db.commit()


def _address(kind: str, config: dict) -> str:
    """Where a message goes, in one spelling, to spot the same place twice."""
    config = config or {}
    if kind == "sms":
        return "sms:" + re.sub(r"[^\d+]", "", str(config.get("to_phone") or ""))
    if kind == "email":
        return "email:" + str(config.get("to_email") or "").strip().lower()
    return ""


def load_people(db, account_id, tier: str) -> SimpleNamespace:
    """Everyone with alerts of their own in this account's organization, read
    once per batch of alerts. Whatever goes wrong here, the shared channels
    must still be sent, so it answers "nobody" instead of raising. `everyone`
    is for ALWAYS_SEND: also those off duty when only people on duty are told."""
    nobody = SimpleNamespace(members=[], everyone=[], ids={}, channels=(), proved=set())
    try:
        channels = [c for c in send_channels_for_tier(tier) if c in ("email", "sms")]
        if not channels:
            return nobody
        org = db.query(Organization).filter(Organization.owner_user_id == account_id).first()
        if org is None:
            return nobody
        members = members_of(db, org)
        # A plan that dropped to a smaller one alerts as many people as it covers.
        limit = member_limit(tier)
        members = [(m, u) for m, u in members[:limit] if not m.muted and (m.email_on or m.sms_on)]
        everyone = members
        if members and org.duty_only:
            now = datetime.utcnow()
            hours = schedule.load(db, org, now)
            members = [(m, u) for m, u in members if schedule.status(hours, m.id, now).on]
        if not everyone:
            return nobody
        ids = {a.tail_number: str(a.id) for a in db.query(Aircraft).filter(
            Aircraft.user_id == account_id, Aircraft.active == True).all()}  # noqa: E712
        proved = phone_verify.own_numbers(db, [u.id for m, u in everyone if m.sms_on])
        return SimpleNamespace(members=members, everyone=everyone, ids=ids, channels=channels, proved=proved)
    except Exception as e:
        print(f"Members' own alerts not read: {type(e).__name__}: {e}")
        db.rollback()
        return nobody


def targets(people, tail: str, alert_type: str, shared=()) -> List[SimpleNamespace]:
    """Who gets this alert on a phone or address of their own. Shaped like an
    Integration (type, config), so the same senders take it. `shared` is the
    channels it already went to: nobody is told twice in the same place.
    `verified` is False for a phone nobody proved: it must not be texted."""
    kind_of = normalize_alert_type(alert_type)
    aircraft_id = people.ids.get(tail)
    told = {_address(i.type, i.config) for i in shared}
    out = []
    for member, user in people.everyone if kind_of in ALWAYS_SEND else people.members:
        if member.aircraft_ids is not None and aircraft_id not in member.aircraft_ids:
            continue
        if kind_of in (member.off_types or []):
            continue
        ways = []
        if member.email_on:
            ways.append(("email", {"to_email": member.alert_email or user.email}))
        if member.sms_on and member.alert_phone:
            ways.append(("sms", {"to_phone": member.alert_phone}))
        for kind, config in ways:
            where = _address(kind, config)
            if kind not in people.channels or where in told:
                continue
            verified = kind != "sms" or (str(user.id), member.alert_phone) in people.proved
            if verified:
                told.add(where)
            out.append(SimpleNamespace(type=kind, config=config, name=person_name(user), verified=verified))
    return out


def stop_texts(db, norm_phone: str) -> int:
    """STOP was texted from this number: no more texts to it."""
    return db.query(OrgMember).filter(
        OrgMember.alert_phone == norm_phone, OrgMember.sms_on == True,  # noqa: E712
    ).update({"sms_on": False}, synchronize_session=False)


def account_by_phone(db, norm_phone: str):
    """The account a member's own number gets alerts about."""
    row = (
        db.query(Organization).join(OrgMember, OrgMember.org_id == Organization.id)
        .filter(OrgMember.alert_phone == norm_phone, OrgMember.sms_on == True,  # noqa: E712
                OrgMember.user_id.in_([uuid.UUID(i) for i in phone_verify.holders(db, norm_phone, shared=False)]))
        .first()
    )
    return db.query(User).filter(User.id == row.owner_user_id).first() if row else None


def members_by_phone(db, norm_phone: str) -> list:
    """(OrgMember, person, account) for whoever verified this as their own
    number, in the organization they work in now (someone who left keeps no
    say). Used for the commands texted back, so texts need not be on."""
    if not norm_phone:
        return []
    out = []
    proved = phone_verify.holders(db, norm_phone, shared=False)
    for member in db.query(OrgMember).filter(OrgMember.alert_phone == norm_phone).order_by(OrgMember.joined_at).all():
        if str(member.user_id) not in proved:
            continue
        org = db.query(Organization).filter(Organization.id == member.org_id).first()
        person = db.query(User).filter(User.id == member.user_id).first()
        if org is None or person is None:
            continue
        ws = workspace(db, person)
        if ws.org is not None and ws.org.id == org.id:
            out.append((member, person, ws.account))
    return out


# ── On duty ──────────────────────────────────────────────────────────────────

# Working hours, and the rules for who is working, are in schedule.py.

def set_duty(db, org, member, on: bool, now: datetime = None) -> schedule.Status:
    """Switch someone on or off by hand, and say where that leaves them. On:
    in a shift, until it ends; otherwise for DUTY_HOURS. Off: a shift they
    are in counts as over."""
    now = now or datetime.utcnow()
    shift_ends = schedule.shift_now(schedule.load(db, org, now), member.id, now)
    member.on_duty_until = now + timedelta(hours=DUTY_HOURS) if on and shift_ends is None else None
    schedule.switch_off_until(db, member, None if on else shift_ends)
    db.commit()
    return schedule.status(schedule.load(db, org, now), member.id, now)


def on_duty_names(db, org, now: datetime = None) -> list:
    now = now or datetime.utcnow()
    hours = schedule.load(db, org, now)
    return [person_name(u) for m, u in members_of(db, org) if schedule.status(hours, m.id, now).on]


# ── Claims ───────────────────────────────────────────────────────────────────

def live_claims(db, account_id, now: datetime = None) -> list:
    """(OrgClaim, Aircraft, claimant) for every claim still open in this account."""
    now = now or datetime.utcnow()
    return (
        db.query(OrgClaim, Aircraft, User)
        .join(Aircraft, Aircraft.id == OrgClaim.aircraft_id)
        .join(User, User.id == OrgClaim.claimed_by)
        .filter(OrgClaim.account_id == account_id, OrgClaim.released_at.is_(None), OrgClaim.expires_at > now)
        .order_by(OrgClaim.claimed_at).all()
    )


def claimed_by_tail(db, account_id, now: datetime = None) -> dict:
    """{tail: who claimed it}, to say so in the alerts."""
    return {a.tail_number: message_name(u) for _, a, u in live_claims(db, account_id, now)}


def _aircraft(db, account, aircraft_id=None, tail=None):
    q = db.query(Aircraft).filter(Aircraft.user_id == account.id, Aircraft.active == True)  # noqa: E712
    if tail is not None:
        return q.filter(Aircraft.tail_number == str(tail).strip().upper()).first()
    try:
        wanted = aircraft_id if isinstance(aircraft_id, uuid.UUID) else uuid.UUID(str(aircraft_id))
    except ValueError:
        return None
    return q.filter(Aircraft.id == wanted).first()


def claim(db, ws, aircraft_id=None, tail=None, now: datetime = None) -> OrgClaim:
    """This person claims an aircraft. Claiming one they already have starts
    its time again; one somebody else has is refused, so two people never
    both think it is theirs."""
    now = now or datetime.utcnow()
    aircraft = _aircraft(db, ws.account, aircraft_id, tail)
    if aircraft is None:
        raise OrgError(404, f"{str(tail).upper()} isn't one of your aircraft." if tail else "That aircraft isn't tracked any more.")
    for c, _, who in live_claims(db, ws.account.id, now):
        if c.aircraft_id != aircraft.id:
            continue
        if who.id != ws.person.id:
            raise OrgError(409, f"{aircraft.tail_number} is already claimed by {person_name(who)}.")
        c.expires_at = now + timedelta(hours=CLAIM_HOURS)
        db.commit()
        return c
    org = ws.org or ensure_org(db, ws.account)
    c = OrgClaim(account_id=ws.account.id, aircraft_id=aircraft.id, claimed_by=ws.person.id,
                 claimed_at=now, expires_at=now + timedelta(hours=CLAIM_HOURS))
    db.add(c)
    activity.record(db, org.id, "claimed", ws.person, tail=aircraft.tail_number)
    db.commit()
    return c


def release(db, ws, claim_id, now: datetime = None) -> None:
    """End a claim: your own, or anyone's if you are an admin."""
    now = now or datetime.utcnow()
    for c, aircraft, who in live_claims(db, ws.account.id, now):
        if str(c.id) == str(claim_id):
            if who.id != ws.person.id and ws.role == "member":
                raise OrgError(403, "Only an admin can release someone else's claim.")
            c.released_at = now
            activity.record(db, ws.org.id if ws.org else None, "released", ws.person, tail=aircraft.tail_number,
                            about=person_name(who) if who.id != ws.person.id else None)
            db.commit()
            return
    raise OrgError(404, "That claim has already ended.")


def release_mine(db, ws, now: datetime = None) -> int:
    now = now or datetime.utcnow()
    mine = [(c, aircraft.tail_number) for c, aircraft, who in live_claims(db, ws.account.id, now) if who.id == ws.person.id]
    for c, tail in mine:
        c.released_at = now
        activity.record(db, ws.org.id if ws.org else None, "released", ws.person, tail=tail)
    db.commit()
    return len(mine)


def drop_claims(db, account_id, user_id) -> None:
    """Someone is leaving: nobody should think they still have an aircraft."""
    db.query(OrgClaim).filter(OrgClaim.account_id == account_id, OrgClaim.claimed_by == user_id,
                              OrgClaim.released_at.is_(None)).update({"released_at": datetime.utcnow()}, synchronize_session=False)


def claims_follow_flight(db, account_id, events, now: datetime = None) -> int:
    """Landings and takeoffs at the home field, as (tail, "landing" or
    "takeoff") in the order they happened, move the end of a live claim: soon
    after a landing, its full time again after a takeoff. So the claim lasts
    through touch-and-goes and taxi-backs and ends after a full stop. Returns
    how many claims moved."""
    now = now or datetime.utcnow()
    last = {tail: kind for tail, kind in events if kind in ("landing", "takeoff")}
    if not last:
        return 0
    rows = (
        db.query(OrgClaim, Aircraft.tail_number).join(Aircraft, Aircraft.id == OrgClaim.aircraft_id)
        .filter(OrgClaim.account_id == account_id, Aircraft.tail_number.in_(list(last)),
                OrgClaim.released_at.is_(None), OrgClaim.expires_at > now).all()
    )
    for c, tail in rows:
        c.expires_at = now + (timedelta(minutes=CLAIM_AFTER_LANDING_MINUTES) if last[tail] == "landing"
                              else timedelta(hours=CLAIM_HOURS))
    if rows:
        db.commit()
    return len(rows)
