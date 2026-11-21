"""Telemetry worker: reads `GET /status` of every robot, interprets it, records it.

Read-only towards the robots: the only call here is `get_status` (plus, with rosbridge, the
subscribe-only `RosbridgeHub`: taps, charging flag, speed). Never `execute_mission`,
`stop_mission` or `say`, and never a resend of an unanswered dispatch: a DISPATCHING mission is
resolved from what the robot reports (running it → DISPATCHED/IN_PROGRESS; idle past
TELEMETRY_DISPATCH_RESOLVE_SECONDS → ABORTED, parcels back to the depot, admin alert).
The watchdog (`watch_stuck_missions`) only raises an admin alert for a sent mission with no
progress for TELEMETRY_MISSION_STUCK_SECONDS; it never commands the robot.

Per reading, one transaction locks the robot's active mission, then the robot (the order
`dispatch.py` uses), runs `interpret()` and applies its facts: robot fields and state, mission
and stop timestamps/outcomes, outbox events (parcels and alerts react in their handlers),
downsampled `RobotSample` rows and throttled `RobotMoved` events for the live map.
"""

import asyncio
import contextlib
import logging
import math
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.robots.base import RobotError as GatewayError
from app.adapters.robots.base import RobotGateway, RobotStatus
from app.adapters.robots.tactile_rosbridge import RosbridgeHub, RosReading
from app.core import outbox
from app.core.clock import clock
from app.core.config import Settings
from app.core.events import SessionFactory
from app.modules.fleet import repository as repo
from app.modules.fleet import service
from app.modules.fleet.events import (
    BatteryLow,
    ChargingCompleted,
    MissionAborted,
    MissionConfirmed,
    MissionDispatched,
    MissionFinished,
    MissionStuck,
    ParcelsBackAtDepot,
    RobotArrivedAtStop,
    RobotError,
    RobotLeftStop,
    RobotMoved,
    RobotOffline,
    RobotRecovered,
)
from app.modules.fleet.interpret import (
    Aborted,
    Arrived,
    BackAtDepot,
    BatteryLowFact,
    ChargingDone,
    Confirmed,
    Errored,
    Finished,
    Interpretation,
    Left,
    MissionView,
    RobotView,
    RosView,
    Rules,
    StopView,
    WentOffline,
    interpret,
)
from app.modules.fleet.models import Mission, MissionStop, Robot, RobotSample
from app.modules.fleet.schemas import AbortReason, MissionState, MissionType, RobotState
from app.modules.parcels import service as parcels_service

logger = logging.getLogger("app.fleet.telemetry")

HELD_PARCELS_DAYS = 7  # parcels of older aborted missions need an admin (P6)

_URL_OR_IP = re.compile(
    r"\w+://\S+"  # URLs
    r"|\b\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?\b"  # IPv4 (+port)
    r"|\[?\b[0-9a-fA-F]{0,4}(?::[0-9a-fA-F]{0,4}){2,7}\b\]?"  # IPv6
    r"|\b[\w.-]+:\d{2,5}\b"  # host:port
    r"|\b[A-Za-z0-9_\-]{24,}\b"  # long token-like strings
)


def sanitize_robot_text(text: str) -> str:
    """Robot error messages go to admins: no URLs or IP addresses, bounded length."""
    return _URL_OR_IP.sub("[redacted]", text).strip()[:200]


def rules_from(settings: Settings) -> Rules:
    return Rules(
        offline_after_s=settings.telemetry_offline_after_seconds,
        give_up_s=settings.telemetry_mission_give_up_seconds,
        dispatch_resolve_s=settings.telemetry_dispatch_resolve_seconds,
        battery_low_pct=settings.telemetry_battery_low_pct,
        battery_low_reset_pct=settings.telemetry_battery_low_pct + 5,
        charge_done_pct=settings.telemetry_charge_done_pct,
        charger_radius_m=settings.telemetry_charger_radius_m,
        robot_time_scale=settings.robot_time_scale,
        return_radius_m=settings.telemetry_return_radius_m,
        ros_taps_confirm=settings.rosbridge_taps_confirm,
    )


@dataclass
class _Memory:
    """Per-robot throttling state (losing it on restart only costs one extra sample/event)."""

    last_sample_at: datetime | None = None
    last_moved_at: datetime | None = None
    last_moved: tuple[float, float, float] | None = None  # x, y, battery


