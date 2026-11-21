import uuid
from datetime import datetime

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import contains_pattern
from app.modules.identity.models import (
    AuthEvent,
    AuthEventKind,
    CodePurpose,
    EmailCode,
    RefreshToken,
    User,
)
from app.modules.identity.schemas import Role


async def get_user(session: AsyncSession, user_id: uuid.UUID) -> User | None:
    return await session.get(User, user_id)


async def get_user_by_email(session: AsyncSession, email: str) -> User | None:
    return await session.scalar(select(User).where(User.email == email))


async def latest_code(
    session: AsyncSession, user_id: uuid.UUID, purpose: CodePurpose
) -> EmailCode | None:
    return await session.scalar(
        select(EmailCode)
        .where(EmailCode.user_id == user_id, EmailCode.purpose == purpose)
        .order_by(EmailCode.created_at.desc())
        .limit(1)
        .with_for_update()
    )


async def burn_open_codes(
    session: AsyncSession, user_id: uuid.UUID, purpose: CodePurpose, now: datetime
) -> None:
    await session.execute(
        update(EmailCode)
        .where(
            EmailCode.user_id == user_id,
            EmailCode.purpose == purpose,
            EmailCode.used_at.is_(None),
        )
        .values(used_at=now)
    )


async def count_events(
    session: AsyncSession,
    kind: AuthEventKind,
    since: datetime,
    *,
    email: str | None = None,
    ip: str | None = None,
) -> tuple[int, datetime | None]:
    """Number of events in the window and the oldest one's time."""
    query = select(func.count(), func.min(AuthEvent.at)).where(
        AuthEvent.kind == kind, AuthEvent.at > since
    )
    if email is not None:
        query = query.where(AuthEvent.email == email)
    if ip is not None:
        query = query.where(AuthEvent.ip == ip)
    count, oldest = (await session.execute(query)).one()
    return int(count), oldest


async def clear_events(session: AsyncSession, kind: AuthEventKind, email: str) -> None:
    await session.execute(delete(AuthEvent).where(AuthEvent.kind == kind, AuthEvent.email == email))


async def get_refresh_token_for_update(
    session: AsyncSession, token_hash: str
) -> RefreshToken | None:
    return await session.scalar(
        select(RefreshToken).where(RefreshToken.token_hash == token_hash).with_for_update()
    )


async def revoke_family(session: AsyncSession, family_id: uuid.UUID, now: datetime) -> None:
    await session.execute(
        update(RefreshToken)
        .where(RefreshToken.family_id == family_id, RefreshToken.revoked_at.is_(None))
        .values(revoked_at=now)
    )


async def revoke_all_for_user(session: AsyncSession, user_id: uuid.UUID, now: datetime) -> None:
    await session.execute(
        update(RefreshToken)
        .where(RefreshToken.user_id == user_id, RefreshToken.revoked_at.is_(None))
        .values(revoked_at=now)
    )


async def emails_for_users(
    session: AsyncSession, user_ids: list[uuid.UUID]
) -> dict[uuid.UUID, str]:
    if not user_ids:
        return {}
    rows = await session.execute(select(User.id, User.email).where(User.id.in_(user_ids)))
    return {uid: email for uid, email in rows}


async def user_ids_with_email_like(session: AsyncSession, fragment: str) -> list[uuid.UUID]:
    rows = await session.scalars(
        select(User.id).where(User.email.ilike(contains_pattern(fragment)))
    )
    return list(rows)


async def verified_users_by_email(
    session: AsyncSession, emails: list[str], role: Role
) -> dict[str, uuid.UUID]:
    if not emails:
        return {}
    rows = await session.execute(
        select(User.email, User.id).where(
            User.email.in_(emails), User.email_verified.is_(True), User.role == role
        )
    )
    return {email: uid for email, uid in rows}


async def emails_wanting_notifications(session: AsyncSession, role: Role) -> list[str]:
    """Verified users of that role with the `notify_email` preference on."""
    rows = await session.scalars(
        select(User.email)
        .where(User.role == role, User.email_verified.is_(True), User.notify_email.is_(True))
        .order_by(User.email)
    )
    return list(rows)
