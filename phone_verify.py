"""Proving a phone number before it gets texts.

Anyone can type any number, so typing one does nothing by itself: FinalPing
texts it a 6-digit code, and only a number whose code came back gets alerts
or test texts, and can text commands back. What is proved is a number for one
use: somebody's own alerts (`holder` is the person), or an account's shared
text channel (`shared`, and `holder` is the account).

A number is one person's at a time. Whoever proved it last has it, and what
others proved about it before ends: numbers change hands, and the code went to
whoever has the phone now. One person may use their number for both.

Texting STOP ends every proof of a number, and no code goes to it until it
texts START. Codes cost money and can be aimed at strangers, so they are
limited per number, per person and in all. Those counts outlive the rows they
are about: deleting an account does not start them again.

No code or number is ever logged, and a code is in no answer of the API.
"""
import hashlib
import hmac
import os
import re
import secrets
from datetime import datetime, timedelta

import aiohttp
from sqlalchemy import or_

from models import PhoneEvent, PhoneVerification

CODE_MINUTES = 10
MAX_TRIES = 5
RESEND_SECONDS = 60
DAY = timedelta(days=1)
# Codes sent in any 24 hours.
PER_NUMBER = 5
PER_PERSON = 10
IN_ALL = int(os.getenv("SMS_VERIFY_DAILY_LIMIT", "200"))
# Codes go only to numbers that start with one of these. Any country can be
# typed in, and texts to some are priced for fraud, so each is opted into.
PREFIXES = tuple(p.strip() for p in os.getenv("SMS_VERIFY_PREFIXES", "+1").split(",") if p.strip().startswith("+"))

PHONE_RE = re.compile(r"^\+[1-9]\d{7,14}$", re.ASCII)
_US_RE = re.compile(r"^\+1[2-9]\d{9}$", re.ASCII)
_CODE_RE = re.compile(r"^\d{6}$", re.ASCII)
TEXT_CHANNELS = ("sms", "whatsapp")

NOT_VERIFIED = "Verify this number first. Nothing is texted to it until then."


class PhoneError(Exception):
    """A refusal, with the HTTP status and the sentence to show."""

    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status, self.detail = status, detail


def normal(phone) -> str:
    return re.sub(r"[^0-9+]", "", str(phone or ""))


def config_phone(config) -> str:
    """The number on a text channel. A saved config of another shape is no
    number, never an error."""
    return normal(config.get("to_phone") if isinstance(config, dict) else None)


def _keyed(value: str) -> str:
    """A hash nobody can reverse by trying every code or number, without the
    server's secret."""
    return hmac.new((os.getenv("JWT_SECRET_KEY") or "").encode(), f"phone:{value}".encode(), hashlib.sha256).hexdigest()


# ── What is proved ───────────────────────────────────────────────────────────

def _proved(db):
    return db.query(PhoneVerification).filter(PhoneVerification.verified_at.isnot(None))


def is_verified(db, holder, phone, shared: bool = False) -> bool:
    return bool(phone) and _proved(db).filter(
        PhoneVerification.user_id == holder, PhoneVerification.shared == shared,
        PhoneVerification.phone == normal(phone)).first() is not None


def holders(db, phone, shared: bool) -> set:
    """The ids, as text, of the people (or accounts) this number is proved for."""
    if not phone:
        return set()
    return {str(r.user_id) for r in _proved(db).filter(
        PhoneVerification.phone == normal(phone), PhoneVerification.shared == shared).all()}


def shared_numbers(db, account_id) -> set:
    """The numbers proved for this account's shared text channel. For the
    sending of alerts: it never raises, and what it can't read isn't proved."""
    try:
        return {r.phone for r in _proved(db).filter(
            PhoneVerification.user_id == account_id, PhoneVerification.shared == True).all()}  # noqa: E712
    except Exception as e:
        print(f"Verified numbers not read: {type(e).__name__}")
        db.rollback()
        return set()


def own_numbers(db, user_ids) -> set:
    """(person's id as text, number) for what these people proved for
    themselves. Never raises, like shared_numbers."""
    try:
        return {(str(r.user_id), r.phone) for r in _proved(db).filter(
            PhoneVerification.user_id.in_(list(user_ids)), PhoneVerification.shared == False).all()}  # noqa: E712
    except Exception as e:
        print(f"Verified numbers not read: {type(e).__name__}")
        db.rollback()
        return set()


def blocks(integration, proved: set) -> bool:
    """Whether this shared channel texts a number nobody proved. `proved`
    comes from shared_numbers."""
    return integration.type in TEXT_CHANNELS and config_phone(integration.config) not in proved


# ── Sending a code and taking it back ────────────────────────────────────────

