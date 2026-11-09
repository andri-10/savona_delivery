from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.identity.schemas import Role
from tests.conftest import RecordingNotifier
from tests.factories import PASSWORD, login, make_user

RESET = "/api/v1/auth/password-reset"
CONFIRM = "/api/v1/auth/password-reset/confirm"
LOGIN = "/api/v1/auth/login"
NEW_PASSWORD = "a-brand-new-password"


async def test_reset_for_unknown_email_is_accepted_without_sending_mail(
    client: AsyncClient, mail: RecordingNotifier
) -> None:
    res = await client.post(RESET, json={"email": "nobody@example.org"})

    assert res.status_code == 202
    assert res.content == b""
    assert mail.sent == []


async def test_reset_flow_changes_the_password_and_ends_all_sessions(
    client: AsyncClient, db_session: AsyncSession, mail: RecordingNotifier
) -> None:
    user = await make_user(db_session)
    email = user.email  # stays readable after a failed request expires `user`
    await login(client, email)
    old_refresh = client.cookies["refresh_token"]

    assert (await client.post(RESET, json={"email": email})).status_code == 202
    res = await client.post(
        CONFIRM,
        json={"email": email, "code": mail.last_code(email), "new_password": NEW_PASSWORD},
    )

    assert res.status_code == 204
    old = await client.post(LOGIN, json={"email": email, "password": PASSWORD})
    assert old.status_code == 401
    client.cookies.set("refresh_token", old_refresh, path="/api/v1/auth")
    assert (await client.post("/api/v1/auth/refresh")).status_code == 401
    await login(client, email, NEW_PASSWORD)


async def test_reset_code_works_once(
    client: AsyncClient, db_session: AsyncSession, mail: RecordingNotifier
) -> None:
    user = await make_user(db_session)
    email = user.email  # stays readable after a failed request expires `user`
    await client.post(RESET, json={"email": email})
    body = {"email": email, "code": mail.last_code(email), "new_password": NEW_PASSWORD}

    first = await client.post(CONFIRM, json=body)
    second = await client.post(CONFIRM, json=body)

    assert (first.status_code, second.status_code) == (204, 400)


async def test_a_new_reset_code_replaces_the_previous_one(
    client: AsyncClient, db_session: AsyncSession, mail: RecordingNotifier
) -> None:
    user = await make_user(db_session)
    email = user.email  # stays readable after a failed request expires `user`
    await client.post(RESET, json={"email": email})
    first_code = mail.last_code(email)
    await client.post(RESET, json={"email": email})
    second_code = mail.last_code(email)

    stale = await client.post(
        CONFIRM, json={"email": email, "code": first_code, "new_password": NEW_PASSWORD}
    )

    if first_code != second_code:
        assert stale.status_code == 400


async def test_reset_confirms_an_unverified_email(
    client: AsyncClient, db_session: AsyncSession, mail: RecordingNotifier
) -> None:
    user = await make_user(db_session, Role.courier, verified=False)
    email = user.email  # stays readable after a failed request expires `user`
    await client.post(RESET, json={"email": email})

    await client.post(
        CONFIRM,
        json={"email": email, "code": mail.last_code(email), "new_password": NEW_PASSWORD},
    )

    await login(client, email, NEW_PASSWORD)


async def test_reset_requests_are_throttled_per_email(
    client: AsyncClient, mail: RecordingNotifier
) -> None:
    for _ in range(3):
        assert (await client.post(RESET, json={"email": "x@example.org"})).status_code == 202

    res = await client.post(RESET, json={"email": "x@example.org"})

    assert res.status_code == 429


async def test_confirm_with_wrong_code_is_rejected(
    client: AsyncClient, db_session: AsyncSession, mail: RecordingNotifier
) -> None:
    user = await make_user(db_session)
    email = user.email  # stays readable after a failed request expires `user`
    await client.post(RESET, json={"email": email})
    wrong = "000000" if mail.last_code(email) != "000000" else "111111"

    res = await client.post(
        CONFIRM, json={"email": email, "code": wrong, "new_password": NEW_PASSWORD}
    )

    assert res.status_code == 400
    await login(client, email, PASSWORD)


async def test_reset_also_kills_access_tokens_issued_before_it(
    client: AsyncClient, db_session: AsyncSession, mail: RecordingNotifier
) -> None:
    user = await make_user(db_session)
    email = user.email
    old_token = await login(client, email)
    await client.post(RESET, json={"email": email})
    await client.post(
        CONFIRM, json={"email": email, "code": mail.last_code(email), "new_password": NEW_PASSWORD}
    )

    old = await client.get("/api/v1/me", headers={"Authorization": f"Bearer {old_token}"})

    assert old.status_code == 401


async def test_login_right_after_a_reset_works(
    client: AsyncClient, db_session: AsyncSession, mail: RecordingNotifier
) -> None:
    # The test clock is frozen: login happens in the same instant as the reset.
    user = await make_user(db_session)
    email = user.email
    await client.post(RESET, json={"email": email})
    await client.post(
        CONFIRM, json={"email": email, "code": mail.last_code(email), "new_password": NEW_PASSWORD}
    )

    token = await login(client, email, NEW_PASSWORD)

    assert (
        await client.get("/api/v1/me", headers={"Authorization": f"Bearer {token}"})
    ).status_code == 200
