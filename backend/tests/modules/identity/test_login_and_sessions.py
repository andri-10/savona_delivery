from datetime import timedelta

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clock import FixedClock
from app.modules.identity.schemas import Role
from tests.factories import PASSWORD, bearer, login, make_user

LOGIN = "/api/v1/auth/login"
REFRESH = "/api/v1/auth/refresh"
LOGOUT = "/api/v1/auth/logout"
ME = "/api/v1/me"


async def test_login_returns_access_token_and_sets_a_safe_refresh_cookie(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    user = await make_user(db_session, Role.courier)
    email = user.email  # stays readable after a failed request expires `user`

    res = await client.post(LOGIN, json={"email": email.upper(), "password": PASSWORD})

    assert res.status_code == 200
    body = res.json()
    assert body["token_type"] == "bearer"
    assert body["expires_in"] == 15 * 60
    assert body["role"] == "courier"
    cookie = res.headers["set-cookie"]
    assert cookie.startswith("refresh_token=")
    assert "HttpOnly" in cookie
    assert "Path=/api/v1/auth" in cookie
    assert "SameSite=lax" in cookie
    assert res.headers["cache-control"] == "no-store"


async def test_wrong_password_is_rejected(client: AsyncClient, db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    email = user.email  # stays readable after a failed request expires `user`

    res = await client.post(LOGIN, json={"email": email, "password": "wrong-password"})

    assert res.status_code == 401
    assert res.json()["code"] == "invalid_credentials"


async def test_unknown_email_gets_the_same_answer_as_a_wrong_password(
    client: AsyncClient,
) -> None:
    res = await client.post(LOGIN, json={"email": "nobody@example.org", "password": PASSWORD})

    assert res.status_code == 401
    assert res.json()["code"] == "invalid_credentials"


async def test_login_is_throttled_per_email_even_with_the_right_password(
    client: AsyncClient, db_session: AsyncSession, clock: FixedClock
) -> None:
    user = await make_user(db_session)
    email = user.email  # stays readable after a failed request expires `user`
    for _ in range(5):
        await client.post(LOGIN, json={"email": email, "password": "wrong-password"})

    blocked = await client.post(LOGIN, json={"email": email, "password": PASSWORD})
    clock.advance(timedelta(minutes=15, seconds=1))
    later = await client.post(LOGIN, json={"email": email, "password": PASSWORD})

    assert blocked.status_code == 429
    assert blocked.json()["code"] == "too_many_attempts"
    assert 0 < int(blocked.headers["retry-after"]) <= 15 * 60
    assert later.status_code == 200


async def test_login_is_throttled_per_ip_across_emails(
    app: FastAPI, db_session: AsyncSession
) -> None:
    user = await make_user(db_session)
    email = user.email  # stays readable after a failed request expires `user`
    transport = ASGITransport(app=app, client=("203.0.113.7", 4000))
    async with AsyncClient(transport=transport, base_url="http://test") as attacker:
        for i in range(20):
            await attacker.post(
                LOGIN, json={"email": f"guess{i}@example.org", "password": "wrong-password"}
            )
        res = await attacker.post(LOGIN, json={"email": email, "password": PASSWORD})

    assert res.status_code == 429


async def test_successful_login_resets_the_failure_count(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    user = await make_user(db_session)
    email = user.email  # stays readable after a failed request expires `user`
    for _ in range(4):
        await client.post(LOGIN, json={"email": email, "password": "wrong-password"})
    await login(client, email)
    for _ in range(4):
        await client.post(LOGIN, json={"email": email, "password": "wrong-password"})

    res = await client.post(LOGIN, json={"email": email, "password": PASSWORD})

    assert res.status_code == 200


async def test_refresh_rotates_the_cookie_and_returns_a_working_access_token(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    user = await make_user(db_session)
    email = user.email  # stays readable after a failed request expires `user`
    await login(client, email)
    first_cookie = client.cookies["refresh_token"]

    res = await client.post(REFRESH)

    assert res.status_code == 200
    assert client.cookies["refresh_token"] != first_cookie
    me = await client.get(ME, headers=bearer(res.json()["access_token"]))
    assert me.status_code == 200


async def test_reusing_a_rotated_refresh_token_revokes_the_whole_session(
    client: AsyncClient, db_session: AsyncSession, clock: FixedClock
) -> None:
    user = await make_user(db_session)
    email = user.email  # stays readable after a failed request expires `user`
    await login(client, email)
    stolen = client.cookies["refresh_token"]
    await client.post(REFRESH)
    current = client.cookies["refresh_token"]
    clock.advance(timedelta(seconds=11))

    client.cookies.set("refresh_token", stolen, path="/api/v1/auth")
    reuse = await client.post(REFRESH)
    client.cookies.set("refresh_token", current, path="/api/v1/auth")
    legit = await client.post(REFRESH)

    assert reuse.status_code == 401
    assert reuse.json()["code"] == "refresh_token_reused"
    assert legit.status_code == 401


async def test_concurrent_refresh_within_the_grace_period_is_not_theft(
    client: AsyncClient, db_session: AsyncSession, clock: FixedClock
) -> None:
    user = await make_user(db_session)
    email = user.email  # stays readable after a failed request expires `user`
    await login(client, email)
    original = client.cookies["refresh_token"]
    await client.post(REFRESH)
    clock.advance(timedelta(seconds=2))

    client.cookies.set("refresh_token", original, path="/api/v1/auth")
    second_tab = await client.post(REFRESH)

    assert second_tab.status_code == 200


async def test_refresh_without_cookie_or_after_expiry_is_rejected(
    client: AsyncClient, db_session: AsyncSession, clock: FixedClock
) -> None:
    user = await make_user(db_session)
    email = user.email  # stays readable after a failed request expires `user`
    missing = await client.post(REFRESH)
    await login(client, email)
    clock.advance(timedelta(days=7, seconds=1))

    expired = await client.post(REFRESH)

    assert missing.status_code == 401
    assert expired.status_code == 401
    assert expired.json()["code"] == "invalid_refresh_token"
    assert 'refresh_token=""' in expired.headers["set-cookie"]


async def test_logout_revokes_the_refresh_token_and_clears_the_cookie(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    user = await make_user(db_session)
    email = user.email  # stays readable after a failed request expires `user`
    await login(client, email)
    token = client.cookies["refresh_token"]

    res = await client.post(LOGOUT)
    client.cookies.set("refresh_token", token, path="/api/v1/auth")
    after = await client.post(REFRESH)

    assert res.status_code == 204
    assert "Max-Age=0" in res.headers["set-cookie"]
    assert after.status_code == 401


async def test_logout_without_a_cookie_is_fine(client: AsyncClient) -> None:
    assert (await client.post(LOGOUT)).status_code == 204


async def test_access_token_expires_after_15_minutes(
    client: AsyncClient, db_session: AsyncSession, clock: FixedClock
) -> None:
    user = await make_user(db_session)
    email = user.email  # stays readable after a failed request expires `user`
    token = await login(client, email)
    clock.advance(timedelta(minutes=15, seconds=1))

    res = await client.get(ME, headers=bearer(token))

    assert res.status_code == 401
    assert res.json()["code"] == "unauthorized"


async def test_tampered_token_is_rejected(client: AsyncClient, db_session: AsyncSession) -> None:
    user = await make_user(db_session)
    email = user.email  # stays readable after a failed request expires `user`
    token = await login(client, email)

    res = await client.get(ME, headers=bearer(token[:-2] + ("AA" if token[-2:] != "AA" else "BB")))

    assert res.status_code == 401


async def test_deleted_user_loses_access_immediately(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    user = await make_user(db_session)
    email = user.email  # stays readable after a failed request expires `user`
    token = await login(client, email)
    await db_session.delete(user)
    await db_session.flush()

    assert (await client.get(ME, headers=bearer(token))).status_code == 401
