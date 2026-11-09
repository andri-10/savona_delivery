"""`Idempotency-Key` (D15): a retried POST with the same key and body gets the first response
again instead of repeating the action. Records are kept 24 h."""

import hashlib
import json
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from fastapi.responses import JSONResponse
from sqlalchemy import String, UniqueConstraint, delete, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from app.core.clock import clock
from app.core.db import Base, UUIDPrimaryKeyMixin
from app.core.errors import AppError

TTL = timedelta(hours=24)


class IdempotencyRecord(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "idempotency_records"
    __table_args__ = (UniqueConstraint("user_id", "key"),)

    user_id: Mapped[uuid.UUID]
    key: Mapped[str] = mapped_column(String(128))
    scope: Mapped[str] = mapped_column(String(200))  # method + route template
    request_hash: Mapped[str] = mapped_column(String(64))
    status_code: Mapped[int]
    body: Mapped[Any] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(index=True)


@dataclass(frozen=True)
class IdempotentRequest:
    user_id: uuid.UUID
    key: str
    scope: str
    request_hash: str


def request_fingerprint(scope: str, path_params: dict[str, Any], body: Any) -> str:
    raw = json.dumps(
        {"scope": scope, "path": path_params, "body": body}, sort_keys=True, default=str
    )
    return hashlib.sha256(raw.encode()).hexdigest()


def _conflict() -> AppError:
    return AppError(
        "idempotency_conflict", "This Idempotency-Key was already used for another request", 409
    )


async def replay(session: AsyncSession, req: IdempotentRequest) -> JSONResponse | None:
    """The stored response for a repeated request, or None for a new one."""
    record = await session.scalar(
        select(IdempotencyRecord).where(
            IdempotencyRecord.user_id == req.user_id,
            IdempotencyRecord.key == req.key,
            IdempotencyRecord.created_at > clock.now() - TTL,
        )
    )
    if record is None:
        return None
    if record.scope != req.scope or record.request_hash != req.request_hash:
        raise _conflict()
    return JSONResponse(status_code=record.status_code, content=record.body)


async def remember(
    session: AsyncSession, req: IdempotentRequest, status_code: int, body: Any
) -> None:
    # Expired records with the same key are dropped so the key can be reused after 24 h.
    await session.execute(
        delete(IdempotencyRecord).where(
            IdempotencyRecord.user_id == req.user_id,
            IdempotencyRecord.key == req.key,
            IdempotencyRecord.created_at <= clock.now() - TTL,
        )
    )
    try:
        async with session.begin_nested():
            session.add(
                IdempotencyRecord(
                    user_id=req.user_id,
                    key=req.key,
                    scope=req.scope,
                    request_hash=req.request_hash,
                    status_code=status_code,
                    body=body,
                    created_at=clock.now(),
                )
            )
    except IntegrityError as exc:
        # The same key raced in from a parallel request: let this one roll back.
        raise _conflict() from exc
