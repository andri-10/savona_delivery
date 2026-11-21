"""Parcel state machine (outline §3) and the customer/admin parcel views.

ANNOUNCED → AT_DEPOT → ASSIGNED → OUT_FOR_DELIVERY → DELIVERED
                │         │              └─→ FAILED → AT_DEPOT (re-planned)
                │         └─→ AT_DEPOT (unassigned by a re-plan)
                └─→ CLOSED (admin: returned to sender, collected at the depot, lost; also
                            from FAILED)

D18: a parcel back at the depot after PARCEL_RETRY_LIMIT delivery attempts stays AT_DEPOT
`on_hold` (not planned; admin alert and customer notification follow `ParcelHoldChanged`) until
an admin releases it for one more attempt or closes it.

Every state entered is recorded in the timeline and emitted as `ParcelStateChanged`.
"""

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import outbox
from app.core.clock import clock
from app.core.config import get_settings
from app.core.db import contains_pattern
from app.core.errors import AppError
from app.core.pagination import Page, PageParams
from app.core.state_machine import StateMachine
from app.modules.customers import service as customers_service
from app.modules.fleet import access_codes, assignments
from app.modules.fleet.assignments import Assignment
from app.modules.parcels import repository as repo
from app.modules.parcels.events import (
    ParcelHoldChanged,
    ParcelLinkedToCustomer,
    ParcelRemoved,
    ParcelStateChanged,
)
from app.modules.parcels.models import Parcel, ParcelEvent
from app.modules.parcels.schemas import (
    AccessCodeOut,
    AdminParcelDetailOut,
    AdminParcelOut,
    AssignedRobotOut,
    CustomerParcelDetailOut,
    CustomerParcelOut,
    DeliveryMethod,
    ParcelCloseReason,
    ParcelState,
    ParcelSummaryOut,
    TimelineEntryOut,
)

S = ParcelState
PARCEL_FLOW = StateMachine[ParcelState](
    "parcel",
    {
        S.ANNOUNCED: frozenset({S.AT_DEPOT}),
        S.AT_DEPOT: frozenset({S.ASSIGNED, S.CLOSED}),
        # ASSIGNED → FAILED: an admin resolved a mission whose dispatch was never answered and
        # the parcels left with the robot.
        S.ASSIGNED: frozenset({S.OUT_FOR_DELIVERY, S.AT_DEPOT, S.FAILED}),
        S.OUT_FOR_DELIVERY: frozenset({S.DELIVERED, S.FAILED}),
        S.FAILED: frozenset({S.AT_DEPOT, S.CLOSED}),
    },
)


def _not_found() -> AppError:
    return AppError("not_found", "Parcel not found", 404)


def _record(
    session: AsyncSession, parcel: Parcel, previous: ParcelState | None, note: str | None
) -> None:
    now = clock.now()
    session.add(ParcelEvent(parcel_id=parcel.id, state=parcel.state, at=now, note=note))
    outbox.add(
        session,
        ParcelStateChanged(
            parcel_id=parcel.id,
            customer_id=parcel.customer_id,
            from_state=previous.value if previous else None,
            to_state=parcel.state.value,
            at=now,
            attempts=parcel.attempts,
        ),
    )


def _transition(
    session: AsyncSession, parcel: Parcel, target: ParcelState, note: str | None = None
) -> None:
    PARCEL_FLOW.check(parcel.state, target)
    previous = parcel.state
    parcel.state = target
    _record(session, parcel, previous, note)


# ---------- lifecycle (called by logistics now, by planning/fleet later) ----------


async def announce(
    session: AsyncSession,
    *,
    van_arrival_id: uuid.UUID,
    courier_company: str,
    tracking_code: str,
    recipient_email: str,
    requires_locked: bool,
    weight_kg: float,
    customer_id: uuid.UUID | None,
) -> Parcel:
    parcel = Parcel(
        id=uuid.uuid4(),
        van_arrival_id=van_arrival_id,
        courier_company=courier_company,
        tracking_code=tracking_code,
        recipient_email=recipient_email.strip().lower(),
        requires_locked=requires_locked,
        weight_kg=weight_kg,
        customer_id=customer_id,
        state=ParcelState.ANNOUNCED,
        attempts=0,
    )
    session.add(parcel)
    await session.flush()
    _record(session, parcel, None, None)
    return parcel


