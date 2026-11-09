from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.identity.schemas import Role
from tests.factories import customer_id_of, headers_for, make_building, make_user

URL = "/api/v1/admin/customers"


async def test_admin_lists_customers_with_building_and_filters(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    admin = await headers_for(client, await make_user(db_session, Role.admin))
    library = await make_building(db_session, "B2 - Library")
    await make_user(db_session, Role.customer, email="giulia@example.org", building=library)
    await make_user(db_session, Role.customer, email="marco@example.org")

    everyone = await client.get(URL, headers=admin)
    in_library = await client.get(URL, headers=admin, params={"building_id": str(library.id)})
    by_email = await client.get(URL, headers=admin, params={"q": "marco@"})

    assert everyone.json()["total"] == 2
    assert [c["email"] for c in in_library.json()["items"]] == ["giulia@example.org"]
    assert in_library.json()["items"][0]["building_name"] == "B2 - Library"
    assert [c["email"] for c in by_email.json()["items"]] == ["marco@example.org"]


async def test_search_treats_wildcards_literally(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    admin = await headers_for(client, await make_user(db_session, Role.admin))
    await make_user(db_session, Role.customer)

    res = await client.get(URL, headers=admin, params={"q": "%"})

    assert res.json()["total"] == 0


async def test_admin_customer_detail_includes_time_windows(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    admin = await headers_for(client, await make_user(db_session, Role.admin))
    user = await make_user(db_session, Role.customer)
    customer_headers = await headers_for(client, user)
    await client.put(
        "/api/v1/customer/time-windows",
        headers=customer_headers,
        json={"windows": [{"weekday": 3, "start": "08:00", "end": "10:00"}]},
    )

    res = await client.get(f"{URL}/{await customer_id_of(db_session, user)}", headers=admin)

    assert res.status_code == 200
    assert res.json()["time_window_count"] == 1
    assert res.json()["time_windows"][0]["weekday"] == 3
    assert res.json()["parcels"] == []


async def test_unknown_customer_is_404(client: AsyncClient, db_session: AsyncSession) -> None:
    admin = await headers_for(client, await make_user(db_session, Role.admin))

    res = await client.get(f"{URL}/00000000-0000-4000-8000-000000000000", headers=admin)

    assert res.status_code == 404


async def test_customers_cannot_list_customers(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    headers = await headers_for(client, await make_user(db_session, Role.customer))

    assert (await client.get(URL, headers=headers)).status_code == 403
