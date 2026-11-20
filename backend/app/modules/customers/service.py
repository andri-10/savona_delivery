"""Buildings (with their robot destination), customer profiles, time windows, admin views."""

import datetime as dt
import itertools
import uuid
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from zoneinfo import ZoneInfo

from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import outbox
from app.core.clock import clock
from app.core.config import get_settings
from app.core.db import contains_pattern
from app.core.errors import AppError
from app.core.pagination import Page, PageParams
from app.modules.customers import repository as repo
from app.modules.customers.events import TimeWindowUpdated
from app.modules.customers.models import Building, Customer, TimeWindow
from app.modules.customers.schemas import (
    AdminCustomerDetailOut,
    AdminCustomerOut,
    BuildingAdminOut,
    BuildingCreateIn,
    BuildingUpdateIn,
    TimeWindowIn,
    TimeWindowOut,
    TimeWindowSetOut,
)
from app.modules.fleet import service as fleet_service
from app.modules.fleet.schemas import RobotModel
from app.modules.identity import service as identity_service
from app.modules.parcels import service as parcels_service

MIN_WINDOW = dt.timedelta(hours=2)
MAX_WINDOWS_PER_DAY = 2


@dataclass(frozen=True)
class CustomerProfile:
    display_name: str
    building_id: uuid.UUID
    building_name: str
    phone: str | None


@dataclass(frozen=True)
class CustomerSummary:
    display_name: str
    building_name: str


def _unknown_building(building_id: uuid.UUID) -> AppError:
    return AppError(
        "unknown_building", "This building does not exist", 422, {"building_id": str(building_id)}
    )


def _building_not_found() -> AppError:
    return AppError("not_found", "Building not found", 404)


# ---------- buildings ----------


async def list_buildings(session: AsyncSession) -> list[Building]:
    return await repo.list_buildings(session)


async def _admin_buildings(
    session: AsyncSession, buildings: Sequence[Building]
) -> list[BuildingAdminOut]:
    destinations = await fleet_service.destinations_by_id(
        session, [b.destination_id for b in buildings if b.destination_id]
    )
    counts = await repo.customer_counts(session, [b.id for b in buildings])
    return [
        BuildingAdminOut(
            id=b.id,
            name=b.name,
            campus_x=b.campus_x,
            campus_y=b.campus_y,
            destination_id=b.destination_id,
            destination_name=destinations[b.destination_id].name
            if b.destination_id in destinations
            else None,
            allowed_models=[RobotModel(m) for m in b.allowed_models],
            customer_count=counts.get(b.id, 0),
        )
        for b in buildings
    ]


async def page_buildings(session: AsyncSession, params: PageParams) -> Page[BuildingAdminOut]:
    rows, total = await repo.page_buildings(session, params)
    return Page(
        items=await _admin_buildings(session, rows), total=total, page=params.page, size=params.size
    )


async def get_building_admin(session: AsyncSession, building_id: uuid.UUID) -> BuildingAdminOut:
    building = await repo.get_building(session, building_id)
    if building is None:
        raise _building_not_found()
    (out,) = await _admin_buildings(session, [building])
    return out


async def _check_destination(session: AsyncSession, destination_id: uuid.UUID | None) -> None:
    if destination_id is None:
        return
    destination = await fleet_service.get_destination(session, destination_id)
    if destination is None:
        raise AppError(
            "unknown_destination",
            "This robot destination does not exist",
            422,
            {"destination_id": str(destination_id)},
        )
    if destination.stale:
        raise AppError(
            "destination_stale",
            "This robot destination is no longer on the Tactile cloud map",
            422,
            {"destination_id": str(destination_id)},
        )


async def _check_name_free(
    session: AsyncSession, name: str, except_id: uuid.UUID | None = None
) -> None:
    existing = await repo.get_building_by_name(session, name)
    if existing is not None and existing.id != except_id:
        raise AppError("building_name_taken", "A building with this name exists", 409)


async def create_building(session: AsyncSession, body: BuildingCreateIn) -> BuildingAdminOut:
    await _check_name_free(session, body.name)
    await _check_destination(session, body.destination_id)
    building = Building(
        name=body.name,
        campus_x=body.campus_x,
        campus_y=body.campus_y,
        destination_id=body.destination_id,
        allowed_models=sorted({m.value for m in body.allowed_models}),
    )
    session.add(building)
    await session.flush()
    return await get_building_admin(session, building.id)