def mark_at_depot(session: AsyncSession, parcels: Sequence[Parcel]) -> None:
    """The van is at the depot: announced parcels are now physically there."""
    now = clock.now()
    for parcel in parcels:
        if parcel.state is ParcelState.ANNOUNCED:
            _transition(session, parcel, ParcelState.AT_DEPOT)
            parcel.arrived_at = now


def assign(session: AsyncSession, parcel: Parcel) -> None:
    _transition(session, parcel, ParcelState.ASSIGNED)


async def assign_all(session: AsyncSession, parcel_ids: Sequence[uuid.UUID]) -> None:
    """Planning put these parcels on a mission (AT_DEPOT → ASSIGNED)."""
    found = {p.id: p for p in await repo.many(session, parcel_ids, lock=True)}
    for parcel_id in parcel_ids:
        parcel = found.get(parcel_id)
        if parcel is None:
            raise _not_found()
        assign(session, parcel)


def unassign(session: AsyncSession, parcel: Parcel) -> None:
    _transition(session, parcel, ParcelState.AT_DEPOT, "Unassigned by a new plan")


def start_delivery(session: AsyncSession, parcel: Parcel) -> None:
    _transition(session, parcel, ParcelState.OUT_FOR_DELIVERY)
    parcel.attempts += 1


def deliver(session: AsyncSession, parcel: Parcel) -> None:
    _transition(session, parcel, ParcelState.DELIVERED)
    parcel.delivered_at = clock.now()


def fail(session: AsyncSession, parcel: Parcel, note: str) -> None:
    _transition(session, parcel, ParcelState.FAILED, note)


# Timeline notes are shown to the customer: fixed, plain texts.
BACK_AT_DEPOT = "Back at the depot, will be re-planned"
RELEASED = "Released by the campus staff for another delivery attempt"
CLOSE_NOTES = {
    ParcelCloseReason.returned_to_sender: "Returned to the sender",
    ParcelCloseReason.collected_at_depot: "Collected at the campus depot",
    ParcelCloseReason.lost: "Closed by the campus staff: it could not be delivered",
}


def _held_note(attempts: int) -> str:
    tries = "attempt" if attempts == 1 else "attempts"
    return f"Back at the depot; on hold after {attempts} delivery {tries}"


def fail_unconfirmed(session: AsyncSession, parcel: Parcel, note: str) -> None:
    """ASSIGNED → FAILED: they left with a robot that never confirmed the mission (admin
    resolve). It counts as a delivery attempt (counted first: the event carries it)."""
    parcel.attempts += 1
    _transition(session, parcel, ParcelState.FAILED, note)


STAFF_BACK = "Back at the depot (confirmed by the campus staff)"


async def on_board_among(session: AsyncSession, parcel_ids: Sequence[uuid.UUID]) -> bool:
    """Any still ASSIGNED or OUT_FOR_DELIVERY (their mission's end not applied yet)."""
    return any(
        p.state in (ParcelState.ASSIGNED, ParcelState.OUT_FOR_DELIVERY)
        for p in await repo.many(session, parcel_ids)
    )


async def back_at_depot(session: AsyncSession, parcel_ids: Sequence[uuid.UUID]) -> list[uuid.UUID]:
    """Admin: these FAILED parcels are physically at the depot again (their robot never
    reported back). Others are left alone. D18 applies as for any return."""
    moved = []
    for parcel in await repo.many(session, parcel_ids, lock=True):
        if parcel.state is ParcelState.FAILED:
            return_to_depot(session, parcel, STAFF_BACK)
            moved.append(parcel.id)
    return moved


def return_to_depot(session: AsyncSession, parcel: Parcel, note: str = BACK_AT_DEPOT) -> None:
    """FAILED → AT_DEPOT. At the retry limit (D18) it is held there for an admin."""
    if parcel.attempts >= get_settings().parcel_retry_limit:
        _transition(session, parcel, ParcelState.AT_DEPOT, _held_note(parcel.attempts))
        parcel.on_hold, parcel.held_at = True, clock.now()
        outbox.add(
            session,
            ParcelHoldChanged(
                parcel_id=parcel.id,
                customer_id=parcel.customer_id,
                on_hold=True,
                attempts=parcel.attempts,
            ),
        )
    else:
        _transition(session, parcel, ParcelState.AT_DEPOT, note)


