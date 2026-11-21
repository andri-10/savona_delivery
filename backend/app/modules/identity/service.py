"""Identity rules (D10): registration with email verification, login with throttling,
rotating refresh tokens with reuse detection, password reset, profile."""

import hmac
import math
import uuid
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.notify.base import EmailMessage
from app.core import security
from app.core.clock import clock
from app.core.config import get_settings
from app.core.errors import AppError
from app.modules.customers import service as customers
from app.modules.identity import repository as repo
from app.modules.identity.models import (
    AuthEvent,
    AuthEventKind,
    CodePurpose,
    EmailCode,
    RefreshToken,
    User,
)
from app.modules.identity.schemas import (
    CourierProfileOut,
    CustomerProfileOut,
    MeOut,
    MeUpdateIn,
    RegisterIn,
    Role,
    StreamTokenOut,
)
from app.modules.logistics import service as couriers
from app.modules.parcels import service as parcels_service


@dataclass(frozen=True)
class IssuedTokens:
    user: User
    access_token: str
    expires_in: int
    refresh_token: str


def normalize_email(email: str) -> str:
    return email.strip().lower()


def _invalid_code() -> AppError:
    return AppError("invalid_code", "Wrong or expired code", 400)


def _too_many(retry_after_s: int) -> AppError:
    return AppError(
        "too_many_attempts",
        "Too many attempts; try again later",
        429,
        {"retry_after_s": retry_after_s},
        headers={"Retry-After": str(retry_after_s)},
    )


# ---------- one-time email codes ----------


async def _issue_code(session: AsyncSession, user: User, purpose: CodePurpose) -> str:
    """New code for (user, purpose); any older open code stops working."""
    settings = get_settings()
    now = clock.now()
    lifetime = (
        timedelta(hours=settings.verify_code_hours)
        if purpose is CodePurpose.verify
        else timedelta(minutes=settings.reset_code_minutes)
    )
    await repo.burn_open_codes(session, user.id, purpose, now)
    code = security.new_email_code()
    session.add(
        EmailCode(
            user_id=user.id,
            purpose=purpose,
            code_hash=security.hash_email_code(user.id, purpose.value, code),
            created_at=now,
            expires_at=now + lifetime,
        )
    )
    return code


async def _consume_code(session: AsyncSession, user: User, purpose: CodePurpose, code: str) -> None:
    """Marks the code used, or raises 400 `invalid_code`. Wrong guesses count against the code
    and are committed before raising, so they survive the request's rollback."""
    settings = get_settings()
    now = clock.now()
    row = await repo.latest_code(session, user.id, purpose)
    if (
        row is None
        or row.used_at is not None
        or row.expires_at <= now
        or row.attempts >= settings.code_max_attempts
    ):
        raise _invalid_code()
    if not hmac.compare_digest(
        row.code_hash, security.hash_email_code(user.id, purpose.value, code)
    ):
        row.attempts += 1
        await session.commit()
        raise _invalid_code()
    row.used_at = now


def _code_email(to: str, purpose: CodePurpose, code: str) -> EmailMessage:
    settings = get_settings()
    if purpose is CodePurpose.verify:
        return EmailMessage(
            to=to,
            subject="Confirm your email for Savona Campus Delivery",
            body=f"Your confirmation code is {code}.\n\n"
            f"It is valid for {settings.verify_code_hours} hours. "
            "If you did not sign up, ignore this email.",
        )
    return EmailMessage(
        to=to,
        subject="Reset your Savona Campus Delivery password",
        body=f"Your password reset code is {code}.\n\n"
        f"It is valid for {settings.reset_code_minutes} minutes. "
        "If you did not ask for it, ignore this email: your password stays the same.",
    )


# ---------- throttling ----------


async def _check_throttle(
    session: AsyncSession, kind: AuthEventKind, *, email: str, ip: str, max_email: int, max_ip: int
) -> None:
    window = timedelta(minutes=get_settings().auth_window_minutes)
    now = clock.now()
    for count, oldest, limit in (
        (*await repo.count_events(session, kind, now - window, email=email), max_email),
        (*await repo.count_events(session, kind, now - window, ip=ip), max_ip),
    ):
        if count >= limit and oldest is not None:
            raise _too_many(max(1, math.ceil((oldest + window - now).total_seconds())))


