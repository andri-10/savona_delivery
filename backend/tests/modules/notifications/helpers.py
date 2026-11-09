import json
from datetime import timedelta
from typing import Any

from httpx import AsyncClient, Response
from sqlalchemy import func, inspect, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.outbox import OutboxEvent
from app.core.security import create_token
from app.modules.identity.models import User
from app.modules.identity.schemas import Role
from app.modules.notifications.models import Notification, StreamEntry
from app.workers.dispatcher import Dispatcher
from tests.factories import headers_for, make_user
from tests.modules.logistics.helpers import add, announce, arrive, row

INBOX = "/api/v1/customer/notifications"


async def drain(dispatcher: Dispatcher) -> int:
    """Run the dispatcher until nothing is due (handlers may emit follow-up events)."""
    total = 0
    for _ in range(20):
        handled = await dispatcher.run_once()
        if handled == 0:
            return total
        total += handled
    raise AssertionError("dispatcher did not settle")


def stream_token(user: User) -> str:
    return create_token(user.id, user.role.value, "stream", timedelta(seconds=60))


def parse_sse(text: str) -> list[dict[str, Any]]:
    """SSE wire format → [{"event", "id", "data", "comment", "retry"}] (one per block)."""
    messages = []
    for block in text.replace("\r\n", "\n").split("\n\n"):
        if not block.strip():
            continue
        msg: dict[str, Any] = {}
        for line in block.split("\n"):
            field, _, value = line.partition(":")
            value = value.removeprefix(" ")
            if field == "":
                msg["comment"] = value
            elif field == "data":
                msg["data"] = json.loads(value)
            else:
                msg[field] = value
        messages.append(msg)
    return messages


def events_of(res: Response) -> list[dict[str, Any]]:
    assert res.status_code == 200, res.text
    assert res.headers["content-type"].startswith("text/event-stream")
    return [m for m in parse_sse(res.text) if "event" in m]


async def open_stream(
    client: AsyncClient, user: User, path: str | None = None, **params: Any
) -> list[dict[str, Any]]:
    if path is None:
        path = f"/api/v1/{'admin' if user.role is Role.admin else 'customer'}/stream"
    res = await client.get(path, params={"token": stream_token(user), **params})
    return events_of(res)


async def parcel_at_depot(
    client: AsyncClient, session: AsyncSession, recipient: User | str, code: str = "TRK-001"
) -> tuple[str, str, dict[str, str]]:
    """A courier brings one parcel for `recipient` to the depot: (parcel id, arrival id,
    courier headers)."""
    courier = await make_user(session, Role.courier)
    headers = await headers_for(client, courier)
    arrival_id = await announce(client, headers)
    email = recipient if isinstance(recipient, str) else recipient.email
    created = await add(client, headers, arrival_id, [row(code, email)])
    await arrive(client, headers, arrival_id)
    return str(created["created"][0]["id"]), arrival_id, headers


async def count(session: AsyncSession, model: type[Any], *where: Any) -> int:
    return int(await session.scalar(select(func.count()).select_from(model).where(*where)) or 0)


async def notifications_of(session: AsyncSession, user: User) -> list[Notification]:
    identity = inspect(user).identity  # no attribute load: `user` may be expired already
    assert identity is not None
    user_id = identity[0]
    session.expire_all()
    return list(
        await session.scalars(
            select(Notification).where(Notification.user_id == user_id).order_by(Notification.seq)
        )
    )


async def outbox_rows(session: AsyncSession, type_: str) -> list[OutboxEvent]:
    session.expire_all()
    return list(
        await session.scalars(
            select(OutboxEvent).where(OutboxEvent.type == type_).order_by(OutboxEvent.id)
        )
    )


__all__ = ["INBOX", "StreamEntry"]
