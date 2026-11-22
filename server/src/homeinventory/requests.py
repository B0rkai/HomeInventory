"""Chores, and requests: something to buy or do, from open through claimed to done.

Buy requests come from stock levels (see `places.set_stock`); chore requests are
reported by hand, or open by themselves when a scheduled chore falls due (checked every
minute and whenever chores or requests are listed, see `schedule.py`). Every state change
is one conditional UPDATE, so when both users tap at once exactly one wins and the other
gets 409. Reporting, claiming and finishing tell the other user (`notify.py`).
"""

import dataclasses
from datetime import UTC, datetime, time
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Response, status
from fastapi import Request as HTTPRequest
from sqlalchemy import and_, case, func, select, update
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session

from homeinventory.activity import record, record_request
from homeinventory.common import (
    NO_CONTENT,
    announce_changes,
    conflict,
    get_live,
    get_notifier,
    get_or_404,
)
from homeinventory.db import get_session
from homeinventory.identity import current_user
from homeinventory.live import LiveUpdates
from homeinventory.models import (
    ACTIVE,
    ACTIVE_WHERE,
    Action,
    Chore,
    Cooking,
    Item,
    Level,
    Location,
    Request,
    RequestKind,
    RequestStatus,
    Stock,
    User,
    UTCDateTime,
    utcnow,
)
from homeinventory.notify import Event, Notifier, message_for
from homeinventory.schedule import History, due_at
from homeinventory.schemas import (
    ChoreCreate,
    ChoreDone,
    ChoreOut,
    ChoreUpdate,
    RequestAssign,
    RequestCreate,
    RequestDone,
    RequestKeep,
    RequestOut,
)
from homeinventory.trip_lines import assign_trips

router = APIRouter(dependencies=[Depends(current_user), Depends(announce_changes)])

CLOSED = (RequestStatus.DONE, RequestStatus.CANCELLED)


def household_timezone(request: HTTPRequest) -> ZoneInfo:
    return ZoneInfo(request.app.state.settings.timezone)


# Buy requests, driven by stock levels


def open_buy_request(session: Session, item_id: int, location_id: int, user: User) -> bool:
    """Opens a request to buy an item for a location, unless one is already open or claimed.
    Whether it opened one."""
    inserted = session.execute(
        insert(Request)
        .values(
            kind=RequestKind.BUY,
            item_id=item_id,
            location_id=location_id,
            status=RequestStatus.OPEN,
            created_by_id=user.id,
            created_at=utcnow(),
        )
        .on_conflict_do_nothing(
            index_elements=[Request.item_id, Request.location_id], index_where=ACTIVE_WHERE
        )
    )
    return bool(inserted.rowcount)


def close_buy_requests(
    session: Session, item_id: int, location_id: int, user: User, closed: RequestStatus
) -> list[int]:
    """Marks the active request to buy an item for a location done or cancelled; the ids."""
    result = session.execute(
        update(Request)
        .where(
            Request.kind == RequestKind.BUY,
            Request.item_id == item_id,
            Request.location_id == location_id,
            Request.status.in_(ACTIVE),
        )
        .values(status=closed, closed_by_id=user.id, closed_at=utcnow())
        .returning(Request.id)
    )
    return list(result.scalars())


SHORT = (Level.LOW, Level.OUT)


def variants_of(session: Session, item: Item) -> list[Item]:
    """The item and the others sharing its name (ignoring case): kinds of one supply."""
    folded = item.name.casefold()
    return [
        i for i in session.scalars(select(Item).order_by(Item.id)) if i.name.casefold() == folded
    ]


def interchangeable(item: Item) -> bool:
    """Whether others will do instead of it: its family's members (its variants, where the
    family is named after it)."""
    return item.family is not None


def group_of(session: Session, item: Item) -> list[Item]:
    """What will do instead of the item, itself included: its family, else just the item."""
    if item.family is None:
        return [item]
    folded = item.family.casefold()
    return [
        i
        for i in session.scalars(select(Item).order_by(Item.id))
        if i.family is not None and i.family.casefold() == folded
    ]


