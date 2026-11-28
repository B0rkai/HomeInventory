"""Shopping trips, the basket and being done."""

from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from homeinventory.models import Request, ShoppingTrip
from homeinventory.requests import check_windows
from homeinventory.trips import check_trips

BELA = {"Tailscale-User-Login": "bela@example.com", "Tailscale-User-Name": "Bela Kovacs"}
BELAS_PHONE = "https://push.example.com/bela"
ANNAS_PHONE = "https://push.example.com/anna"
BUDAPEST = ZoneInfo("Europe/Budapest")


def day(offset: int) -> date:
    return datetime.now(BUDAPEST).date() + timedelta(days=offset)


def trip(api, offset: int) -> int:
    response = api("POST", "/trips", {"day": str(day(offset))})
    assert response.status_code == 201, response.text
    return response.json()["id"]


def run_out(api, house, item: str = "sugar") -> dict:
    api("PUT", f"/locations/{house['pantry']}/stock/{house[item]}", {"level": "out"})
    return line_of(api, house[item])


def line_of(api, item_id: int) -> dict:
    return next(r for r in api("GET", "/requests").json() if r["item_id"] == item_id)


def level(api, location_id: int, item_id: int) -> str | None:
    rows = api("GET", "/stock").json()
    return next(
        (r["level"] for r in rows if (r["location_id"], r["item_id"]) == (location_id, item_id)),
        None,
    )


def subscribe(api, endpoint: str, headers=None) -> None:
    body = {"endpoint": endpoint, "keys": {"p256dh": "k", "auth": "a"}}
    if headers is None:
        api("PUT", "/push/subscriptions", body)
    else:
        api("PUT", "/push/subscriptions", body, headers)


def plan_chicken(api, offset: int) -> None:
    """Paprikás csirke in `offset` days; the chicken (1 day) is kept nowhere."""
    top = api("POST", "/groups", {"name": "Élelmiszer", "hue": "food"}).json()["id"]
    api("POST", "/groups", {"name": "Hús", "parent_id": top, "icons": ["meat"], "keeps_days": 1})
    recipe = api(
        "POST", "/recipes", {"name": "Paprikás csirke", "ingredients": [{"name": "Csirkemell"}]}
    ).json()
    api("POST", "/cookings", {"recipe_id": recipe["id"], "day": str(day(offset))})


def chicken_line(api) -> dict:
    return next(
        r for r in api("GET", "/requests").json() if r["for_cooking"] and r["item_id"] is not None
    )


def test_a_shortage_goes_on_the_first_trip(api, house) -> None:
    assert run_out(api, house)["trip_id"] is None
    later = trip(api, 3)
    first = trip(api, 1)
    assert line_of(api, house["sugar"])["trip_id"] == first
    assert [t["id"] for t in api("GET", "/trips").json()] == [first, later]
    # Written by hand: the same.
    written = api("POST", "/requests", {"name": "Elem"}).json()
    assert written["trip_id"] == first
    # Dropping the trip moves its lines on.
    assert api("DELETE", f"/trips/{first}").status_code == 204
    assert line_of(api, house["sugar"])["trip_id"] == later


def test_fresh_food_goes_on_the_last_trip_in_its_window(api) -> None:
    plan_chicken(api, 5)
    # Worth buying from day 4, needed on day 5.
    trip(api, 2)
    assert chicken_line(api)["trip_id"] is None
    on_four = trip(api, 4)
    on_five = trip(api, 5)
    assert chicken_line(api)["trip_id"] == on_five
    api("PATCH", f"/trips/{on_five}", {"day": str(day(6))})
    assert chicken_line(api)["trip_id"] == on_four


def test_suggestions_cover_the_lines_no_trip_does(api, house) -> None:
    plan_chicken(api, 5)
    line = chicken_line(api)
    run_out(api, house)  # no cooking waits for it: no suggestion
    assert api("GET", "/trips/suggestions").json() == [
        {"day": str(day(4)), "request_ids": [line["id"]]}
    ]
    trip(api, 4)
    assert api("GET", "/trips/suggestions").json() == []


def test_a_past_day_is_refused(api) -> None:
    assert api("POST", "/trips", {"day": str(day(-1))}).status_code == 422