@dataclass
class Telemetry:
    sessions: SessionFactory
    gateway: RobotGateway
    rules: Rules
    sample_s: float = 10
    position_event_s: float = 1
    planned_timeout_s: float = 600
    # B10: a delivery waiting for the staff's "loaded" is released only after this (None = no
    # loading step: fake robots).
    loading_timeout_s: float | None = None
    stuck_s: float = 900
    alert_clear_s: float = 60  # healthy this long without a break: offline/error alerts resolve
    ros: RosbridgeHub | None = None  # rosbridge evidence (lan/fake robots), else polling only
    _memory: dict[uuid.UUID, _Memory] = field(default_factory=dict)

    async def run(self, stop: asyncio.Event, poll_s: float) -> None:
        while not stop.is_set():
            await self.poll_all()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=poll_s)

    async def poll_all(self) -> None:
        await self.release_stale_planned()
        try:
            await self.watch_stuck_missions()
        except Exception as exc:  # an alert feature never stops the readings
            logger.error("Mission watchdog failed: %s", type(exc).__name__)
        async with self.sessions() as session:
            robot_ids = [r.id for r in await repo.list_robots(session)]
        results = await asyncio.gather(
            *(self.poll(robot_id) for robot_id in robot_ids), return_exceptions=True
        )
        for robot_id, result in zip(robot_ids, results, strict=True):
            if isinstance(result, Exception):
                logger.error("Telemetry for robot %s failed: %s", robot_id, type(result).__name__)

    async def poll(self, robot_id: uuid.UUID) -> Interpretation | None:
        """Read one robot (outside any transaction), then apply the reading."""
        async with self.sessions() as session:
            robot = await repo.get_robot(session, robot_id)
            if robot is None:
                return None
            ref = await service.robot_ref(session, robot)
        status: RobotStatus | None
        started = clock.now()
        try:
            status = await self.gateway.get_status(ref)
        except GatewayError:
            status = None
        at = clock.now()
        ros: RosReading | None = None
        if self.ros is not None:
            try:
                ros = self.ros.reading(ref, at)
            except Exception as exc:  # rosbridge is extra evidence: never blocks polling
                logger.warning("rosbridge %s: no reading (%s)", ref.name, type(exc).__name__)
        return await self.apply(robot_id, status, at, started=started, ros=ros)

    async def release_stale_planned(self) -> int:
        """PLANNED missions whose dispatch step never ran or failed (it is retry=False) would
        keep their parcels ASSIGNED forever. They were never sent: abort and release them. A
        delivery still waiting for its loading confirmation (B10) gets `loading_timeout_s`; a
        loaded one that is released holds its robot (its shelves must be emptied first)."""
        age = timedelta(seconds=self.planned_timeout_s)
        loading_age = (
            None if self.loading_timeout_s is None else timedelta(seconds=self.loading_timeout_s)
        )

        async def due(
            session: AsyncSession, mission_id: uuid.UUID | None = None
        ) -> list[uuid.UUID]:
            return await repo.planned_older_than(
                session, age, loading_age, loaded_before=clock.now() - age, mission_id=mission_id
            )

        async with self.sessions() as session:
            stale = await due(session)
        released = 0
        for mission_id in stale:
            async with self.sessions() as session, session.begin():
                mission = await repo.lock_mission(session, mission_id)
                if mission is None or mission.state is not MissionState.PLANNED:
                    continue
                if not await due(session, mission_id):
                    continue  # e.g. "loaded" confirmed since the scan: its dispatch is coming
                service.set_mission_state(mission, MissionState.ABORTED)
                mission.aborted_reason = AbortReason.dispatch_failed
                mission.finished_at = clock.now()
                outbox.add(
                    session,
                    MissionAborted(
                        robot_id=mission.robot_id,
                        mission_id=mission.id,
                        reason=AbortReason.dispatch_failed.value,
                        parcel_ids=await repo.parcel_ids_of_mission(session, mission.id),
                    ),
                )
                if mission.loaded_at is not None:
                    # The parcels are on its shelves but recorded at the depot: no new trip
                    # until someone unloads it and releases the robot.
                    await service.hold_robot(session, mission.robot_id, "loaded, not sent: unload")
                logger.warning("Mission %s was never dispatched; parcels released", mission.id)
                released += 1
        return released

    async def watch_stuck_missions(self) -> int:
        """Alert once per stuck period: a sent mission whose last progress (claim, start, a stop
        reached or left) is older than `stuck_s`, not alerted since that progress. Records the
        alert time on the mission; never contacts the robot."""
        now = clock.now()
        limit = timedelta(seconds=self.stuck_s)
        async with self.sessions() as session:
            due = [
                (mission_id, progress)
                for mission_id, progress, alerted in await repo.active_mission_progress(session)
                if now - progress >= limit and (alerted is None or alerted < progress)
            ]
        alerted = 0
        for mission_id, _ in due:
            async with self.sessions() as session, session.begin():
                # Never wait behind dispatch or a reading: a busy mission is looked at next poll.
                mission = await repo.lock_mission(session, mission_id, skip_locked=True)
                if mission is None:
                    continue
                fresh = await repo.active_mission_progress(session, mission_id)
                if not fresh:
                    continue  # ended meanwhile
                (_, progress, last_alert) = fresh[0]
                if now - progress < limit or (last_alert is not None and last_alert >= progress):
                    continue  # progress meanwhile, or already told
                mission.stuck_alerted_at = now
                outbox.add(
                    session,
                    MissionStuck(robot_id=mission.robot_id, mission_id=mission.id, since=progress),
                )
                logger.warning("Mission %s: no progress for %.0f s", mission.id, self.stuck_s)
                alerted += 1
        return alerted

    async def apply(
        self,
        robot_id: uuid.UUID,
        status: RobotStatus | None,
        at: datetime,
        *,
        started: datetime | None = None,
        ros: RosReading | None = None,
    ) -> Interpretation | None:
        """`at`: when the answer arrived; `started`: when it was asked for (stored as the
        reading time, so the gap to the next reading is never underestimated, B8). `ros`: the
        robot's rosbridge evidence, None when rosbridge is not used for it."""
        async with self.sessions() as session, session.begin():
            mission_id = await repo.active_mission_id(session, robot_id)
            mission = await repo.lock_mission(session, mission_id) if mission_id else None
            if mission is not None and mission.state not in (
                MissionState.DISPATCHING,
                MissionState.DISPATCHED,
                MissionState.IN_PROGRESS,
            ):
                mission = None  # ended meanwhile (e.g. resolved by an admin)
            robot = await repo.lock_robot(session, robot_id)
            if robot is None:
                return None
            seen_before = robot.last_seen_at
            stops = await repo.stops_of(session, mission.id) if mission else []
            prev = await self._robot_view(session, robot)
            view = await self._mission_view(session, mission, stops) if mission else None
            ros_view = (
                RosView(charging=ros.charging, taps=ros.taps, asked_at=started) if ros else None
            )
            result = interpret(prev, status, at, view, self.rules, ros_view)
            await self._apply_facts(session, robot, mission, stops, result, at)
            speed = ros.speed_mps if ros else None
            moved = self._update_robot(robot, status, result, started or at, speed)
            service.set_robot_state(session, robot, result.robot_state, at, observed=True)
            self._track_recovery(session, robot, status, at, seen_before)
            self._sample(session, robot, status, at)
            if moved:
                outbox.add(session, RobotMoved(robot_id=robot.id))
            return result

    # ---------- views for interpret() ----------

    async def _robot_view(self, session: AsyncSession, robot: Robot) -> RobotView:
        charger = (
            await repo.get_destination(session, robot.charging_destination_id)
            if robot.charging_destination_id
            else None
        )
        home = (
            await repo.get_destination(session, robot.return_destination_id)
            if robot.return_destination_id
            else None
        )
        return RobotView(
            state=robot.state,
            state_since=robot.state_since,
            last_seen_at=robot.last_seen_at,
            last_index=robot.destination_index,
            last_wait_s=robot.wait_remaining_s,
            battery_pct=robot.battery_pct,
            battery_low_reported=robot.battery_low_reported,
            charger=(charger.x, charger.y) if charger else None,
            return_point=(home.x, home.y) if home else None,
            last_x=robot.x,
            last_y=robot.y,
            last_healthy_at=robot.last_healthy_at,
        )

    async def _mission_view(
        self, session: AsyncSession, mission: Mission, stops: list[MissionStop]
    ) -> MissionView:
        names = await repo.destinations_by_id(session, [s.destination_id for s in stops])
        end = names.get(stops[-1].destination_id) if stops else None
        return MissionView(
            id=mission.id,
            type=mission.type,
            state=mission.state,
            destinations=tuple(names[s.destination_id].name for s in stops),
            stops=tuple(
                StopView(
                    seq=s.seq,
                    is_return=s.is_return,
                    arrived=s.arrived_at is not None,
                    left=s.left_at is not None,
                )
                for s in stops
            ),
            claimed_at=mission.dispatch_claimed_at,
            stop_requested=mission.stop_requested_at is not None,
            end_point=(end.x, end.y) if end else None,
        )

    # ---------- applying ----------

    async def _apply_facts(
        self,
        session: AsyncSession,
        robot: Robot,
        mission: Mission | None,
        stops: list[MissionStop],
        result: Interpretation,
        at: datetime,
    ) -> None:
        by_seq = {s.seq: s for s in stops}
        parcels = await repo.parcels_by_stop(session, [s.id for s in stops]) if mission else {}

        def stop_parcels(seq: int) -> list[uuid.UUID]:
            stop = by_seq.get(seq)
            return list(parcels.get(stop.id, [])) if stop else []

        def all_parcels() -> list[uuid.UUID]:
            return [p for s in stops for p in parcels.get(s.id, [])]

        for fact in result.facts:
            match fact:
                case WentOffline():
                    outbox.add(session, RobotOffline(robot_id=robot.id))
                case Errored():
                    outbox.add(session, RobotError(robot_id=robot.id))
                case BatteryLowFact(battery_pct=pct):
                    outbox.add(session, BatteryLow(robot_id=robot.id, battery_pct=pct))
                case ChargingDone(battery_pct=pct):
                    outbox.add(session, ChargingCompleted(robot_id=robot.id, battery_pct=pct))
                case BackAtDepot():
                    recent = await repo.parcels_last_aborted_on(
                        session, robot.id, at - timedelta(days=HELD_PARCELS_DAYS)
                    )
                    held = await parcels_service.failed_among(session, recent)
                    if held:
                        outbox.add(session, ParcelsBackAtDepot(robot_id=robot.id, parcel_ids=held))
                case Confirmed() if mission is not None:
                    self._confirm(session, mission, all_parcels(), at)
                case Arrived(seq=seq) if mission is not None and seq in by_seq:
                    by_seq[seq].arrived_at = at
                    outbox.add(
                        session,
                        RobotArrivedAtStop(
                            robot_id=robot.id,
                            mission_id=mission.id,
                            stop_seq=seq,
                            parcel_ids=stop_parcels(seq),
                        ),
                    )
                case Left(seq=seq, outcome=outcome) if mission is not None and seq in by_seq:
                    by_seq[seq].left_at = at
                    by_seq[seq].outcome = outcome
                    outbox.add(
                        session,
                        RobotLeftStop(
                            robot_id=robot.id,
                            mission_id=mission.id,
                            stop_seq=seq,
                            outcome=outcome.value,
                            parcel_ids=stop_parcels(seq),
                        ),
                    )
                case Finished() if mission is not None:
                    if mission.state is MissionState.DISPATCHED:
                        service.set_mission_state(mission, MissionState.IN_PROGRESS)
                    service.set_mission_state(mission, MissionState.COMPLETED)
                    mission.finished_at = at
                    for stop in stops:
                        # The end of the route: the return point, or the destination of a
                        # parking mission (charger, or the depot for a trip home).
                        if stop.is_return or (
                            mission.type is MissionType.parking and stop is stops[-1]
                        ):
                            stop.arrived_at = stop.arrived_at or at
                    outbox.add(
                        session,
                        MissionFinished(
                            robot_id=robot.id, mission_id=mission.id, parcel_ids=all_parcels()
                        ),
                    )
                    logger.info("Mission %s completed", mission.id)
                case Aborted(reason=reason) if mission is not None:
                    service.set_mission_state(mission, MissionState.ABORTED)
                    mission.aborted_reason = reason
                    mission.finished_at = at
                    outbox.add(
                        session,
                        MissionAborted(
                            robot_id=robot.id,
                            mission_id=mission.id,
                            reason=reason.value,
                            parcel_ids=all_parcels(),
                        ),
                    )
                    logger.warning("Mission %s aborted (%s)", mission.id, reason.value)

    @staticmethod
    def _confirm(
        session: AsyncSession, mission: Mission, parcel_ids: list[uuid.UUID], at: datetime
    ) -> None:
        if mission.state is MissionState.DISPATCHING:
            # The robot runs a mission whose dispatch had no answer: it did get it.
            service.set_mission_state(mission, MissionState.DISPATCHED)
            mission.started_at = mission.started_at or at
            mission.dispatch_uncertain = False
            outbox.add(
                session,
                MissionDispatched(
                    mission_id=mission.id, robot_id=mission.robot_id, parcel_ids=parcel_ids
                ),
            )
            logger.info("Mission %s: the robot is running it (dispatch resolved)", mission.id)
        if mission.state is MissionState.DISPATCHED:
            service.set_mission_state(mission, MissionState.IN_PROGRESS)
            outbox.add(session, MissionConfirmed(mission_id=mission.id, robot_id=mission.robot_id))

    def _track_recovery(
        self,
        session: AsyncSession,
        robot: Robot,
        status: RobotStatus | None,
        at: datetime,
        seen_before: datetime | None,
    ) -> None:
        """Announce once that the robot has been online and healthy for `alert_clear_s` without
        a break, counting observed time only: going OFFLINE or ERROR, a missed or incomplete
        answer, or a gap longer than the offline threshold (e.g. a worker restart) starts over."""
        gap = (
            seen_before is not None
            and (at - seen_before).total_seconds() > self.rules.offline_after_s
        )
        if (
            robot.state in (RobotState.OFFLINE, RobotState.ERROR)
            or status is None
            or status.missing_safety_fields
            or gap
        ):
            robot.healthy_since, robot.recovery_reported = None, False
            return
        if robot.healthy_since is None:
            robot.healthy_since = at
        if not robot.recovery_reported and (
            (at - robot.healthy_since).total_seconds() >= self.alert_clear_s
        ):
            robot.recovery_reported = True
            outbox.add(
                session, RobotRecovered(robot_id=robot.id, healthy_since=robot.healthy_since)
            )

    def _update_robot(
        self,
        robot: Robot,
        status: RobotStatus | None,
        result: Interpretation,
        at: datetime,
        ros_speed: float | None = None,
    ) -> bool:
        """Store the reading (timestamped `at`); True when the live map needs a position event.
        Speed: rosbridge odom when fresh, else estimated from the last two positions."""
        robot.battery_low_reported = result.battery_low_reported
        if status is None:
            return False
        if status.healthy:
            robot.last_healthy_at = at
        if ros_speed is not None:
            robot.speed_mps = ros_speed
        elif robot.last_seen_at is not None and robot.x is not None and robot.y is not None:
            dt = (at - robot.last_seen_at).total_seconds()
            dist = math.hypot(status.x - robot.x, status.y - robot.y)
            robot.speed_mps = round(dist / dt, 2) if dt > 0 else robot.speed_mps
        robot.x, robot.y, robot.yaw = status.x, status.y, status.yaw
        robot.battery_pct = status.battery_percentage
        robot.wait_remaining_s = status.wait_remaining_time
        robot.destination_index = status.current_destination_index
        robot.health = _health(status)
        robot.charging = result.robot_state is RobotState.CHARGING
        robot.last_seen_at = at

        memory = self._memory.setdefault(robot.id, _Memory())
        now_point = (status.x, status.y, status.battery_percentage)
        changed = memory.last_moved is None or (
            math.hypot(now_point[0] - memory.last_moved[0], now_point[1] - memory.last_moved[1])
            > 0.05
            or abs(now_point[2] - memory.last_moved[2]) >= 0.5
        )
        due = (
            memory.last_moved_at is None
            or (at - memory.last_moved_at).total_seconds() >= self.position_event_s
        )
        if changed and due:
            memory.last_moved_at, memory.last_moved = at, now_point
            return True
        return False

    def _sample(
        self, session: AsyncSession, robot: Robot, status: RobotStatus | None, at: datetime
    ) -> None:
        memory = self._memory.setdefault(robot.id, _Memory())
        due = memory.last_sample_at is None or (
            (at - memory.last_sample_at).total_seconds() >= self.sample_s
        )
        if not due:
            return
        memory.last_sample_at = at
        session.add(
            RobotSample(
                robot_id=robot.id,
                ts=at,
                x=status.x if status else None,
                y=status.y if status else None,
                yaw=status.yaw if status else None,
                battery_pct=status.battery_percentage if status else None,
                speed_mps=robot.speed_mps if status else None,
                state=robot.state,
                destination_index=status.current_destination_index if status else None,
            )
        )


def _health(status: RobotStatus) -> dict[str, Any]:
    return {
        "localization_ok": status.localization_is_fine and status.localization_received,
        "navigation_ok": status.navigation_is_fine and status.odom_received,
        "configuration_ok": status.configuration_is_fine,
        "network_ok": status.network_is_fine,
        "cameras_ok": status.cameras_are_fine,
        "cloud_ok": status.cloud_is_fine,
        "error_message": sanitize_robot_text(status.error_message),
    }
