"""What the website's Stripe webhook changes here: a plan starts, is paid for
again, or ends (/api/licenses/provision, /renew and /{key}/expire in main.py).

Stripe delivers an event at least once and in any order, so each of these can
be repeated and always leaves the account where one delivery would have. Every
function returns the accounts whose tracking has to be reloaded: only those,
because reloading an account that is already tracked forgets which alerts an
inbound aircraft has had.
"""

from datetime import datetime

from feeder import is_feeder_license, sync_feeder_license
from models import License, User, read_optional_column
from plans import live_license

# An ended licence stays ended. Stripe never brings a cancelled subscription
# back: subscribing again makes a new one, with a licence of its own.
ENDED = "expired"


def clean_email(value) -> str:
    return (value or "").lower().strip()


def _buyer(db, email: str) -> User:
    buyer = db.query(User).filter(User.email == email).first()
    if buyer is None:
        buyer = User(email=email)
        db.add(buyer)
        db.flush()
    return buyer


def _needs_reload(before) -> bool:
    """Nothing was tracked, or only the feeder plan's first few aircraft."""
    return before is None or is_feeder_license(before)


def start(db, lic, email: str) -> list:
    """Give a licence that was just made to its buyer. Commits both together,
    so a repeat never finds a licence that belongs to nobody."""
    email = clean_email(email)
    if not email:
        db.commit()
        return []
    buyer = _buyer(db, email)
    before = live_license(db, buyer)
    buyer.license_id = lic.id
    db.commit()
    return [buyer] if _needs_reload(before) else []


def start_again(db, lic, email: str, subscription_id: str = None) -> list:
    """The same licence sent a second time: finish what the first try did not.
    An account that has another paid plan by now keeps it."""
    if subscription_id and not lic.stripe_subscription_id:
        lic.stripe_subscription_id = subscription_id
        db.commit()
    email = clean_email(email)
    if lic.status == ENDED or not email:
        return []
    buyer = _buyer(db, email)
    before = live_license(db, buyer)
    if before is not None and not is_feeder_license(before):
        db.commit()
        return []
    buyer.license_id = lic.id
    db.commit()
    return [buyer] if live_license(db, buyer) is not None else []


def paid_through(db, lic, until: datetime) -> list:
    """The plan is paid until this date."""
    users = db.query(User).filter(User.license_id == lic.id).all()
    lapsed = [u for u in users if live_license(db, u) is None]
    lic.expires_at = until
    lic.status = "active"
    db.commit()
    return lapsed


def end(db, lic) -> list:
    """The subscription is over: the account is back to having no plan, or to
    the free one if its receiver feeds. Aircraft, people and settings stay."""
    lic.status = ENDED
    lic.expires_at = min(lic.expires_at or datetime.utcnow(), datetime.utcnow())
    users = db.query(User).filter(User.license_id == lic.id).all()
    for user in users:
        user.license_id = None
    db.commit()
    for user in users:
        sync_feeder_license(db, user, read_optional_column(db, user, "gs_feed"))
    return users