def test_going_takes_its_lines_and_those_joining(api, house) -> None:
    on = trip(api, 1)
    run_out(api, house)
    response = api("POST", f"/trips/{on}/go", headers=BELA)
    assert response.json()["goer_name"] == "Bela Kovacs"
    assert line_of(api, house["sugar"])["claimed_by_name"] == "Bela Kovacs"
    # Only one goes.
    assert api("POST", f"/trips/{on}/go").status_code == 409
    # A line joining later is his too.
    paper = run_out(api, house, "paper")
    assert paper["claimed_by_name"] == "Bela Kovacs"
    # Taking it back opens them again; only his own.
    assert api("POST", f"/trips/{on}/ungo").status_code == 409
    assert api("POST", f"/trips/{on}/ungo", headers=BELA).json()["goer_id"] is None
    assert line_of(api, house["sugar"])["status"] == "open"


def test_the_basket_is_bought_once_done(api, house, pushes) -> None:
    subscribe(api, BELAS_PHONE, BELA)
    on = trip(api, 0)
    later = trip(api, 2)
    sugar = run_out(api, house)
    paper = run_out(api, house, "paper")
    response = api("PUT", f"/requests/{sugar['id']}/basket", {})
    assert response.status_code == 200, response.text
    ticked = response.json()
    assert (ticked["basket_by_name"], ticked["claimed_by_name"], ticked["status"]) == (
        "Anna Kovacs",
        "Anna Kovacs",
        "claimed",
    )
    # In her basket: not his to tick.
    assert api("PUT", f"/requests/{sugar['id']}/basket", {}, BELA).status_code == 409
    # Nothing is bought yet.
    assert level(api, house["pantry"], house["sugar"]) == "out"
    pushes.clear()
    response = api("POST", "/shopping/done", {"trip_id": on})
    assert [r["id"] for r in response.json()] == [sugar["id"]]
    assert level(api, house["pantry"], house["sugar"]) == "plenty"
    # The trip is over; what's left of it moves on.
    assert [t["id"] for t in api("GET", "/trips").json()] == [later]
    assert line_of(api, house["paper"])["trip_id"] == later
    assert paper["id"] == line_of(api, house["paper"])["id"]
    [(to, message)] = pushes
    assert (to, message["event"], message["count"], message["actor"]) == (
        BELAS_PHONE,
        "shopped",
        1,
        "Anna Kovacs",
    )


def test_unticking_takes_it_out_of_the_basket(api, house) -> None:
    sugar = run_out(api, house)
    api("PUT", f"/requests/{sugar['id']}/basket", {})
    assert api("DELETE", f"/requests/{sugar['id']}/basket", headers=BELA).status_code == 409
    out = api("DELETE", f"/requests/{sugar['id']}/basket").json()
    assert (out["basket_by_id"], out["claimed_by_name"]) == (None, "Anna Kovacs")
    # Done with nothing in the basket buys nothing.
    assert api("POST", "/shopping/done", {}).json() == []
    assert line_of(api, house["sugar"])["status"] == "claimed"


def test_several_of_a_family_can_be_picked(api, house) -> None:
    ids = [
        api("POST", "/items", {"name": name}).json()["id"] for name in ("Kenyér", "Kifli", "Zsemle")
    ]
    for item in ids:
        api("PATCH", f"/items/{item}", {"family": "Pékáru"})
    for wanted in ("plenty", "out"):
        for item in ids:
            api("PUT", f"/locations/{house['pantry']}/stock/{item}", {"level": wanted})
    [line] = [r for r in api("GET", "/requests").json() if r["item_id"] in ids]
    assert (
        api("PUT", f"/requests/{line['id']}/basket", {"item_ids": [house["sugar"]]}).status_code
        == 422
    )
    api("PUT", f"/requests/{line['id']}/basket", {"item_ids": ids[:2]})
    api("POST", "/shopping/done", {})
    assert [level(api, house["pantry"], item) for item in ids] == ["plenty", "plenty", "out"]
    assert not [r for r in api("GET", "/requests").json() if r["item_id"] in ids]


def test_an_item_with_no_place_is_put_somewhere_when_done(api, house) -> None:
    written = api("POST", "/requests", {"name": "Elem"}).json()
    kept = api("POST", f"/requests/{written['id']}/keep", {"name": "Elem"}).json()
    api("PUT", f"/requests/{kept['id']}/basket", {})
    assert api("POST", "/shopping/done", {}).status_code == 422
    done = api(
        "POST",
        "/shopping/done",
        {"places": [{"request_id": kept["id"], "location_id": house["wc"]}]},
    )
    assert done.status_code == 200, done.text
    assert level(api, house["wc"], kept["item_id"]) == "plenty"