def _checked(phone) -> str:
    typed = re.sub(r"[\s().-]", "", str(phone or ""))
    if not PHONE_RE.match(typed) or (typed.startswith("+1") and not _US_RE.match(typed)):
        raise PhoneError(400, "Enter the full number with its country code, like +19405551234.")
    if not typed.startswith(PREFIXES):
        raise PhoneError(400, "FinalPing can't text numbers in that country yet.")
    return typed


def _row(db, holder, phone: str, shared: bool):
    return db.query(PhoneVerification).filter(
        PhoneVerification.user_id == holder, PhoneVerification.shared == shared, PhoneVerification.phone == phone).first()


def _is_stopped(db, phone: str) -> bool:
    return db.query(PhoneEvent.id).filter(PhoneEvent.kind == "stop", PhoneEvent.phone_hash == _keyed(phone)).first() is not None


def _stopped_error() -> PhoneError:
    ours = os.getenv("TWILIO_PHONE_NUMBER")
    return PhoneError(409, f"This number texted STOP, so we can't text it. Text START from it to {ours or 'FinalPing'}, then ask for a code.")


def _check_limits(db, person_id, phone: str, now: datetime) -> None:
    sent = db.query(PhoneEvent).filter(PhoneEvent.kind == "code", PhoneEvent.at > now - DAY)
    here = sent.filter(PhoneEvent.phone_hash == _keyed(phone))
    last = here.order_by(PhoneEvent.at.desc()).first()
    if last is not None and now - last.at < timedelta(seconds=RESEND_SECONDS):
        wait = RESEND_SECONDS - int((now - last.at).total_seconds())
        raise PhoneError(429, f"A code was just sent. You can ask for another in {wait} seconds.")
    if here.count() >= PER_NUMBER or sent.filter(PhoneEvent.person_id == person_id).count() >= PER_PERSON:
        raise PhoneError(429, "That's a lot of codes for one day. Try again tomorrow.")
    if sent.count() >= IN_ALL:
        print("Phone codes: the daily limit for everyone is used up (SMS_VERIFY_DAILY_LIMIT)")
        raise PhoneError(429, "We can't send more codes today. Try again tomorrow.")


async def send_code(db, person_id, holder, phone, shared: bool = False, now: datetime = None) -> bool:
    """Text a code to this number for `person_id`, who is asking. True: no
    code was needed, because this person has already proved the number."""
    now = now or datetime.utcnow()
    phone = _checked(phone)
    if _is_stopped(db, phone):
        raise _stopped_error()
    if is_verified(db, holder, phone, shared):
        return True
    if _proved(db).filter(PhoneVerification.phone == phone, PhoneVerification.verified_by == person_id).first():
        _prove(db, person_id, holder, phone, shared, now)
        db.commit()
        return True
    _check_limits(db, person_id, phone, now)

    # What was asked for and never finished has no more use after a day.
    db.query(PhoneEvent).filter(PhoneEvent.kind == "code", PhoneEvent.at < now - 2 * DAY).delete(synchronize_session=False)
    db.query(PhoneVerification).filter(
        PhoneVerification.user_id == holder, PhoneVerification.verified_at.is_(None),
        PhoneVerification.sent_at < now - DAY).delete(synchronize_session=False)
    code = f"{secrets.randbelow(1_000_000):06d}"
    row = _row(db, holder, phone, shared)
    if row is None:
        row = PhoneVerification(user_id=holder, shared=shared, phone=phone)
        db.add(row)
        db.flush()
    row.code_hash = _keyed(f"{row.id}:{code}")
    row.sent_at, row.expires_at, row.attempts = now, now + timedelta(minutes=CODE_MINUTES), 0
    # Counted before it is sent, so asking many times at once gets no more.
    db.add(PhoneEvent(kind="code", at=now, person_id=person_id, phone_hash=_keyed(phone)))
    db.commit()

    problem = await send_text(phone, f"Your FinalPing code is {code}. It works for {CODE_MINUTES} minutes. "
                                     "If you didn't ask for it, ignore this text. Reply STOP to get no more.")
    if problem is None:
        return False
    row.code_hash = None
    db.commit()
    if problem == 21610:        # it texted STOP, maybe before we kept track
        stopped(db, phone)
        db.commit()
        raise _stopped_error()
    if problem in (21211, 21614, 21612, 21408, 30006):
        raise PhoneError(400, "That number can't get texts. Check it, or use a mobile number.")
    raise PhoneError(502, "The code didn't go out. Try again in a minute.")


