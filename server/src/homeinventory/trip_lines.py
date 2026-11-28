"""Which shopping trip each line on the list is bought on (docs/features.md, the meal
planner, shopping trips).

A line's window runs from the day it's worth buying from (fresh food for a cooking,
`Request.buy_from`) to the day of the cooking it's for; a plain shortage, or a line
written by hand, any day. Of the trips inside it, a line of fresh food goes on the last
(freshest), anything else on the first. Nothing about it is stored that the trips and the
windows don't say, so it's settled again whenever they may have changed: with the lines
(`cooking_lines.settle`), the trips, and every time the list is read.
"""

from dataclasses import dataclass
from datetime import date, timedelta

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from homeinventory.models import (
    ACTIVE,
    Cooking,
    Request,
    RequestKind,
    RequestStatus,
    ShoppingTrip,
    utcnow,
)


def open_trips(session: Session) -> list[ShoppingTrip]:
    """The trips not ended yet, earliest first."""
    return list(
        session.scalars(
            select(ShoppingTrip)
            .where(ShoppingTrip.ended_at.is_(None))
            .order_by(ShoppingTrip.day, ShoppingTrip.id)
        )
    )


def _lines(session: Session) -> list[Request]:
    return list(
        session.scalars(
            select(Request)
            .where(Request.kind == RequestKind.BUY, Request.status.in_(ACTIVE))
            .order_by(Request.id)
        )
    )


def _cooking_days(session: Session) -> dict[int, date]:
    return {id: day for id, day in session.execute(select(Cooking.id, Cooking.day))}


def window_end(request: Request, days: dict[int, date]) -> date | None:
    """The last day a line can be bought on: its cooking's; none for a shortage."""
    return days.get(request.cooking_id) if request.cooking_id is not None else None


def assign_trips(session: Session) -> None:
    """Puts each line on the trip inside its window, if any. A line ticked in the shop
    stays where it is while its trip lasts. A line joining a trip someone goes on is
    theirs, unless someone has claimed it already."""
    trips = open_trips(session)
    ids = {trip.id for trip in trips}
    days = _cooking_days(session)
    for request in _lines(session):
        if request.basket_by_id is not None and request.trip_id in ids:
            continue
        start, end = request.buy_from, window_end(request, days)
        fits = [
            trip
            for trip in trips
            if (start is None or trip.day >= start) and (end is None or trip.day <= end)
        ]
        trip = (fits[-1] if start is not None else fits[0]) if fits else None
        request.trip_id = trip and trip.id
        if trip is not None and trip.goer_id is not None and request.status == RequestStatus.OPEN:
            request.status = RequestStatus.CLAIMED
            request.claimed_by_id = trip.goer_id
            request.claimed_at = utcnow()
    session.flush()


@dataclass
class Suggestion:
    day: date
    request_ids: list[int]


def suggest_trips(session: Session, today: date) -> list[Suggestion]:
    """The fewest days covering the lines no trip covers that a cooking waits for: the
    earliest deadline's day before (or its window's first day, if later), covering every
    line whose window holds it; then again for the rest."""
    days = _cooking_days(session)
    waiting = []
    for request in _lines(session):
        end = window_end(request, days)
        if request.trip_id is None and end is not None and end >= today:
            waiting.append((max(request.buy_from or today, today), end, request.id))
    out = []
    while waiting:
        start, end, _ = min(waiting, key=lambda line: line[1])
        day = max(start, end - timedelta(days=1), today)
        covered = [line for line in waiting if line[0] <= day <= line[1]]
        out.append(Suggestion(day, sorted(line[2] for line in covered)))
        waiting = [line for line in waiting if line not in covered]
    return sorted(out, key=lambda suggestion: suggestion.day)


def merge_trips(session: Session) -> dict[int, int]:
    """A day has one trip: two on the same day (planned for one, moved or rolled onto it)
    become the one planned first. Its goer stays, else the other's goes; their lines join
    it, claims and baskets as they were. Which trip each dropped one went into."""
    kept: dict[date, ShoppingTrip] = {}
    merged: dict[int, int] = {}
    for trip in open_trips(session):
        into = kept.setdefault(trip.day, trip)
        if into is trip:
            continue
        if into.goer_id is None:
            into.goer_id = trip.goer_id
        if trip.told_on is not None and (into.told_on is None or trip.told_on > into.told_on):
            into.told_on = trip.told_on  # told already today: not again
        session.execute(update(Request).where(Request.trip_id == trip.id).values(trip_id=into.id))
        session.delete(trip)
        merged[trip.id] = into.id
    if merged:
        session.flush()
        assign_trips(session)
        for into in {kept_id for kept_id in merged.values()}:
            session.refresh(session.get_one(ShoppingTrip, into))
    return merged


def roll_trips(session: Session, today: date) -> bool:
    """A trip whose day passed with nobody done didn't happen: it moves on to today (into
    today's, if there is one). Whether any did, or any merged."""
    late = [trip for trip in open_trips(session) if trip.day < today]
    for trip in late:
        trip.day = today
    if late:
        session.flush()
        assign_trips(session)
    return bool(merge_trips(session)) or bool(late)
