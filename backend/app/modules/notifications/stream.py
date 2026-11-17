"""SSE streams (/customer/stream, /admin/stream).

Worker side: `publish_to_streams` turns a dispatched event into a `StreamEntry` with its
audience and sends `NOTIFY app_events` (delivered on commit).

API side: each open stream keeps a cursor (the last `seq` sent, which is also the SSE `id`),
wakes on the hub or every `poll_seconds`, reads the entries after its cursor for its viewer and
renders each one from the *current* data, re-checking ownership. Reconnecting with
`Last-Event-ID` (header or `last_event_id` query) resumes after that entry, within the replay
window.
"""

import asyncio
import contextlib
import uuid
from collections.abc import AsyncGenerator, Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from fastapi.sse import ServerSentEvent
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import events
from app.core.clock import clock
from app.core.events import HandlerContext, handles
from app.core.stream_hub import STREAM_CHANNEL, StreamHub
from app.modules.customers import service as customers_service
from app.modules.fleet import repository as fleet_repo
from app.modules.fleet import views as fleet_views
from app.modules.fleet.events import (
    BatteryLow,
    ChargingCompleted,
    MissionAborted,
    MissionConfirmed,
    MissionDispatched,
    MissionDispatchFailed,
    MissionFinished,
    MissionLoaded,
    MissionRejected,
    RobotArrivedAtStop,
    RobotError,
    RobotHoldChanged,
    RobotLeftStop,
    RobotMoved,
    RobotOffline,
    RobotStateChanged,
)
from app.modules.identity import service as identity_service
from app.modules.identity.schemas import Role
from app.modules.notifications import repository as repo
from app.modules.notifications import service
from app.modules.notifications.events import AdminAlertRaised, NotificationCreated
from app.modules.notifications.schemas import (
    AdminParcelUpdatedEvent,
    AlertCode,
    AlertEvent,
    AlertOut,
    MissionUpdatedEvent,
    NotificationCreatedEvent,
    ParcelRemovedEvent,
    ParcelUpdatedEvent,
    PlanningRunEvent,
    RobotPositionEvent,
    RobotPositionOut,
    RobotUpdatedEvent,
)
from app.modules.parcels import service as parcels_service
from app.modules.parcels.events import ParcelLinkedToCustomer, ParcelRemoved, ParcelStateChanged
from app.modules.planning import views as planning_views
from app.modules.planning.events import PlanningRunUpdated

type SessionFactory = Callable[[], AbstractAsyncContextManager[AsyncSession]]

ALERT_TEXT = {
    AlertCode.robot_offline: "A robot stopped sending telemetry.",
    AlertCode.robot_error: "A robot reports an error.",
    AlertCode.battery_low: "A robot's battery is low.",
    AlertCode.dispatch_failed: "A mission could not be sent to a robot.",
    AlertCode.plan_rejected: "A delivery plan was rejected by validation.",
    AlertCode.unmatched_recipient: "A parcel was entered for an email without a verified "
    "customer; it will not be delivered until that customer signs up and verifies.",
    AlertCode.retry_limit_reached: "A parcel reached the delivery retry limit.",
    AlertCode.event_handler_failed: "A background step failed repeatedly and was given up; "
    "see the worker log.",
    AlertCode.planner_failed: "The planner failed or timed out; nothing was planned. The next "
    "trigger tries again.",
    AlertCode.mission_aborted: "A mission was stopped or given up. Parcels on board stay FAILED "
    "until the robot is back at its depot; check where the robot and its load are.",
}


# ---------- worker side: publish ----------


async def _customer_users(session: AsyncSession, customer_id: uuid.UUID | None) -> list[uuid.UUID]:
    if customer_id is None:
        return []
    user_id = await customers_service.user_id_for_customer(session, customer_id)
    return [user_id] if user_id else []


ROBOT_EVENTS = (
    RobotStateChanged,
    RobotHoldChanged,
    RobotOffline,
    RobotError,
    BatteryLow,
    ChargingCompleted,
)
MISSION_EVENTS = (
    MissionDispatched,
    MissionLoaded,
    MissionConfirmed,
    MissionFinished,
    MissionAborted,
    MissionRejected,
    MissionDispatchFailed,
    RobotArrivedAtStop,
    RobotLeftStop,
)


async def _carrying_customers(session: AsyncSession, robot_id: uuid.UUID) -> set[uuid.UUID]:
    """Customers with a parcel OUT_FOR_DELIVERY on this robot's current mission (CU-2)."""
    mission_id = await fleet_repo.active_mission_id(session, robot_id)
    if mission_id is None:
        return set()
    parcel_ids = await fleet_repo.parcel_ids_of_mission(session, mission_id)
    return await parcels_service.customers_out_for_delivery(session, parcel_ids)


