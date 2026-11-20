"""Energy module: fixed EMS settings (Table I + daily schedule of L(t)), equipment, charging
sessions, and the EnergyProvider that planning reads L(t) from.

Settings are versioned (a change adds a row; the newest is in force), so the charging-time KPI
can split past charging by the level that applied then. Without any row the built-in default
(Table I + an assumed PV-shaped day, `adapters/energy/static.py`) applies.
"""

import datetime as dt
import uuid
from collections.abc import Sequence
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.energy.base import EnergyLevel, EnergyProfile, Slot, Threshold
from app.adapters.energy.static import (
    DEFAULT_PROFILE,
    StaticEnergyProvider,
    schedule_problems,
    split_by_level,
)
from app.core import outbox
from app.core.clock import clock
from app.core.config import get_settings
from app.core.errors import AppError
from app.modules.energy.events import EnergySettingsChanged
from app.modules.energy.models import ChargingSession, EnergySetting, Equipment
from app.modules.energy.schemas import (
    EnergyOverviewOut,
    EnergySettingsIn,
    EnergySettingsOut,
    EnergySlotOut,
    EnergyThresholdOut,
    EquipmentOut,
    RobotBatteryOut,
)
from app.modules.fleet import service as fleet_service

LEVELS = (1, 2, 3, 4)


# ---------- settings ----------


def _profile(row: EnergySetting) -> EnergyProfile:
    return EnergyProfile(
        thresholds=tuple(
            Threshold(t["level"], float(t["e_min_pct"]), float(t["e_max_pct"]))
            for t in row.thresholds
        ),
        schedule=tuple(
            Slot(dt.time.fromisoformat(s["start"]), dt.time.fromisoformat(s["end"]), s["level"])
            for s in row.schedule
        ),
    )


async def _current_row(session: AsyncSession) -> EnergySetting | None:
    return await session.scalar(
        select(EnergySetting).order_by(EnergySetting.valid_from.desc()).limit(1)
    )


async def provider(session: AsyncSession) -> StaticEnergyProvider:
    """The EnergyProvider for ENERGY_PROVIDER (only `static`: there is no real EMS)."""
    row = await _current_row(session)
    profile = _profile(row) if row is not None else DEFAULT_PROFILE
    return StaticEnergyProvider(profile, get_settings().app_timezone)


async def level_at(session: AsyncSession, t: dt.datetime) -> EnergyLevel:
    return (await provider(session)).level_at(t)


async def next_level_change(session: AsyncSession, t: dt.datetime) -> dt.datetime:
    return (await provider(session)).next_change(t)


def _settings_out(profile: EnergyProfile, updated_at: dt.datetime | None) -> EnergySettingsOut:
    return EnergySettingsOut(
        thresholds=[
            EnergyThresholdOut(level=t.level, e_min_pct=t.e_min_pct, e_max_pct=t.e_max_pct)
            for t in sorted(profile.thresholds, key=lambda t: t.level)
        ],
        schedule=[
            EnergySlotOut(start=s.start, end=s.end, level=s.level)
            for s in sorted(profile.schedule, key=lambda s: s.start)
        ],
        updated_at=updated_at,
    )


def settings_problems(body: EnergySettingsIn) -> list[str]:
    problems = []
    levels = sorted(t.level for t in body.thresholds)
    if levels != list(LEVELS):
        problems.append("thresholds: give each level 1-4 exactly once")
    for t in body.thresholds:
        if t.e_min_pct >= t.e_max_pct:
            problems.append(f"level {t.level}: e_min_pct must be below e_max_pct")
    for s in body.schedule:
        if s.start.second or s.end.second or s.start.microsecond or s.end.microsecond:
            problems.append(f"{s.start}-{s.end}: whole minutes only")
    slots = [Slot(s.start, s.end, s.level) for s in body.schedule]
    return problems + schedule_problems(slots)


async def replace_settings(
    session: AsyncSession, body: EnergySettingsIn, user_id: uuid.UUID | None
) -> EnergySettingsOut:
    problems = settings_problems(body)
    if problems:
        raise AppError(
            "invalid_energy_settings",
            "The energy settings are not valid",
            422,
            details={"problems": problems},
        )
    now = clock.now()
    row = EnergySetting(
        id=uuid.uuid4(),
        thresholds=[t.model_dump(mode="json") for t in body.thresholds],
        schedule=[
            {"start": s.start.strftime("%H:%M"), "end": s.end.strftime("%H:%M"), "level": s.level}
            for s in body.schedule
        ],
        valid_from=now,
        created_by=user_id,
    )
    session.add(row)
    await session.flush()
    outbox.add(session, EnergySettingsChanged(setting_id=row.id))  # planning re-plans
    return _settings_out(_profile(row), now)


async def current_settings(session: AsyncSession) -> EnergySettingsOut:
    row = await _current_row(session)
    if row is None:
        return _settings_out(DEFAULT_PROFILE, None)
    return _settings_out(_profile(row), row.valid_from)


async def _versions(
    session: AsyncSession, before: dt.datetime
) -> list[tuple[dt.datetime, EnergyProfile]]:
    rows = await session.scalars(select(EnergySetting).where(EnergySetting.valid_from < before))
    return [(r.valid_from, _profile(r)) for r in rows]


