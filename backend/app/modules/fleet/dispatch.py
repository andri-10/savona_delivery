"""Sending a planned mission to its robot: the only code path that calls `execute_mission`.

    1. status    read the robot's live status (read-only, may be retried by the adapter)
    2. claim     own committed transaction: lock the mission, still PLANNED? validate it
                 (planning/validation.py) → refused: ABORTED (validation_failed), never sent;
                 accepted: PLANNED → DISPATCHING. The partial unique index "one active mission
                 per robot" makes a second claim for the robot fail even with two workers.
    3. send      `execute_mission` exactly once, outside the claim/record transactions (the
                 worker's HandlerRun transaction stays open meanwhile; it holds no row the
                 dispatch needs)
       (a `parking` mission to the robot's charger goes through `RobotGateway.go_charge`, B3)
    4. record    own committed transaction:
                 2xx                          → DISPATCHED, robot DELIVERING / GOING_TO_CHARGE /
                                                 RETURNING (parking back to its return point)
                 4xx, or not sent at all      → ABORTED (dispatch_failed)
                 no answer / 5xx / any other  → stays DISPATCHING with `dispatch_uncertain`:
                                                 the robot may be driving; never resent

A crash between 2 and 4 also leaves the mission in DISPATCHING; the redelivered `MissionPlanned`
then flags it uncertain and alerts. Whatever happens, a mission that left PLANNED is never sent
again by this code. Telemetry (P3B) or an admin resolves DISPATCHING missions.
"""

import logging
import uuid
from dataclasses import dataclass, field
from typing import Literal

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.robots.base import (
    Destination,
    MissionInvalid,
    RobotError,
    RobotGateway,
    RobotRejected,
    RobotStatus,
    RobotUnavailable,
)
from app.core import outbox
from app.core.clock import clock
from app.core.config import get_settings
from app.core.events import SessionFactory
from app.modules.customers import service as customers_service
from app.modules.fleet import access_codes, service
from app.modules.fleet import repository as repo
from app.modules.fleet.events import MissionDispatched, MissionDispatchFailed, MissionRejected
from app.modules.fleet.models import Mission, Robot
from app.modules.fleet.schemas import AbortReason, MissionState, MissionType, RobotState
from app.modules.parcels import service as parcels_service
from app.modules.parcels.schemas import ParcelState
from app.modules.planning.validation import (
    Limits,
    MissionPlan,
    ParcelFacts,
    Problem,
    RobotFacts,
    StopFacts,
    payload_destinations,
    validate_mission,
)

logger = logging.getLogger("app.fleet.dispatch")

LOADABLE = frozenset({ParcelState.AT_DEPOT, ParcelState.ASSIGNED})

Outcome = Literal["dispatched", "rejected", "failed", "uncertain", "skipped", "awaiting_loading"]


@dataclass(frozen=True)
class DispatchResult:
    outcome: Outcome
    problems: tuple[Problem, ...] = ()


