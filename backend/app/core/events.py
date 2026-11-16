"""Handler registry for domain events (outline §5, skill `domain-events`).

    @handles(ParcelStateChanged)
    async def notify_customer(session, event, ctx): ...

Handlers run in the worker, each in its own transaction, at least once: they must be
idempotent (check the current state before changing it). A handler that changes state emits
its own events with `outbox.add`; handlers never call each other.

**Side effects outside the database.** The `HandlerRun` dedupe row commits together with the
handler's own transaction, so an external call that succeeded right before a rollback, timeout
or crash *will* run again. That is fine for email (at worst a duplicate), never for robots:
- `execute_mission` (and any other robot command) is never called from a retried handler.
  Register such handlers with `retry=False` (a failure gives the event up at once and alerts the
  admin) and claim the work in its own committed transaction first (e.g. mission
  PLANNED → DISPATCHING, then call the robot outside any open transaction, then record the
  result); a redelivered event that finds DISPATCHING never sends again.
- Better: a dedicated orchestrator/dispatch task owns robot calls and events only wake it.
"""

from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, is_dataclass
from typing import Any

from pydantic import TypeAdapter
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.notify.base import Notifier

type SessionFactory = Callable[[], AbstractAsyncContextManager[AsyncSession]]


@dataclass(frozen=True)
class HandlerContext:
    event_id: int  # outbox row id: stable across redeliveries, usable as a dedupe key
    notifier: Notifier
    # Fresh sessions for handlers that must commit steps of their own (robot dispatch claims
    # the mission before calling the robot). Normal handlers use the session they are given.
    sessions: SessionFactory


type Handler = Callable[[AsyncSession, Any, HandlerContext], Awaitable[None]]


@dataclass(frozen=True)
class RegisteredHandler:
    name: str
    func: Handler
    retry: bool = True  # False: a failure gives the event up at once (robot side effects)


_event_types: dict[str, type[Any]] = {}
_handlers: dict[str, list[RegisteredHandler]] = {}


def handles[F: Handler](*event_types: type[Any], retry: bool = True) -> Callable[[F], F]:
    def register(func: F) -> F:
        name = f"{func.__module__}.{func.__qualname__}"
        for event_type in event_types:
            if not is_dataclass(event_type):
                raise TypeError(f"{event_type!r} is not an event dataclass")
            _event_types[event_type.__name__] = event_type
            registered = _handlers.setdefault(event_type.__name__, [])
            if any(h.name == name for h in registered):
                raise ValueError(f"{name} is registered twice for {event_type.__name__}")
            registered.append(RegisteredHandler(name, func, retry))
        return func

    return register


def handlers_for(event_type: str) -> list[RegisteredHandler]:
    return list(_handlers.get(event_type, ()))


_adapters: dict[type[Any], TypeAdapter[Any]] = {}


def _adapter(event_type: type[Any]) -> TypeAdapter[Any]:
    if event_type not in _adapters:
        _adapters[event_type] = TypeAdapter(event_type)
    return _adapters[event_type]


def event_class(event_type: str) -> type[Any] | None:
    return _event_types.get(event_type)


def register_event_types(*event_types: type[Any]) -> None:
    """Make events decodable without a handler (e.g. for the SSE renderers)."""
    for event_type in event_types:
        _event_types[event_type.__name__] = event_type


def decode(event_type: str, payload: dict[str, Any]) -> Any:
    """Outbox JSON → the event dataclass (UUIDs, datetimes and lists restored)."""
    cls = _event_types.get(event_type)
    if cls is None:
        raise LookupError(f"unknown event type {event_type}")
    return _adapter(cls).validate_python(payload)