async def update_building(
    session: AsyncSession, building_id: uuid.UUID, body: BuildingUpdateIn
) -> BuildingAdminOut:
    building = await repo.get_building(session, building_id)
    if building is None:
        raise _building_not_found()
    changes = body.model_dump(exclude_unset=True)
    if changes.get("name") is not None:
        await _check_name_free(session, changes["name"], except_id=building.id)
        building.name = changes["name"]
    for field in ("campus_x", "campus_y"):
        if changes.get(field) is not None:
            setattr(building, field, changes[field])
    if "destination_id" in changes:  # explicit null removes the mapping
        await _check_destination(session, changes["destination_id"])
        building.destination_id = changes["destination_id"]
    if changes.get("allowed_models") is not None:
        building.allowed_models = sorted({RobotModel(m).value for m in changes["allowed_models"]})
    await session.flush()
    return await get_building_admin(session, building.id)


def _building_in_use(customer_count: int | None) -> AppError:
    return AppError(
        "building_in_use",
        "Customers have this building; move them first",
        409,
        {"customer_count": customer_count},
    )


async def delete_building(session: AsyncSession, building_id: uuid.UUID) -> None:
    # The exclusive lock waits for sign-ups/moves into this building that are in flight, so
    # the count below sees them; later ones wait for us and then find no building (422).
    building = await repo.lock_building(session, building_id, exclusive=True)
    if building is None:
        raise _building_not_found()
    in_use = (await repo.customer_counts(session, [building.id])).get(building.id, 0)
    if in_use:
        raise _building_in_use(in_use)
    try:
        async with session.begin_nested():
            await session.delete(building)
    except IntegrityError as exc:
        # Still referenced (a row the count could not see): a conflict, not a server error.
        raise _building_in_use(None) from exc


async def buildings_for_destinations(
    session: AsyncSession, destination_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, tuple[uuid.UUID, str]]:
    """destination id → (building id, building name) for mapped destinations."""
    return {
        b.destination_id: (b.id, b.name)
        for b in await repo.buildings_with_destinations(session, destination_ids)
        if b.destination_id is not None
    }


async def allowed_models_for_destinations(
    session: AsyncSession, destination_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, frozenset[str]]:
    """destination id → robot models its building allows (B5). Destinations without a building
    are absent (not a delivery point)."""
    return {
        b.destination_id: frozenset(b.allowed_models)
        for b in await repo.buildings_with_destinations(session, destination_ids)
        if b.destination_id is not None
    }


async def upsert_building(
    session: AsyncSession,
    *,
    name: str,
    campus_x: float,
    campus_y: float,
    destination_id: uuid.UUID | None,
) -> Building:
    """Seed helper: match by name."""
    building = await repo.get_building_by_name(session, name)
    if building is None:
        building = Building(name=name, campus_x=campus_x, campus_y=campus_y)
        session.add(building)
    building.campus_x, building.campus_y = campus_x, campus_y
    building.destination_id = destination_id
    await session.flush()
    return building


async def building_id_by_name(session: AsyncSession, name: str) -> uuid.UUID | None:
    building = await repo.get_building_by_name(session, name)
    return building.id if building else None


# ---------- customer profiles ----------


async def create_customer(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    building_id: uuid.UUID,
    display_name: str,
    phone: str | None,
) -> Customer:
    if await repo.lock_building(session, building_id, exclusive=False) is None:
        raise _unknown_building(building_id)
    customer = Customer(
        user_id=user_id, building_id=building_id, display_name=display_name, phone=phone
    )
    session.add(customer)
    return customer


async def get_customer_by_user(session: AsyncSession, user_id: uuid.UUID) -> Customer | None:
    return await repo.get_customer_by_user(session, user_id)


async def require_customer(session: AsyncSession, user_id: uuid.UUID) -> Customer:
    customer = await repo.get_customer_by_user(session, user_id)
    if customer is None:
        raise AppError("not_found", "Customer profile not found", 404)
    return customer


async def user_id_for_customer(session: AsyncSession, customer_id: uuid.UUID) -> uuid.UUID | None:
    return await repo.user_id_for_customer(session, customer_id)


async def customer_ids_by_user(
    session: AsyncSession, user_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, uuid.UUID]:
    return await repo.customer_ids_by_user(session, user_ids)


