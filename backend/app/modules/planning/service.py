"""Planning runs (skill planner-integration): triggers → snapshot → planner → validation → apply.

One run at a time (the orchestrator in the single worker). Every mission the planner proposes is
checked against the contract and by `validate_mission()` on the robot's *fresh* status; a
rejected mission is stored on the run with its problems and its parcels stay AT_DEPOT. Accepted
missions are created with `fleet.plan_mission` (PLANNED, parcels ASSIGNED, `MissionPlanned`), and
the existing dispatch path sends them: planning never calls `execute_mission` itself. Applying
re-checks that robots are still idle and parcels still at the depot; stale parts are dropped.
"""

import asyncio
import json
import logging
import math
import time
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.planner.base import PlannerClient, PlannerError
from app.adapters.planner.schemas import (
    CONTRACT_VERSION,
    BuildingIn,
    DepotIn,
    EnergyIn,
    LimitsIn,
    MissionOut,
    ParcelIn,
    PlanRequest,
    PlanResponse,
    RobotIn,
    TimeWindowIn,
)
from app.adapters.robots.base import Destination, RobotError, RobotGateway, RobotStatus
from app.core import outbox
from app.core.clock import clock
from app.core.config import Settings
from app.core.errors import AppError
from app.core.events import SessionFactory
from app.modules.customers import service as customers_service
from app.modules.energy import service as energy_service
from app.modules.fleet import repository as fleet_repo
from app.modules.fleet import service as fleet_service
from app.modules.fleet.models import Robot, RobotDestination
from app.modules.fleet.schemas import MissionType, RobotState, Shelf
from app.modules.notifications import service as notifications_service
from app.modules.notifications.schemas import AlertCode
from app.modules.parcels import service as parcels_service
from app.modules.planning.events import PlanningRunUpdated
from app.modules.planning.models import PlanningRun, PlanningTriggerRow
from app.modules.planning.schemas import PlanningRunStatus, PlanningTrigger
from app.modules.planning.validation import (
    MAX_SHELF_KG,
    Limits,
    MissionPlan,
    ParcelFacts,
    Problem,
    RobotFacts,
    StopFacts,
    validate_mission,
)

logger = logging.getLogger("app.planning")


def locked_deliveries_allowed(settings: Settings) -> bool:
    """TODO(B1): how a real TR4 takes the door code is unknown (field name, keypad format). A
    guessed TACTILE_ACCESS_CODE_FIELD that the robot ignores would send it off with a code the
    customer cannot use, so locked parcels are planned on fake robots only until B1 is answered;
    on real robots they wait AT_DEPOT (listed as unassigned on every run)."""
    return settings.robot_mode == "fake"


PLANNING_DISABLED = "planning disabled (PLANNING_ENABLED): planned only, nothing created"


# ---------- triggers ----------


async def add_trigger(
    session: AsyncSession,
    kind: PlanningTrigger,
    *,
    dry_run: bool = False,
    reason: str | None = None,
) -> bool:
    """Queue a reason to plan; True if it joins triggers already waiting (coalesced)."""
    waiting = await pending_triggers(session)
    session.add(
        PlanningTriggerRow(kind=kind, dry_run=dry_run, reason=reason, created_at=clock.now())
    )
    return waiting > 0


async def pending_triggers(session: AsyncSession) -> int:
    count = await session.scalar(
        select(func.count())
        .select_from(PlanningTriggerRow)
        .where(PlanningTriggerRow.run_id.is_(None))
    )
    return int(count or 0)


# ---------- the run ----------


@dataclass
class _RobotSnap:
    robot: Robot
    status: RobotStatus | None
    state: str | None  # planner state, None = not offered to the planner
    return_point: RobotDestination | None
    charger: RobotDestination | None


@dataclass
class _Snapshot:
    request: PlanRequest
    robots: dict[str, _RobotSnap]
    buildings: dict[str, customers_service.PlanningBuilding]
    destinations: dict[uuid.UUID, RobotDestination]
    parcels: dict[str, parcels_service.PlannableParcel]
    waiting: list[str]  # every plannable parcel, offered to the planner or not

    def request_building(self, parcel_id: str) -> str | None:
        return next((p.building for p in self.request.parcels if p.id == parcel_id), None)


@dataclass
class _Outcome:
    accepted: list[tuple[_RobotSnap, MissionOut]] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    proposed: int = 0


