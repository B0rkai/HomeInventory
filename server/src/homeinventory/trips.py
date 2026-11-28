"""Shopping trips and the shop: a day someone goes, the lines bought on it
(`trip_lines.py`), ticking them into the basket in the shop, and saying one's done once
home and things are put away, which buys what's in the basket.

A trip is claimed like a line ("Megyek"): whoever goes gets its lines, and those joining it
later. Its day passing with nobody done moves it on a day; being done ends it, and what's
left of it moves on to the next trip that fits. The morning of a trip, everyone is told.
"""

import dataclasses
from datetime import date, datetime, time
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from homeinventory.common import NO_CONTENT, announce_changes, conflict, get_notifier, get_or_404
from homeinventory.cooking_lines import settle
from homeinventory.db import get_session
from homeinventory.identity import current_user
from homeinventory.models import (
    ACTIVE,
    Item,
    Request,
    RequestKind,
    RequestStatus,
    ShoppingTrip,
    User,
    utcnow,
)
from homeinventory.notify import Notifier, trip_message
from homeinventory.requests import (
    check_picks,
    check_place,
    doer,
    household_timezone,
    mark_bought,
    needs_place,
)
from homeinventory.schemas import (
    BasketPut,
    RequestAssign,
    RequestOut,
    ShoppingDone,
    TripCreate,
    TripOut,
    TripSuggestion,
    TripUpdate,
)
from homeinventory.trip_lines import assign_trips, merge_trips, roll_trips, suggest_trips

router = APIRouter(dependencies=[Depends(current_user), Depends(announce_changes)])

# The morning push about a trip today, from this hour (the household's time).
TRIP_TELL_AT = time(7)


def _unprocessable(detail: str) -> HTTPException:
    return HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail)


def _today(tz: ZoneInfo) -> date:
    return datetime.now(tz).date()


def _check_day(day: date, tz: ZoneInfo) -> None:
    if day < _today(tz):
        raise _unprocessable("A trip is planned for today or later")


def _open_trip(session: Session, trip_id: int) -> ShoppingTrip:
    trip = get_or_404(session, ShoppingTrip, trip_id)
    if trip.ended_at is not None:
        raise conflict("The trip is over")
    return trip


def _count(session: Session, trip_id: int) -> int:
    return session.scalar(
        select(func.count(Request.id)).where(Request.trip_id == trip_id, Request.status.in_(ACTIVE))
    )


def _go(session: Session, trip: ShoppingTrip, goer: User, *conditions) -> None:
    """Makes someone the trip's goer, if it's still as expected (409 otherwise): its open
    lines are theirs."""
    changed = session.execute(
        update(ShoppingTrip)
        .where(ShoppingTrip.id == trip.id, ShoppingTrip.ended_at.is_(None), *conditions)
        .values(goer_id=goer.id)
    )
    if not changed.rowcount:
        raise conflict("The trip has changed in the meantime")
    session.execute(
        update(Request)
        .where(Request.trip_id == trip.id, Request.status == RequestStatus.OPEN)
        .values(status=RequestStatus.CLAIMED, claimed_by_id=goer.id, claimed_at=utcnow())
    )
    session.refresh(trip)


def check_trips(session: Session, notifier: Notifier, now: datetime, tz: ZoneInfo) -> bool:
    """Moves on the trips whose day passed, and from the morning tells everyone about the
    ones today, once each. Whether anything changed."""
    local = now.astimezone(tz)
    today = local.date()
    rolled = roll_trips(session, today)
    told = []
    if local.time() >= TRIP_TELL_AT:
        told = [
            trip
            for trip in session.scalars(
                select(ShoppingTrip).where(
                    ShoppingTrip.day == today, ShoppingTrip.ended_at.is_(None)
                )
            )
            if trip.told_on != today
        ]
        for trip in told:
            trip.told_on = today
    session.commit()
    for trip in told:
        notifier.send(
            session,
            None,
            trip_message(
                "trip",
                trip.goer_name,
                today.isoformat(),
                _count(session, trip.id),
                f"trip-{trip.id}",
            ),
        )
    return rolled


@router.get("/trips")
def list_trips(
    session: Session = Depends(get_session),
    tz: ZoneInfo = Depends(household_timezone),
) -> list[TripOut]:
    """The trips not ended, earliest first."""
    if roll_trips(session, _today(tz)):
        session.commit()
    trips = session.scalars(
        select(ShoppingTrip)
        .where(ShoppingTrip.ended_at.is_(None))
        .order_by(ShoppingTrip.day, ShoppingTrip.id)
    )
    return [TripOut.model_validate(trip) for trip in trips]