async def get_profile(session: AsyncSession, user_id: uuid.UUID) -> CustomerProfile | None:
    customer = await repo.get_customer_by_user(session, user_id)
    if customer is None:
        return None
    building = await repo.get_building(session, customer.building_id)
    return CustomerProfile(
        display_name=customer.display_name,
        building_id=customer.building_id,
        building_name=building.name if building else "",
        phone=customer.phone,
    )


async def update_profile(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    display_name: str | None = None,
    phone: str | None = None,
    building_id: uuid.UUID | None = None,
) -> None:
    customer = await require_customer(session, user_id)
    if building_id is not None and building_id != customer.building_id:
        if await repo.lock_building(session, building_id, exclusive=False) is None:
            raise _unknown_building(building_id)
        customer.building_id = building_id
    if display_name is not None:
        customer.display_name = display_name
    if phone is not None:
        customer.phone = phone or None


async def building_name_for_customer(session: AsyncSession, customer_id: uuid.UUID) -> str:
    return (
        (await summaries(session, [customer_id]))
        .get(customer_id, CustomerSummary("", ""))
        .building_name
    )


async def summaries(
    session: AsyncSession, customer_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, CustomerSummary]:
    return {
        cid: CustomerSummary(display_name=name, building_name=building)
        for cid, name, building in await repo.names_and_buildings(session, customer_ids)
    }


# ---------- time windows ----------


def _invalid_windows(problems: list[dict[str, object]]) -> AppError:
    return AppError(
        "time_window_invalid",
        "Time windows must last at least 2 hours, at most 2 per day, without overlaps",
        422,
        problems,
    )


def validate_windows(windows: Sequence[TimeWindowIn], today: dt.date) -> None:
    """Rules (paper + outline): start < end, ≥ 2 h, whole minutes, ≤ 2 per day, no overlap.
    A day is a weekday (weekly windows) or a date (one-off windows, not in the past)."""
    problems: list[dict[str, object]] = []
    groups: dict[object, list[tuple[int, TimeWindowIn]]] = defaultdict(list)
    for i, w in enumerate(windows):
        if w.start.second or w.start.microsecond or w.end.second or w.end.microsecond:
            problems.append({"index": i, "reason": "whole_minutes"})
            continue
        start = dt.datetime.combine(today, w.start)
        end = dt.datetime.combine(today, w.end)
        if end <= start:
            problems.append({"index": i, "reason": "end_before_start"})
            continue
        if end - start < MIN_WINDOW:
            problems.append({"index": i, "reason": "shorter_than_2h"})
            continue
        if w.date is not None and w.date < today:
            problems.append({"index": i, "reason": "date_in_past"})
            continue
        groups[("date", w.date) if w.date is not None else ("weekday", w.weekday)].append((i, w))
    for items in groups.values():
        if len(items) > MAX_WINDOWS_PER_DAY:
            problems.extend({"index": i, "reason": "more_than_2_per_day"} for i, _ in items[2:])
        ordered = sorted(items, key=lambda item: item[1].start)
        for (_, a), (j, b) in itertools.pairwise(ordered):
            if b.start < a.end:
                problems.append({"index": j, "reason": "overlap"})
    if problems:
        raise _invalid_windows(sorted(problems, key=lambda p: int(str(p["index"]))))


def _window_out(w: TimeWindow) -> TimeWindowOut:
    return TimeWindowOut(
        id=w.id, weekday=w.weekday, date=w.on_date, start=w.start_time, end=w.end_time
    )


async def get_time_windows(session: AsyncSession, customer: Customer) -> TimeWindowSetOut:
    rows = await repo.time_windows(session, customer.id)
    return TimeWindowSetOut(
        windows=[_window_out(w) for w in rows],
        updated_at=max((w.updated_at for w in rows), default=None),
    )


def campus_today() -> dt.date:
    return clock.now().astimezone(ZoneInfo(get_settings().app_timezone)).date()


async def replace_time_windows(
    session: AsyncSession, customer: Customer, windows: Sequence[TimeWindowIn]
) -> TimeWindowSetOut:
    validate_windows(windows, campus_today())
    await session.execute(delete(TimeWindow).where(TimeWindow.customer_id == customer.id))
    for w in windows:
        session.add(
            TimeWindow(
                customer_id=customer.id,
                weekday=w.weekday,
                on_date=w.date,
                start_time=w.start,
                end_time=w.end,
            )
        )
    await session.flush()
    outbox.add(session, TimeWindowUpdated(customer_id=customer.id))
    return await get_time_windows(session, customer)


# ---------- admin customer views ----------