async def run_planning(
    sessions: SessionFactory,
    planner: PlannerClient,
    gateway: RobotGateway,
    settings: Settings,
) -> uuid.UUID | None:
    """Consume every pending trigger into one run. Returns the run id (None: nothing pending)."""
    run_id = await _claim(sessions, planner.name, settings.planning_active)
    if run_id is None:
        return None
    started = time.monotonic()
    try:
        await _execute(sessions, planner, gateway, settings, run_id, started)
    except Exception as exc:
        logger.error("Planning run %s failed: %s", run_id, type(exc).__name__)
        logger.debug("Planning traceback", exc_info=True)
        await _finish(
            sessions,
            run_id,
            started,
            status=PlanningRunStatus.FAILED,
            error=f"internal error ({type(exc).__name__})",
            alert=AlertCode.planner_failed,
        )
    return run_id


async def _claim(
    sessions: SessionFactory, planner_name: str, planning_active: bool
) -> uuid.UUID | None:
    """Real triggers are consumed first, all together; dry-run triggers get their own run, so a
    dry run never becomes a real one. With planning switched off every run is a dry run."""
    async with sessions() as session, session.begin():
        pending = list(
            await session.scalars(
                select(PlanningTriggerRow)
                .where(PlanningTriggerRow.run_id.is_(None))
                .order_by(PlanningTriggerRow.id)
                .with_for_update(skip_locked=True)
            )
        )
        real = [t for t in pending if not t.dry_run]
        triggers = real or pending
        if not triggers:
            return None
        run = PlanningRun(
            id=uuid.uuid4(),
            status=PlanningRunStatus.RUNNING,
            trigger_event=triggers[0].kind,
            coalesced_triggers=len(triggers),
            dry_run=not real or not planning_active,
            planner=planner_name,
            started_at=clock.now(),
            request={},
            validation_errors=[],
            mission_ids=[],
            unassigned_parcel_ids=[],
            error=None if planning_active or not real else PLANNING_DISABLED,
        )
        session.add(run)
        await session.flush()
        for t in triggers:
            t.run_id = run.id
        outbox.add(session, PlanningRunUpdated(run_id=run.id))
        return run.id


async def _execute(
    sessions: SessionFactory,
    planner: PlannerClient,
    gateway: RobotGateway,
    settings: Settings,
    run_id: uuid.UUID,
    started: float,
) -> None:
    snap = await _snapshot(sessions, gateway, settings, run_id)
    request_json = snap.request.model_dump(mode="json")
    if not any(r.state == "idle" for r in snap.robots.values()):
        # Nobody to plan deliveries for; a robot charged at its charger may still go home.
        home_ids, home_problems = await _home_trips(sessions, snap, set(), settings, run_id)
        await _finish(
            sessions,
            run_id,
            started,
            status=PlanningRunStatus.SUCCEEDED if home_ids else PlanningRunStatus.SKIPPED,
            request=request_json,
            problems=home_problems,
            mission_ids=home_ids,
            missions_planned=len(home_ids),
            unassigned=list(snap.parcels),
        )
        return
    try:
        response = await asyncio.wait_for(
            planner.plan(snap.request), timeout=settings.planner_timeout_s
        )
    except Exception as exc:  # planner error or timeout: nothing changes, never retried here
        if isinstance(exc, TimeoutError):
            reason = "timed out"
        elif isinstance(exc, PlannerError):
            reason = f"failed: {exc}"  # fixed texts (http_client.py), never the planner's answer
        else:
            reason = f"error ({type(exc).__name__})"
        logger.warning("Planner %s: %s", planner.name, reason)
        await _finish(
            sessions,
            run_id,
            started,
            status=PlanningRunStatus.FAILED,
            request=request_json,
            error=f"planner {reason}",
            alert=AlertCode.planner_failed,
        )
        return

    outcome = _check(snap, response, settings)
    run = await _load_run(sessions, run_id)
    note = run.error  # e.g. planning disabled
    created: list[uuid.UUID] = []
    assigned: set[str] = set()
    charging = [c for c in response.charging if c.action == "start" and c.robot_id in snap.robots]
    if not run.dry_run:
        created, assigned, stale = await _apply(sessions, snap, outcome, run_id)
        outcome.problems += stale
        if settings.planning_auto_charge:
            busy = {rs.robot.id for rs, _ in outcome.accepted}
            charge_ids, charge_problems = await _send_to_charge(
                sessions,
                snap,
                [c for c in charging if uuid.UUID(c.robot_id) not in busy],
                settings,
                run_id,
            )
            created += charge_ids
            outcome.problems += charge_problems
        busy = {rs.robot.id for rs, _ in outcome.accepted}
        home_ids, home_problems = await _home_trips(sessions, snap, busy, settings, run_id)
        created += home_ids
        outcome.problems += home_problems
    else:
        assigned = {p for _, m in outcome.accepted for s in m.stops for p in s.parcel_ids}

    if outcome.proposed == 0 and not charging and not created:
        status = PlanningRunStatus.SKIPPED
    elif outcome.proposed and not outcome.accepted and not charging and not created:
        status = PlanningRunStatus.REJECTED
    else:
        status = PlanningRunStatus.SUCCEEDED
    await _finish(
        sessions,
        run_id,
        started,
        status=status,
        request=request_json,
        response=_stored_response(response),
        problems=outcome.problems,
        mission_ids=created,
        missions_planned=len(created) if not run.dry_run else len(outcome.accepted),
        parcels_assigned=len(assigned),
        charging_decisions=len(charging),
        unassigned=[p for p in snap.waiting if p not in assigned],
        error=note,
        alert=AlertCode.plan_rejected if outcome.problems else None,
    )