def _record_event(session: AsyncSession, kind: AuthEventKind, email: str, ip: str) -> None:
    session.add(AuthEvent(kind=kind, email=email, ip=ip, at=clock.now()))


# ---------- tokens ----------


async def _issue_tokens(
    session: AsyncSession, user: User, family_id: uuid.UUID | None = None
) -> IssuedTokens:
    settings = get_settings()
    now = clock.now()
    access_lifetime = timedelta(minutes=settings.access_token_minutes)
    refresh = security.new_opaque_token()
    session.add(
        RefreshToken(
            user_id=user.id,
            family_id=family_id or uuid.uuid4(),
            token_hash=security.hash_opaque_token(refresh),
            created_at=now,
            expires_at=now + timedelta(days=settings.refresh_token_days),
        )
    )
    access = security.create_token(
        user.id, user.role.value, "access", access_lifetime, user.token_version
    )
    return IssuedTokens(
        user=user,
        access_token=access,
        expires_in=int(access_lifetime.total_seconds()),
        refresh_token=refresh,
    )


def invalid_refresh(code: str = "invalid_refresh_token") -> AppError:
    return AppError(code, "Session expired; please sign in again", 401)


# ---------- use cases ----------


async def register(session: AsyncSession, body: RegisterIn) -> tuple[User, EmailMessage]:
    email = normalize_email(body.email)
    if await repo.get_user_by_email(session, email) is not None:
        raise AppError("email_taken", "This email is already registered", 409)
    user = User(
        email=email,
        password_hash=security.hash_password(body.password),
        role=Role(body.role),
        email_verified=False,
        notify_email=False,
    )
    session.add(user)
    await session.flush()
    if user.role is Role.customer:
        assert body.building_id is not None  # enforced by RegisterIn
        await customers.create_customer(
            session,
            user_id=user.id,
            building_id=body.building_id,
            display_name=body.display_name,
            phone=body.phone,
        )
    else:
        assert body.company_name is not None  # enforced by RegisterIn
        await couriers.create_courier(
            session, user_id=user.id, display_name=body.display_name, company_name=body.company_name
        )
    code = await _issue_code(session, user, CodePurpose.verify)
    return user, _code_email(email, CodePurpose.verify, code)


async def verify_email(session: AsyncSession, email: str, code: str) -> None:
    user = await repo.get_user_by_email(session, normalize_email(email))
    if user is None:
        raise _invalid_code()
    if user.email_verified:
        return  # idempotent: a double submit must not show an error
    await _consume_code(session, user, CodePurpose.verify, code)
    user.email_verified = True
    await _on_email_verified(session, user)


async def login(session: AsyncSession, email: str, password: str, ip: str) -> IssuedTokens:
    settings = get_settings()
    email = normalize_email(email)
    await _check_throttle(
        session,
        AuthEventKind.login_failed,
        email=email,
        ip=ip,
        max_email=settings.login_max_failures_per_email,
        max_ip=settings.login_max_failures_per_ip,
    )
    user = await repo.get_user_by_email(session, email)
    password_ok = security.verify_password(
        user.password_hash if user else security.dummy_password_hash(), password
    )
    if user is None or not password_ok:
        _record_event(session, AuthEventKind.login_failed, email, ip)
        await session.commit()  # keep the failure even though the request fails
        raise AppError("invalid_credentials", "Email or password is wrong", 401)
    if not user.email_verified:
        raise AppError("email_not_verified", "Confirm your email first", 403)
    await repo.clear_events(session, AuthEventKind.login_failed, email)
    return await _issue_tokens(session, user)