def family_short(session: Session, group: list[Item]) -> bool:
    """Whether a family (or the variants of an item where any will do) is short in the whole
    house: kept somewhere, and every member low or out wherever it's kept."""
    levels = list(
        session.scalars(select(Stock.level).where(Stock.item_id.in_([i.id for i in group])))
    )
    return bool(levels) and all(level in SHORT for level in levels)


def sync_variants_at(
    session: Session,
    group: list[Item],
    location_id: int,
    user: User,
    prefer: Item | None = None,
    closed: RequestStatus = RequestStatus.DONE,
) -> tuple[bool, list[int]]:
    """For a supply where any variant (or any of a family) will do, after a change at
    `location_id`: once every member is short wherever it's kept, it goes on the list for
    each place keeping it (as one of the restocked members kept there, `prefer` if it can;
    the list shows them as one line); once one member anywhere isn't, it comes off
    everywhere (as `closed`). Whether it opened a request, and the ids it closed."""
    ids = [item.id for item in group]
    if not family_short(session, group):
        places = set(session.scalars(select(Stock.location_id).where(Stock.item_id.in_(ids))))
        return False, [
            id
            for place in sorted(places | {location_id})
            for item_id in ids
            for id in close_buy_requests(session, item_id, place, user, closed)
        ]
    rows = list(session.scalars(select(Stock).where(Stock.item_id.in_(ids))))
    opened = False
    for place in sorted({row.location_id for row in rows}):
        active = session.scalar(
            select(Request.id)
            .where(
                Request.item_id.in_(ids),
                Request.location_id == place,
                Request.status.in_(ACTIVE),
            )
            .limit(1)
        )
        kept = {row.item_id for row in rows if row.location_id == place}
        candidates = [item for item in group if item.id in kept and item.restock]
        if active or not candidates:
            continue
        target = prefer if prefer in candidates else candidates[0]
        opened = open_buy_request(session, target.id, place, user) or opened
    return opened, []


def merge_variant_requests(session: Session, group: list[Item], user: User) -> None:
    """Any variant (or any of a family) now will do: unless the group is short in the whole
    house its requests go, and where it is, one stays per place."""
    ids = [item.id for item in group]
    short = family_short(session, group)
    places = set(session.scalars(select(Stock.location_id).where(Stock.item_id.in_(ids))))
    for location_id in places:
        active = list(
            session.scalars(
                select(Request)
                .where(
                    Request.item_id.in_(ids),
                    Request.location_id == location_id,
                    Request.status.in_(ACTIVE),
                )
                .order_by(Request.id)
            )
        )
        for request in active[1:] if short else active:
            request.status = RequestStatus.CANCELLED
            request.closed_by_id = user.id
            request.closed_at = utcnow()


# Chores


def check_place(session: Session, request: Request, location_id: int) -> int:
    """Where an item with no place (a written line taken into the inventory) goes."""
    if request.item_id is None or request.location_id is not None:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, "Only an item with no place is put somewhere"
        )
    return get_or_404(session, Location, location_id).id


def needs_place(request: Request) -> bool:
    """An item with no place that isn't bought just for a cooking: it's put somewhere once
    bought."""
    return request.item_id is not None and request.location_id is None and not request.for_cooking


def check_picks(session: Session, request: Request, item_ids: list[int]) -> list[Item]:
    """The variants (or family members) bought of the item a line asks for."""
    wanted = session.get_one(Item, request.item_id) if request.item_id is not None else None
    picks = [get_or_404(session, Item, item_id) for item_id in dict.fromkeys(item_ids)]
    if picks and (
        wanted is None
        or any(
            pick not in variants_of(session, wanted) and pick not in group_of(session, wanted)
            for pick in picks
        )
    ):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, "Not a variant of the item asked for"
        )
    return picks