def test_marked_for_someone_on_the_admin_pages(api, house) -> None:
    sugar = run_out(api, house)
    api("PUT", f"/requests/{sugar['id']}/basket", {}, BELA)
    bela = next(u for u in api("GET", "/users").json() if u["name"] == "Bela Kovacs")
    # Anna's basket is empty; Bela's isn't.
    assert api("POST", "/shopping/done", {}).json() == []
    assert len(api("POST", "/shopping/done", {"by": bela["id"]}).json()) == 1


def test_a_trip_not_done_moves_on_and_is_told_in_the_morning(app, api, house, pushes) -> None:
    subscribe(api, BELAS_PHONE, BELA)
    subscribe(api, ANNAS_PHONE)
    on = trip(api, 0)
    run_out(api, house)
    pushes.clear()
    with app.state.sessionmaker() as session:
        session.get_one(ShoppingTrip, on).day = day(-2)
        session.commit()

        def at(when: date, hour: int) -> datetime:
            return datetime(when.year, when.month, when.day, hour, tzinfo=BUDAPEST)

        assert check_trips(session, app.state.notifier, at(day(0), 6), BUDAPEST)
        assert session.get_one(ShoppingTrip, on).day == day(0)
        assert pushes == []
        assert not check_trips(session, app.state.notifier, at(day(0), 7), BUDAPEST)
        check_trips(session, app.state.notifier, at(day(0), 9), BUDAPEST)
    assert sorted((to, m["event"], m["count"]) for to, m in pushes) == [
        (ANNAS_PHONE, "trip", 1),
        (BELAS_PHONE, "trip", 1),
    ]


def test_a_window_with_a_trip_in_it_isnt_told(app, api, pushes) -> None:
    subscribe(api, BELAS_PHONE, BELA)
    plan_chicken(api, 5)
    trip(api, 4)
    pushes.clear()
    with app.state.sessionmaker() as session:
        [request] = session.query(Request).filter(Request.item_id.is_not(None)).all()
        request.created_at = datetime(2020, 1, 1, tzinfo=UTC)
        session.commit()
        opens = day(4)
        check_windows(
            session,
            app.state.notifier,
            datetime(opens.year, opens.month, opens.day, 8, tzinfo=BUDAPEST),
            BUDAPEST,
        )
    assert pushes == []


def test_a_day_has_one_trip(api, house) -> None:
    first = trip(api, 1)
    # Planning another for that day answers with the one there.
    assert trip(api, 1) == first
    assert [t["id"] for t in api("GET", "/trips").json()] == [first]


def test_moving_a_trip_onto_a_day_with_one_makes_them_one(api, house) -> None:
    run_out(api, house)
    other = trip(api, 1)
    later = trip(api, 3)
    api("POST", f"/trips/{later}/go", headers=BELA)
    # Sugar is on the first trip; Bela goes on the later one, which moves onto its day.
    assert line_of(api, house["sugar"])["trip_id"] == other
    moved = api("PATCH", f"/trips/{later}", {"day": str(day(1))}).json()
    assert moved["id"] == other  # the one planned first stays
    assert moved["goer_name"] == "Bela Kovacs"  # and the goer comes with the other
    assert [t["id"] for t in api("GET", "/trips").json()] == [other]
    sugar = line_of(api, house["sugar"])
    assert (sugar["trip_id"], sugar["claimed_by_name"]) == (other, "Bela Kovacs")


def test_a_late_trip_moves_into_todays(app, api, house, pushes) -> None:
    subscribe(api, ANNAS_PHONE)
    today = trip(api, 0)
    late = trip(api, 1)
    run_out(api, house)
    paper = api("POST", "/requests", {"name": "Elem"}).json()
    api("PUT", f"/requests/{paper['id']}/basket", {}, BELA)  # ticked in the shop already
    with app.state.sessionmaker() as session:
        session.get_one(ShoppingTrip, today).told_on = day(0)  # told this morning
        late_trip = session.get_one(ShoppingTrip, late)
        late_trip.day = day(-1)
        session.commit()
        session.execute(
            Request.__table__.update().where(Request.id == paper["id"]).values(trip_id=late)
        )
        session.commit()
        pushes.clear()
        now = datetime.combine(day(0), datetime.min.time(), BUDAPEST).replace(hour=9)
        assert check_trips(session, app.state.notifier, now, BUDAPEST)
        assert session.get(ShoppingTrip, late) is None
    assert [t["id"] for t in api("GET", "/trips").json()] == [today]
    assert line_of(api, house["sugar"])["trip_id"] == today
    basket = next(r for r in api("GET", "/requests").json() if r["id"] == paper["id"])
    assert (basket["trip_id"], basket["basket_by_name"]) == (today, "Bela Kovacs")
    assert pushes == []  # today's was told already: not again
