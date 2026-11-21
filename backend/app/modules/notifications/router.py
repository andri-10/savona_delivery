"""In-app inbox, SSE streams and notifier fan-out."""

from collections.abc import AsyncIterator
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Request, status
from fastapi.sse import EventSourceResponse

from app.core.api import reqs
from app.core.config import get_settings
from app.core.db import SessionDep, get_sessionmaker
from app.core.errors import error_responses, stream_error_responses
from app.core.pagination import Page, PageDep
from app.core.stream_hub import StreamHub
from app.modules.identity.deps import CurrentUser, require_role, require_stream_role, role_router
from app.modules.identity.schemas import Role
from app.modules.notifications import service
from app.modules.notifications.schemas import (
    AdminStreamEvent,
    AlertCode,
    AlertOut,
    AlertState,
    CustomerStreamEvent,
    NotificationOut,
)
from app.modules.notifications.stream import (
    SessionFactory,
    StreamContext,
    StreamSettings,
    Viewer,
    event_stream,
    parse_last_event_id,
    to_viewer,
)

inbox_router = role_router(Role.customer, prefix="/customer/notifications", tag="customer")
customer_stream_router = APIRouter(
    prefix="/customer",
    tags=["customer"],
    dependencies=[Depends(require_stream_role(Role.customer))],
    responses=stream_error_responses(401, 403),
)
admin_stream_router = APIRouter(
    prefix="/admin",
    tags=["admin"],
    dependencies=[Depends(require_stream_role(Role.admin))],
    responses=stream_error_responses(401, 403),
)

alerts_router = role_router(Role.admin, prefix="/admin/alerts", tag="admin")

CustomerDep = Annotated[CurrentUser, Depends(require_role(Role.customer))]
AdminDep = Annotated[CurrentUser, Depends(require_role(Role.admin))]


@inbox_router.get(
    "",
    response_model=Page[NotificationOut],
    summary="Own inbox, newest first ('on its way' with the TR4 code hint, delivered, …)",
    openapi_extra=reqs("EV-2", "CU-3", "CU-4"),
)
async def list_notifications(
    session: SessionDep, user: CustomerDep, page: PageDep, unread_only: bool = False
) -> Page[NotificationOut]:
    return await service.list_for_user(session, user.id, page, unread_only)


@inbox_router.post(
    "/{notification_id}/read",
    status_code=status.HTTP_204_NO_CONTENT,
    responses=error_responses(404),
    summary="Mark one notification as read",
    description="Idempotent: an already read notification keeps its first `read_at`.",
    openapi_extra=reqs("CU-3"),
)
async def mark_notification_read(
    session: SessionDep, user: CustomerDep, notification_id: UUID
) -> None:
    await service.mark_read(session, user.id, notification_id)


# ---------- admin alerts ----------

ALERTS_ADDED = "Alert dedupe and acknowledge/resolve (P6)"


@alerts_router.get(
    "",
    response_model=Page[AlertOut],
    summary="Admin alerts, most recent first (default: not resolved)",
    description="One alert per code and subject (the parcel, else the robot) until resolved: "
    "raising it again increases `count` and `last_at`, and reopens it (state `open`, pushed on "
    "the stream again) if it was acknowledged or concerns another mission.",
    openapi_extra=reqs("AD-1", "AD-4", added=ALERTS_ADDED),
)
async def list_alerts(
    session: SessionDep,
    page: PageDep,
    state: Annotated[
        list[AlertState] | None, Query(description="Default: open and acknowledged")
    ] = None,
    code: AlertCode | None = None,
    robot_id: UUID | None = None,
    parcel_id: UUID | None = None,
) -> Page[AlertOut]:
    return await service.list_alerts(
        session,
        page,
        states=state or [AlertState.open, AlertState.acknowledged],
        code=code,
        robot_id=robot_id,
        parcel_id=parcel_id,
    )


@alerts_router.post(
    "/{alert_id}/acknowledge",
    response_model=AlertOut,
    responses=error_responses(404, 409),
    summary="Mark an alert as seen (it stays deduplicated until resolved)",
    description="Idempotent. 409 `alert_resolved` for a resolved alert.",
    openapi_extra=reqs("AD-1", added=ALERTS_ADDED),
)
async def acknowledge_alert(session: SessionDep, admin: AdminDep, alert_id: UUID) -> AlertOut:
    return await service.acknowledge_alert(session, alert_id, admin.id)