def mark_bought(
    session: Session, user: User, request: Request, picks: list[Item], put: int | None
) -> Event:
    """A line just marked done: what was bought (`picks`, else the item asked for) goes
    back to plenty where it's needed (or `put`, for an item with no place), kept there from
    now on if it wasn't; one bought for a cooking that's kept nowhere has no level. Logged;
    returns what to tell."""
    event: Event = "done"
    location_id = put or request.location_id
    if request.item_id is None:
        record_request(session, user, Action.DONE, request)
        return event
    for item in picks or [session.get_one(Item, request.item_id)]:
        if location_id is None:
            # Bought for a cooking, kept nowhere: there's no level to set.
            record(session, user, Action.DONE, item=item)
            continue
        action = Action.DONE
        # Where any variant (or family member) will do, lots of any of them elsewhere counts.
        sources = [i.id for i in group_of(session, item)]
        # Another place stocked up on it: it was fetched from there, not bought. That
        # place's level stays; nobody books every roll carried upstairs.
        if session.scalar(
            select(Stock.id).where(
                Stock.item_id.in_(sources),
                Stock.location_id != location_id,
                Stock.level == Level.LOTS,
            )
        ):
            event, action = "fetched", Action.FETCHED
        values = {"level": Level.PLENTY, "updated_by_id": user.id, "updated_at": utcnow()}
        session.execute(
            insert(Stock)
            .values(item_id=item.id, location_id=location_id, **values)
            .on_conflict_do_update(index_elements=[Stock.item_id, Stock.location_id], set_=values)
        )
        record(session, user, action, item=item, location_id=location_id)
        if interchangeable(item):
            # Bought one: the family comes off the list at its other places too.
            sync_variants_at(session, group_of(session, item), location_id, user)
    return event


def doer(session: Session, user: User, by: int | None) -> User:
    """Who did the work: whoever marks it, or the person it's marked for. Admin hands work
    out but doesn't do it, so it's never marked for Admin."""
    if by is None:
        return user
    doer = session.get(User, by)
    if doer is None or doer.admin:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "No such person")
    return doer


def _check_chore_name(
    session: Session, location_id: int | None, name: str, own_id: int | None = None
) -> None:
    folded = name.casefold()
    if any(
        chore.name.casefold() == folded and chore.id != own_id
        for chore in session.scalars(select(Chore).where(Chore.location_id == location_id))
    ):
        raise conflict("This location (or the house) already has a chore with this name")


def _last_done(session: Session, chore_ids: list[int]) -> dict[int, Request]:
    """Each chore's latest done request, by chore id."""
    latest = (
        select(Request.chore_id, func.max(Request.closed_at).label("closed_at"))
        .where(Request.chore_id.in_(chore_ids), Request.status == RequestStatus.DONE)
        .group_by(Request.chore_id)
        .subquery()
    )
    requests = session.scalars(
        select(Request).join(
            latest,
            and_(Request.chore_id == latest.c.chore_id, Request.closed_at == latest.c.closed_at),
        )
    )
    return {request.chore_id: request for request in requests if request.chore_id}


def _histories(session: Session, chore_ids: list[int]) -> dict[int, tuple[History, bool]]:
    """Each chore's request history, and whether it has an open or claimed request."""
    rows = session.execute(
        select(
            Request.chore_id,
            func.max(Request.created_at),
            func.max(case((Request.status.in_(CLOSED), Request.closed_at))),
            func.max(case((Request.status.in_(ACTIVE), 1), else_=0)),
        )
        .where(Request.chore_id.in_(chore_ids))
        .group_by(Request.chore_id)
    )
    return {
        chore_id: (History(last_created=_utc(created), last_closed=_utc(closed)), bool(active))
        for chore_id, created, closed, active in rows
    }


def _utc(value: datetime | str | None) -> datetime | None:
    """An aggregate's time: SQLite hands it back untyped, as naive UTC text."""
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    return UTCDateTime().process_result_value(value, None)


