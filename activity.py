"""What people in an organization did, newest first, for the Organization
page: who claimed an aircraft, answered an alert, went on duty, joined.

Names are kept as they were, so the history still reads after someone leaves
or an aircraft is removed. Nothing here may stop the thing it describes: a row
that can't be written is logged and forgotten, by the kind of error only: a
database error's text repeats the values, names and addresses included.
"""
from datetime import datetime, timedelta

from models import OrgActivity

KEEP_DAYS = 90
MAX_LIMIT = 100
SCHEDULE_REPEAT_MINUTES = 10
ADMINS_ONLY = ("invited",)          # carries somebody's email address

KINDS = ("claimed", "released", "acked", "duty_on", "duty_off", "joined", "left", "removed", "invited",
         "role_changed", "schedule_changed", "renamed", "flight_added", "flight_changed", "flight_cancelled", "flight_back",
         "calendar_added", "calendar_removed")


def _name(user) -> str:
    from orgs import person_name     # orgs imports this module
    return person_name(user)


def record(db, org_id, kind: str, who=None, tail=None, about=None) -> None:
    """Add a row to the session, for the caller to commit along with what it
    describes. `who` is the User who did it, None for the shared phone."""
    if org_id is None:
        return
    db.flush()          # the caller's own changes: their errors are not ours to swallow
    try:
        with db.begin_nested():
            now = datetime.utcnow()
            db.query(OrgActivity).filter(
                OrgActivity.org_id == org_id, OrgActivity.at < now - timedelta(days=KEEP_DAYS),
            ).delete(synchronize_session=False)
            db.add(OrgActivity(
                org_id=org_id, at=now, kind=kind, who_id=who.id if who is not None else None,
                who=_name(who)[:255] if who is not None else None,
                tail=str(tail)[:20] if tail else None, about=str(about)[:300] if about else None,
            ))
    except Exception as e:
        print(f"Activity not recorded ({kind}): {type(e).__name__}")


def note(db, org_id, kind: str, who=None, tail=None, about=None) -> None:
    """record() for something already committed: commits by itself."""
    try:
        record(db, org_id, kind, who, tail, about)
        db.commit()
    except Exception as e:
        print(f"Activity not saved ({kind}): {type(e).__name__}")
        db.rollback()


def note_schedule(db, org_id, who, about: str) -> None:
    """Somebody's hours were changed. Setting up a week is many small saves:
    one row for each editor and person per SCHEDULE_REPEAT_MINUTES."""
    try:
        recent = db.query(OrgActivity.id).filter(
            OrgActivity.org_id == org_id, OrgActivity.kind == "schedule_changed", OrgActivity.who_id == who.id,
            OrgActivity.about == about, OrgActivity.at > datetime.utcnow() - timedelta(minutes=SCHEDULE_REPEAT_MINUTES),
        ).first()
    except Exception as e:
        print(f"Activity not read: {type(e).__name__}")
        db.rollback()
        return
    if recent is None:
        note(db, org_id, "schedule_changed", who, about=about)


def page(db, org_id, person, admin: bool, limit: int = 30, before: datetime = None) -> dict:
    """{"items": [...], "more": bool}, newest first, older than `before`."""
    limit = max(1, min(int(limit), MAX_LIMIT))
    q = db.query(OrgActivity).filter(OrgActivity.org_id == org_id,
                                     OrgActivity.at > datetime.utcnow() - timedelta(days=KEEP_DAYS))
    if not admin:
        q = q.filter(OrgActivity.kind.notin_(ADMINS_ONLY))
    if before is not None:
        q = q.filter(OrgActivity.at < before)
    ordered = q.order_by(OrgActivity.at.desc(), OrgActivity.id)
    rows = ordered.limit(limit + 1).all()
    more = len(rows) > limit
    if more and rows[limit].at == rows[limit - 1].at:
        # The next page starts before the last row's time, so rows of that
        # same moment have to be on this one.
        last = rows[limit - 1].at
        rows = [r for r in rows[:limit] if r.at != last] + ordered.filter(OrgActivity.at == last).all()
        more = q.filter(OrgActivity.at < last).first() is not None
    else:
        rows = rows[:limit]
    return {
        "items": [{"id": str(r.id), "at": r.at.isoformat(), "kind": r.kind, "who": r.who,
                   "you": r.who_id is not None and r.who_id == person.id, "tail": r.tail, "about": r.about} for r in rows],
        "more": more,
    }


def forget_user(db, user, org=None) -> None:
    """An account is being deleted: what it did goes, and so does the whole
    history of the organization it owns."""
    db.query(OrgActivity).filter(OrgActivity.who_id == user.id).delete(synchronize_session=False)
    if org is not None:
        db.query(OrgActivity).filter(OrgActivity.org_id == org.id).delete(synchronize_session=False)
