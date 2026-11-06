import logging
from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app import __version__
from app.core.api import PUBLIC, reqs
from app.core.clock import clock
from app.core.config import get_settings
from app.core.db import SessionDep
from app.core.errors import error_responses
from app.modules.identity.deps import require_role
from app.modules.identity.schemas import Role

logger = logging.getLogger(__name__)

# Public on purpose: used by docker healthchecks and the frontend before login. Deployment
# details (environment, robot/planner mode) are admin-only: GET /admin/system.
router = APIRouter(tags=["system"])
admin_router = APIRouter(
    prefix="/admin",
    tags=["admin"],
    dependencies=[Depends(require_role(Role.admin))],
    responses=error_responses(401, 403),
)

DatabaseState = Literal["ok", "down"]


class HealthOut(BaseModel):
    status: Literal["ok", "degraded"]
    database: DatabaseState
    version: str
    time: datetime


class SystemInfoOut(BaseModel):
    version: str
    environment: str
    database: DatabaseState
    robot_mode: Literal["fake", "lan", "cloud"]
    planner_mode: Literal["reference", "http"]
    notify_email: Literal["off", "smtp"]
    energy_provider: str = Field(description="`static` until a real EMS exists")
    time: datetime


async def _database_state(session: AsyncSession) -> DatabaseState:
    try:
        await session.execute(text("SELECT 1"))
        return "ok"
    except Exception as exc:
        logger.warning("Database unreachable (%s)", type(exc).__name__)
        await session.rollback()
        return "down"


@router.get(
    "/health",
    response_model=HealthOut,
    responses={503: {"model": HealthOut}},
    dependencies=PUBLIC,
    summary="Liveness and database check",
)
async def health(session: SessionDep, response: Response) -> HealthOut:
    database = await _database_state(session)
    if database == "down":
        response.status_code = 503
    return HealthOut(
        status="ok" if database == "ok" else "degraded",
        database=database,
        version=__version__,
        time=clock.now(),
    )


@admin_router.get(
    "/system",
    response_model=SystemInfoOut,
    name="get_system_info",
    summary="Deployment info: environment, robot/planner/email modes, database",
    openapi_extra=reqs("AD-4", "AD-5", added="Moved out of the public /health (P1)"),
)
async def get_system_info(session: SessionDep) -> SystemInfoOut:
    settings = get_settings()
    return SystemInfoOut(
        version=__version__,
        environment=settings.app_env,
        database=await _database_state(session),
        robot_mode=settings.robot_mode,
        planner_mode=settings.planner_mode,
        notify_email=settings.notify_email,
        energy_provider=settings.energy_provider,
        time=clock.now(),
    )