async def refresh(session: AsyncSession, raw_token: str | None) -> IssuedTokens:
    if not raw_token:
        raise invalid_refresh()
    settings = get_settings()
    now = clock.now()
    row = await repo.get_refresh_token_for_update(session, security.hash_opaque_token(raw_token))
    if row is None or row.revoked_at is not None or row.expires_at <= now:
        raise invalid_refresh()
    if row.rotated_at is not None:
        grace = timedelta(seconds=settings.refresh_reuse_grace_seconds)
        if now - row.rotated_at > grace:
            # A rotated token came back: assume it was stolen and end the whole session family.
            await repo.revoke_family(session, row.family_id, now)
            await session.commit()
            raise invalid_refresh("refresh_token_reused")
        # Within the grace window: two tabs refreshing at once, not theft.
    else:
        row.rotated_at = now
    user = await repo.get_user(session, row.user_id)
    if user is None or not user.email_verified:
        raise invalid_refresh()
    return await _issue_tokens(session, user, family_id=row.family_id)


async def logout(session: AsyncSession, raw_token: str | None) -> None:
    if not raw_token:
        return
    row = await repo.get_refresh_token_for_update(session, security.hash_opaque_token(raw_token))
    if row is not None:
        await repo.revoke_family(session, row.family_id, clock.now())


async def request_password_reset(session: AsyncSession, email: str, ip: str) -> EmailMessage | None:
    """Throttled by email and IP whether or not the account exists, so 429 reveals nothing."""
    settings = get_settings()
    email = normalize_email(email)
    await _check_throttle(
        session,
        AuthEventKind.reset_requested,
        email=email,
        ip=ip,
        max_email=settings.reset_max_requests_per_email,
        max_ip=settings.login_max_failures_per_ip,
    )
    _record_event(session, AuthEventKind.reset_requested, email, ip)
    user = await repo.get_user_by_email(session, email)
    if user is None:
        return None
    code = await _issue_code(session, user, CodePurpose.reset)
    return _code_email(email, CodePurpose.reset, code)


async def confirm_password_reset(
    session: AsyncSession, email: str, code: str, new_password: str
) -> None:
    """Also confirms the email (the code proves ownership): the way out for a user whose
    verification code was lost, without letting anyone re-register an unverified address."""
    email = normalize_email(email)
    user = await repo.get_user_by_email(session, email)
    if user is None:
        raise _invalid_code()
    await _consume_code(session, user, CodePurpose.reset, code)
    now = clock.now()
    user.password_hash = security.hash_password(new_password)
    was_verified = user.email_verified
    user.email_verified = True
    if not was_verified:
        await _on_email_verified(session, user)
    user.token_version += 1  # every access/stream token issued so far stops working
    await repo.burn_open_codes(session, user.id, CodePurpose.verify, now)
    await repo.revoke_all_for_user(session, user.id, now)
    await repo.clear_events(session, AuthEventKind.login_failed, email)


async def get_me(session: AsyncSession, user: User) -> MeOut:
    customer = await customers.get_profile(session, user.id)
    courier = await couriers.get_profile(session, user.id)
    return MeOut(
        id=user.id,
        email=user.email,
        role=user.role,
        email_verified=user.email_verified,
        notify_email=user.notify_email,
        customer=CustomerProfileOut(
            display_name=customer.display_name,
            building_id=customer.building_id,
            building_name=customer.building_name,
            phone=customer.phone,
        )
        if customer
        else None,
        courier=CourierProfileOut(
            display_name=courier.display_name, company_name=courier.company_name
        )
        if courier
        else None,
        created_at=user.created_at,
    )


_PROFILE_FIELDS = {
    Role.customer: {"display_name", "phone", "building_id", "notify_email"},
    Role.courier: {"display_name", "company_name", "notify_email"},
    Role.admin: {"notify_email"},
}


async def update_me(session: AsyncSession, user: User, body: MeUpdateIn) -> MeOut:
    changes = body.model_dump(exclude_unset=True)
    not_allowed = sorted(set(changes) - _PROFILE_FIELDS[user.role])
    if not_allowed:
        raise AppError(
            "field_not_allowed",
            f"These fields cannot be changed for a {user.role.value}",
            422,
            {"fields": not_allowed},
        )
    if changes.get("notify_email") is not None:
        user.notify_email = changes["notify_email"]
    if user.role is Role.customer:
        await customers.update_profile(
            session,
            user_id=user.id,
            display_name=changes.get("display_name"),
            phone=changes.get("phone"),
            building_id=changes.get("building_id"),
        )
    elif user.role is Role.courier:
        await couriers.update_profile(
            session,
            user_id=user.id,
            display_name=changes.get("display_name"),
            company_name=changes.get("company_name"),
        )
    await session.flush()
    await session.refresh(user)
    return await get_me(session, user)


