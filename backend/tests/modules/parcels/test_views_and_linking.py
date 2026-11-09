from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.identity.schemas import Role
from tests.conftest import RecordingNotifier
from tests.factories import PASSWORD, customer_id_of, headers_for, make_building, make_user
from tests.modules.logistics.helpers import add, announce, arrive, row

MINE = "/api/v1/customer/parcels"
ADMIN = "/api/v1/admin/parcels"


async def _deliver_to(
    client: AsyncClient, db_session: AsyncSession, rows: list[dict[str, object]]
) -> list[dict[str, object]]:
    courier = await headers_for(client, await make_user(db_session, Role.courier))
    arrival = await announce(client, courier)
    created: list[dict[str, object]] = (await add(client, courier, arrival, rows))["created"]
    await arrive(client, courier, arrival)
    return created


async def test_customer_sees_own_parcels_with_status_and_timeline(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    building = await make_building(db_session, "B2 - Library")
    giulia = await make_user(
        db_session, Role.customer, email="giulia@example.org", building=building
    )
    headers = await headers_for(client, giulia)
    created = await _deliver_to(
        client, db_session, [row("G-001", "giulia@example.org", requires_locked=True)]
    )

    listed = await client.get(MINE, headers=headers)
    detail = await client.get(f"{MINE}/{created[0]['id']}", headers=headers)

    assert listed.json()["total"] == 1
    item = listed.json()["items"][0]
    assert (item["state"], item["delivery_method"], item["building_name"]) == (
        "AT_DEPOT",
        "locked",
        "B2 - Library",
    )
    assert item["courier_company"] == "Riviera Express"
    assert [t["state"] for t in detail.json()["timeline"]] == ["ANNOUNCED", "AT_DEPOT"]
    assert detail.json()["robot"] is None
    assert detail.json()["access_code_available"] is False


async def test_customer_gets_404_for_someone_elses_parcel(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    await make_user(db_session, Role.customer, email="giulia@example.org")
    marco = await headers_for(client, await make_user(db_session, Role.customer))
    created = await _deliver_to(client, db_session, [row("G-002", "giulia@example.org")])

    res = await client.get(f"{MINE}/{created[0]['id']}", headers=marco)

    assert res.status_code == 404
    assert (await client.get(MINE, headers=marco)).json()["total"] == 0


async def test_customer_state_filter(client: AsyncClient, db_session: AsyncSession) -> None:
    headers = await headers_for(
        client, await make_user(db_session, Role.customer, email="giulia@example.org")
    )
    await _deliver_to(client, db_session, [row("G-003", "giulia@example.org")])

    at_depot = await client.get(MINE, headers=headers, params={"state": ["AT_DEPOT", "ASSIGNED"]})
    delivered = await client.get(MINE, headers=headers, params={"state": "DELIVERED"})

    assert at_depot.json()["total"] == 1
    assert delivered.json()["total"] == 0


async def test_admin_lists_all_parcels_with_filters_and_detail(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    admin = await headers_for(client, await make_user(db_session, Role.admin))
    giulia = await make_user(db_session, Role.customer, email="giulia@example.org")
    created = await _deliver_to(
        client,
        db_session,
        [
            row("RVX-100", "giulia@example.org", requires_locked=True),
            row("RVX-200", "stranger@example.org"),
        ],
    )

    everything = await client.get(ADMIN, headers=admin)
    locked = await client.get(ADMIN, headers=admin, params={"requires_locked": "true"})
    giulias = await client.get(
        ADMIN, headers=admin, params={"customer_id": str(await customer_id_of(db_session, giulia))}
    )
    search = await client.get(ADMIN, headers=admin, params={"q": "200"})
    detail = await client.get(f"{ADMIN}/{created[1]['id']}", headers=admin)

    assert everything.json()["total"] == 2
    assert [p["tracking_code"] for p in locked.json()["items"]] == ["RVX-100"]
    assert [p["tracking_code"] for p in giulias.json()["items"]] == ["RVX-100"]
    assert giulias.json()["items"][0]["customer_name"] == "Giulia Rossi"
    assert [p["tracking_code"] for p in search.json()["items"]] == ["RVX-200"]
    assert detail.json()["customer_id"] is None
    assert detail.json()["recipient_email"] == "stranger@example.org"
    assert [t["state"] for t in detail.json()["timeline"]] == ["ANNOUNCED", "AT_DEPOT"]


async def test_admin_parcel_404_and_role_guard(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    admin = await headers_for(client, await make_user(db_session, Role.admin))
    customer = await headers_for(client, await make_user(db_session, Role.customer))

    missing = await client.get(f"{ADMIN}/00000000-0000-4000-8000-000000000000", headers=admin)
    forbidden = await client.get(ADMIN, headers=customer)

    assert missing.status_code == 404
    assert forbidden.status_code == 403


async def test_parcel_waiting_for_an_unknown_email_is_linked_when_that_customer_verifies(
    client: AsyncClient, db_session: AsyncSession, mail: RecordingNotifier
) -> None:
    created = await _deliver_to(client, db_session, [row("LATE-001", "newbie@example.org")])
    building = await make_building(db_session)
    await client.post(
        "/api/v1/auth/register",
        json={
            "email": "newbie@example.org",
            "password": PASSWORD,
            "role": "customer",
            "display_name": "Newbie",
            "building_id": str(building.id),
        },
    )
    unverified_admin_view = await client.get(
        f"{ADMIN}/{created[0]['id']}",
        headers=await headers_for(client, await make_user(db_session, Role.admin)),
    )

    await client.post(
        "/api/v1/auth/verify-email",
        json={"email": "newbie@example.org", "code": mail.last_code("newbie@example.org")},
    )
    login = await client.post(
        "/api/v1/auth/login", json={"email": "newbie@example.org", "password": PASSWORD}
    )
    mine = await client.get(
        MINE, headers={"Authorization": f"Bearer {login.json()['access_token']}"}
    )

    assert unverified_admin_view.json()["customer_id"] is None
    assert [p["tracking_code"] for p in mine.json()["items"]] == ["LATE-001"]


async def test_password_reset_that_verifies_the_email_also_links_parcels(
    client: AsyncClient, db_session: AsyncSession, mail: RecordingNotifier
) -> None:
    user = await make_user(db_session, Role.customer, email="lost@example.org", verified=False)
    await _deliver_to(client, db_session, [row("LOST-01", "lost@example.org")])

    await client.post("/api/v1/auth/password-reset", json={"email": "lost@example.org"})
    await client.post(
        "/api/v1/auth/password-reset/confirm",
        json={
            "email": "lost@example.org",
            "code": mail.last_code("lost@example.org"),
            "new_password": "a-brand-new-password",
        },
    )

    login = await client.post(
        "/api/v1/auth/login",
        json={"email": "lost@example.org", "password": "a-brand-new-password"},
    )
    mine = await client.get(
        MINE, headers={"Authorization": f"Bearer {login.json()['access_token']}"}
    )
    assert user is not None
    assert login.status_code == 200, login.text
    assert mine.status_code == 200, mine.text
    assert mine.json()["total"] == 1
