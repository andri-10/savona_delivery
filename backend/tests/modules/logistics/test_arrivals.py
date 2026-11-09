import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.outbox import OutboxEvent
from app.modules.identity.schemas import Role
from tests.factories import headers_for, make_user
from tests.modules.logistics.helpers import ARRIVALS, add, announce, arrive, key, row


@pytest.fixture
async def courier(client: AsyncClient, db_session: AsyncSession) -> dict[str, str]:
    return await headers_for(client, await make_user(db_session, Role.courier))


async def test_courier_announces_an_expected_arrival(
    client: AsyncClient, db_session: AsyncSession, courier: dict[str, str]
) -> None:
    res = await client.post(
        ARRIVALS,
        headers=courier | key(),
        json={"expected_at": "2026-11-20T10:30:00Z", "vehicle_plate": "GE 482 SV"},
    )

    assert res.status_code == 201
    assert res.json()["status"] == "expected"
    assert res.json()["parcel_count"] == 0
    assert await db_session.scalar(
        select(OutboxEvent).where(OutboxEvent.type == "VanArrivalAnnounced")
    )


async def test_arrival_moves_parcels_to_the_depot_and_emits_parcels_arrived(
    client: AsyncClient, db_session: AsyncSession, courier: dict[str, str]
) -> None:
    arrival = await announce(client, courier)
    added = await add(client, courier, arrival, [row("RVX-1"), row("RVX-2")])

    await arrive(client, courier, arrival)
    detail = (await client.get(f"{ARRIVALS}/{arrival}", headers=courier)).json()

    assert detail["status"] == "arrived"
    assert detail["arrived_at"] is not None
    assert {p["state"] for p in detail["parcels"]} == {"AT_DEPOT"}
    event = await db_session.scalar(select(OutboxEvent).where(OutboxEvent.type == "ParcelsArrived"))
    assert event is not None
    assert sorted(event.payload["parcel_ids"]) == sorted(p["id"] for p in added["created"])


async def test_arriving_twice_is_409(client: AsyncClient, courier: dict[str, str]) -> None:
    arrival = await announce(client, courier)
    await arrive(client, courier, arrival)

    res = await client.post(f"{ARRIVALS}/{arrival}/arrive", headers=courier | key())

    assert res.status_code == 409
    assert res.json()["code"] == "already_arrived"


async def test_duplicate_tracking_codes_are_reported_not_added(
    client: AsyncClient, courier: dict[str, str]
) -> None:
    arrival = await announce(client, courier)
    await add(client, courier, arrival, [row("RVX-1")])

    second = await add(client, courier, arrival, [row("RVX-1"), row("RVX-2"), row("RVX-2")])

    assert [p["tracking_code"] for p in second["created"]] == ["RVX-2"]
    assert second["duplicates"] == ["RVX-1", "RVX-2"]


async def test_the_same_tracking_code_is_fine_for_another_courier_company(
    client: AsyncClient, db_session: AsyncSession, courier: dict[str, str]
) -> None:
    other_user = await make_user(db_session, Role.courier)
    from app.modules.logistics.models import Courier

    other = await db_session.scalar(select(Courier).where(Courier.user_id == other_user.id))
    assert other is not None
    other.company_name = "Other Express"
    await db_session.commit()
    other_headers = await headers_for(client, other_user)
    await add(client, courier, await announce(client, courier), [row("SAME-1")])

    res = await add(client, other_headers, await announce(client, other_headers), [row("SAME-1")])

    assert len(res["created"]) == 1


async def test_parcels_added_after_arrival_go_straight_to_the_depot(
    client: AsyncClient, courier: dict[str, str]
) -> None:
    arrival = await announce(client, courier)
    await arrive(client, courier, arrival)

    res = await add(client, courier, arrival, [row("LATE-1")])

    assert res["created"][0]["state"] == "AT_DEPOT"


async def test_recipients_are_matched_to_verified_customers_only(
    client: AsyncClient, db_session: AsyncSession, courier: dict[str, str]
) -> None:
    await make_user(db_session, Role.customer, email="giulia@example.org")
    await make_user(db_session, Role.customer, email="pending@example.org", verified=False)
    arrival = await announce(client, courier)

    res = await add(
        client,
        courier,
        arrival,
        [row("AAA", "Giulia@Example.org"), row("BBB", "pending@example.org"), row("CCC")],
    )

    matched = {p["tracking_code"]: p["customer_matched"] for p in res["created"]}
    assert matched == {"AAA": True, "BBB": False, "CCC": False}


async def test_idempotent_retry_returns_the_first_response_without_a_second_arrival(
    client: AsyncClient, courier: dict[str, str]
) -> None:
    headers = courier | key()
    body = {"expected_at": "2026-11-20T10:00:00Z"}

    first = await client.post(ARRIVALS, headers=headers, json=body)
    retry = await client.post(ARRIVALS, headers=headers, json=body)
    listed = await client.get(ARRIVALS, headers=courier)

    assert retry.status_code == 201
    assert retry.json() == first.json()
    assert listed.json()["total"] == 1


