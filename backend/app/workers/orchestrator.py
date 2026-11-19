"""Planning orchestrator (worker task): one planning run at a time, triggers coalesced.

Waits for pending triggers, lets PLANNER_DEBOUNCE_S pass so a burst of events (a van with 20
parcels, several robots finishing) becomes one run, then runs the planner. While parcels wait at
the depot it also re-plans every PLANNING_RESCAN_MINUTES (time windows open over time)."""

import asyncio
import contextlib
import logging
from datetime import datetime

from app.adapters.planner.base import PlannerClient
from app.adapters.robots.base import RobotGateway
from app.core.clock import clock
from app.core.config import Settings
from app.core.events import SessionFactory
from app.modules.planning import service
from app.modules.planning.schemas import PlanningTrigger

logger = logging.getLogger("app.workers.orchestrator")

POLL_S = 1.0


class Orchestrator:
    def __init__(
        self,
        sessions: SessionFactory,
        planner: PlannerClient,
        gateway: RobotGateway,
        settings: Settings,
    ) -> None:
        self._sessions = sessions
        self._planner = planner
        self._gateway = gateway
        self._settings = settings
        self._last_rescan: datetime | None = None
        self._settled_at: datetime | None = None  # a settling robot becomes eligible then
        self._level_change_at: datetime | None = None  # next slot boundary of L(t)

    async def run(self, stop: asyncio.Event) -> None:
        recovered = await service.recover_interrupted(self._sessions)
        if recovered:
            logger.warning("%d interrupted planning run(s) marked FAILED and re-queued", recovered)
        self._last_rescan = clock.now()
        while not stop.is_set():
            if await self.step():
                continue
            await _wait(stop, POLL_S)

    async def step(self, *, debounce: bool = True) -> bool:
        """One iteration; True if a run happened."""
        async with self._sessions() as session:
            pending = await service.pending_triggers(session)
        if not pending:
            await self._maybe_wake_for_settled_robot()
            await self._maybe_wake_for_energy_level()
            await self._maybe_rescan()
            return False
        if debounce:
            await asyncio.sleep(self._settings.planner_debounce_s)  # let the burst finish
        run_id = await service.run_planning(
            self._sessions, self._planner, self._gateway, self._settings
        )
        async with self._sessions() as session:
            self._settled_at = await service.next_settled_at(session, self._settings)
        self._level_change_at = None  # the EMS schedule may have changed: look it up again
        return run_id is not None

    async def _maybe_wake_for_settled_robot(self) -> None:
        """A run skipped a robot that had only just become idle: plan again once it settled."""
        if self._settled_at is None or clock.now() < self._settled_at:
            return
        self._settled_at = None
        async with self._sessions() as session, session.begin():
            await service.add_trigger(session, PlanningTrigger.RobotIdle)

    async def _maybe_wake_for_energy_level(self) -> None:
        """L(t) moves to the next slot: charging decisions (e_min/e_max) may change."""
        if self._level_change_at is None:
            async with self._sessions() as session:
                self._level_change_at = await service.next_energy_change(session)
            return
        if clock.now() < self._level_change_at:
            return
        self._level_change_at = None
        async with self._sessions() as session, session.begin():
            await service.add_trigger(session, PlanningTrigger.EnergyLevelChanged)

    async def _maybe_rescan(self) -> None:
        if not service.rescan_due(self._last_rescan, self._settings):
            return
        self._last_rescan = clock.now()
        async with self._sessions() as session, session.begin():
            if await service.parcels_waiting(session, self._settings):
                await service.add_trigger(session, PlanningTrigger.Scheduled)


async def _wait(stop: asyncio.Event, seconds: float) -> None:
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(stop.wait(), timeout=seconds)
