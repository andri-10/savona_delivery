"""Admin read models for planning: runs, status, KPIs (computed from our data, not the planner)."""

import statistics
import uuid
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clock import clock
from app.core.config import Settings
from app.core.errors import AppError, require_aware
from app.core.pagination import Page, PageParams
from app.modules.customers import service as customers_service
from app.modules.energy import service as energy_service
from app.modules.fleet import service as fleet_service
from app.modules.fleet.schemas import MissionState
from app.modules.parcels import service as parcels_service
from app.modules.planning import service
from app.modules.planning.models import PlanningRun
from app.modules.planning.schemas import (
    KpisOut,
    LevelChargingOut,
    PlanningRunDetailOut,
    PlanningRunOut,
    PlanningRunStatus,
    PlanningStatusOut,
    RobotKpiOut,
    WaitingTimeOut,
)

MAX_KPI_RANGE = timedelta(days=31)


def run_out(run: PlanningRun) -> PlanningRunOut:
    return PlanningRunOut(
        id=run.id,
        trigger_event=run.trigger_event,
        coalesced_triggers=run.coalesced_triggers,
        status=run.status,
        dry_run=run.dry_run,
        planner="http" if run.planner == "http" else "reference",
        started_at=run.started_at,
        duration_ms=run.duration_ms,
        missions_planned=run.missions_planned,
        parcels_assigned=run.parcels_assigned,
        charging_decisions=run.charging_decisions,
        error=run.error,
    )


async def run_out_by_id(session: AsyncSession, run_id: uuid.UUID) -> PlanningRunOut | None:
    run = await session.get(PlanningRun, run_id, populate_existing=True)
    return run_out(run) if run else None


async def page_runs(
    session: AsyncSession, params: PageParams, status: PlanningRunStatus | None
) -> Page[PlanningRunOut]:
    query = select(PlanningRun)
    if status is not None:
        query = query.where(PlanningRun.status == status)
    total = int(await session.scalar(select(func.count()).select_from(query.subquery())) or 0)
    rows = await session.scalars(
        query.order_by(PlanningRun.started_at.desc(), PlanningRun.id)
        .offset(params.offset)
        .limit(params.size)
    )
    return Page(items=[run_out(r) for r in rows], total=total, page=params.page, size=params.size)


async def run_detail(session: AsyncSession, run_id: uuid.UUID) -> PlanningRunDetailOut:
    run = await session.get(PlanningRun, run_id, populate_existing=True)
    if run is None:
        raise AppError("not_found", "Planning run not found", 404)
    return PlanningRunDetailOut(
        **run_out(run).model_dump(),
        request=run.request or {},
        response=run.response,
        validation_errors=list(run.validation_errors or []),
        mission_ids=list(run.mission_ids or []),
        unassigned_parcel_ids=list(run.unassigned_parcel_ids or []),
    )


async def status(session: AsyncSession, settings: Settings) -> PlanningStatusOut:
    running = await session.scalar(
        select(PlanningRun)
        .where(PlanningRun.status == PlanningRunStatus.RUNNING)
        .order_by(PlanningRun.started_at.desc())
        .limit(1)
    )
    last = await session.scalar(
        select(PlanningRun)
        .where(PlanningRun.status != PlanningRunStatus.RUNNING)
        .order_by(PlanningRun.started_at.desc())
        .limit(1)
    )
    return PlanningStatusOut(
        state="running" if running else "idle",
        planner_mode=settings.planner_mode,
        current_run_id=running.id if running else None,
        pending_triggers=await service.pending_triggers(session),
        last_run=run_out(last) if last else None,
        last_update=last.finished_at if last else None,
    )


# ---------- KPIs ----------


def _period(
    start: datetime | None, end: datetime | None, settings: Settings
) -> tuple[datetime, datetime]:
    require_aware(start, end)
    if start is None:
        tz = ZoneInfo(settings.app_timezone)
        today = clock.now().astimezone(tz).date()
        start = datetime.combine(today, time.min, tz)
    end = end or clock.now()
    if start >= end:
        raise AppError("invalid_range", "`from` must be before `to`", 422)
    if end - start > MAX_KPI_RANGE:
        raise AppError("invalid_range", "At most 31 days per request", 422)
    return start, end


def _mean(values: list[float]) -> float | None:
    return round(statistics.fmean(values), 1) if values else None