@router.get("/trips/suggestions")
def list_trip_suggestions(
    session: Session = Depends(get_session),
    tz: ZoneInfo = Depends(household_timezone),
) -> list[TripSuggestion]:
    """The fewest days that would cover the lines a cooking waits for and no trip does."""
    today = _today(tz)
    roll_trips(session, today)
    assign_trips(session)
    session.commit()
    return [
        TripSuggestion(**dataclasses.asdict(suggestion))
        for suggestion in suggest_trips(session, today)
    ]


@router.post("/trips", status_code=status.HTTP_201_CREATED)
def create_trip(
    new: TripCreate,
    user: User = Depends(current_user),
    session: Session = Depends(get_session),
    tz: ZoneInfo = Depends(household_timezone),
) -> TripOut:
    """Plans a trip for a day: the lines whose window holds it go on it. A day has one
    trip: planning one for a day that has it answers with that one."""
    _check_day(new.day, tz)
    existing = session.scalar(
        select(ShoppingTrip)
        .where(ShoppingTrip.day == new.day, ShoppingTrip.ended_at.is_(None))
        .order_by(ShoppingTrip.id)
    )
    if existing is not None:
        return TripOut.model_validate(existing)
    trip = ShoppingTrip(day=new.day, created_by_id=None if user.admin else user.id)
    session.add(trip)
    session.flush()
    assign_trips(session)
    session.commit()
    return TripOut.model_validate(trip)


@router.patch("/trips/{trip_id}")
def update_trip(
    trip_id: int,
    update: TripUpdate,
    session: Session = Depends(get_session),
    tz: ZoneInfo = Depends(household_timezone),
) -> TripOut:
    """Moves a trip to another day; its lines follow the windows. Onto a day with a trip,
    the two become one (`merge_trips`), which it answers with."""
    trip = _open_trip(session, trip_id)
    _check_day(update.day, tz)
    trip.day = update.day
    trip.told_on = None
    session.flush()
    assign_trips(session)
    into = merge_trips(session).get(trip.id, trip.id)
    session.commit()
    return TripOut.model_validate(session.get_one(ShoppingTrip, into))


@router.delete("/trips/{trip_id}", **NO_CONTENT)
def delete_trip(trip_id: int, session: Session = Depends(get_session)) -> None:
    """Drops a planned trip: its lines move to another that fits, if any. Claims stay."""
    trip = _open_trip(session, trip_id)
    session.execute(update(Request).where(Request.trip_id == trip.id).values(trip_id=None))
    session.delete(trip)
    session.flush()
    assign_trips(session)
    session.commit()


@router.post("/trips/{trip_id}/go")
def go_on_trip(
    trip_id: int,
    user: User = Depends(current_user),
    session: Session = Depends(get_session),
    notifier: Notifier = Depends(get_notifier),
) -> TripOut:
    """Says "I'm going": the trip's open lines are theirs, and those joining it later. Only
    a trip nobody goes on yet; the other is told."""
    trip = _open_trip(session, trip_id)
    _go(session, trip, user, ShoppingTrip.goer_id.is_(None))
    session.commit()
    notifier.send(
        session,
        user.id,
        trip_message(
            "going",
            user.display_name,
            trip.day.isoformat(),
            _count(session, trip.id),
            f"trip-{trip.id}",
        ),
    )
    return TripOut.model_validate(trip)


@router.post("/trips/{trip_id}/assign")
def assign_trip(
    trip_id: int,
    assign: RequestAssign,
    user: User = Depends(current_user),
    session: Session = Depends(get_session),
    notifier: Notifier = Depends(get_notifier),
) -> TripOut:
    """Sends someone on a trip (the admin pages), whoever went before; they're told."""
    goer = session.get(User, assign.user_id)
    if goer is None or goer.admin:
        raise _unprocessable("No such person")
    trip = _open_trip(session, trip_id)
    _go(session, trip, goer)
    session.commit()
    if goer.id != user.id:
        notifier.send(
            session,
            user.id,
            trip_message(
                "going",
                goer.display_name,
                trip.day.isoformat(),
                _count(session, trip.id),
                f"trip-{trip.id}",
            ),
            to_user_id=goer.id,
        )
    return TripOut.model_validate(trip)


@router.post("/trips/{trip_id}/ungo")
def leave_trip(
    trip_id: int,
    user: User = Depends(current_user),
    session: Session = Depends(get_session),
) -> TripOut:
    """Takes back one's own "I'm going" (on the admin pages, anyone's): the lines it gave
    them that aren't in their basket are open again."""
    trip = _open_trip(session, trip_id)
    goer_id = trip.goer_id
    if goer_id is None or (goer_id != user.id and not user.admin):
        raise conflict("The trip has changed in the meantime")
    trip.goer_id = None
    session.execute(
        update(Request)
        .where(
            Request.trip_id == trip.id,
            Request.status == RequestStatus.CLAIMED,
            Request.claimed_by_id == goer_id,
            Request.basket_by_id.is_(None),
        )
        .values(status=RequestStatus.OPEN, claimed_by_id=None, claimed_at=None)
    )
    session.commit()
    session.refresh(trip)
    return TripOut.model_validate(trip)


