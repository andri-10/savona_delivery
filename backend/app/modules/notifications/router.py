from collections.abc import AsyncIterator
from uuid import UUID

from fastapi import APIRouter, Depends, status
from fastapi.sse import EventSourceResponse

from app.core.api import reqs
from app.core.errors import error_responses, not_implemented, stream_error_responses
from app.core.pagination import Page, PageDep
from app.modules.identity.deps import require_stream_role, role_router
from app.modules.identity.schemas import Role
from app.modules.notifications.schemas import (
    AdminStreamEvent,
    CustomerStreamEvent,
    NotificationOut,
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


@inbox_router.get(
    "",
    response_model=Page[NotificationOut],
    summary="Own inbox, newest first ('on its way' with the TR4 code hint, delivered, …)",
    openapi_extra=reqs("EV-2", "CU-3", "CU-4"),
)
async def list_notifications(page: PageDep, unread_only: bool = False) -> Page[NotificationOut]:
    raise not_implemented("2")


@inbox_router.post(
    "/{notification_id}/read",
    status_code=status.HTTP_204_NO_CONTENT,
    responses=error_responses(404),
    summary="Mark one notification as read",
    openapi_extra=reqs("CU-3"),
)
async def mark_notification_read(notification_id: UUID) -> None:
    raise not_implemented("2")


async def _streams_not_built_yet() -> None:
    # Raised here, not in the generator: errors inside an SSE generator surface as 500s.
    raise not_implemented("2")


@customer_stream_router.get(
    "/stream",
    dependencies=[Depends(_streams_not_built_yet)],
    response_class=EventSourceResponse,
    name="stream",
    summary="SSE: own parcel updates, assigned robot positions, new notifications",
    description="Robot positions only for robots carrying the caller's parcels while "
    "OUT_FOR_DELIVERY. Supports `Last-Event-ID`. Closed by the server after at most 15 min; "
    "reconnect with a fresh stream token.",
    openapi_extra=reqs("EV-2", "CU-1", "CU-2", "CU-3"),
)
async def stream_customer() -> AsyncIterator[CustomerStreamEvent]:
    return
    yield  # pragma: no cover


@admin_stream_router.get(
    "/stream",
    dependencies=[Depends(_streams_not_built_yet)],
    response_class=EventSourceResponse,
    name="stream",
    summary="SSE: parcels, robots, missions, planning runs and alerts",
    openapi_extra=reqs("AD-1", "AD-4", "AD-5"),
)
async def stream_admin() -> AsyncIterator[AdminStreamEvent]:
    return
    yield  # pragma: no cover


routers = [inbox_router, customer_stream_router, admin_stream_router]