def _due_at(chore: Chore, history: History, now: datetime, tz: ZoneInfo) -> datetime | None:
    due = due_at(
        repeat_days=chore.repeat_days,
        weekdays=chore.weekdays,
        scheduled_at=chore.scheduled_at,
        history=history,
        now=now,
        tz=tz,
    )
    # The API speaks UTC; the client shows local time.
    return due and due.astimezone(UTC)


def check_due_chores(
    session: Session, notifier: Notifier, live: LiveUpdates, now: datetime, tz: ZoneInfo
) -> None:
    """Opens a request for every scheduled chore that has fallen due since it was dealt
    with, and tells everyone."""
    opened = []
    chores = list(session.scalars(select(Chore).where(Chore.scheduled_at.is_not(None))))
    histories = _histories(session, [chore.id for chore in chores])
    for chore in chores:
        history, active = histories.get(chore.id, (History(), False))
        due = _due_at(chore, history, now, tz)
        if active or due is None or due > now:
            continue
        inserted = session.execute(
            insert(Request)
            .values(
                kind=RequestKind.CHORE,
                chore_id=chore.id,
                location_id=chore.location_id,
                status=RequestStatus.OPEN,
                created_by_id=None,
                created_at=due,
            )
            .on_conflict_do_nothing(index_elements=[Request.chore_id], index_where=ACTIVE_WHERE)
            .returning(Request.id)
        )
        opened.extend(inserted.scalars())
    session.commit()
    for id in opened:
        notifier.send(
            session, None, message_for(session, session.get_one(Request, id), "due", None)
        )
    if opened:
        live.publish(None)


# A line for a cooking coming into its buying window is told about in the morning, not at
# the midnight it opens.
WINDOW_TELL_AT = time(7)


def check_windows(session: Session, notifier: Notifier, now: datetime, tz: ZoneInfo) -> None:
    """Tells everyone about the lines for cookings worth buying from today on: once each,
    from the morning, and only those that waited for today (one open on the day it went on
    the list was told about with the cooking) with no shopping trip to buy them on."""
    local = now.astimezone(tz)
    if local.time() < WINDOW_TELL_AT:
        return
    today = local.date()
    opening = list(
        session.scalars(
            select(Request).where(
                Request.buy_from == today,
                Request.window_told.is_(False),
                Request.status.in_(ACTIVE),
            )
        )
    )
    for request in opening:
        request.window_told = True
    session.commit()
    for request in opening:
        # A trip is planned for it: that's what's told about.
        if request.trip_id is not None or request.created_at.astimezone(tz).date() >= today:
            continue
        cooking = request.cooking_id and session.get(Cooking, request.cooking_id)
        message = message_for(session, request, "window", None)
        notifier.send(
            session,
            None,
            dataclasses.replace(
                message,
                tag=f"window-{request.id}",
                day=cooking.day.isoformat() if cooking else None,
            ),
        )


def _chore_outs(session: Session, chores: list[Chore], tz: ZoneInfo) -> list[ChoreOut]:
    ids = [chore.id for chore in chores]
    last = _last_done(session, ids)
    histories = _histories(session, ids)
    now = utcnow()
    outs = []
    for chore in chores:
        done = last.get(chore.id)
        history = histories.get(chore.id, (History(), False))[0]
        outs.append(
            ChoreOut(
                id=chore.id,
                location_id=chore.location_id,
                name=chore.name,
                icon=chore.icon,
                last_done_at=done and done.closed_at,
                last_done_by_name=done and done.closed_by and done.closed_by.display_name,
                repeat_days=chore.repeat_days,
                repeat_weekdays=sorted(chore.weekdays),
                next_due_at=_due_at(chore, history, now, tz),
                one_off=chore.one_off,
            )
        )
    return outs