def _note(session: AsyncSession, parcel: Parcel, note: str) -> None:
    """A timeline entry without a state change (the current state is repeated)."""
    session.add(ParcelEvent(parcel_id=parcel.id, state=parcel.state, at=clock.now(), note=note))


async def release_hold(session: AsyncSession, parcel_id: uuid.UUID) -> Parcel:
    """Admin: one more delivery attempt for a parcel held at the retry limit (D18). If that one
    fails too, it is held again."""
    parcel = await repo.lock(session, parcel_id)
    if parcel is None:
        raise _not_found()
    if parcel.state is not ParcelState.AT_DEPOT or not parcel.on_hold:
        raise AppError("parcel_not_on_hold", "Only a parcel held at the depot can be released", 409)
    parcel.on_hold, parcel.held_at = False, None
    _note(session, parcel, RELEASED)
    outbox.add(
        session,
        ParcelHoldChanged(
            parcel_id=parcel.id,
            customer_id=parcel.customer_id,
            on_hold=False,
            attempts=parcel.attempts,
        ),
    )
    return parcel


async def close(session: AsyncSession, parcel_id: uuid.UUID, reason: ParcelCloseReason) -> Parcel:
    """Admin: end a parcel at the depot (held or not) or a FAILED one (e.g. lost with its
    robot) without a robot delivery. Never one that is planned or on a robot."""
    parcel = await repo.lock(session, parcel_id)
    if parcel is None:
        raise _not_found()
    if parcel.state not in (ParcelState.AT_DEPOT, ParcelState.FAILED):
        raise AppError(
            "parcel_not_closable",
            "Only a parcel at the depot or a failed one can be closed",
            409,
            {"state": parcel.state.value},
        )
    _transition(session, parcel, ParcelState.CLOSED, CLOSE_NOTES[reason])
    parcel.closed_reason = reason
    parcel.on_hold, parcel.held_at = False, None
    return parcel


def is_plannable(parcel: Parcel) -> bool:
    """Unlinked parcels (no customer for the recipient email) are never planned, nor held
    ones (D18)."""
    return (
        parcel.state is ParcelState.AT_DEPOT
        and parcel.customer_id is not None
        and not parcel.on_hold
    )


async def link_unmatched(session: AsyncSession, email: str, customer_id: uuid.UUID) -> int:
    """Attach parcels that arrived for `email` before its customer existed or was verified."""
    linked = 0
    for parcel in await repo.unlinked_for_email(session, email.strip().lower()):
        parcel.customer_id = customer_id
        outbox.add(session, ParcelLinkedToCustomer(parcel_id=parcel.id, customer_id=customer_id))
        linked += 1
    return linked


async def for_arrival(session: AsyncSession, van_arrival_id: uuid.UUID) -> list[Parcel]:
    return await repo.for_arrival(session, van_arrival_id)


async def existing_tracking_codes(
    session: AsyncSession, courier_company: str, codes: Sequence[str]
) -> set[str]:
    return await repo.existing_tracking_codes(session, courier_company, codes)


async def delete_announced(session: AsyncSession, parcel: Parcel) -> None:
    if parcel.state is not ParcelState.ANNOUNCED:
        raise AppError("already_arrived", "This parcel is already at the depot", 409)
    outbox.add(
        session,
        ParcelRemoved(
            parcel_id=parcel.id,
            customer_id=parcel.customer_id,
            tracking_code=parcel.tracking_code,
            courier_company=parcel.courier_company,
        ),
    )
    await session.delete(parcel)


@dataclass(frozen=True)
class ParcelBrief:
    """What event handlers need to know about a parcel's current state."""

    id: uuid.UUID
    tracking_code: str
    courier_company: str
    state: ParcelState
    customer_id: uuid.UUID | None
    requires_locked: bool
    attempts: int = 0
    on_hold: bool = False
    closed_reason: ParcelCloseReason | None = None


async def brief(session: AsyncSession, parcel_id: uuid.UUID) -> ParcelBrief | None:
    parcel = await repo.get(session, parcel_id, fresh=True)
    if parcel is None:
        return None
    return ParcelBrief(
        id=parcel.id,
        tracking_code=parcel.tracking_code,
        courier_company=parcel.courier_company,
        state=parcel.state,
        customer_id=parcel.customer_id,
        requires_locked=parcel.requires_locked,
        attempts=parcel.attempts,
        on_hold=parcel.on_hold,
        closed_reason=parcel.closed_reason,
    )


