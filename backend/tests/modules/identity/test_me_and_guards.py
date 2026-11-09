from datetime import timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clock import FixedClock
from app.core.security import create_token
from app.modules.identity.schemas import Role
from tests.factories import bearer, login, make_building, make_user

ME = "/api/v1/me"


async def test_me_shows_the_customer_profile_with_building(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    building = await make_building(db_session, "B2 - Library")
    user = await make_user(db_session, Role.customer, building=building)
    email = user.email  # stays readable after a failed request expires `user`

    res = await client.get(ME, headers=bearer(await login(client, email)))

    assert res.status_code == 200
    body = res.json()
    assert body["role"] == "customer"
    assert body["customer"]["building_name"] == "B2 - Library"
    assert body["courier"] is None
    assert "password" not in str(body)


async def test_me_shows_the_courier_profile(client: AsyncClient, db_session: AsyncSession) -> None:
    user = await make_user(db_session, Role.courier)
    email = user.email  # stays readable after a failed request expires `user`

    body = (await client.get(ME, headers=bearer(await login(client, email)))).json()

    assert body["courier"] == {"display_name": "Luca Ferrari", "company_name": "Riviera Express"}
    assert body["customer"] is None


async def test_customer_can_move_to_another_building_and_toggle_email(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    user = await make_user(db_session, Role.customer)
    email = user.email  # stays readable after a failed request expires `user`
    other = await make_building(db_session, "B4 - Residence hall")
    token = await login(client, email)

    res = await client.patch(
        ME,
        headers=bearer(token),
        json={"building_id": str(other.id), "notify_email": True, "phone": "+39 333 0000000"},
    )

    assert res.status_code == 200
    assert res.json()["customer"]["building_name"] == "B4 - Residence hall"
    assert res.json()["customer"]["phone"] == "+39 333 0000000"
    assert res.json()["notify_email"] is True


@pytest.mark.parametrize(
    ("role", "field", "value"),
    [
        (Role.courier, "building_id", "00000000-0000-4000-8000-000000000000"),
        (Role.customer, "company_name", "ACME"),
        (Role.admin, "display_name", "Boss"),
    ],
)
async def test_profile_fields_of_another_role_are_refused(
    client: AsyncClient, db_session: AsyncSession, role: Role, field: str, value: str
) -> None:
    user = await make_user(db_session, role)
    email = user.email  # stays readable after a failed request expires `user`

    res = await client.patch(ME, headers=bearer(await login(client, email)), json={field: value})

    assert res.status_code == 422
    assert res.json()["code"] == "field_not_allowed"


async def test_moving_to_an_unknown_building_is_refused(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    user = await make_user(db_session, Role.customer)
    email = user.email  # stays readable after a failed request expires `user`

    res = await client.patch(
        ME,
        headers=bearer(await login(client, email)),
        json={"building_id": "00000000-0000-4000-8000-000000000000"},
    )

    assert res.status_code == 422
    assert res.json()["code"] == "unknown_building"


@pytest.mark.parametrize("role", [Role.customer, Role.courier])
async def test_non_admins_get_403_on_admin_routes(
    client: AsyncClient, db_session: AsyncSession, role: Role
) -> None:
    user = await make_user(db_session, role)
    email = user.email  # stays readable after a failed request expires `user`

    res = await client.get("/api/v1/admin/system", headers=bearer(await login(client, email)))

    assert res.status_code == 403
    assert res.json()["code"] == "forbidden"


async def test_customer_gets_403_on_courier_routes(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    user = await make_user(db_session, Role.customer)
    email = user.email  # stays readable after a failed request expires `user`

    res = await client.get(
        "/api/v1/courier/van-arrivals", headers=bearer(await login(client, email))
    )

    assert res.status_code == 403


async def test_role_change_takes_effect_without_a_new_token(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    user = await make_user(db_session, Role.courier)
    email = user.email  # stays readable after a failed request expires `user`
    token = await login(client, email)
    user.role = Role.admin
    await db_session.flush()

    res = await client.get("/api/v1/admin/system", headers=bearer(token))

    assert res.status_code == 200


async def test_admin_system_info_shows_deployment_modes(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    admin = await make_user(db_session, Role.admin)

    res = await client.get("/api/v1/admin/system", headers=bearer(await login(client, admin.email)))

    assert res.status_code == 200
    body = res.json()
    assert body["environment"] == "test"
    assert body["robot_mode"] == "fake"
    assert body["planner_mode"] == "reference"
    assert body["database"] == "ok"


async def test_stream_token_is_short_lived_and_not_a_bearer_token(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    user = await make_user(db_session, Role.customer)
    email = user.email  # stays readable after a failed request expires `user`
    token = await login(client, email)

    res = await client.post("/api/v1/auth/stream-token", headers=bearer(token))
    stream_token = res.json()["token"]

    assert res.status_code == 200
    assert res.json()["expires_in"] == 60
    assert res.headers["cache-control"] == "no-store"
    assert (await client.get(ME, headers=bearer(stream_token))).status_code == 401


async def test_access_token_is_not_accepted_as_a_stream_token(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    user = await make_user(db_session, Role.customer)
    email = user.email  # stays readable after a failed request expires `user`
    token = await login(client, email)

    res = await client.get("/api/v1/customer/stream", params={"token": token})

    assert res.status_code == 401


async def test_stream_token_of_a_customer_cannot_open_the_admin_stream(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    user = await make_user(db_session, Role.customer)
    email = user.email  # stays readable after a failed request expires `user`
    token = await login(client, email)
    stream_token = (await client.post("/api/v1/auth/stream-token", headers=bearer(token))).json()

    res = await client.get("/api/v1/admin/stream", params={"token": stream_token["token"]})

    assert res.status_code == 403


async def test_expired_stream_token_is_rejected(
    client: AsyncClient, db_session: AsyncSession, clock: FixedClock
) -> None:
    user = await make_user(db_session, Role.admin)
    stream_token = create_token(user.id, "admin", "stream", timedelta(seconds=60))
    clock.advance(timedelta(seconds=61))

    res = await client.get("/api/v1/admin/stream", params={"token": stream_token})

    assert res.status_code == 401


async def test_valid_stream_token_opens_the_stream(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    user = await make_user(db_session, Role.admin)
    token = create_token(user.id, "admin", "stream", timedelta(seconds=60))

    res = await client.get("/api/v1/admin/stream", params={"token": token})

    assert res.status_code == 200
    assert res.headers["content-type"].startswith("text/event-stream")