MAX_STORED_META_BYTES = 16 * 1024
MAX_STORED_RESPONSE_BYTES = 256 * 1024


def _stored_response(response: PlanResponse) -> dict[str, Any]:
    """What the run keeps of the planner's answer: all of it when small, a summary when not (a
    chatty planner would otherwise add megabytes per run, every rescan)."""
    data = response.model_dump(mode="json")
    meta_size = len(json.dumps(data.get("meta", {})))
    if meta_size > MAX_STORED_META_BYTES:
        data["meta"] = {"truncated": True, "bytes": meta_size}
    size = len(json.dumps(data))
    if size > MAX_STORED_RESPONSE_BYTES:
        return {
            "contract_version": response.contract_version[:10],
            "truncated": True,
            "bytes": size,
            "missions": len(response.missions),
            "charging": len(response.charging),
            "unassigned_parcel_ids": len(response.unassigned_parcel_ids),
        }
    return data


async def _load_run(sessions: SessionFactory, run_id: uuid.UUID) -> PlanningRun:
    async with sessions() as session:
        run = await session.get(PlanningRun, run_id)
        assert run is not None
        return run


# ---------- snapshot → request ----------


async def _snapshot(
    sessions: SessionFactory, gateway: RobotGateway, settings: Settings, run_id: uuid.UUID
) -> _Snapshot:
    now = clock.now()
    async with sessions() as session:
        robots = [
            r
            for r in await fleet_repo.list_robots(session)
            if r.state not in (RobotState.OFFLINE, RobotState.ERROR)
        ]
        refs = {r.id: await fleet_service.robot_ref(session, r) for r in robots}
        active = {r.id: await fleet_repo.open_mission_id(session, r.id) for r in robots}
        buildings = {str(b.id): b for b in await customers_service.planning_buildings(session)}
        destinations = await fleet_repo.destinations_by_id(
            session,
            [
                *(b.destination_id for b in buildings.values()),
                *(
                    d
                    for r in robots
                    for d in (r.return_destination_id, r.charging_destination_id)
                    if d
                ),
            ],
        )
        parcels = await parcels_service.plannable(session, settings.parcel_retry_limit)
        homes = await customers_service.buildings_of_customers(
            session, sorted({p.customer_id for p in parcels})
        )
        day = now.astimezone(ZoneInfo(settings.app_timezone)).date()
        windows = await customers_service.windows_on(session, sorted(homes), day)
        energy = await energy_service.level_at(session, now)  # L(t) from the EnergyProvider
        trigger_kinds = list(
            await session.scalars(
                select(PlanningTriggerRow.kind)
                .where(PlanningTriggerRow.run_id == run_id)
                .order_by(PlanningTriggerRow.id)
            )
        )

    # Fresh, read-only status for robots that might get work (outside any transaction).
    async def read(robot: Robot) -> RobotStatus | None:
        if robot.state not in (RobotState.IDLE, RobotState.CHARGING) or active[robot.id]:
            return None
        try:
            return await gateway.get_status(refs[robot.id])
        except RobotError:
            return None

    statuses = await asyncio.gather(*(read(r) for r in robots))
    snaps: dict[str, _RobotSnap] = {}
    for robot, status in zip(robots, statuses, strict=True):
        home = (
            destinations.get(robot.return_destination_id) if robot.return_destination_id else None
        )
        charger = (
            destinations.get(robot.charging_destination_id)
            if robot.charging_destination_id
            else None
        )
        snaps[str(robot.id)] = _RobotSnap(
            robot=robot,
            status=status,
            state=_planner_state(robot, status, home, active[robot.id], settings, now),
            return_point=home,
            charger=charger,
        )

    usable = {
        str(p.id): p
        for p in parcels
        if (locked_deliveries_allowed(settings) or not p.requires_locked)
        and str(homes.get(p.customer_id)) in buildings
        and not destinations[buildings[str(homes[p.customer_id])].destination_id].stale
    }
    depot = next((s.return_point for s in snaps.values() if s.return_point), None)
    request = PlanRequest(
        planning_time=now,
        triggers=[k.value for k in trigger_kinds],
        energy=EnergyIn(level=energy.level, e_min_pct=energy.e_min_pct, e_max_pct=energy.e_max_pct),
        limits=LimitsIn(
            parcels_per_shelf=settings.parcels_per_shelf,
            route_factor=settings.validation_route_factor,
            stop_wait_s=settings.validation_stop_wait_s,
            battery_reserve_pct=settings.validation_battery_reserve_pct,
        ),
        depot=DepotIn(
            destination=depot.name if depot else "DEPOT",
            x=depot.x if depot else 0.0,
            y=depot.y if depot else 0.0,
        ),
        robots=[
            r for r in (_robot_in_or_none(s, settings) for s in snaps.values()) if r is not None
        ],
        parcels=[
            ParcelIn(
                id=pid,
                customer_id=str(p.customer_id),
                building=str(homes[p.customer_id]),
                requires_locked=p.requires_locked,
                weight_kg=p.weight_kg,
                arrived_at=p.arrived_at,
                time_windows=[
                    TimeWindowIn(start=a.astimezone(UTC), end=b.astimezone(UTC))
                    for a, b in windows.get(p.customer_id, [])
                ],
            )
            for pid, p in usable.items()
        ],
        buildings=[
            BuildingIn(
                id=bid,
                name=b.name,
                destination=destinations[b.destination_id].name,
                x=destinations[b.destination_id].x,
                y=destinations[b.destination_id].y,
                allowed_models=sorted(m for m in b.allowed_models if m in ("TR3", "TR4")),
            )
            for bid, b in buildings.items()
            if not destinations[b.destination_id].stale
        ],
    )
    return _Snapshot(request, snaps, buildings, destinations, usable, [str(p.id) for p in parcels])