async def _audience(session: AsyncSession, event: Any) -> tuple[bool, list[uuid.UUID]]:
    """(admin stream?, customer user ids)."""
    match event:
        case RobotMoved():
            users = [
                u
                for c in await _carrying_customers(session, event.robot_id)
                for u in await _customer_users(session, c)
            ]
            return True, users
        case _ if isinstance(event, ROBOT_EVENTS + MISSION_EVENTS):
            return True, []
        case PlanningRunUpdated():
            return True, []
        case ParcelStateChanged() | ParcelLinkedToCustomer() | ParcelRemoved():
            return True, await _customer_users(session, event.customer_id)
        case NotificationCreated():
            return False, [event.user_id]
        case AdminAlertRaised():
            return True, []
    return False, []


@handles(
    ParcelStateChanged,
    ParcelLinkedToCustomer,
    ParcelRemoved,
    NotificationCreated,
    AdminAlertRaised,
    RobotMoved,
    PlanningRunUpdated,
    *ROBOT_EVENTS,
    *MISSION_EVENTS,
)
async def publish_to_streams(session: AsyncSession, event: Any, ctx: HandlerContext) -> None:
    admin, user_ids = await _audience(session, event)
    if not admin and not user_ids:
        return
    seq = await repo.insert_stream_entry(
        session, event_id=ctx.event_id, admin=admin, user_ids=user_ids, at=clock.now()
    )
    if seq is not None:
        await session.execute(
            text("SELECT pg_notify(:channel, :payload)"),
            {"channel": STREAM_CHANNEL, "payload": str(seq)},
        )


# ---------- API side: render per viewer ----------


@dataclass(frozen=True)
class Viewer:
    user_id: uuid.UUID
    role: Role
    token_version: int
    customer_id: uuid.UUID | None  # set for customers

    @property
    def is_admin(self) -> bool:
        return self.role is Role.admin


async def render(session: AsyncSession, viewer: Viewer, event: Any) -> BaseModel | None:
    """The message for this viewer, or None (gone since, or not theirs)."""
    match event:
        case ParcelStateChanged() | ParcelLinkedToCustomer():
            if viewer.is_admin:
                admin_view = await parcels_service.admin_snapshot(session, event.parcel_id)
                return AdminParcelUpdatedEvent(parcel=admin_view) if admin_view else None
            if viewer.customer_id is None:
                return None
            view = await parcels_service.customer_snapshot(
                session, event.parcel_id, viewer.customer_id
            )
            return ParcelUpdatedEvent(parcel=view) if view else None
        case ParcelRemoved():
            if viewer.is_admin or (
                viewer.customer_id is not None and event.customer_id == viewer.customer_id
            ):
                return ParcelRemovedEvent(parcel_id=event.parcel_id)
            return None
        case NotificationCreated():
            if viewer.is_admin or event.user_id != viewer.user_id:
                return None
            notification = await service.get_for_user(
                session, viewer.user_id, event.notification_id
            )
            return NotificationCreatedEvent(notification=notification) if notification else None
        case AdminAlertRaised():
            if not viewer.is_admin:
                return None
            code = AlertCode(event.code)
            return AlertEvent(
                alert=AlertOut(
                    severity=event.severity,  # one of ALERT_SEVERITY's values
                    code=code,
                    message=ALERT_TEXT[code],
                    robot_id=event.robot_id,
                    parcel_id=event.parcel_id,
                    at=event.at,
                )
            )
        case RobotMoved():
            if not viewer.is_admin and (
                viewer.customer_id is None
                or viewer.customer_id not in await _carrying_customers(session, event.robot_id)
            ):
                return None  # only while the robot carries this customer's parcel
            robot = await fleet_views.robot_out(session, event.robot_id)
            if robot is None:
                return None
            return RobotPositionEvent(
                robot=RobotPositionOut(
                    robot_id=robot.id,
                    state=robot.state,
                    x=robot.x,
                    y=robot.y,
                    yaw=robot.yaw,
                    battery_pct=robot.battery_pct,
                    speed_mps=robot.speed_mps,
                    ts=robot.last_seen_at or clock.now(),
                )
            )
        case _ if isinstance(event, ROBOT_EVENTS):
            if not viewer.is_admin:
                return None
            robot = await fleet_views.robot_out(session, event.robot_id)
            return RobotUpdatedEvent(robot=robot) if robot else None
        case PlanningRunUpdated():
            if not viewer.is_admin:
                return None
            run = await planning_views.run_out_by_id(session, event.run_id)
            return PlanningRunEvent(run=run) if run else None
        case _ if isinstance(event, MISSION_EVENTS):
            if not viewer.is_admin:
                return None
            mission = await fleet_views.mission_out(session, event.mission_id)
            return MissionUpdatedEvent(mission=mission) if mission else None
    return None