async def dispatch_mission(
    sessions: SessionFactory,
    gateway: RobotGateway,
    mission_id: uuid.UUID,
    limits: Limits,
    *,
    require_loaded: bool = False,
) -> DispatchResult:
    """`require_loaded` (B10): a delivery waits for the depot staff's "loaded" confirmation
    (`MissionLoaded` dispatches it then)."""
    # 1. live status (read-only)
    async with sessions() as session:
        mission = await repo.get_mission(session, mission_id)
        state = mission.state if mission is not None else None
        robot = await repo.get_robot(session, mission.robot_id) if mission is not None else None
        ref = await service.robot_ref(session, robot) if robot is not None else None
    if state is MissionState.DISPATCHING:
        await _flag_stranded_claim(sessions, mission_id)
        return DispatchResult("skipped")
    if state is not MissionState.PLANNED or ref is None:
        return DispatchResult("skipped")
    if require_loaded and mission is not None and _awaits_loading(mission):
        return DispatchResult("awaiting_loading")
    status: RobotStatus | None
    try:
        status = await gateway.get_status(ref)
    except RobotError:
        status = None  # validation reports robot_offline

    # 2. claim (validate, PLANNED → DISPATCHING), committed before the robot is called
    claim = await _claim(sessions, mission_id, status, limits, require_loaded)
    if not isinstance(claim, _Claimed):
        return claim

    # 3. send exactly once
    try:
        if claim.mission_type == "parking" and claim.destinations == [ref.charging_destination]:
            await gateway.go_charge(ref)  # the validated charger is what go_charge sends (B3)
        else:
            await gateway.execute_mission(
                ref, claim.destinations, claim.mission_type, access_code=claim.access_code
            )
        outcome: Outcome = "dispatched"
    except (RobotRejected, MissionInvalid):
        outcome = "failed"  # refused, or never left
    except RobotUnavailable as exc:
        outcome = "uncertain" if exc.maybe_sent else "failed"
    except RobotError:
        outcome = "failed"  # NotSupported: refused before sending
    except Exception:
        logger.error("Mission %s: unexpected error while sending; treated as uncertain", mission_id)
        outcome = "uncertain"

    # 4. record
    await _record(sessions, mission_id, outcome)
    return DispatchResult(outcome)


@dataclass(frozen=True)
class _Claimed:
    destinations: list[Destination]
    mission_type: Literal["delivery", "parking"]
    access_code: str | None = field(default=None, repr=False)  # never logged


async def _claim(
    sessions: SessionFactory,
    mission_id: uuid.UUID,
    status: RobotStatus | None,
    limits: Limits,
    require_loaded: bool,
) -> _Claimed | DispatchResult:
    try:
        return await _claim_once(sessions, mission_id, status, limits, require_loaded)
    except IntegrityError:
        # Another active mission appeared for this robot meanwhile (unique index backstop).
        return await _reject_after_race(sessions, mission_id)


async def _claim_once(
    sessions: SessionFactory,
    mission_id: uuid.UUID,
    status: RobotStatus | None,
    limits: Limits,
    require_loaded: bool,
) -> _Claimed | DispatchResult:
    async with sessions() as session, session.begin():
        mission = await repo.lock_mission(session, mission_id)
        if mission is None or mission.state is not MissionState.PLANNED:
            return DispatchResult("skipped")  # already claimed: never send twice
        if require_loaded and _awaits_loading(mission):
            return DispatchResult("awaiting_loading")
        robot = await repo.lock_robot(session, mission.robot_id)
        assert robot is not None  # FK
        codes = await access_codes.for_dispatch(session, mission.id)
        plan, facts = await _plan(session, mission, robot, has_access_code=bool(codes))
        problems = validate_mission(facts, status, plan, limits)
        if len(codes) > 1:  # one door, one code per mission (D13); validation allows one stop
            problems.append(Problem("access_code_mismatch", "One access code per mission"))
        if codes and get_settings().robot_mode != "fake":
            # TODO(B1): the real TR4 code field is unconfirmed; never drive off with a code the
            # robot may have ignored (planning does not offer locked parcels there either).
            problems.append(
                Problem("access_code_unconfirmed", "TR4 access codes need blocker B1 answered")
            )
        if await repo.open_mission_id(session, robot.id, other_than=mission.id):
            problems.append(Problem("robot_has_active_mission", "The robot has another mission"))
        if problems:
            await _reject(session, mission, problems)
            return DispatchResult("rejected", tuple(problems))
        service.set_mission_state(mission, MissionState.DISPATCHING)
        mission.dispatch_claimed_at = clock.now()
        await session.flush()  # IntegrityError here rolls the claim back
        return _Claimed(
            payload_destinations(plan),
            plan.mission_type,
            access_code=codes[0].code if codes else None,
        )


async def _reject_after_race(sessions: SessionFactory, mission_id: uuid.UUID) -> DispatchResult:
    problem = Problem("robot_has_active_mission", "Another mission is running")
    async with sessions() as session, session.begin():
        mission = await repo.lock_mission(session, mission_id)
        if mission is not None and mission.state is MissionState.PLANNED:
            await _reject(session, mission, [problem])
    return DispatchResult("rejected", (problem,))