async def _admin_rows(
    session: AsyncSession, customers: Sequence[Customer]
) -> list[AdminCustomerOut]:
    ids = [c.id for c in customers]
    emails = await identity_service.emails_for_users(session, [c.user_id for c in customers])
    buildings = await repo.buildings_by_id(session, [c.building_id for c in customers])
    parcel_counts = await parcels_service.counts_by_customer(session, ids)
    window_counts = await repo.time_window_counts(session, ids)
    return [
        AdminCustomerOut(
            id=c.id,
            display_name=c.display_name,
            email=emails.get(c.user_id, ""),
            phone=c.phone,
            building_id=c.building_id,
            building_name=buildings[c.building_id].name if c.building_id in buildings else "",
            parcel_count=parcel_counts.get(c.id, (0, 0))[0],
            active_parcel_count=parcel_counts.get(c.id, (0, 0))[1],
            time_window_count=window_counts.get(c.id, 0),
        )
        for c in customers
    ]


async def page_customers(
    session: AsyncSession,
    params: PageParams,
    *,
    building_id: uuid.UUID | None = None,
    q: str | None = None,
) -> Page[AdminCustomerOut]:
    query = select(Customer)
    if building_id is not None:
        query = query.where(Customer.building_id == building_id)
    if q:
        matching_users = await identity_service.user_ids_with_email_like(session, q)
        query = query.where(
            Customer.display_name.ilike(contains_pattern(q)) | Customer.user_id.in_(matching_users)
        )
    total = await session.scalar(select(func.count()).select_from(query.subquery()))
    rows = list(
        await session.scalars(
            query.order_by(Customer.display_name, Customer.id)
            .offset(params.offset)
            .limit(params.size)
        )
    )
    return Page(
        items=await _admin_rows(session, rows),
        total=int(total or 0),
        page=params.page,
        size=params.size,
    )


async def get_customer_admin(
    session: AsyncSession, customer_id: uuid.UUID
) -> AdminCustomerDetailOut:
    customer = await repo.get_customer(session, customer_id)
    if customer is None:
        raise AppError("not_found", "Customer not found", 404)
    (row,) = await _admin_rows(session, [customer])
    return AdminCustomerDetailOut(
        **row.model_dump(),
        time_windows=[_window_out(w) for w in await repo.time_windows(session, customer.id)],
        parcels=await parcels_service.recent_summaries(session, customer.id),
    )


# ---------- for planning ----------


@dataclass(frozen=True)
class PlanningBuilding:
    id: uuid.UUID
    name: str
    destination_id: uuid.UUID
    allowed_models: frozenset[str]


async def planning_buildings(session: AsyncSession) -> list[PlanningBuilding]:
    """Buildings a robot can serve (mapped to a destination)."""
    return [
        PlanningBuilding(b.id, b.name, b.destination_id, frozenset(b.allowed_models))
        for b in await repo.list_buildings(session)
        if b.destination_id is not None
    ]


async def buildings_of_customers(
    session: AsyncSession, customer_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, uuid.UUID]:
    if not customer_ids:
        return {}
    rows = await session.execute(
        select(Customer.id, Customer.building_id).where(Customer.id.in_(customer_ids))
    )
    return {customer_id: building_id for customer_id, building_id in rows}


async def windows_on(
    session: AsyncSession, customer_ids: Sequence[uuid.UUID], day: dt.date
) -> dict[uuid.UUID, list[tuple[dt.datetime, dt.datetime]]]:
    """Each customer's windows on `day` (campus local date) as aware datetimes. Dated windows
    replace that weekday's windows on that date. Customers without windows are absent."""
    if not customer_ids:
        return {}
    rows = await session.scalars(
        select(TimeWindow).where(
            TimeWindow.customer_id.in_(customer_ids),
            (TimeWindow.on_date == day) | (TimeWindow.weekday == day.weekday()),
        )
    )
    by_customer: dict[uuid.UUID, list[TimeWindow]] = defaultdict(list)
    for w in rows:
        by_customer[w.customer_id].append(w)
    tz = ZoneInfo(get_settings().app_timezone)
    result = {}
    for customer_id, windows in by_customer.items():
        dated = [w for w in windows if w.on_date is not None]
        chosen = dated or windows
        result[customer_id] = sorted(
            (
                dt.datetime.combine(day, w.start_time, tz),
                dt.datetime.combine(day, w.end_time, tz),
            )
            for w in chosen
        )
    return result