@router.get("/chores")
def list_chores(
    session: Session = Depends(get_session),
    tz: ZoneInfo = Depends(household_timezone),
    notifier: Notifier = Depends(get_notifier),
    live: LiveUpdates = Depends(get_live),
) -> list[ChoreOut]:
    check_due_chores(session, notifier, live, utcnow(), tz)
    chores = session.scalars(select(Chore).order_by(Chore.location_id, Chore.id))
    return _chore_outs(session, list(chores), tz)


@router.post("/chores", status_code=status.HTTP_201_CREATED)
def create_chore(
    new: ChoreCreate,
    user: User = Depends(current_user),
    session: Session = Depends(get_session),
    tz: ZoneInfo = Depends(household_timezone),
    notifier: Notifier = Depends(get_notifier),
) -> ChoreOut:
    """Adds a lasting chore to a place (or the house), or a one-off to-do, which is
    reported at once."""
    if new.location_id is not None:
        get_or_404(session, Location, new.location_id)
    # One-off to-dos may share a name: they come and go.
    if not new.one_off:
        _check_chore_name(session, new.location_id, new.name)
    chore = Chore(location_id=new.location_id, name=new.name, icon=new.icon, one_off=new.one_off)
    session.add(chore)
    session.flush()
    if chore.one_off:
        request = Request(
            kind=RequestKind.CHORE,
            chore_id=chore.id,
            location_id=chore.location_id,
            status=RequestStatus.OPEN,
            created_by_id=user.id,
            created_at=utcnow(),
        )
        session.add(request)
        record(session, user, Action.REPORTED, chore=chore, location_id=chore.location_id)
    session.commit()
    if chore.one_off:
        notifier.send(
            session, user.id, message_for(session, request, "reported", user.display_name)
        )
    return _chore_outs(session, [chore], tz)[0]


def _drop_if_one_off(session: Session, request: Request) -> None:
    """A one-off to-do goes, with its request, once it's done or cancelled."""
    if request.chore_id is None:
        return
    chore = session.get_one(Chore, request.chore_id)
    if chore.one_off:
        session.delete(chore)
        session.commit()


@router.patch("/chores/{chore_id}")
def update_chore(
    chore_id: int,
    update: ChoreUpdate,
    session: Session = Depends(get_session),
    tz: ZoneInfo = Depends(household_timezone),
) -> ChoreOut:
    chore = get_or_404(session, Chore, chore_id)
    if update.name is not None:
        _check_chore_name(session, chore.location_id, update.name, own_id=chore.id)
        chore.name = update.name
    if "icon" in update.model_fields_set:
        chore.icon = update.icon
    if {"repeat_days", "repeat_weekdays"} & update.model_fields_set:
        chore.repeat_days = update.repeat_days
        chore.repeat_weekdays = (
            sum(1 << day for day in set(update.repeat_weekdays)) if update.repeat_weekdays else None
        )
        repeats = chore.repeat_days is not None or chore.repeat_weekdays is not None
        chore.scheduled_at = utcnow() if repeats else None
    session.commit()
    return _chore_outs(session, [chore], tz)[0]


@router.delete("/chores/{chore_id}", **NO_CONTENT)
def delete_chore(chore_id: int, session: Session = Depends(get_session)) -> None:
    """Deletes a chore and its requests."""
    session.delete(get_or_404(session, Chore, chore_id))
    session.commit()