async def test_reusing_a_key_for_a_different_request_is_409(
    client: AsyncClient, courier: dict[str, str]
) -> None:
    headers = courier | key()
    await client.post(ARRIVALS, headers=headers, json={"expected_at": "2026-11-20T10:00:00Z"})

    res = await client.post(ARRIVALS, headers=headers, json={"expected_at": "2026-11-20T11:00:00Z"})

    assert res.status_code == 409
    assert res.json()["code"] == "idempotency_conflict"


async def test_idempotent_parcel_intake_is_not_applied_twice(
    client: AsyncClient, courier: dict[str, str]
) -> None:
    arrival = await announce(client, courier)
    headers = courier | key()
    body = {"parcels": [row("ONCE-1")]}

    first = await client.post(f"{ARRIVALS}/{arrival}/parcels", headers=headers, json=body)
    retry = await client.post(f"{ARRIVALS}/{arrival}/parcels", headers=headers, json=body)

    assert retry.json() == first.json()
    assert retry.json()["duplicates"] == []
    detail = await client.get(f"{ARRIVALS}/{arrival}", headers=courier)
    assert detail.json()["parcel_count"] == 1


async def test_cancel_removes_an_expected_arrival_and_its_parcels(
    client: AsyncClient, courier: dict[str, str]
) -> None:
    arrival = await announce(client, courier)
    await add(client, courier, arrival, [row("X-1")])

    res = await client.delete(f"{ARRIVALS}/{arrival}", headers=courier)

    assert res.status_code == 204
    assert (await client.get(f"{ARRIVALS}/{arrival}", headers=courier)).status_code == 404
    again = await add(client, courier, await announce(client, courier), [row("X-1")])
    assert again["duplicates"] == []


async def test_arrived_arrival_cannot_be_cancelled_and_its_parcels_cannot_be_removed(
    client: AsyncClient, courier: dict[str, str]
) -> None:
    arrival = await announce(client, courier)
    parcel = (await add(client, courier, arrival, [row("X-1")]))["created"][0]["id"]
    await arrive(client, courier, arrival)

    cancel = await client.delete(f"{ARRIVALS}/{arrival}", headers=courier)
    remove = await client.delete(f"{ARRIVALS}/{arrival}/parcels/{parcel}", headers=courier)

    assert (cancel.status_code, cancel.json()["code"]) == (409, "already_arrived")
    assert (remove.status_code, remove.json()["code"]) == (409, "already_arrived")


async def test_courier_removes_a_mistaken_parcel_before_arrival(
    client: AsyncClient, db_session: AsyncSession, courier: dict[str, str]
) -> None:
    arrival = await announce(client, courier)
    created = (await add(client, courier, arrival, [row("OK-1"), row("TYPO-1")]))["created"]

    res = await client.delete(f"{ARRIVALS}/{arrival}/parcels/{created[1]['id']}", headers=courier)

    assert res.status_code == 204
    detail = (await client.get(f"{ARRIVALS}/{arrival}", headers=courier)).json()
    assert [p["tracking_code"] for p in detail["parcels"]] == ["OK-1"]
    removed = await db_session.scalar(
        select(OutboxEvent).where(OutboxEvent.type == "ParcelRemoved")
    )
    assert removed is not None and removed.payload["parcel_id"] == created[1]["id"]


async def test_couriers_cannot_see_or_touch_other_couriers_arrivals(
    client: AsyncClient, db_session: AsyncSession, courier: dict[str, str]
) -> None:
    arrival = await announce(client, courier)
    other = await headers_for(client, await make_user(db_session, Role.courier))

    assert (await client.get(f"{ARRIVALS}/{arrival}", headers=other)).status_code == 404
    assert (await client.get(ARRIVALS, headers=other)).json()["total"] == 0
    assert (
        await client.post(f"{ARRIVALS}/{arrival}/arrive", headers=other | key())
    ).status_code == 404
    assert (await client.delete(f"{ARRIVALS}/{arrival}", headers=other)).status_code == 404
    res = await client.post(
        f"{ARRIVALS}/{arrival}/parcels", headers=other | key(), json={"parcels": [row("ZZZ")]}
    )
    assert res.status_code == 404


async def test_list_filters_by_status(client: AsyncClient, courier: dict[str, str]) -> None:
    await announce(client, courier)
    arrived = await announce(client, courier)
    await arrive(client, courier, arrived)

    res = await client.get(ARRIVALS, headers=courier, params={"status": "arrived"})

    assert [a["id"] for a in res.json()["items"]] == [arrived]


async def test_customers_cannot_use_courier_endpoints(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    headers = await headers_for(client, await make_user(db_session, Role.customer))

    assert (await client.get(ARRIVALS, headers=headers)).status_code == 403
