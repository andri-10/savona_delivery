from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import Query, status

from app.core.api import reqs
from app.core.errors import error_responses, not_implemented
from app.core.pagination import Page, PageDep
from app.modules.identity.deps import role_router
from app.modules.identity.schemas import Role
from app.modules.planning.schemas import (
    KpisOut,
    PlanningRunDetailOut,
    PlanningRunOut,
    PlanningRunStatus,
    PlanningStatusOut,
    PlanningTriggerIn,
    PlanningTriggerOut,
)

router = role_router(Role.admin, prefix="/admin/planning", tag="admin")


@router.get(
    "/status",
    response_model=PlanningStatusOut,
    summary="Is the planner running, pending triggers, last run",
    openapi_extra=reqs("AD-5", added="AD-5 asks for the current planning status"),
)
async def get_planning_status() -> PlanningStatusOut:
    raise not_implemented("4")


@router.get(
    "/runs",
    response_model=Page[PlanningRunOut],
    summary="Planning runs, newest first",
    openapi_extra=reqs("AD-5"),
)
async def list_planning_runs(
    page: PageDep, status_: Annotated[PlanningRunStatus | None, Query(alias="status")] = None
) -> Page[PlanningRunOut]:
    raise not_implemented("4")


@router.get(
    "/runs/{run_id}",
    response_model=PlanningRunDetailOut,
    responses=error_responses(404),
    summary="Run with planner request/response, validation errors and missions",
    openapi_extra=reqs("AD-5"),
)
async def get_planning_run(run_id: UUID) -> PlanningRunDetailOut:
    raise not_implemented("4")


@router.post(
    "/trigger",
    response_model=PlanningTriggerOut,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Queue a manual planning run (may move robots unless dry_run)",
    description="Same pipeline as event-triggered runs: every mission is validated before "
    "dispatch. `dry_run` stores the run without dispatching.",
    openapi_extra=reqs("AD-5"),
)
async def trigger_planning(body: PlanningTriggerIn) -> PlanningTriggerOut:
    raise not_implemented("4")


@router.get(
    "/kpis",
    response_model=KpisOut,
    summary="KPIs over a period (default: today)",
    openapi_extra=reqs("AD-5"),
)
async def get_kpis(
    from_: Annotated[datetime | None, Query(alias="from")] = None, to: datetime | None = None
) -> KpisOut:
    raise not_implemented("5")


routers = [router]