@router.post("/chores/{chore_id}/requests", status_code=status.HTTP_201_CREATED)
def report_chore(
    chore_id: int,
    response: Response,
    user: User = Depends(current_user),
    session: Session = Depends(get_session),
    notifier: Notifier = Depends(get_notifier),
) -> RequestOut:
    """Reports that a chore needs doing; if it's already reported, returns that request (200)."""
    chore = get_or_404(session, Chore, chore_id)
    inserted = session.execute(
        insert(Request)
        .values(
            kind=RequestKind.CHORE,
            chore_id=chore.id,
            location_id=chore.location_id,
            status=RequestStatus.OPEN,
            created_by_id=user.id,
            created_at=utcnow(),
        )
        .on_conflict_do_nothing(index_elements=[Request.chore_id], index_where=ACTIVE_WHERE)
    )
    if inserted.rowcount:
        record(session, user, Action.REPORTED, chore=chore, location_id=chore.location_id)
    session.commit()
    request = session.scalars(
        select(Request).where(Request.chore_id == chore.id, Request.status.in_(ACTIVE))
    ).one()
    if inserted.rowcount:
        notifier.send(
            session, user.id, message_for(session, request, "reported", user.display_name)
        )
    else:
        response.status_code = status.HTTP_200_OK
    return RequestOut.model_validate(request)


@router.post("/chores/{chore_id}/done")
def complete_chore(
    chore_id: int,
    done: ChoreDone | None = None,
    user: User = Depends(current_user),
    session: Session = Depends(get_session),
    tz: ZoneInfo = Depends(household_timezone),
    notifier: Notifier = Depends(get_notifier),
) -> ChoreOut:
    """Records a chore as done just now: its open or claimed request if it has one (and
    tells the other), else a request that's done from the start (nobody needs telling).
    `by`: the person who did it, when marked for them."""
    chore = get_or_404(session, Chore, chore_id)
    user = doer(session, user, done and done.by)
    now = utcnow()
    closed = {"status": RequestStatus.DONE, "closed_by_id": user.id, "closed_at": now}
    finished = session.execute(
        update(Request)
        .where(Request.chore_id == chore.id, Request.status.in_(ACTIVE))
        .values(**closed)
        .returning(Request.id)
    )
    finished_ids = list(finished.scalars())
    if not finished_ids:
        session.add(
            Request(
                kind=RequestKind.CHORE,
                chore_id=chore.id,
                location_id=chore.location_id,
                created_by_id=user.id,
                created_at=now,
                **closed,
            )
        )
    record(session, user, Action.DONE, chore=chore, location_id=chore.location_id)
    session.commit()
    for id in finished_ids:
        request = session.get_one(Request, id)
        notifier.send(session, user.id, message_for(session, request, "done", user.display_name))
    out = _chore_outs(session, [chore], tz)[0]
    if chore.one_off:
        session.delete(chore)
        session.commit()
    return out


# Requests


@router.get("/requests")
def list_requests(
    session: Session = Depends(get_session),
    tz: ZoneInfo = Depends(household_timezone),
    notifier: Notifier = Depends(get_notifier),
    live: LiveUpdates = Depends(get_live),
) -> list[RequestOut]:
    """The open and claimed requests, oldest first, scheduled chores that fell due included."""
    check_due_chores(session, notifier, live, utcnow(), tz)
    # Lines that went on by any road find their trip.
    assign_trips(session)
    session.commit()
    requests = session.scalars(
        select(Request).where(Request.status.in_(ACTIVE)).order_by(Request.id)
    )
    return [RequestOut.model_validate(request) for request in requests]


@router.post("/requests", status_code=status.HTTP_201_CREATED)
def create_request(
    new: RequestCreate,
    user: User = Depends(current_user),
    session: Session = Depends(get_session),
    notifier: Notifier = Depends(get_notifier),
) -> RequestOut:
    """Writes something on the shopping list that isn't kept track of: no item, no place.
    Done or cancelled, it's gone like any request; the same name may be on it twice."""
    request = Request(
        kind=RequestKind.BUY,
        name=new.name,
        status=RequestStatus.OPEN,
        created_by_id=user.id,
        created_at=utcnow(),
    )
    session.add(request)
    record(session, user, Action.LISTED, name=new.name)
    session.flush()
    assign_trips(session)
    session.commit()
    notifier.send(session, user.id, message_for(session, request, "reported", user.display_name))
    return RequestOut.model_validate(request)


