from datetime import timedelta

from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clock import FixedClock
from app.modules.customers.models import Customer
from app.modules.identity.models import User
from tests.conftest import RecordingNotifier
from tests.factories import PASSWORD, make_building

REGISTER = "/api/v1/auth/register"
VERIFY = "/api/v1/auth/verify-email"
LOGIN = "/api/v1/auth/login"


async def _register_customer(client: AsyncClient, session: AsyncSession, email: str) -> None:
    building = await make_building(session)
    res = await client.post(
        REGISTER,
        json={
            "email": email,
            "password": PASSWORD,
            "role": "customer",
            "display_name": "Giulia Rossi",
            "building_id": str(building.id),
        },
    )
    assert res.status_code == 201, res.text


async def test_register_customer_creates_unverified_user_and_emails_a_code(
    client: AsyncClient, db_session: AsyncSession, mail: RecordingNotifier
) -> None:
    await _register_customer(client, db_session, "Giulia.Rossi@Example.org")

    user = await db_session.scalar(select(User).where(User.email == "giulia.rossi@example.org"))
    assert user is not None and not user.email_verified
    assert await db_session.scalar(select(Customer).where(Customer.user_id == user.id))
    assert mail.sent[-1].to == "giulia.rossi@example.org"
    assert len(mail.last_code("giulia.rossi@example.org")) == 6


async def test_register_courier_needs_no_building(
    client: AsyncClient, mail: RecordingNotifier
) -> None:
    res = await client.post(
        REGISTER,
        json={
            "email": "luca@example.org",
            "password": PASSWORD,
            "role": "courier",
            "display_name": "Luca Ferrari",
            "company_name": "Riviera Express",
        },
    )

    assert res.status_code == 201
    assert res.json()["role"] == "courier"
    assert res.json()["email_verified"] is False


async def test_register_rejects_a_taken_email_case_insensitively(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    await _register_customer(client, db_session, "giulia@example.org")
    building = await make_building(db_session)

    res = await client.post(
        REGISTER,
        json={
            "email": "GIULIA@example.org",
            "password": PASSWORD,
            "role": "customer",
            "display_name": "Other",
            "building_id": str(building.id),
        },
    )

    assert res.status_code == 409
    assert res.json()["code"] == "email_taken"


async def test_register_customer_with_unknown_building_is_rejected(client: AsyncClient) -> None:
    res = await client.post(
        REGISTER,
        json={
            "email": "x@example.org",
            "password": PASSWORD,
            "role": "customer",
            "display_name": "X",
            "building_id": "00000000-0000-4000-8000-000000000000",
        },
    )

    assert res.status_code == 422
    assert res.json()["code"] == "unknown_building"


async def test_admin_role_cannot_be_self_registered(client: AsyncClient) -> None:
    res = await client.post(
        REGISTER,
        json={"email": "a@example.org", "password": PASSWORD, "role": "admin", "display_name": "A"},
    )

    assert res.status_code == 422


async def test_short_password_is_rejected(client: AsyncClient) -> None:
    res = await client.post(
        REGISTER,
        json={
            "email": "a@example.org",
            "password": "short",
            "role": "courier",
            "display_name": "A",
            "company_name": "C",
        },
    )

    assert res.status_code == 422


async def test_unverified_user_cannot_log_in_until_the_code_is_confirmed(
    client: AsyncClient, db_session: AsyncSession, mail: RecordingNotifier
) -> None:
    email = "giulia@example.org"
    await _register_customer(client, db_session, email)

    before = await client.post(LOGIN, json={"email": email, "password": PASSWORD})
    verified = await client.post(VERIFY, json={"email": email, "code": mail.last_code(email)})
    after = await client.post(LOGIN, json={"email": email, "password": PASSWORD})

    assert before.status_code == 403
    assert before.json()["code"] == "email_not_verified"
    assert verified.status_code == 204
    assert after.status_code == 200


async def test_wrong_code_is_rejected(
    client: AsyncClient, db_session: AsyncSession, mail: RecordingNotifier
) -> None:
    email = "giulia@example.org"
    await _register_customer(client, db_session, email)
    wrong = "000000" if mail.last_code(email) != "000000" else "111111"

    res = await client.post(VERIFY, json={"email": email, "code": wrong})

    assert res.status_code == 400
    assert res.json()["code"] == "invalid_code"


async def test_expired_code_is_rejected(
    client: AsyncClient, db_session: AsyncSession, mail: RecordingNotifier, clock: FixedClock
) -> None:
    email = "giulia@example.org"
    await _register_customer(client, db_session, email)
    clock.advance(timedelta(hours=24, seconds=1))

    res = await client.post(VERIFY, json={"email": email, "code": mail.last_code(email)})

    assert res.status_code == 400


async def test_code_is_burned_after_five_wrong_tries(
    client: AsyncClient, db_session: AsyncSession, mail: RecordingNotifier
) -> None:
    email = "giulia@example.org"
    await _register_customer(client, db_session, email)
    code = mail.last_code(email)
    wrong = "000000" if code != "000000" else "111111"

    for _ in range(5):
        assert (await client.post(VERIFY, json={"email": email, "code": wrong})).status_code == 400
    res = await client.post(VERIFY, json={"email": email, "code": code})

    assert res.status_code == 400


async def test_verify_with_unknown_email_reveals_nothing(client: AsyncClient) -> None:
    res = await client.post(VERIFY, json={"email": "nobody@example.org", "code": "123456"})

    assert res.status_code == 400
    assert res.json()["code"] == "invalid_code"


async def test_verifying_twice_is_harmless(
    client: AsyncClient, db_session: AsyncSession, mail: RecordingNotifier
) -> None:
    email = "giulia@example.org"
    await _register_customer(client, db_session, email)
    body = {"email": email, "code": mail.last_code(email)}

    first = await client.post(VERIFY, json=body)
    second = await client.post(VERIFY, json=body)

    assert (first.status_code, second.status_code) == (204, 204)
