import datetime as dt

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError
from app.core.outbox import OutboxEvent
from app.modules.customers.schemas import TimeWindowIn
from app.modules.customers.service import validate_windows
from app.modules.identity.schemas import Role
from tests.factories import headers_for, make_user

URL = "/api/v1/customer/time-windows"
TODAY = dt.date(2026, 11, 20)  # the frozen test clock, a Friday


def w(start: str, end: str, weekday: int | None = 0, date: dt.date | None = None) -> TimeWindowIn:
    return TimeWindowIn(
        weekday=None if date else weekday,
        date=date,
        start=dt.time.fromisoformat(start),
        end=dt.time.fromisoformat(end),
    )


def reasons(windows: list[TimeWindowIn]) -> list[str]:
    with pytest.raises(AppError) as err:
        validate_windows(windows, TODAY)
    assert err.value.code == "time_window_invalid"
    return [p["reason"] for p in err.value.details]


def test_two_windows_of_at_least_two_hours_per_day_are_fine() -> None:
    validate_windows([w("09:00", "11:00"), w("14:00", "18:00"), w("09:00", "11:00", 1)], TODAY)


def test_windows_shorter_than_two_hours_are_rejected() -> None:
    assert reasons([w("09:00", "10:59")]) == ["shorter_than_2h"]


def test_end_must_be_after_start() -> None:
    assert reasons([w("12:00", "10:00")]) == ["end_before_start"]


def test_at_most_two_windows_per_weekday() -> None:
    assert reasons([w("08:00", "10:00"), w("11:00", "13:00"), w("14:00", "16:00")]) == [
        "more_than_2_per_day"
    ]


def test_overlapping_windows_on_the_same_day_are_rejected() -> None:
    assert reasons([w("09:00", "12:00"), w("11:00", "14:00")]) == ["overlap"]


def test_touching_windows_do_not_overlap() -> None:
    validate_windows([w("09:00", "11:00"), w("11:00", "13:00")], TODAY)


def test_dated_windows_are_grouped_per_date_and_not_in_the_past() -> None:
    validate_windows(
        [w("09:00", "11:00", date=TODAY), w("09:00", "11:00", date=TODAY + dt.timedelta(1))],
        TODAY,
    )
    assert reasons([w("09:00", "11:00", date=TODAY - dt.timedelta(1))]) == ["date_in_past"]


def test_times_are_whole_minutes() -> None:
    assert reasons([w("09:00:30", "11:00")]) == ["whole_minutes"]


async def test_customer_replaces_and_reads_own_windows_and_planning_is_triggered(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    headers = await headers_for(client, await make_user(db_session, Role.customer))
    body = {
        "windows": [
            {"weekday": 0, "start": "10:00", "end": "12:00"},
            {"date": "2026-11-21", "start": "14:00", "end": "17:30"},
        ]
    }

    put = await client.put(URL, headers=headers, json=body)
    got = await client.get(URL, headers=headers)

    assert put.status_code == 200
    assert got.json()["windows"] == put.json()["windows"]
    assert [(x["weekday"], x["date"], x["start"]) for x in got.json()["windows"]] == [
        (0, None, "10:00:00"),
        (None, "2026-11-21", "14:00:00"),
    ]
    event = await db_session.scalar(
        select(OutboxEvent).where(OutboxEvent.type == "TimeWindowUpdated")
    )
    assert event is not None


async def test_invalid_windows_change_nothing(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    headers = await headers_for(client, await make_user(db_session, Role.customer))
    await client.put(
        URL, headers=headers, json={"windows": [{"weekday": 1, "start": "09:00", "end": "11:00"}]}
    )

    res = await client.put(
        URL, headers=headers, json={"windows": [{"weekday": 1, "start": "09:00", "end": "10:00"}]}
    )

    assert res.status_code == 422
    assert res.json()["details"] == [{"index": 0, "reason": "shorter_than_2h"}]
    assert len((await client.get(URL, headers=headers)).json()["windows"]) == 1


async def test_customers_only_see_their_own_windows(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    alice = await headers_for(client, await make_user(db_session, Role.customer))
    bob = await headers_for(client, await make_user(db_session, Role.customer))
    await client.put(
        URL, headers=alice, json={"windows": [{"weekday": 2, "start": "09:00", "end": "11:00"}]}
    )

    assert (await client.get(URL, headers=bob)).json() == {"windows": [], "updated_at": None}


async def test_couriers_have_no_time_windows(client: AsyncClient, db_session: AsyncSession) -> None:
    headers = await headers_for(client, await make_user(db_session, Role.courier))

    assert (await client.get(URL, headers=headers)).status_code == 403


async def test_times_with_a_utc_offset_are_rejected_not_a_500(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    headers = await headers_for(client, await make_user(db_session, Role.customer))

    res = await client.put(
        URL,
        headers=headers,
        json={"windows": [{"weekday": 4, "start": "08:00:00+01:00", "end": "11:00"}]},
    )

    assert res.status_code == 422
    assert res.json()["code"] == "validation_error"


def test_problems_are_listed_in_index_order() -> None:
    windows = [w("09:00", "11:00", date=TODAY + dt.timedelta(days=i)) for i in range(11)]
    windows[2] = w("09:00", "09:30", date=TODAY + dt.timedelta(days=2))
    windows[10] = w("09:00", "10:00", date=TODAY + dt.timedelta(days=10))

    with pytest.raises(AppError) as err:
        validate_windows(windows, TODAY)

    assert [p["index"] for p in err.value.details] == [2, 10]
