"""Transactional outbox (D3): events are rows written in the same transaction as the state
change. The worker dispatches them (phase 2 part B); until then rows simply accumulate."""

import dataclasses
import uuid
from datetime import date, datetime
from enum import Enum
from typing import Any

from sqlalchemy import BigInteger, Identity, String
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from app.core.clock import clock
from app.core.db import Base


class OutboxEvent(Base):
    __tablename__ = "outbox_events"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)  # dispatch order
    type: Mapped[str] = mapped_column(String(64), index=True)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB)
    created_at: Mapped[datetime]
    dispatched_at: Mapped[datetime | None] = mapped_column(index=True)
    attempts: Mapped[int] = mapped_column(default=0)
    last_error: Mapped[str | None] = mapped_column(String(500))
    failed_at: Mapped[datetime | None]


def _jsonable(value: Any) -> Any:
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, list | tuple):
        return [_jsonable(v) for v in value]
    if isinstance(value, dict):
        return {k: _jsonable(v) for k, v in value.items()}
    return value


def add(session: AsyncSession, event: Any) -> OutboxEvent:
    """Queue a domain event (a frozen dataclass named in the past tense) in the current
    transaction. It is only ever dispatched if that transaction commits."""
    if not dataclasses.is_dataclass(event) or isinstance(event, type):
        raise TypeError("events are dataclass instances")
    row = OutboxEvent(
        type=type(event).__name__,
        payload=_jsonable(dataclasses.asdict(event)),
        created_at=clock.now(),
    )
    session.add(row)
    return row