def _planner_state(
    robot: Robot,
    status: RobotStatus | None,
    home: RobotDestination | None,
    active_mission: uuid.UUID | None,
    settings: Settings,
    now: datetime,
) -> str | None:
    """`idle` only when the robot could take a mission right now: not on hold, no mission of
    ours (planned or running), IDLE for the settling time, a complete healthy status, nothing
    running, standing at its depot (parcels are loaded there)."""
    if robot.on_hold:
        return None
    if robot.state in (RobotState.DELIVERING, RobotState.RETURNING, RobotState.GOING_TO_CHARGE):
        return "delivering"
    if active_mission is not None:
        return "delivering"
    if status is None:
        return None  # no fresh answer: not offered
    if robot.state is RobotState.CHARGING:
        return "charging"
    settled = robot.state_since is None or (
        now - robot.state_since >= timedelta(seconds=settings.planning_idle_settle_seconds)
    )
    ready = (
        settled
        and not status.missing_safety_fields
        and status.healthy
        and not status.mission_in_progress
        and home is not None
        and math.hypot(status.x - home.x, status.y - home.y) <= settings.telemetry_return_radius_m
    )
    # Idle but elsewhere (e.g. still at its charger): not offered for deliveries (P5 sends it
    # back); reported as charging so the planner does not plan for it.
    return "idle" if ready else "charging"


def _robot_in_or_none(s: _RobotSnap, settings: Settings) -> RobotIn | None:
    """One robot with odd values (e.g. battery over 100 %) is left out, not the whole run."""
    if s.state is None or s.return_point is None:
        return None
    try:
        return _robot_in(s, settings)
    except ValidationError:
        logger.warning("Robot %s left out of planning: unusable values", s.robot.name)
        s.state = None
        return None