# ---------- views ----------


def _method(parcel: Parcel) -> DeliveryMethod:
    return DeliveryMethod.locked if parcel.requires_locked else DeliveryMethod.open


async def _timeline(session: AsyncSession, parcel_id: uuid.UUID) -> list[TimelineEntryOut]:
    return [
        TimelineEntryOut(state=e.state, at=e.at, note=e.note)
        for e in await repo.timeline(session, parcel_id)
    ]


def _eta_model() -> assignments.EtaModel:
    s = get_settings()
    return assignments.EtaModel(
        speed_mps=s.validation_speed_mps,
        route_factor=s.validation_route_factor,
        stop_wait_s=s.validation_stop_wait_s,
    )


async def _assignments(
    session: AsyncSession, parcels: Sequence[Parcel], *, open_only: bool = True
) -> dict[uuid.UUID, Assignment]:
    return await assignments.for_parcels(
        session, [p.id for p in parcels], now=clock.now(), eta=_eta_model(), open_only=open_only
    )


def _customer_out(
    parcel: Parcel, building_name: str, assignment: Assignment | None
) -> CustomerParcelOut:
    return CustomerParcelOut(
        id=parcel.id,
        tracking_code=parcel.tracking_code,
        state=parcel.state,
        delivery_method=_method(parcel),
        courier_company=parcel.courier_company,
        building_name=building_name,
        arrived_at=parcel.arrived_at,
        delivered_at=parcel.delivered_at,
        eta=assignment.eta if assignment and parcel.state is S.OUT_FOR_DELIVERY else None,
        updated_at=parcel.updated_at,
    )


async def list_for_customer(
    session: AsyncSession,
    customer_id: uuid.UUID,
    params: PageParams,
    states: Sequence[ParcelState] | None,
) -> Page[CustomerParcelOut]:
    query = select(Parcel).where(Parcel.customer_id == customer_id)
    if states:
        query = query.where(Parcel.state.in_(states))
    rows, total = await repo.page(session, query, params)
    building = await customers_service.building_name_for_customer(session, customer_id)
    assigned = await _assignments(session, rows)
    return Page(
        items=[_customer_out(p, building, assigned.get(p.id)) for p in rows],
        total=total,
        page=params.page,
        size=params.size,
    )


async def get_for_customer(
    session: AsyncSession, customer_id: uuid.UUID, parcel_id: uuid.UUID
) -> CustomerParcelDetailOut:
    parcel = await repo.get(session, parcel_id)
    if parcel is None or parcel.customer_id != customer_id:
        raise _not_found()  # same answer for "not yours": no existence leak
    building = await customers_service.building_name_for_customer(session, customer_id)
    assignment = (await _assignments(session, [parcel])).get(parcel.id)
    return CustomerParcelDetailOut(
        **_customer_out(parcel, building, assignment).model_dump(),
        timeline=await _timeline(session, parcel.id),
        robot=_robot_out(parcel, assignment),
        access_code_available=await _code_live(session, parcel),
    )


def _robot_out(parcel: Parcel, a: Assignment | None) -> AssignedRobotOut | None:
    if a is None or a.shelf is None or parcel.state not in (S.ASSIGNED, S.OUT_FOR_DELIVERY):
        return None
    on_board = parcel.state is S.OUT_FOR_DELIVERY and a.departed
    return AssignedRobotOut(
        id=a.robot_id,
        name=a.robot_name,
        model=a.robot_model,
        # Position only while the robot carries this customer's parcel (as on the stream).
        x=a.robot_x if on_board else None,
        y=a.robot_y if on_board else None,
        battery_pct=a.robot_battery_pct,
        stop_seq=a.stop_seq,
        shelf=a.shelf,
        eta=a.eta if on_board else None,
    )


async def _code_live(session: AsyncSession, parcel: Parcel) -> bool:
    if not parcel.requires_locked or parcel.state is not S.OUT_FOR_DELIVERY:
        return False
    return parcel.id in await access_codes.live_for_parcels(session, [parcel.id])


