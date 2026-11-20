import logging
from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import Depends, Query, status

from app.core.api import reqs
from app.core.clock import clock
from app.core.config import get_settings
from app.core.db import SessionDep
from app.core.errors import error_responses
from app.core.pagination import Page, PageDep
from app.modules.identity.deps import CurrentUser, require_role, role_router
from app.modules.identity.schemas import Role
from app.modules.planning import service, views
from app.modules.planning.schemas import (
    KpisOut,
    PlanningRunDetailOut,
    PlanningRunOut,
    PlanningRunStatus,
    PlanningStatusOut,
    PlanningTrigger,
    PlanningTriggerIn,
    PlanningTriggerOut,
)

logger = logging.getLogger("app.planning")
router = role_router(Role.admin, prefix="/admin/planning", tag="admin")
AdminDep = Annotated[CurrentUser, Depends(require_role(Role.admin))]


@router.get(
    "/status",
    response_model=PlanningStatusOut,
    summary="Is the planner running, pending triggers, last run",
    openapi_extra=reqs("AD-5", added="AD-5 asks for the current planning status"),
)
async def get_planning_status(session: SessionDep) -> PlanningStatusOut:
    return await views.status(session, get_settings())


@router.get(
    "/runs",
    response_model=Page[PlanningRunOut],
    summary="Planning runs, newest first",
    openapi_extra=reqs("AD-5"),
)
async def list_planning_runs(
    page: PageDep,
    session: SessionDep,
    status_: Annotated[PlanningRunStatus | None, Query(alias="status")] = None,
) -> Page[PlanningRunOut]:
    return await views.page_runs(session, page, status_)


@router.get(
    "/runs/{run_id}",
    response_model=PlanningRunDetailOut,
    responses=error_responses(404),
    summary="Run with planner request/response, validation errors and missions",
    openapi_extra=reqs("AD-5"),
)
async def get_planning_run(run_id: UUID, session: SessionDep) -> PlanningRunDetailOut:
    return await views.run_detail(session, run_id)


@router.post(
    "/trigger",
    response_model=PlanningTriggerOut,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Queue a manual planning run (may move robots unless dry_run)",
    description="Same pipeline as event-triggered runs: every mission is validated before "
    "dispatch. `dry_run` stores the run without dispatching. A queued manual trigger is merged "
    "with other pending triggers; the run is a dry run only if every merged trigger is.",
    openapi_extra=reqs("AD-5"),
)
async def trigger_planning(
    body: PlanningTriggerIn, session: SessionDep, admin: AdminDep
) -> PlanningTriggerOut:
    coalesced = await service.add_trigger(
        session, PlanningTrigger.Manual, dry_run=body.dry_run, reason=body.reason
    )
    logger.info("Admin %s queued a planning run (dry_run=%s)", admin.id, body.dry_run)
    return PlanningTriggerOut(accepted_at=clock.now(), coalesced=coalesced)


@router.get(
    "/kpis",
    response_model=KpisOut,
    summary="KPIs over a period (default: today, at most 31 days)",
    description="Computed from our records; every definition is in docs/kpis.md. Waiting time: "
    "depot arrival → robot at the building. Travel time: mission time (dispatch → back) "
    "clipped to the period. Utilization: mission time / online time (telemetry). Charging "
    "time per EMS level: charging sessions split by the L(t) in force at each moment. "
    "Planner time: runs that called the planner. Delivery delay: collected parcels after "
    "their customer's time window (null when nobody had windows).",
    openapi_extra=reqs("AD-5"),
)
async def get_kpis(
    session: SessionDep,
    from_: Annotated[datetime | None, Query(alias="from")] = None,
    to: datetime | None = None,
) -> KpisOut:
    return await views.kpis(session, get_settings(), from_, to)


routers = [router]
