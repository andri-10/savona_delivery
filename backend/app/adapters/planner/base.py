from typing import Protocol

from app.adapters.planner.schemas import PlanRequest, PlanResponse


class PlannerError(Exception):
    """The planner failed or answered something unusable. Messages are fixed texts."""


class PlannerClient(Protocol):
    """Reference planner (in process) or, from P5, the PhD student's service over HTTP."""

    name: str

    async def plan(self, request: PlanRequest) -> PlanResponse: ...