async def access_code_for_customer(
    session: AsyncSession, customer_id: uuid.UUID, parcel_id: uuid.UUID
) -> AccessCodeOut:
    """CU-4: the TR4 door code, to the owner only, from departure until the robot leaves the
    stop or the mission ends. Every other case is the same 404 (no existence leak)."""
    parcel = await repo.get(session, parcel_id, fresh=True)
    if (
        parcel is None
        or parcel.customer_id != customer_id
        or not parcel.requires_locked
        or parcel.state is not S.OUT_FOR_DELIVERY
    ):
        raise _not_found()
    code = await access_codes.for_owner(session, parcel.id)
    if code is None:
        raise _not_found()
    return AccessCodeOut(parcel_id=parcel.id, code=code, expires_at=None)


@dataclass(frozen=True)
class LoadFacts:
    """What mission validation needs about a parcel on a robot."""

    id: uuid.UUID
    customer_id: uuid.UUID | None
    requires_locked: bool
    weight_kg: float | None
    state: ParcelState


async def load_facts(
    session: AsyncSession, parcel_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, LoadFacts]:
    return {
        p.id: LoadFacts(p.id, p.customer_id, p.requires_locked, p.weight_kg, p.state)
        for p in await repo.many(session, parcel_ids)
    }


async def failed_among(session: AsyncSession, parcel_ids: Sequence[uuid.UUID]) -> list[uuid.UUID]:
    return [p.id for p in await repo.many(session, parcel_ids) if p.state is ParcelState.FAILED]


@dataclass(frozen=True)
class PlannableParcel:
    id: uuid.UUID
    customer_id: uuid.UUID
    requires_locked: bool
    weight_kg: float
    arrived_at: datetime


async def plannable(session: AsyncSession) -> list[PlannableParcel]:
    """At the depot, linked to a customer, not held at the retry limit (D18)."""
    return [
        PlannableParcel(p.id, p.customer_id, p.requires_locked, p.weight_kg, p.arrived_at)
        for p in await repo.at_depot(session)
        if p.customer_id is not None and not p.on_hold and p.arrived_at is not None
    ]


async def customers_out_for_delivery(
    session: AsyncSession, parcel_ids: Sequence[uuid.UUID]
) -> set[uuid.UUID]:
    return {
        p.customer_id
        for p in await repo.many(session, parcel_ids)
        if p.state is ParcelState.OUT_FOR_DELIVERY and p.customer_id is not None
    }


async def customer_snapshot(
    session: AsyncSession, parcel_id: uuid.UUID, customer_id: uuid.UUID
) -> CustomerParcelOut | None:
    """Current state for the customer stream; None unless the parcel belongs to `customer_id`."""
    parcel = await repo.get(session, parcel_id, fresh=True)
    if parcel is None or parcel.customer_id != customer_id:
        return None
    building = await customers_service.building_name_for_customer(session, customer_id)
    return _customer_out(parcel, building, (await _assignments(session, [parcel])).get(parcel.id))


async def admin_snapshot(session: AsyncSession, parcel_id: uuid.UUID) -> AdminParcelOut | None:
    parcel = await repo.get(session, parcel_id, fresh=True)
    if parcel is None:
        return None
    (row,) = await _admin_out(session, [parcel])
    return row


async def _admin_out(session: AsyncSession, parcels: Sequence[Parcel]) -> list[AdminParcelOut]:
    customer_ids = [p.customer_id for p in parcels if p.customer_id is not None]
    profiles = await customers_service.summaries(session, customer_ids)
    assigned = await _assignments(session, parcels, open_only=False)
    out = []
    for p in parcels:
        profile = profiles.get(p.customer_id) if p.customer_id else None
        a = assigned.get(p.id)
        out.append(
            AdminParcelOut(
                id=p.id,
                tracking_code=p.tracking_code,
                state=p.state,
                delivery_method=_method(p),
                weight_kg=p.weight_kg,
                customer_id=p.customer_id,
                customer_name=profile.display_name if profile else None,
                building_name=profile.building_name if profile else None,
                robot_id=a.robot_id if a else None,  # the open mission, else the last one
                robot_name=a.robot_name if a else None,
                mission_id=a.mission_id if a else None,
                attempts=p.attempts,
                on_hold=p.on_hold,
                closed_reason=p.closed_reason,
                arrived_at=p.arrived_at,
                delivered_at=p.delivered_at,
                updated_at=p.updated_at,
            )
        )
    return out