def check_code(db, person_id, holder, phone, code, shared: bool = False, now: datetime = None) -> str:
    """The code came back: this number is proved, and is returned."""
    now = now or datetime.utcnow()
    phone = _checked(phone)
    typed = re.sub(r"[\s-]", "", code) if isinstance(code, str) else ""
    if not _CODE_RE.match(typed):
        raise PhoneError(400, "Enter the 6 digits from the text.")
    row = _row(db, holder, phone, shared)
    if row is None or not row.code_hash:
        raise PhoneError(400, "That code can't be used any more. Send a new one.")
    if row.expires_at <= now:
        raise PhoneError(400, "That code has expired. Send a new one.")
    # Counted before it is looked at, in one statement: many tries at once are still only so many.
    allowed = db.query(PhoneVerification).filter(
        PhoneVerification.id == row.id, PhoneVerification.attempts < MAX_TRIES,
    ).update({"attempts": PhoneVerification.attempts + 1}, synchronize_session=False)
    db.commit()
    db.refresh(row)
    if not allowed:
        raise PhoneError(429, "Too many wrong tries. Send a new code.")
    if not row.code_hash or not hmac.compare_digest(row.code_hash, _keyed(f"{row.id}:{typed}")):
        left = MAX_TRIES - row.attempts
        raise PhoneError(400, "That isn't the code. " + (f"{left} {'try' if left == 1 else 'tries'} left." if left > 0 else "Send a new one."))
    _prove(db, person_id, holder, phone, shared, now)
    db.commit()
    return phone


def _prove(db, person_id, holder, phone: str, shared: bool, now: datetime) -> None:
    row = _row(db, holder, phone, shared)
    if row is None:
        row = PhoneVerification(user_id=holder, shared=shared, phone=phone)
        db.add(row)
    row.code_hash, row.verified_at, row.verified_by = None, now, person_id
    db.flush()
    # The newest proof wins: what other people proved, or were about to, ends.
    db.query(PhoneVerification).filter(
        PhoneVerification.phone == phone, PhoneVerification.id != row.id,
        or_(PhoneVerification.verified_by.is_(None), PhoneVerification.verified_by != person_id),
    ).update({"verified_at": None, "verified_by": None, "code_hash": None}, synchronize_session=False)


async def send_text(phone: str, body: str):
    """None once Twilio has taken the message, or its error code (0 if it has none)."""
    sid, token, ours = (os.environ.get(k) for k in ("TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN", "TWILIO_PHONE_NUMBER"))
    if not sid or not token or not ours:
        print("Phone code not sent: Twilio credentials not set")
        return 0
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
            async with session.post(
                f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json",
                auth=aiohttp.BasicAuth(sid, token), data={"From": ours, "To": phone, "Body": body},
            ) as response:
                if response.status == 201:
                    return None
                code = twilio_error(await response.text())
                print(f"Phone code not sent: Twilio {response.status}, error {code}")
                return code
    except Exception as e:
        print(f"Phone code not sent: {type(e).__name__}")
        return 0


def twilio_error(body: str) -> int:
    """The error code in an answer from Twilio. The rest of it repeats the
    number, so only this may be logged."""
    found = re.search(r'"code"\s*:\s*(\d+)', body or "")
    return int(found.group(1)) if found else 0


# ── STOP, START, and people going ────────────────────────────────────────────

def stopped(db, phone) -> None:
    """STOP came from this number. For the caller to commit."""
    phone = normal(phone)
    if not _is_stopped(db, phone):
        db.add(PhoneEvent(kind="stop", at=datetime.utcnow(), phone_hash=_keyed(phone)))
    db.query(PhoneVerification).filter(PhoneVerification.phone == phone).update(
        {"verified_at": None, "verified_by": None, "code_hash": None}, synchronize_session=False)


def started(db, phone) -> None:
    """START came from this number: it may be sent a code again. For the caller to commit."""
    db.query(PhoneEvent).filter(PhoneEvent.kind == "stop", PhoneEvent.phone_hash == _keyed(normal(phone))).delete(
        synchronize_session=False)


def forget_member(db, user_id) -> None:
    """Someone is out of an organization: the proof of their own number goes.
    A shared channel they proved goes on for its account, proved by nobody who
    is still there: so the next person to prove that number takes it."""
    db.query(PhoneVerification).filter(
        PhoneVerification.user_id == user_id, PhoneVerification.shared == False,  # noqa: E712
    ).delete(synchronize_session=False)
    db.query(PhoneVerification).filter(
        PhoneVerification.shared == True, PhoneVerification.verified_by == user_id,  # noqa: E712
    ).update({"verified_by": None}, synchronize_session=False)


def forget_user(db, user_id) -> None:
    """An account is being deleted."""
    forget_member(db, user_id)
    db.query(PhoneVerification).filter(PhoneVerification.user_id == user_id).delete(synchronize_session=False)
