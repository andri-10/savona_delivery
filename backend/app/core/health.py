import logging
from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Response
from pydantic import BaseModel
from sqlalchemy import text

from app import __version__
from app.core.api import PUBLIC
from app.core.clock import clock
from app.core.config import get_settings
from app.core.db import SessionDep

logger = logging.getLogger(__name__)

# Public on purpose: used by docker healthchecks and the frontend before login.
router = APIRouter(tags=["system"])


class HealthOut(BaseModel):
    status: Literal["ok", "degraded"]
    database: Literal["ok", "down"]
    version: str
    environment: str
    robot_mode: str
    planner_mode: str
    time: datetime


@router.get(
    "/health",
    response_model=HealthOut,
    responses={503: {"model": HealthOut}},
    dependencies=PUBLIC,
    summary="Liveness and database check",
)
async def health(session: SessionDep, response: Response) -> HealthOut:
    try:
        await session.execute(text("SELECT 1"))
        database: Literal["ok", "down"] = "ok"
    except Exception as exc:
        logger.warning("Health check: database unreachable (%s)", type(exc).__name__)
        await session.rollback()
        database = "down"
        response.status_code = 503
    settings = get_settings()
    return HealthOut(
        status="ok" if database == "ok" else "degraded",
        database=database,
        version=__version__,
        environment=settings.app_env,
        robot_mode=settings.robot_mode,
        planner_mode=settings.planner_mode,
        time=clock.now(),
    )