def _robot_in(s: _RobotSnap, settings: Settings) -> RobotIn:
    r, status = s.robot, s.status
    open_shelves = (
        r.open_shelves
        if r.model.value == "TR3"
        else (
            min(1, r.open_shelves) if settings.tr4_open_shelf_enabled else 0  # TODO(B4)
        )
    )
    assert s.return_point is not None
    return RobotIn(
        id=str(r.id),
        name=r.name,
        model=r.model.value,
        state=s.state,
        battery_pct=status.battery_percentage if status else (r.battery_pct or 0.0),
        battery_capacity_wh=r.battery_capacity_wh,
        open_shelves=min(3, open_shelves),
        locked_compartments=r.locked_compartments,
        max_shelf_kg=MAX_SHELF_KG[r.model.value],
        speed_mps=settings.validation_speed_mps,
        consumption_moving_wh_min=settings.validation_drain_moving_wh_per_min,
        consumption_waiting_wh_min=settings.validation_drain_waiting_wh_per_min,
        charging_power_w=settings.planning_charging_power_w,
        return_destination=s.return_point.name,
        x=status.x if status else (r.x or 0.0),
        y=status.y if status else (r.y or 0.0),
    )


# ---------- checking the plan ----------


def _check(snap: _Snapshot, response: PlanResponse, settings: Settings) -> _Outcome:
    out = _Outcome(proposed=len(response.missions))
    if response.contract_version != CONTRACT_VERSION:
        out.problems.append(f"planner: contract_version {response.contract_version[:10]!r}")
        return out
    limits = Limits.from_settings(settings)
    used_robots: set[str] = set()
    used_parcels: set[str] = set()
    for mission in response.missions:
        rs = snap.robots.get(mission.robot_id)
        label = rs.robot.name if rs else "unknown robot"
        problems = _contract_problems(snap, mission, used_robots, used_parcels)
        if not problems and rs is not None:
            plan, facts = _mission_plan(snap, rs, mission)
            problems = [_describe(p) for p in validate_mission(facts, rs.status, plan, limits)]
        if problems:
            out.problems += [f"{label}: {p}" for p in problems]
            continue
        assert rs is not None
        used_robots.add(mission.robot_id)
        used_parcels.update(p for s in mission.stops for p in s.parcel_ids)
        out.accepted.append((rs, mission))
    return out


def _contract_problems(
    snap: _Snapshot, mission: MissionOut, used_robots: set[str], used_parcels: set[str]
) -> list[str]:
    rs = snap.robots.get(mission.robot_id)
    if rs is None or rs.state != "idle":
        return ["planner_robot_not_idle"]
    if len(mission.stops) > 4:  # 3 stops + the return point (manual)
        return ["planner_too_many_stops"]
    mine = [p for s in mission.stops for p in s.parcel_ids]
    if len(mine) != len(set(mine)):
        return ["planner_parcel_twice"]
    if mission.robot_id in used_robots:
        return ["planner_robot_used_twice"]
    if not mission.stops or not mission.stops[-1].is_return:
        return ["planner_no_return_stop"]
    problems = []
    if any(s.is_return for s in mission.stops[:-1]):
        problems.append("planner_return_not_last")
    if rs.return_point is None or mission.stops[-1].building != rs.return_point.name:
        problems.append("planner_wrong_return_point")
    if mission.stops[-1].parcel_ids:
        problems.append("planner_parcels_on_return_stop")
    for s in mission.stops[:-1]:
        if s.building not in snap.buildings:
            problems.append("planner_unknown_building")
        if not s.parcel_ids:
            problems.append("planner_empty_stop")
        for p in s.parcel_ids:
            if p not in snap.parcels:
                problems.append("planner_unknown_parcel")
            elif p in used_parcels:
                problems.append("planner_parcel_twice")
            elif snap.request_building(p) != s.building:
                problems.append("planner_parcel_wrong_building")
    return sorted(set(problems))