events.register_event_types(
    ParcelStateChanged,
    ParcelLinkedToCustomer,
    ParcelRemoved,
    NotificationCreated,
    AdminAlertRaised,
    RobotMoved,
    PlanningRunUpdated,
    *ROBOT_EVENTS,
    *MISSION_EVENTS,
)


# ---------- API side: the stream loop ----------


@dataclass(frozen=True)
class StreamSettings:
    max_seconds: float  # the server closes the stream after this; the client reconnects
    poll_seconds: float  # re-read and re-check the user even without a wake-up
    replay_minutes: float  # how far back Last-Event-ID can resume
    retry_ms: int = 3000
    batch: int = 100


@dataclass(frozen=True)
class StreamContext:
    hub: StreamHub
    sessions: SessionFactory
    settings: StreamSettings


def parse_last_event_id(header: str | None, query: int | None) -> int | None:
    """The browser's own reconnect sends the header; a fresh EventSource (new stream token)
    passes the query parameter. The header wins: it is the newer of the two."""
    if header is not None and header.strip().isdigit():
        return int(header.strip())
    return query


async def _read(
    ctx: StreamContext, viewer: Viewer, cursor: int | None, last_event_id: int | None
) -> tuple[int, list[tuple[int, BaseModel]], bool] | None:
    """One short-lived session: (new cursor, messages, more waiting?) or None to end."""
    async with ctx.sessions() as session:
        if not await identity_service.stream_still_allowed(
            session, viewer.user_id, viewer.role, viewer.token_version
        ):
            return None
        if cursor is None:
            latest = await repo.last_stream_seq(session)
            cursor = latest if last_event_id is None else max(0, min(last_event_id, latest))
        since = clock.now() - timedelta(minutes=ctx.settings.replay_minutes)
        rows = await repo.stream_entries_after(
            session,
            cursor,
            since=since,
            limit=ctx.settings.batch,
            user_id=None if viewer.is_admin else viewer.user_id,
        )
        messages: list[tuple[int, BaseModel]] = []
        for row in rows:
            seq, event_type, payload = row.seq, row.type, row.payload
            cursor = seq
            try:
                event = events.decode(event_type, payload)
            except (LookupError, ValueError):
                continue
            message = await render(session, viewer, event)
            if message is not None:
                messages.append((seq, message))
        return cursor, messages, len(rows) == ctx.settings.batch


async def event_stream(
    ctx: StreamContext, viewer: Viewer, last_event_id: int | None
) -> AsyncGenerator[ServerSentEvent]:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + ctx.settings.max_seconds
    cursor: int | None = None
    yield ServerSentEvent(comment="connected", retry=ctx.settings.retry_ms)
    last_output = loop.time()
    with ctx.hub.subscribe() as wake:
        while not ctx.hub.closing:
            wake.clear()  # before reading: a wake-up during the read triggers another read
            result = await _read(ctx, viewer, cursor, last_event_id)
            if result is None:
                return  # user deleted, role changed or password reset
            cursor, messages, more = result
            for seq, message in messages:
                yield ServerSentEvent(
                    id=str(seq),
                    event=message.type,  # type: ignore[attr-defined]  # every message has one
                    data=message,
                )
                last_output = loop.time()
            if more:
                continue
            # Heartbeat after poll_seconds without output, even while other users' events
            # keep waking this stream.
            if loop.time() - last_output >= ctx.settings.poll_seconds:
                yield ServerSentEvent(comment="heartbeat")
                last_output = loop.time()
            remaining = deadline - loop.time()
            if remaining <= 0:
                return
            until_heartbeat = ctx.settings.poll_seconds - (loop.time() - last_output)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(wake.wait(), timeout=min(until_heartbeat, remaining))


async def to_viewer(
    session: AsyncSession, user_id: uuid.UUID, role: Role, token_version: int
) -> Viewer:
    customer_id = None
    if role is Role.customer:
        customer_id = (await customers_service.require_customer(session, user_id)).id
    return Viewer(user_id=user_id, role=role, token_version=token_version, customer_id=customer_id)