def _transition(
    session: Session,
    request_id: int,
    *conditions,
    logged: tuple[User, Action] | None = None,
    assignee: User | None = None,
    **values,
) -> Request:
    """Changes a request if it's still in the expected state; 409 if someone got there first.
    Logs it as `logged` (who, what) unless the caller does."""
    changed = session.execute(
        update(Request).where(Request.id == request_id, *conditions).values(**values)
    )
    if not changed.rowcount:
        get_or_404(session, Request, request_id)
        raise conflict("The request has changed in the meantime")
    request = session.scalars(
        select(Request).where(Request.id == request_id).execution_options(populate_existing=True)
    ).one()
    if logged:
        record_request(session, *logged, request, assignee)
    session.commit()
    return request


@router.post("/requests/{request_id}/claim")
def claim_request(
    request_id: int,
    user: User = Depends(current_user),
    session: Session = Depends(get_session),
    notifier: Notifier = Depends(get_notifier),
) -> RequestOut:
    """Says "I'm on it". Only an open request can be claimed."""
    request = _transition(
        session,
        request_id,
        Request.status == RequestStatus.OPEN,
        logged=(user, Action.CLAIMED),
        status=RequestStatus.CLAIMED,
        claimed_by_id=user.id,
        claimed_at=utcnow(),
        # A nudge was about an earlier claim.
        reminded_by_id=None,
        reminded_at=None,
    )
    notifier.send(session, user.id, message_for(session, request, "claimed", user.display_name))
    return RequestOut.model_validate(request)


@router.post("/requests/{request_id}/assign")
def assign_request(
    request_id: int,
    assign: RequestAssign,
    user: User = Depends(current_user),
    session: Session = Depends(get_session),
    notifier: Notifier = Depends(get_notifier),
) -> RequestOut:
    """Gives a request to someone (the admin pages): claimed for them, whether it was open
    or someone's already; they're told. They can hand it back like their own claim."""
    assignee = session.get(User, assign.user_id)
    if assignee is None or assignee.admin:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "No such person")
    request = _transition(
        session,
        request_id,
        Request.status.in_(ACTIVE),
        logged=(user, Action.ASSIGNED),
        assignee=assignee,
        status=RequestStatus.CLAIMED,
        claimed_by_id=assignee.id,
        claimed_at=utcnow(),
        reminded_by_id=None,
        reminded_at=None,
    )
    if assignee.id != user.id:
        notifier.send(
            session,
            user.id,
            message_for(session, request, "assigned", user.display_name),
            to_user_id=assignee.id,
        )
    return RequestOut.model_validate(request)


@router.post("/requests/{request_id}/unclaim")
def unclaim_request(
    request_id: int,
    user: User = Depends(current_user),
    session: Session = Depends(get_session),
) -> RequestOut:
    """Takes back one's own claim, opening the request again."""
    request = _transition(
        session,
        request_id,
        Request.status == RequestStatus.CLAIMED,
        Request.claimed_by_id == user.id,
        logged=(user, Action.UNCLAIMED),
        status=RequestStatus.OPEN,
        claimed_by_id=None,
        claimed_at=None,
        reminded_by_id=None,
        reminded_at=None,
    )
    return RequestOut.model_validate(request)


@router.post("/requests/{request_id}/done")
def complete_request(
    request_id: int,
    done: RequestDone | None = None,
    user: User = Depends(current_user),
    session: Session = Depends(get_session),
    notifier: Notifier = Depends(get_notifier),
) -> RequestOut:
    """Marks a request done, whoever claimed it; a bought item's level goes back to plenty
    (one written in by hand has none, nor one bought for a cooking that's kept nowhere).
    Where any variant will do, `item_id` says which was bought: that one goes to plenty in
    the place, kept there from now on if it wasn't. An item with no place (a written line
    taken into the inventory) is put in `location_id` as it's bought, kept there from now on.
    `by`: the person who bought it, when marked for them."""
    user = doer(session, user, done and done.by)
    bought = None
    put = None
    if done and done.location_id is not None:
        put = check_place(session, get_or_404(session, Request, request_id), done.location_id)
    if done and done.item_id is not None:
        [bought] = check_picks(session, get_or_404(session, Request, request_id), [done.item_id])
    request = _transition(
        session,
        request_id,
        Request.status.in_(ACTIVE),
        status=RequestStatus.DONE,
        closed_by_id=user.id,
        closed_at=utcnow(),
    )
    event = mark_bought(session, user, request, [bought] if bought else [], put)
    session.commit()
    notifier.send(
        session, user.id, message_for(session, request, event, user.display_name, item=bought)
    )
    out = RequestOut.model_validate(request)
    _drop_if_one_off(session, request)
    return out