def _mission_plan(
    snap: _Snapshot, rs: _RobotSnap, mission: MissionOut
) -> tuple[MissionPlan, RobotFacts]:
    stops: list[StopFacts] = []
    for s in mission.stops[:-1]:
        b = snap.buildings[s.building]
        d = snap.destinations[b.destination_id]
        stops.append(
            StopFacts(
                destination=Destination(x=d.x, y=d.y, yaw=d.yaw, name=d.name),
                shelf=Shelf(s.shelf) if s.shelf else None,
                allowed_models=b.allowed_models,
                stale=d.stale,
                parcels=[
                    ParcelFacts(
                        id=p,
                        customer_id=str(snap.parcels[p].customer_id),
                        requires_locked=snap.parcels[p].requires_locked,
                        weight_kg=snap.parcels[p].weight_kg,
                    )
                    for p in s.parcel_ids
                ],
            )
        )
    home = rs.return_point
    assert home is not None
    stops.append(
        StopFacts(
            destination=Destination(x=home.x, y=home.y, yaw=home.yaw, name=home.name),
            shelf=None,
            is_return=True,
            stale=home.stale,
        )
    )
    facts = _robot_facts(rs)
    # A locked stop gets its TR4 door code when the mission is stored (fleet.plan_mission, D13);
    # dispatch re-validates against the stored code before anything reaches the robot.
    locked = any(s.shelf is Shelf.locked for s in stops)
    return MissionPlan("delivery", stops, loop_mission=False, has_access_code=locked), facts


def _describe(p: Problem) -> str:
    return f"{p.code} (stop {p.stop_seq})" if p.stop_seq else p.code


# ---------- applying ----------


async def _apply(
    sessions: SessionFactory, snap: _Snapshot, outcome: _Outcome, run_id: uuid.UUID
) -> tuple[list[uuid.UUID], set[str], list[str]]:
    created: list[uuid.UUID] = []
    assigned: set[str] = set()
    stale: list[str] = []
    async with sessions() as session, session.begin():
        for rs, mission in outcome.accepted:
            robot = await fleet_repo.lock_robot(session, rs.robot.id)
            if (
                robot is None
                or robot.state is not RobotState.IDLE
                or robot.on_hold
                or await fleet_repo.open_mission_id(session, robot.id) is not None
            ):
                stale.append(f"{rs.robot.name}: stale_robot_busy")
                continue
            stops = [
                fleet_service.PlannedStop(
                    destination_id=snap.buildings[s.building].destination_id,
                    shelf=Shelf(s.shelf) if s.shelf else None,
                    parcel_ids=[uuid.UUID(p) for p in s.parcel_ids],
                )
                for s in mission.stops[:-1]
            ]
            try:
                async with session.begin_nested():
                    created_mission = await fleet_service.plan_mission(
                        session, robot, MissionType.delivery, stops, planning_run_id=run_id
                    )
            except (AppError, IntegrityError):
                # A parcel left the depot list since the snapshot (e.g. a courier fix), or the
                # robot got another open mission meanwhile (unique index).
                stale.append(f"{rs.robot.name}: stale_parcels_or_robot")
                continue
            created.append(created_mission.id)
            assigned.update(p for s in mission.stops for p in s.parcel_ids)
    for problem in stale:
        logger.info("Planning run %s dropped a stale part: %s", run_id, problem)
    return created, assigned, stale


async def _send_to_charge(
    sessions: SessionFactory,
    snap: _Snapshot,
    decisions: Sequence[Any],
    settings: Settings,
    run_id: uuid.UUID,
) -> tuple[list[uuid.UUID], list[str]]:
    """PLANNING_AUTO_CHARGE: a parking mission to the robot's charger, validated like any other
    (B3 gate: refused on real robots until confirmed). Dispatch validates it again."""
    created: list[uuid.UUID] = []
    problems: list[str] = []
    limits = Limits.from_settings(settings)
    async with sessions() as session, session.begin():
        for decision in decisions:
            rs = snap.robots[decision.robot_id]
            if rs.charger is None or rs.state != "idle":
                continue
            c = rs.charger
            plan = MissionPlan(
                "parking",
                [StopFacts(Destination(x=c.x, y=c.y, yaw=c.yaw, name=c.name), None, stale=c.stale)],
            )
            refused = validate_mission(_robot_facts(rs), rs.status, plan, limits)
            if refused:
                problems += [f"{rs.robot.name} (charge): {_describe(p)}" for p in refused]
                continue
            robot = await fleet_repo.lock_robot(session, rs.robot.id)
            if (
                robot is None
                or robot.state is not RobotState.IDLE
                or robot.on_hold
                or await fleet_repo.open_mission_id(session, robot.id)
            ):
                problems.append(f"{rs.robot.name} (charge): stale_robot_busy")
                continue
            try:
                async with session.begin_nested():
                    mission = await fleet_service.plan_mission(
                        session,
                        robot,
                        MissionType.parking,
                        [fleet_service.PlannedStop(c.id, None, [])],
                        planning_run_id=run_id,
                    )
            except IntegrityError:  # another open mission appeared (unique index)
                problems.append(f"{rs.robot.name} (charge): stale_robot_busy")
                continue
            created.append(mission.id)
    return created, problems