async def _reject(session: AsyncSession, mission: Mission, problems: list[Problem]) -> None:
    service.set_mission_state(mission, MissionState.ABORTED)
    mission.aborted_reason = AbortReason.validation_failed
    mission.validation_errors = [p.as_dict() for p in problems]
    mission.finished_at = clock.now()
    outbox.add(
        session,
        MissionRejected(
            mission_id=mission.id,
            robot_id=mission.robot_id,
            codes=sorted({p.code for p in problems}),
            parcel_ids=await repo.parcel_ids_of_mission(session, mission.id),
        ),
    )
    logger.warning(
        "Mission %s refused by validation: %s",
        mission.id,
        ", ".join(sorted({p.code for p in problems})),
    )


async def _record(sessions: SessionFactory, mission_id: uuid.UUID, outcome: Outcome) -> None:
    async with sessions() as session, session.begin():
        mission = await repo.lock_mission(session, mission_id)
        if mission is None or mission.state is not MissionState.DISPATCHING:
            logger.error("Mission %s changed while dispatching; result not recorded", mission_id)
            if mission is not None and outcome in ("dispatched", "uncertain"):
                # The robot may be driving a mission we already closed: tell an admin (never
                # stop or resend automatically).
                outbox.add(
                    session,
                    MissionDispatchFailed(
                        mission_id=mission.id, robot_id=mission.robot_id, uncertain=True
                    ),
                )
            return
        robot = await repo.lock_robot(session, mission.robot_id)
        assert robot is not None
        now = clock.now()
        if outcome == "dispatched":
            service.set_mission_state(mission, MissionState.DISPATCHED)
            mission.started_at = now
            if mission.type is not MissionType.parking:
                busy = RobotState.DELIVERING
            elif await _ends_at_charger(session, mission.id, robot):
                busy = RobotState.GOING_TO_CHARGE
            else:
                busy = RobotState.RETURNING  # back to its return point (e.g. after charging)
            if service.ROBOT_FLOW.can(robot.state, busy):
                service.set_robot_state(session, robot, busy, now)  # else telemetry moved it
            outbox.add(
                session,
                MissionDispatched(
                    mission_id=mission.id,
                    robot_id=robot.id,
                    parcel_ids=await repo.parcel_ids_of_mission(session, mission.id),
                ),
            )
            logger.info("Mission %s dispatched to %s", mission.id, robot.name)
            # Parcels go OUT_FOR_DELIVERY in parcels/handlers.py ("on its way" follows).
        elif outcome == "failed":
            service.set_mission_state(mission, MissionState.ABORTED)
            mission.aborted_reason = AbortReason.dispatch_failed
            mission.finished_at = now
            outbox.add(
                session,
                MissionDispatchFailed(
                    mission_id=mission.id,
                    robot_id=robot.id,
                    uncertain=False,
                    parcel_ids=await repo.parcel_ids_of_mission(session, mission.id),
                ),
            )
            logger.warning("Mission %s: the robot did not take it", mission.id)
            # Parcels go back to AT_DEPOT in parcels/handlers.py; planning picks them up again.
        else:
            mission.dispatch_uncertain = True  # stays DISPATCHING: never resent
            outbox.add(
                session,
                MissionDispatchFailed(mission_id=mission.id, robot_id=robot.id, uncertain=True),
            )
            logger.error("Mission %s: no answer from the robot; it may be driving", mission.id)
            # Telemetry (fleet/telemetry.py) confirms it or aborts it; never resent.


async def _flag_stranded_claim(sessions: SessionFactory, mission_id: uuid.UUID) -> None:
    """`MissionPlanned` delivered again while the mission is DISPATCHING: the earlier attempt
    crashed between claim and record (a running dispatch holds the event's HandlerRun row, so a
    second worker waits for it instead). The robot may have the mission: never resend, but make
    sure someone is told (once)."""
    async with sessions() as session, session.begin():
        mission = await repo.lock_mission(session, mission_id)
        if mission is None or mission.state is not MissionState.DISPATCHING:
            return
        if mission.dispatch_uncertain:
            return
        mission.dispatch_uncertain = True
        outbox.add(
            session,
            MissionDispatchFailed(mission_id=mission.id, robot_id=mission.robot_id, uncertain=True),
        )
        logger.error("Mission %s: dispatch was interrupted; the robot may have it", mission_id)
        # Telemetry resolves it: running → DISPATCHED/IN_PROGRESS, idle past a timeout → ABORTED.


