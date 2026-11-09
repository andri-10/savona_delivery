from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import outbox
from app.core.errors import AppError
from app.core.outbox import OutboxEvent
from app.core.state_machine import StateMachine


@dataclass(frozen=True)
class SomethingHappened:
    thing_id: UUID
    at: datetime
    tags: list[str]


async def test_outbox_row_exists_after_commit_with_a_json_payload(db_session: AsyncSession) -> None:
    thing = uuid4()
    outbox.add(
        db_session,
        SomethingHappened(thing_id=thing, at=datetime(2026, 11, 20, tzinfo=UTC), tags=["a"]),
    )
    await db_session.commit()

    row = await db_session.scalar(
        select(OutboxEvent).where(OutboxEvent.type == "SomethingHappened")
    )

    assert row is not None
    assert row.payload == {"thing_id": str(thing), "at": "2026-11-20T00:00:00+00:00", "tags": ["a"]}
    assert row.dispatched_at is None


async def test_outbox_row_disappears_with_a_rollback(db_session: AsyncSession) -> None:
    outbox.add(db_session, SomethingHappened(thing_id=uuid4(), at=datetime.now(UTC), tags=[]))
    await db_session.flush()
    await db_session.rollback()

    rows = await db_session.scalars(
        select(OutboxEvent).where(OutboxEvent.type == "SomethingHappened")
    )

    assert list(rows) == []


def test_outbox_only_takes_dataclass_events(db_session: AsyncSession) -> None:
    with pytest.raises(TypeError):
        outbox.add(db_session, {"type": "nope"})


class Light(StrEnum):
    RED = "RED"
    GREEN = "GREEN"
    YELLOW = "YELLOW"


def test_state_machine_allows_listed_transitions_and_rejects_others_with_409() -> None:
    sm = StateMachine[Light](
        "light", {Light.RED: frozenset({Light.GREEN}), Light.GREEN: frozenset({Light.YELLOW})}
    )

    sm.check(Light.RED, Light.GREEN)
    with pytest.raises(AppError) as err:
        sm.check(Light.RED, Light.YELLOW)

    assert err.value.status == 409
    assert err.value.details == {"from": "RED", "to": "YELLOW"}
