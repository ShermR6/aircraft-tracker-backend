"""The routes for flights and linked calendars, under /api/org. The rules are
in flights.py and flight_calendars.py.

Members may add, change and cancel their own flights, so these ask for the
person who signed in and check the role here, like the rest of /api/org."""
from fastapi import Depends, HTTPException, Request

import activity
import database
import flight_calendars
import flights
import orgs
import schedule
from calendar_feed import FeedError

ADMINS_ONLY = "Only an admin of your organization can change this."


def add_routes(app, get_person, get_db, limiter) -> None:

    def place(db, person):
        ws = orgs.workspace(db, person)
        return ws, ws.org or orgs.ensure_org(db, ws.account)

    def admin(db, person):
        ws, org = place(db, person)
        if ws.role == "member":
            raise HTTPException(status_code=403, detail=ADMINS_ONLY)
        return ws, org

    def refused(db, e: Exception) -> HTTPException:
        """Undo what was tried and say why."""
        db.rollback()
        return HTTPException(status_code=getattr(e, "status", 400), detail=str(e))

    no = (ValueError, orgs.OrgError, FeedError)

    @app.get("/api/org/flights")
    async def get_flights(start: str, end: str, person=Depends(get_person), db=Depends(get_db)):
        """Everybody's flights from one date to another."""
        ws, org = place(db, person)
        try:
            first, last = schedule.read_date(start), schedule.read_date(end)
            if not 0 <= (last - first).days <= flights.MAX_DAYS_SHOWN:
                raise ValueError("Ask for up to two months at a time.")
        except ValueError as e:
            raise refused(db, e)
        return flights.page(db, ws, org, first, last)

    @app.post("/api/org/flights")
    async def add_flight(body: dict, person=Depends(get_person), db=Depends(get_db)):
        """Book an aircraft. A member books it for themselves."""
        ws, org = place(db, person)
        try:
            aircraft, who = flights.add(db, ws, org, body)
        except no as e:
            raise refused(db, e)
        activity.record(db, org.id, "flight_added", person, tail=aircraft.tail_number, about=who)
        db.commit()
        return {"ok": True}

    @app.put("/api/org/flights/{flight_id}")
    async def change_flight(flight_id: str, body: dict, person=Depends(get_person), db=Depends(get_db)):
        ws, org = place(db, person)
        try:
            aircraft, who = flights.change(db, ws, org, flights.to_change(db, ws, org, flight_id), body)
        except no as e:
            raise refused(db, e)
        activity.record(db, org.id, "flight_changed", person, tail=aircraft.tail_number, about=who)
        db.commit()
        return {"ok": True}

    @app.post("/api/org/flights/{flight_id}/back")
    async def flight_is_back(flight_id: str, person=Depends(get_person), db=Depends(get_db)):
        """Its landing was not heard, and somebody says it is back."""
        ws, org = place(db, person)
        try:
            tail, who = flights.described(db, org, flights.mark_back(db, ws, org, flight_id))
        except no as e:
            raise refused(db, e)
        activity.record(db, org.id, "flight_back", person, tail=tail, about=who)
        db.commit()
        return {"ok": True}

    @app.delete("/api/org/flights/{flight_id}")
    async def cancel_flight(flight_id: str, person=Depends(get_person), db=Depends(get_db)):
        ws, org = place(db, person)
        try:
            flight = flights.to_change(db, ws, org, flight_id)
        except no as e:
            raise refused(db, e)
        tail, who = flights.described(db, org, flight)
        flights.cancel(db, flight)
        activity.record(db, org.id, "flight_cancelled", person, tail=tail, about=who)
        db.commit()
        return {"ok": True}

    @app.put("/api/org/flights-settings")
    async def change_flight_settings(body: dict, person=Depends(get_person), db=Depends(get_db)):
        """How long after the end of a flight the overdue alert goes out."""
        _, org = admin(db, person)
        try:
            flights.set_overdue_after(db, org, body.get("overdue_after"))
        except no as e:
            raise refused(db, e)
        return {"ok": True}

    @app.get("/api/org/calendars")
    async def get_calendars(person=Depends(get_person), db=Depends(get_db)):
        ws, org = place(db, person)
        return {"calendars": flight_calendars.listed(db, org), "can_edit": ws.role != "member"}

    @app.post("/api/org/calendars")
    @limiter.limit("10/minute")
    async def link_calendar(request: Request, body: dict, person=Depends(get_person), db=Depends(get_db)):
        """Link a calendar, and say at once what was found in it."""
        ws, org = admin(db, person)
        org_id = org.id
        try:
            found = await flight_calendars.link(db, database.SessionLocal, ws, org, body)
        except no as e:
            raise refused(db, e)
        except Exception as e:
            # Never on to Sentry: its report would hold the link.
            print(f"Calendar not linked: {type(e).__name__}")
            raise refused(db, FeedError("The calendar could not be read. Try again in a minute."))
        activity.note(db, org_id, "calendar_added", person, about=" ".join(str(body["name"]).split()))
        return found

    @app.post("/api/org/calendars/{calendar_id}/refresh")
    @limiter.limit("20/minute")
    async def refresh_calendar(request: Request, calendar_id: str, person=Depends(get_person), db=Depends(get_db)):
        _, org = admin(db, person)
        try:
            calendar = flight_calendars.find(db, org, calendar_id)
            key, url = calendar.id, flight_calendars.ask_again(db, calendar)
            return await flight_calendars.refresh(database.SessionLocal, key, url)
        except no as e:
            raise refused(db, e)
        except Exception as e:
            print(f"Calendar not refreshed: {type(e).__name__}")
            raise refused(db, FeedError("The calendar could not be read. Try again in a minute."))

    @app.delete("/api/org/calendars/{calendar_id}")
    async def unlink_calendar(calendar_id: str, person=Depends(get_person), db=Depends(get_db)):
        """Unlink a calendar. Its flights that have not begun go too."""
        _, org = admin(db, person)
        try:
            calendar = flight_calendars.find(db, org, calendar_id)
        except no as e:
            raise refused(db, e)
        name = calendar.name
        flight_calendars.unlink(db, org, calendar)
        activity.record(db, org.id, "calendar_removed", person, about=name)
        db.commit()
        return {"ok": True}