# ---------- overview ----------


async def overview(session: AsyncSession) -> EnergyOverviewOut:
    energy = await provider(session)
    now = clock.now()
    current = energy.level_at(now)
    robots = await fleet_service.robot_batteries(session)
    last_ended = dict(
        (
            await session.execute(
                select(ChargingSession.robot_id, func.max(ChargingSession.ended_at)).group_by(
                    ChargingSession.robot_id
                )
            )
        ).all()
    )
    equipment = await session.scalars(select(Equipment).order_by(Equipment.type, Equipment.name))
    return EnergyOverviewOut(
        provider=energy.name,
        current_level=current.level,
        current_threshold=EnergyThresholdOut(
            level=current.level, e_min_pct=current.e_min_pct, e_max_pct=current.e_max_pct
        ),
        settings=await current_settings(session),
        equipment=[
            EquipmentOut(id=e.id, name=e.name, type=e.type, specs=e.specs) for e in equipment
        ],
        robots=[
            RobotBatteryOut(
                robot_id=r.id,
                robot_name=r.name,
                model=r.model,
                state=r.state,
                battery_pct=r.battery_pct,
                battery_capacity_wh=r.battery_capacity_wh,
                charging=r.charging,
                last_charge_ended_at=last_ended.get(r.id),
            )
            for r in robots
        ],
    )


# ---------- charging sessions ----------


async def charging_started(
    session: AsyncSession, robot_id: uuid.UUID, at: dt.datetime, battery_pct: float | None
) -> None:
    """Idempotent: at most one open session per robot (partial unique index)."""
    open_ = await session.scalar(
        select(ChargingSession.id).where(
            ChargingSession.robot_id == robot_id, ChargingSession.ended_at.is_(None)
        )
    )
    if open_ is None:
        session.add(ChargingSession(robot_id=robot_id, started_at=at, start_pct=battery_pct))


async def charging_ended(
    session: AsyncSession, robot_id: uuid.UUID, at: dt.datetime, battery_pct: float | None
) -> None:
    row = await session.scalar(
        select(ChargingSession)
        .where(ChargingSession.robot_id == robot_id, ChargingSession.ended_at.is_(None))
        .with_for_update()
    )
    if row is not None:
        row.ended_at = max(at, row.started_at)
        row.end_pct = battery_pct


async def charging_per_level(
    session: AsyncSession, start: dt.datetime, end: dt.datetime
) -> dict[int, float]:
    """Seconds robots spent charging in [start, end), by the L(t) level in force at each moment
    (open sessions count up to `end` or now)."""
    now = clock.now()
    rows = await session.scalars(
        select(ChargingSession).where(
            ChargingSession.started_at < end,
            (ChargingSession.ended_at.is_(None)) | (ChargingSession.ended_at > start),
        )
    )
    versions = await _versions(session, end)
    tz = get_settings().app_timezone
    out: dict[int, float] = {}
    for r in rows:
        a = max(r.started_at, start)
        b = min(r.ended_at or now, end)
        for level, seconds in split_by_level(a, b, versions, tz).items():
            out[level] = out.get(level, 0.0) + seconds
    return out


# ---------- equipment ----------


def equipment_seed(chargers: Sequence[str], robots: Sequence[tuple[str, float]]) -> list[Any]:
    """From the docs: the TR3/TR4 installation manuals (battery, charging base) and the paper
    (charging power, depot PV + EMS). Nothing here is measured on the campus."""
    items: list[tuple[str, str, dict[str, Any]]] = [
        (
            f"Charging base {name}",
            "charging_base",
            {
                "destination": name,
                "connector": "RoboteQ RPBAS90-100 (on the base and the robot)",
                "supply": "Schuko 220 V, 50 Hz",
                "charging_power_w": 512,
                "source": "TR3/TR4 installation manuals; charging power from the paper",
            },
        )
        for name in chargers
    ]
    items += [
        (
            f"Battery {name}",
            "battery",
            {
                "robot": name,
                "chemistry": "LiFePO4",
                "voltage_v": 24,
                "capacity_ah": 24,
                "capacity_wh": capacity_wh,
                "cycles": 6000,
                "source": "TR3/TR4 installation manuals (the paper simulates 537 Wh)",
            },
        )
        for name, capacity_wh in robots
    ]
    items.append(
        (
            "Depot photovoltaics + EMS",
            "pv",
            {
                "levels": 4,
                "slot_minutes": 120,
                "provider": "static",
                "note": "Rooftop PV with an energy management system (paper). No ratings are "
                "known and no real EMS is connected: L(t) comes from the fixed settings.",
            },
        )
    )
    return items


async def seed_equipment(session: AsyncSession) -> tuple[int, int]:
    """(created, already there); matched by name, existing rows are kept as edited."""
    batteries = await fleet_service.robot_batteries(session)
    chargers = sorted({b.charging_destination for b in batteries if b.charging_destination})
    created = existing = 0
    for name, type_, specs in equipment_seed(
        chargers, [(b.name, b.battery_capacity_wh) for b in batteries]
    ):
        if await session.scalar(select(Equipment.id).where(Equipment.name == name)):
            existing += 1
            continue
        session.add(Equipment(name=name, type=type_, specs=specs))
        created += 1
    await session.flush()
    return created, existing