async def list_for_admin(
    session: AsyncSession,
    params: PageParams,
    *,
    states: Sequence[ParcelState] | None = None,
    customer_id: uuid.UUID | None = None,
    robot_id: uuid.UUID | None = None,
    requires_locked: bool | None = None,
    on_hold: bool | None = None,
    q: str | None = None,
) -> Page[AdminParcelOut]:
    query = select(Parcel)
    if on_hold is not None:
        query = query.where(Parcel.on_hold.is_(on_hold))
    if states:
        query = query.where(Parcel.state.in_(states))
    if customer_id is not None:
        query = query.where(Parcel.customer_id == customer_id)
    if robot_id is not None:
        query = query.where(Parcel.id.in_(assignments.parcels_on_robot(robot_id)))
    if requires_locked is not None:
        query = query.where(Parcel.requires_locked == requires_locked)
    if q:
        query = query.where(Parcel.tracking_code.ilike(contains_pattern(q)))
    rows, total = await repo.page(session, query, params)
    return Page(
        items=await _admin_out(session, rows), total=total, page=params.page, size=params.size
    )


async def get_for_admin(session: AsyncSession, parcel_id: uuid.UUID) -> AdminParcelDetailOut:
    parcel = await repo.get(session, parcel_id)
    if parcel is None:
        raise _not_found()
    (row,) = await _admin_out(session, [parcel])
    a = (await _assignments(session, [parcel], open_only=False)).get(parcel.id)
    return AdminParcelDetailOut(
        **row.model_dump(),
        recipient_email=parcel.recipient_email,
        van_arrival_id=parcel.van_arrival_id,
        courier_company=parcel.courier_company,
        shelf=a.shelf if a else None,
        stop_seq=a.stop_seq if a else None,
        timeline=await _timeline(session, parcel.id),
    )


async def counts_by_customer(
    session: AsyncSession, customer_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, tuple[int, int]]:
    return await repo.counts_by_customer(session, customer_ids)


async def recent_summaries(
    session: AsyncSession, customer_id: uuid.UUID, limit: int = 50
) -> list[ParcelSummaryOut]:
    return [
        ParcelSummaryOut(
            id=p.id,
            tracking_code=p.tracking_code,
            state=p.state,
            delivery_method=_method(p),
            updated_at=p.updated_at,
        )
        for p in await repo.recent_for_customer(session, customer_id, limit)
    ]


async def counts_by_arrival(
    session: AsyncSession, arrival_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, int]:
    return await repo.counts_by_arrival(session, arrival_ids)


# ---------- KPIs ----------


@dataclass(frozen=True)
class ParcelKpis:
    arrived: int
    delivered: int
    failed_attempts: int


async def kpi_counts(session: AsyncSession, start: datetime, end: datetime) -> ParcelKpis:
    """Parcels that reached the depot in [start, end), how many of them are delivered, and
    failed delivery attempts (FAILED transitions) in the period."""
    arrived_q = select(Parcel).where(Parcel.arrived_at >= start, Parcel.arrived_at < end)
    arrived = int(await session.scalar(select(func.count()).select_from(arrived_q.subquery())) or 0)
    delivered = int(
        await session.scalar(
            select(func.count()).select_from(
                arrived_q.where(Parcel.state == ParcelState.DELIVERED).subquery()
            )
        )
        or 0
    )
    failed = int(
        await session.scalar(
            select(func.count())
            .select_from(ParcelEvent)
            .where(
                ParcelEvent.state == ParcelState.FAILED,
                ParcelEvent.at >= start,
                ParcelEvent.at < end,
            )
        )
        or 0
    )
    return ParcelKpis(arrived=arrived, delivered=delivered, failed_attempts=failed)


async def customers_of(
    session: AsyncSession, parcel_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, uuid.UUID]:
    """parcel id → customer id (unlinked parcels left out)."""
    return {p.id: p.customer_id for p in await repo.many(session, parcel_ids) if p.customer_id}


async def arrival_facts(
    session: AsyncSession, parcel_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, tuple[datetime | None, bool]]:
    """parcel id → (arrived at the depot, requires a locked compartment)."""
    return {p.id: (p.arrived_at, p.requires_locked) for p in await repo.many(session, parcel_ids)}
