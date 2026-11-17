"""The planner for PLANNER_MODE. The HTTP client for the PhD student's service comes in P5."""

import asyncio

from app.adapters.planner import reference
from app.adapters.planner.base import PlannerClient, PlannerError
from app.adapters.planner.schemas import PlanRequest, PlanResponse
from app.core.config import get_settings


class ReferencePlanner:
    name = "reference"

    async def plan(self, request: PlanRequest) -> PlanResponse:
        # Pure CPU work; a thread keeps the worker's event loop (telemetry, dispatch) responsive.
        return await asyncio.to_thread(reference.plan, request)


class HttpPlannerNotReady:
    """PLANNER_MODE=http before P5: every run fails visibly instead of silently planning with
    something else."""

    name = "http"

    async def plan(self, request: PlanRequest) -> PlanResponse:
        raise PlannerError("the HTTP planner client is not implemented yet (P5)")


def get_planner() -> PlannerClient:
    if get_settings().planner_mode == "http":
        return HttpPlannerNotReady()
    return ReferencePlanner()
