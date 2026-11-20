"""The planner for PLANNER_MODE: the reference planner in process, or the PhD student's
service over HTTP (B2)."""

import asyncio

from app.adapters.planner import reference
from app.adapters.planner.base import PlannerClient
from app.adapters.planner.http_client import HttpPlanner
from app.adapters.planner.schemas import PlanRequest, PlanResponse
from app.core.config import get_settings


class ReferencePlanner:
    name = "reference"

    async def plan(self, request: PlanRequest) -> PlanResponse:
        # Pure CPU work; a thread keeps the worker's event loop (telemetry, dispatch) responsive.
        return await asyncio.to_thread(reference.plan, request)


def get_planner() -> PlannerClient:
    settings = get_settings()
    if settings.planner_mode == "http":
        return HttpPlanner(settings)
    return ReferencePlanner()