async def kpis(
    session: AsyncSession, settings: Settings, start: datetime | None, end: datetime | None
) -> KpisOut:
    start, end = _period(start, end, settings)
    counts = await parcels_service.kpi_counts(session, start, end)

    # Waiting time: depot arrival → robot at the parcel's stop (paper's main KPI).
    reached = await fleet_service.stop_arrivals_between(session, start, end)
    facts = await parcels_service.arrival_facts(session, [p for p, _ in reached])
    waits: dict[str, list[float]] = {"all": [], "open": [], "locked": []}
    for parcel_id, at in reached:
        arrived, locked = facts.get(parcel_id, (None, False))
        if arrived is None:
            continue
        seconds = (at - arrived).total_seconds()
        waits["all"].append(seconds)
        waits["locked" if locked else "open"].append(seconds)

    # Travel time and utilization per robot (every robot, also idle ones).
    robots = []
    fleet_travel = 0.0
    for t in await fleet_service.robot_times(
        session, start, end, settings.telemetry_sample_seconds
    ):
        fleet_travel += t.mission_s
        robots.append(
            RobotKpiOut(
                robot_id=t.robot_id,
                robot_name=t.robot_name,
                travel_time_s=round(t.mission_s, 1),
                utilization=round(min(1.0, t.mission_s / t.online_s), 3) if t.online_s else 0.0,
                missions=t.missions,
            )
        )
    # Completion rate: missions started in the period that completed.
    missions = await fleet_service.missions_started_between(session, start, end)
    completed = sum(1 for m in missions if m.state is MissionState.COMPLETED)

    charging = await energy_service.charging_per_level(session, start, end)
    runs = list(
        await session.scalars(
            select(PlanningRun).where(PlanningRun.started_at >= start, PlanningRun.started_at < end)
        )
    )
    # Planner execution time: runs that called the planner (skipped runs never do; a FAILED run
    # counts only when the planner itself failed, not an internal error before the call).
    durations = [
        float(r.duration_ms)
        for r in runs
        if r.duration_ms is not None
        and r.status in PLANNER_CALLED
        and not (r.status is PlanningRunStatus.FAILED and not (r.error or "").startswith("planner"))
        # a run that only sent a robot home from its charger never asked the planner
        and (r.status is PlanningRunStatus.FAILED or r.response is not None)
    ]
    return KpisOut(
        **{"from": start},
        to=end,
        parcels_total=counts.arrived,
        parcels_delivered=counts.delivered,
        parcels_failed=counts.failed_attempts,
        undelivered_pct=(
            round(100 * (counts.arrived - counts.delivered) / counts.arrived, 1)
            if counts.arrived
            else 0.0
        ),
        completion_rate=round(completed / len(missions), 3) if missions else 0.0,
        avg_waiting_time=WaitingTimeOut(
            overall_s=_mean(waits["all"]),
            open_s=_mean(waits["open"]),
            locked_s=_mean(waits["locked"]),
        ),
        avg_delivery_delay_s=await _delivery_delay(session, settings, start, end),
        fleet_travel_time_s=round(fleet_travel, 1),
        robots=robots,
        charging_per_level=[
            LevelChargingOut(level=level, charging_time_s=round(charging.get(level, 0.0), 1))
            for level in (1, 2, 3, 4)
        ],
        planner_avg_ms=_mean(durations),
        planning_runs=len(runs),
    )


PLANNER_CALLED = (PlanningRunStatus.SUCCEEDED, PlanningRunStatus.REJECTED, PlanningRunStatus.FAILED)


async def _delivery_delay(
    session: AsyncSession, settings: Settings, start: datetime, end: datetime
) -> float | None:
    """Mean lateness of collected parcels whose customer had time windows that day: 0 inside
    a window (or before the first one), else the time since the last window ended. Uses the
    customer's current windows (not a history)."""
    delivered = await fleet_service.deliveries_between(session, start, end)
    customers = await parcels_service.customers_of(session, [p for p, _ in delivered])
    tz = ZoneInfo(settings.app_timezone)
    delays: list[float] = []
    windows_by_day: dict[object, dict[uuid.UUID, list[tuple[datetime, datetime]]]] = {}
    for parcel_id, at in delivered:
        customer = customers.get(parcel_id)
        if customer is None:
            continue
        day = at.astimezone(tz).date()
        if day not in windows_by_day:
            windows_by_day[day] = await customers_service.windows_on(
                session, sorted(set(customers.values())), day
            )
        windows = windows_by_day[day].get(customer)
        if not windows:
            continue  # available all day: never late
        if any(a <= at < b for a, b in windows):
            delays.append(0.0)
            continue
        ended = [b for _, b in windows if b <= at]
        delays.append((at - max(ended)).total_seconds() if ended else 0.0)
    return _mean(delays)