# The shop


def _line(session: Session, request_id: int) -> Request:
    request = get_or_404(session, Request, request_id)
    if request.kind != RequestKind.BUY or request.status not in ACTIVE:
        raise conflict("The request has changed in the meantime")
    return request


@router.put("/requests/{request_id}/basket")
def put_in_basket(
    request_id: int,
    put: BasketPut,
    user: User = Depends(current_user),
    session: Session = Depends(get_session),
) -> RequestOut:
    """Ticks a line in the shop: it's in their basket (and theirs, if anyone else had
    claimed it), bought once they're done. Where any variant will do, `item_ids` are the
    ones picked; sent again, they replace those. Not a line in someone else's basket."""
    request = _line(session, request_id)
    picks = check_picks(session, request, put.item_ids)
    now = utcnow()
    changed = session.execute(
        update(Request)
        .where(
            Request.id == request.id,
            Request.status.in_(ACTIVE),
            (Request.basket_by_id.is_(None)) | (Request.basket_by_id == user.id),
        )
        .values(
            status=RequestStatus.CLAIMED,
            claimed_by_id=user.id,
            claimed_at=request.claimed_at if request.claimed_by_id == user.id else now,
            basket_by_id=user.id,
            basket_at=request.basket_at or now,
            basket_items=[pick.id for pick in picks],
            reminded_by_id=None,
            reminded_at=None,
        )
    )
    if not changed.rowcount:
        raise conflict("The request has changed in the meantime")
    session.commit()
    session.refresh(request)
    return RequestOut.model_validate(request)


@router.delete("/requests/{request_id}/basket")
def take_from_basket(
    request_id: int,
    user: User = Depends(current_user),
    session: Session = Depends(get_session),
) -> RequestOut:
    """Unticks a line: out of their basket again (still theirs)."""
    request = _line(session, request_id)
    changed = session.execute(
        update(Request)
        .where(Request.id == request.id, Request.basket_by_id == user.id)
        .values(basket_by_id=None, basket_at=None, basket_items=[])
    )
    if not changed.rowcount:
        raise conflict("The request has changed in the meantime")
    session.flush()
    assign_trips(session)
    session.commit()
    session.refresh(request)
    return RequestOut.model_validate(request)


@router.post("/shopping/done")
def finish_shopping(
    done: ShoppingDone,
    user: User = Depends(current_user),
    session: Session = Depends(get_session),
    notifier: Notifier = Depends(get_notifier),
    tz: ZoneInfo = Depends(household_timezone),
) -> list[RequestOut]:
    """Home, things put away: the lines in their basket are bought (as one bought at a
    time), an item with no place put where `places` says. `trip_id` ends that trip; what's
    left of it moves on to the next that fits. The other is told once."""
    user = doer(session, user, done.by)
    trip = _open_trip(session, done.trip_id) if done.trip_id is not None else None
    basket = list(
        session.scalars(
            select(Request)
            .where(Request.basket_by_id == user.id, Request.status.in_(ACTIVE))
            .order_by(Request.id)
        )
    )
    places = {put.request_id: put.location_id for put in done.places}
    puts = {}
    for request in basket:
        if needs_place(request):
            if request.id not in places:
                raise _unprocessable("Say where each item with no place goes")
            puts[request.id] = check_place(session, request, places[request.id])
    bought = []
    for request in basket:
        changed = session.execute(
            update(Request)
            .where(Request.id == request.id, Request.status.in_(ACTIVE))
            .values(status=RequestStatus.DONE, closed_by_id=user.id, closed_at=utcnow())
        )
        if not changed.rowcount:
            continue
        session.refresh(request)
        # A picked item deleted since is left out.
        picks = check_picks(
            session, request, [id for id in request.basket_items if session.get(Item, id)]
        )
        mark_bought(session, user, request, picks, puts.get(request.id))
        bought.append(request)
    if trip is not None:
        trip.ended_at = utcnow()
    session.flush()
    settle(session, user)
    session.commit()
    if bought:
        notifier.send(
            session,
            user.id,
            trip_message(
                "shopped",
                user.display_name,
                _today(tz).isoformat(),
                # Things, not lines: an item wanted in two places is one.
                len({request.item_id or -request.id for request in bought}),
                "shopped",
            ),
        )
    return [RequestOut.model_validate(request) for request in bought]
