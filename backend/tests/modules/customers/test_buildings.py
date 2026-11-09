import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.customers import repository as customers_repo
from app.modules.identity.schemas import Role
from tests.factories import headers_for, make_building, make_destination, make_user

ADMIN_BUILDINGS = "/api/v1/admin/buildings"


@pytest.fixture
async def admin(client: AsyncClient, db_session: AsyncSession) -> dict[str, str]:
    return await headers_for(client, await make_user(db_session, Role.admin))


async def test_public_building_list_needs_no_login(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    await make_building(db_session, "B2 - Library")

    res = await client.get("/api/v1/buildings")

    assert res.status_code == 200
    assert res.json() == [
        {"id": res.json()[0]["id"], "name": "B2 - Library", "campus_x": 10.0, "campus_y": 20.0}
    ]


async def test_admin_creates_a_building_mapped_to_a_destination(
    client: AsyncClient, db_session: AsyncSession, admin: dict[str, str]
) -> None:
    destination = await make_destination(db_session, "B6_ENTRANCE")

    res = await client.post(
        ADMIN_BUILDINGS,
        headers=admin,
        json={
            "name": "B6 - Gym",
            "campus_x": 5,
            "campus_y": 6,
            "destination_id": str(destination.id),
            "allowed_models": ["TR4"],
        },
    )

    assert res.status_code == 201
    body = res.json()
    assert body["destination_name"] == "B6_ENTRANCE"
    assert body["allowed_models"] == ["TR4"]
    assert body["customer_count"] == 0


async def test_building_names_are_unique_ignoring_case(
    client: AsyncClient, db_session: AsyncSession, admin: dict[str, str]
) -> None:
    await make_building(db_session, "B2 - Library")

    res = await client.post(
        ADMIN_BUILDINGS, headers=admin, json={"name": "b2 - library", "campus_x": 1, "campus_y": 1}
    )

    assert res.status_code == 409
    assert res.json()["code"] == "building_name_taken"


async def test_unknown_destination_is_rejected(client: AsyncClient, admin: dict[str, str]) -> None:
    res = await client.post(
        ADMIN_BUILDINGS,
        headers=admin,
        json={
            "name": "X",
            "campus_x": 1,
            "campus_y": 1,
            "destination_id": "00000000-0000-4000-8000-000000000000",
        },
    )

    assert res.status_code == 422
    assert res.json()["code"] == "unknown_destination"


async def test_patch_changes_only_given_fields_and_null_removes_the_mapping(
    client: AsyncClient, db_session: AsyncSession, admin: dict[str, str]
) -> None:
    destination = await make_destination(db_session)
    building = await make_building(db_session, "B1", destination=destination)
    url = f"{ADMIN_BUILDINGS}/{building.id}"

    renamed = await client.patch(url, headers=admin, json={"name": "B1 - Lecture halls"})
    unmapped = await client.patch(url, headers=admin, json={"destination_id": None})

    assert renamed.json()["destination_id"] == str(destination.id)
    assert renamed.json()["name"] == "B1 - Lecture halls"
    assert unmapped.json()["destination_id"] is None
    assert unmapped.json()["name"] == "B1 - Lecture halls"


async def test_building_in_use_cannot_be_deleted(
    client: AsyncClient, db_session: AsyncSession, admin: dict[str, str]
) -> None:
    building = await make_building(db_session)
    await make_user(db_session, Role.customer, building=building)

    res = await client.delete(f"{ADMIN_BUILDINGS}/{building.id}", headers=admin)

    assert res.status_code == 409
    assert res.json()["code"] == "building_in_use"
    assert res.json()["details"] == {"customer_count": 1}


async def test_a_customer_the_count_did_not_see_still_gives_409_instead_of_500(
    client: AsyncClient,
    db_session: AsyncSession,
    admin: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P2A review: a sign-up committing between the count and the delete hit the foreign key."""
    building = await make_building(db_session)
    await make_user(db_session, Role.customer, building=building)
    url = f"{ADMIN_BUILDINGS}/{building.id}"

    async def nobody(*_: object) -> dict[object, int]:
        return {}

    monkeypatch.setattr(customers_repo, "customer_counts", nobody)

    res = await client.delete(url, headers=admin)

    assert res.status_code == 409
    assert res.json()["code"] == "building_in_use"
    assert res.json()["details"] == {"customer_count": None}
    assert (await client.get(url, headers=admin)).status_code == 200


async def test_unused_building_is_deleted(
    client: AsyncClient, db_session: AsyncSession, admin: dict[str, str]
) -> None:
    building = await make_building(db_session)

    deleted = await client.delete(f"{ADMIN_BUILDINGS}/{building.id}", headers=admin)
    again = await client.get(f"{ADMIN_BUILDINGS}/{building.id}", headers=admin)

    assert deleted.status_code == 204
    assert again.status_code == 404


async def test_admin_list_shows_customer_counts(
    client: AsyncClient, db_session: AsyncSession, admin: dict[str, str]
) -> None:
    building = await make_building(db_session, "B4 - Residence hall")
    for _ in range(2):
        await make_user(db_session, Role.customer, building=building)

    res = await client.get(ADMIN_BUILDINGS, headers=admin)

    row = next(b for b in res.json()["items"] if b["name"] == "B4 - Residence hall")
    assert row["customer_count"] == 2


async def test_admin_destination_list_shows_which_building_uses_each(
    client: AsyncClient, db_session: AsyncSession, admin: dict[str, str]
) -> None:
    destination = await make_destination(db_session, "B2_ENTRANCE")
    await make_building(db_session, "B2 - Library", destination=destination)

    res = await client.get("/api/v1/admin/destinations", headers=admin)

    row = next(d for d in res.json()["items"] if d["name"] == "B2_ENTRANCE")
    assert row["building_name"] == "B2 - Library"


@pytest.mark.parametrize("role", [Role.customer, Role.courier])
async def test_only_admins_manage_buildings(
    client: AsyncClient, db_session: AsyncSession, role: Role
) -> None:
    headers = await headers_for(client, await make_user(db_session, role))

    res = await client.post(
        ADMIN_BUILDINGS, headers=headers, json={"name": "X", "campus_x": 1, "campus_y": 1}
    )

    assert res.status_code == 403