async def _ends_at_charger(session: AsyncSession, mission_id: uuid.UUID, robot: Robot) -> bool:
    stops = await repo.stops_of(session, mission_id)
    return bool(stops) and stops[-1].destination_id == robot.charging_destination_id


def _awaits_loading(mission: Mission) -> bool:
    """Deliveries are loaded by depot staff first (B10); a parking (charge) trip carries none."""
    return mission.type is MissionType.delivery and mission.loaded_at is None


def _parcel_facts(
    parcel_id: uuid.UUID, load: parcels_service.LoadFacts | None, elsewhere: bool
) -> ParcelFacts:
    if load is None:  # gone since planning: never "fewer parcels", always a refusal
        return ParcelFacts(str(parcel_id), None, False, None, loadable=False)
    return ParcelFacts(
        id=str(parcel_id),
        customer_id=str(load.customer_id) if load.customer_id else None,
        requires_locked=load.requires_locked,
        weight_kg=load.weight_kg,
        loadable=load.state in LOADABLE,
        on_other_active_mission=elsewhere,
    )


async def _plan(
    session: AsyncSession, mission: Mission, robot: Robot, *, has_access_code: bool
) -> tuple[MissionPlan, RobotFacts]:
    stops = await repo.stops_of(session, mission.id)
    destinations = await repo.destinations_by_id(
        session,
        [
            *(s.destination_id for s in stops),
            *(d for d in (robot.return_destination_id, robot.charging_destination_id) if d),
        ],
    )
    allowed = await customers_service.allowed_models_for_destinations(
        session, [s.destination_id for s in stops]
    )
    parcel_ids = await repo.parcels_by_stop(session, [s.id for s in stops])
    all_parcels = [p for ids in parcel_ids.values() for p in ids]
    loads = await parcels_service.load_facts(session, all_parcels)
    elsewhere = await repo.parcels_on_other_active_missions(session, mission.id, all_parcels)

    def point(destination_id: uuid.UUID) -> Destination:
        d = destinations[destination_id]
        return Destination(x=d.x, y=d.y, yaw=d.yaw, name=d.name)

    def name(destination_id: uuid.UUID | None) -> str | None:
        return destinations[destination_id].name if destination_id in destinations else None

    plan = MissionPlan(
        mission_type="parking" if mission.type is MissionType.parking else "delivery",
        stops=[
            StopFacts(
                destination=point(s.destination_id),
                shelf=s.shelf,
                is_return=s.is_return,
                allowed_models=allowed.get(s.destination_id),
                stale=destinations[s.destination_id].stale,
                parcels=[
                    _parcel_facts(pid, loads.get(pid), pid in elsewhere)
                    for pid in parcel_ids.get(s.id, [])
                ],
            )
            for s in stops
        ],
        loop_mission=False,
        has_access_code=has_access_code,
        # Planning never makes a mission for a held robot; a parking mission without a run is
        # an admin's charge or send-home (validation lets only the trip home through a hold).
        sent_home_by_admin=mission.type is MissionType.parking and mission.planning_run_id is None,
    )
    home = destinations.get(robot.return_destination_id) if robot.return_destination_id else None
    facts = RobotFacts(
        name=robot.name,
        model=robot.model.value,
        state=robot.state,
        open_shelves=robot.open_shelves,
        locked_compartments=robot.locked_compartments,
        battery_capacity_wh=robot.battery_capacity_wh,
        return_destination=name(robot.return_destination_id),
        charging_destination=name(robot.charging_destination_id),
        return_point=(home.x, home.y) if home else None,
        on_hold=robot.on_hold,
    )
    return plan, facts