@alerts_router.post(
    "/{alert_id}/resolve",
    response_model=AlertOut,
    responses=error_responses(404),
    summary="Close an alert: the next occurrence opens a new one",
    description="Idempotent. Only the alert changes: robots, missions and parcels have their "
    "own admin actions.",
    openapi_extra=reqs("AD-1", added=ALERTS_ADDED),
)
async def resolve_alert(session: SessionDep, admin: AdminDep, alert_id: UUID) -> AlertOut:
    return await service.resolve_alert(session, alert_id, admin.id)


# ---------- streams ----------


def get_stream_hub(request: Request) -> StreamHub:
    hub: StreamHub = request.app.state.stream_hub
    return hub


def get_stream_sessions() -> SessionFactory:
    """Streams open a short session per read, never the request's session (it closes before
    the stream starts and must not hold a pool connection for 15 minutes)."""
    return get_sessionmaker()


def get_stream_settings() -> StreamSettings:
    s = get_settings()
    return StreamSettings(
        max_seconds=s.stream_max_seconds,
        poll_seconds=s.stream_poll_seconds,
        replay_minutes=s.stream_replay_minutes,
    )


def _stream_context(
    hub: Annotated[StreamHub, Depends(get_stream_hub)],
    sessions: Annotated[SessionFactory, Depends(get_stream_sessions)],
    settings: Annotated[StreamSettings, Depends(get_stream_settings)],
) -> StreamContext:
    return StreamContext(hub=hub, sessions=sessions, settings=settings)


StreamContextDep = Annotated[StreamContext, Depends(_stream_context)]
LastEventIdHeader = Annotated[
    str | None,
    Header(
        alias="Last-Event-ID",
        description="Sent by the browser when EventSource reconnects by itself.",
    ),
]
LastEventIdQuery = Annotated[
    int | None,
    Query(
        ge=0,
        description="`id` of the last event received, for a new EventSource after a fresh "
        "stream token. Resumes within the last hour; older or unknown ids start live.",
    ),
]


async def _customer_viewer(
    session: SessionDep, user: Annotated[CurrentUser, Depends(require_stream_role(Role.customer))]
) -> Viewer:
    return await to_viewer(session, user.id, user.role, user.user.token_version)


async def _admin_viewer(
    session: SessionDep, user: Annotated[CurrentUser, Depends(require_stream_role(Role.admin))]
) -> Viewer:
    return await to_viewer(session, user.id, user.role, user.user.token_version)


@customer_stream_router.get(
    "/stream",
    response_class=EventSourceResponse,
    name="stream",
    summary="SSE: own parcel updates, assigned robot positions, new notifications",
    description="Robot positions only for robots carrying the caller's parcels while "
    "OUT_FOR_DELIVERY. Each event has an `id`; resume with `Last-Event-ID` or "
    "`?last_event_id=`. A `: heartbeat` comment every 15 s. Closed by the server after at most "
    "15 min, or at once when the password is reset; reconnect with a fresh stream token.",
    openapi_extra=reqs("EV-2", "CU-1", "CU-2", "CU-3"),
)
async def stream_customer(
    viewer: Annotated[Viewer, Depends(_customer_viewer)],
    ctx: StreamContextDep,
    last_event_id_header: LastEventIdHeader = None,
    last_event_id: LastEventIdQuery = None,
) -> AsyncIterator[CustomerStreamEvent]:
    resume = parse_last_event_id(last_event_id_header, last_event_id)
    async for item in event_stream(ctx, viewer, resume):
        yield item  # type: ignore[misc]  # ServerSentEvent wrapping a CustomerStreamEvent


@admin_stream_router.get(
    "/stream",
    response_class=EventSourceResponse,
    name="stream",
    summary="SSE: parcels, robots, missions, planning runs and alerts",
    description="Each event has an `id`; resume with `Last-Event-ID` or `?last_event_id=`. "
    "A `: heartbeat` comment every 15 s; closed by the server after at most 15 min.",
    openapi_extra=reqs("AD-1", "AD-4", "AD-5"),
)
async def stream_admin(
    viewer: Annotated[Viewer, Depends(_admin_viewer)],
    ctx: StreamContextDep,
    last_event_id_header: LastEventIdHeader = None,
    last_event_id: LastEventIdQuery = None,
) -> AsyncIterator[AdminStreamEvent]:
    resume = parse_last_event_id(last_event_id_header, last_event_id)
    async for item in event_stream(ctx, viewer, resume):
        yield item  # type: ignore[misc]


routers = [inbox_router, alerts_router, customer_stream_router, admin_stream_router]