# Charged "enough" to leave the charger: e_max(L) of the paper's Table I, minus this margin
# (a real battery may stop a little short of its target).
HOME_MARGIN_PCT = 2.0


def charged_at_charger(rs: _RobotSnap, e_max_pct: float, settings: Settings) -> bool:
    """IDLE (no longer charging) at its own charger with at least e_max(L): time to go home.
    Below that it stays docked, so a robot that just arrived is never sent away uncharged."""
    status, charger, home = rs.status, rs.charger, rs.return_point
    if status is None or charger is None or home is None:
        return False
    if rs.robot.state is not RobotState.IDLE or rs.robot.on_hold:
        return False
    if not status.healthy or status.mission_in_progress or status.missing_safety_fields:
        return False
    at_charger = (
        math.hypot(status.x - charger.x, status.y - charger.y)
        <= settings.telemetry_charger_radius_m
    )
    at_home = math.hypot(status.x - home.x, status.y - home.y) <= settings.telemetry_return_radius_m
    target = min(e_max_pct, settings.telemetry_charge_done_pct) - HOME_MARGIN_PCT
    return at_charger and not at_home and status.battery_percentage >= target


async def _home_trips(
    sessions: SessionFactory,
    snap: _Snapshot,
    busy: set[uuid.UUID],
    settings: Settings,
    run_id: uuid.UUID,
) -> tuple[list[uuid.UUID], list[str]]:
    """Only in a real run (never a dry run) and only where parking trips are allowed (B3)."""
    if not Limits.from_settings(settings).charge_via_parking:
        return [], []
    if not any(
        charged_at_charger(rs, snap.request.energy.e_max_pct, settings)
        for rs in snap.robots.values()
    ):
        return [], []
    if (await _load_run(sessions, run_id)).dry_run:
        return [], []
    return await _send_home(sessions, snap, busy, settings, run_id)


async def _send_home(
    sessions: SessionFactory,
    snap: _Snapshot,
    busy: set[uuid.UUID],
    settings: Settings,
    run_id: uuid.UUID,
) -> tuple[list[uuid.UUID], list[str]]:
    """A robot charged at its charger goes back to its return point (a parking mission,
    validated like any other; B3 gate as for charging), so it can take deliveries again."""
    created: list[uuid.UUID] = []
    problems: list[str] = []
    limits = Limits.from_settings(settings)
    e_max = snap.request.energy.e_max_pct
    async with sessions() as session, session.begin():
        for rs in snap.robots.values():
            if rs.robot.id in busy or not charged_at_charger(rs, e_max, settings):
                continue
            home = rs.return_point
            assert home is not None
            plan = MissionPlan(
                "parking",
                [
                    StopFacts(
                        Destination(x=home.x, y=home.y, yaw=home.yaw, name=home.name),
                        None,
                        stale=home.stale,
                    )
                ],
            )
            refused = validate_mission(_robot_facts(rs), rs.status, plan, limits)
            if refused:
                problems += [f"{rs.robot.name} (home): {_describe(p)}" for p in refused]
                continue
            robot = await fleet_repo.lock_robot(session, rs.robot.id)
            if (
                robot is None
                or robot.state is not RobotState.IDLE
                or robot.on_hold
                or await fleet_repo.open_mission_id(session, robot.id)
            ):
                problems.append(f"{rs.robot.name} (home): stale_robot_busy")
                continue
            try:
                async with session.begin_nested():
                    mission = await fleet_service.plan_mission(
                        session,
                        robot,
                        MissionType.parking,
                        [fleet_service.PlannedStop(home.id, None, [])],
                        planning_run_id=run_id,
                    )
            except IntegrityError:  # another open mission appeared (unique index)
                problems.append(f"{rs.robot.name} (home): stale_robot_busy")
                continue
            created.append(mission.id)
            logger.info("Planning run %s sends %s home from its charger", run_id, robot.name)
    return created, problems