@router.post("/requests/{request_id}/keep")
def keep_request(
    request_id: int,
    keep: RequestKeep,
    user: User = Depends(current_user),
    session: Session = Depends(get_session),
) -> RequestOut:
    """Takes something written on the shopping list into the inventory: the line becomes
    one of an item (one of the same name and variant, or a new one) with no place yet,
    claimed as it was; done asks where it goes. Where that item is already on the list
    with no place, the written line just goes. 409 if the line was dealt with meanwhile."""

    def key(name: str, variant: str | None) -> tuple[str, str | None]:
        return name.casefold(), variant and variant.casefold()

    wanted = key(keep.name, keep.variant)
    item = next(
        (i for i in session.scalars(select(Item)) if key(i.name, i.variant) == wanted), None
    )
    if item is None:
        item = Item(name=keep.name, variant=keep.variant, restock=keep.restock)
        session.add(item)
        session.flush()
    written = (Request.name.is_not(None), Request.status.in_(ACTIVE))
    on_already = session.scalar(
        select(Request).where(
            Request.item_id == item.id,
            Request.location_id.is_(None),
            Request.status.in_(ACTIVE),
        )
    )
    if on_already is not None:
        # Commits it all, or nothing if the line is gone.
        _transition(
            session,
            request_id,
            *written,
            status=RequestStatus.CANCELLED,
            closed_by_id=user.id,
            closed_at=utcnow(),
        )
        return RequestOut.model_validate(on_already)
    return RequestOut.model_validate(
        _transition(session, request_id, *written, item_id=item.id, name=None)
    )


@router.post("/requests/{request_id}/remind")
def remind_request(
    request_id: int,
    user: User = Depends(current_user),
    session: Session = Depends(get_session),
    tz: ZoneInfo = Depends(household_timezone),
    notifier: Notifier = Depends(get_notifier),
) -> RequestOut:
    """Asks whoever claimed a request when it'll be done: a push to their devices. Only
    someone else's claim, and once a (local) day; 409 otherwise."""
    now = utcnow()
    today = datetime.combine(now.astimezone(tz).date(), time(), tz)
    request = _transition(
        session,
        request_id,
        Request.status == RequestStatus.CLAIMED,
        Request.claimed_by_id != user.id,
        (Request.reminded_at.is_(None)) | (Request.reminded_at < today),
        logged=(user, Action.REMINDED),
        reminded_by_id=user.id,
        reminded_at=now,
    )
    notifier.send(
        session,
        user.id,
        message_for(session, request, "reminder", user.display_name),
        to_user_id=request.claimed_by_id,
    )
    return RequestOut.model_validate(request)


@router.post("/requests/{request_id}/cancel")
def cancel_request(
    request_id: int,
    user: User = Depends(current_user),
    session: Session = Depends(get_session),
) -> RequestOut:
    """Drops a request that's no longer needed; a buy request leaves the level as it is."""
    request = _transition(
        session,
        request_id,
        Request.status.in_(ACTIVE),
        logged=(user, Action.CANCELLED),
        status=RequestStatus.CANCELLED,
        closed_by_id=user.id,
        closed_at=utcnow(),
    )
    out = RequestOut.model_validate(request)
    _drop_if_one_off(session, request)
    return out
