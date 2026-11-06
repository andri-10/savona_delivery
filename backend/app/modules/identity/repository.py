import uuid
from datetime import datetime

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.identity.models import (
    AuthEvent,
    AuthEventKind,
    CodePurpose,
    EmailCode,
    RefreshToken,
    User,
)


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