def _robot_facts(rs: _RobotSnap) -> RobotFacts:
    robot, home = rs.robot, rs.return_point
    return RobotFacts(
        name=robot.name,
        model=robot.model.value,
        state=robot.state,
        open_shelves=robot.open_shelves,
        locked_compartments=robot.locked_compartments,
        battery_capacity_wh=robot.battery_capacity_wh,
        return_destination=home.name if home else None,
        charging_destination=rs.charger.name if rs.charger else None,
        return_point=(home.x, home.y) if home else None,
        on_hold=robot.on_hold,
    )


# ---------- finishing ----------


async def _finish(
    sessions: SessionFactory,
    run_id: uuid.UUID,
    started: float,
    *,
    status: PlanningRunStatus,
    request: dict[str, Any] | None = None,
    response: dict[str, Any] | None = None,
    problems: Sequence[str] = (),
    mission_ids: Sequence[uuid.UUID] = (),
    missions_planned: int = 0,
    parcels_assigned: int = 0,
    charging_decisions: int = 0,
    unassigned: Sequence[str] = (),
    error: str | None = None,
    alert: AlertCode | None = None,
) -> None:
    async with sessions() as session, session.begin():
        run = await session.get(PlanningRun, run_id, with_for_update=True)
        assert run is not None
        run.status = status
        run.finished_at = clock.now()
        run.duration_ms = int((time.monotonic() - started) * 1000)
        if request is not None:
            run.request = request
        run.response = response
        run.validation_errors = list(problems)
        run.mission_ids = list(mission_ids)
        run.missions_planned = missions_planned
        run.parcels_assigned = parcels_assigned
        run.charging_decisions = charging_decisions
        run.unassigned_parcel_ids = [uuid.UUID(p) for p in unassigned]
        run.error = error
        outbox.add(session, PlanningRunUpdated(run_id=run_id))
        if alert is not None and await _news(session, run):
            await notifications_service.raise_alert(session, alert)
    logger.info(
        "Planning run %s: %s, %d mission(s), %d problem(s)",
        run_id,
        status.value,
        missions_planned,
        len(problems),
    )


async def _news(session: AsyncSession, run: PlanningRun) -> bool:
    """Alert once per situation: not when the previous run ended the same way (same status,
    same problems, same error), as happens when every trigger re-plans the same refusal."""
    previous = await session.scalar(
        select(PlanningRun)
        .where(PlanningRun.id != run.id, PlanningRun.status != PlanningRunStatus.RUNNING)
        .order_by(PlanningRun.started_at.desc(), PlanningRun.id.desc())
        .limit(1)
    )
    if previous is None:
        return True
    return (previous.status, sorted(previous.validation_errors or []), previous.error) != (
        run.status,
        sorted(run.validation_errors or []),
        run.error,
    )


async def recover_interrupted(sessions: SessionFactory) -> int:
    """Runs left RUNNING by a crash: FAILED, and their reason queued again."""
    async with sessions() as session, session.begin():
        runs = list(
            await session.scalars(
                select(PlanningRun).where(PlanningRun.status == PlanningRunStatus.RUNNING)
            )
        )
        for run in runs:
            run.status = PlanningRunStatus.FAILED
            run.finished_at = clock.now()
            run.error = "interrupted (worker restart)"
            session.add(
                PlanningTriggerRow(
                    kind=run.trigger_event, dry_run=run.dry_run, created_at=clock.now()
                )
            )
            outbox.add(session, PlanningRunUpdated(run_id=run.id))
        return len(runs)


async def parcels_waiting(session: AsyncSession, settings: Settings) -> bool:
    return bool(await parcels_service.plannable(session, settings.parcel_retry_limit))


async def next_energy_change(session: AsyncSession) -> datetime:
    """When L(t) may change next (a slot boundary of the EMS schedule)."""
    return await energy_service.next_level_change(session, clock.now())


def rescan_due(last: datetime | None, settings: Settings) -> bool:
    return last is None or clock.now() - last >= timedelta(minutes=settings.planning_rescan_minutes)


async def next_settled_at(session: AsyncSession, settings: Settings) -> datetime | None:
    """When the next robot that is idle but still settling becomes eligible for planning (the
    trigger that made it idle has been consumed by then, so the orchestrator must wake itself)."""
    settle = timedelta(seconds=settings.planning_idle_settle_seconds)
    soonest: datetime | None = None
    for robot in await fleet_repo.list_robots(session):
        if robot.state is not RobotState.IDLE or robot.on_hold or robot.state_since is None:
            continue
        ready_at = robot.state_since + settle
        if ready_at > clock.now() and (soonest is None or ready_at < soonest):
            soonest = ready_at
    return soonest