def create_stream_token(user: User) -> StreamTokenOut:
    seconds = get_settings().stream_token_seconds
    token = security.create_token(
        user.id, user.role.value, "stream", timedelta(seconds=seconds), user.token_version
    )
    return StreamTokenOut(token=token, expires_in=seconds)


async def create_admin(session: AsyncSession, email: str, password: str) -> User:
    email = normalize_email(email)
    if await repo.get_user_by_email(session, email) is not None:
        raise AppError("email_taken", "This email is already registered", 409)
    user = User(
        email=email,
        password_hash=security.hash_password(password),
        role=Role.admin,
        email_verified=True,
        notify_email=False,
    )
    session.add(user)
    await session.flush()
    return user


async def ensure_demo_user(
    session: AsyncSession,
    role: Role,
    email: str,
    password: str,
    *,
    display_name: str,
    building_id: uuid.UUID | None = None,
    company_name: str | None = None,
) -> tuple[User, bool]:
    """Seed helper: a verified account per role, created once. An existing account (any role)
    is left exactly as it is, password included. (user, created)."""
    email = normalize_email(email)
    existing = await repo.get_user_by_email(session, email)
    if existing is not None:
        return existing, False
    user = User(
        email=email,
        password_hash=security.hash_password(password),
        role=role,
        email_verified=True,
        notify_email=False,
    )
    session.add(user)
    await session.flush()
    if role is Role.customer:
        assert building_id is not None
        await customers.create_customer(
            session, user_id=user.id, building_id=building_id, display_name=display_name, phone=None
        )
    elif role is Role.courier:
        assert company_name is not None
        await couriers.create_courier(
            session, user_id=user.id, display_name=display_name, company_name=company_name
        )
    await session.flush()
    return user, True


async def _on_email_verified(session: AsyncSession, user: User) -> None:
    """Parcels that arrived for this address before the customer existed get linked now.
    Only verified addresses are linked, so nobody can claim parcels by typing an email."""
    if user.role is not Role.customer:
        return
    customer = await customers.get_customer_by_user(session, user.id)
    if customer is not None:
        await parcels_service.link_unmatched(session, user.email, customer.id)


# ---------- lookups for other modules ----------


async def emails_for_users(
    session: AsyncSession, user_ids: list[uuid.UUID]
) -> dict[uuid.UUID, str]:
    return await repo.emails_for_users(session, user_ids)


async def user_ids_with_email_like(session: AsyncSession, fragment: str) -> list[uuid.UUID]:
    return await repo.user_ids_with_email_like(session, fragment.strip().lower())


async def verified_customer_user_ids(
    session: AsyncSession, emails: list[str]
) -> dict[str, uuid.UUID]:
    """email → user id, for verified customer accounts only."""
    return await repo.verified_users_by_email(
        session, [normalize_email(e) for e in emails], Role.customer
    )


@dataclass(frozen=True)
class EmailContact:
    email: str
    wants_email: bool  # the user's `notify_email` preference


async def email_contact(session: AsyncSession, user_id: uuid.UUID) -> EmailContact | None:
    """Where to send optional notification emails; None for unknown or unverified users."""
    user = await repo.get_user(session, user_id)
    if user is None or not user.email_verified:
        return None
    return EmailContact(email=user.email, wants_email=user.notify_email)


async def admin_alert_recipients(session: AsyncSession) -> list[str]:
    """Verified admins who chose to get notifications by email (alerts, see notifications)."""
    return await repo.emails_wanting_notifications(session, Role.admin)


async def stream_still_allowed(
    session: AsyncSession, user_id: uuid.UUID, role: Role, token_version: int
) -> bool:
    """Re-checked by open SSE streams: deleted users, role changes and password resets end them."""
    user = await repo.get_user(session, user_id)
    return user is not None and user.role is role and user.token_version == token_version
