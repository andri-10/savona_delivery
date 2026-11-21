"""Destination sync: pull the Tactile cloud's destinations into `robot_destinations`. READ-ONLY.

The cloud (Directus) is only ever read: `GET /items/Destination` with each robot's token
(`RobotGateway.list_destinations`; fake robots serve the same listing). Nothing here can POST,
PATCH or DELETE upstream: changes there are permanent and affect the whole fleet (manual,
docs/context/03-robots.md §5).

Locally (one admin action, one transaction after the reads):
- names in the cloud: created, or updated when the pose changed (and no longer stale);
- names two robots disagree on: left as they were, reported as conflicts;
- names gone from the cloud: kept and marked stale when a building, a robot or any mission uses
  them (planning and dispatch refuse stale destinations); deleted otherwise;
- if any robot's listing failed, nothing is marked stale or deleted (the listing is partial).

The cloud is read before the write transaction starts, so no DB transaction stays open across
network calls. Two syncs never interleave (advisory transaction lock).
"""

import asyncio
import logging
import math
import uuid
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.robots.base import Destination, NotSupported, RobotGateway, RobotRef
from app.adapters.robots.base import RobotError as GatewayError
from app.core.clock import clock
from app.core.config import get_settings
from app.core.errors import AppError
from app.modules.customers import service as customers_service
from app.modules.fleet import repository as repo
from app.modules.fleet import service
from app.modules.fleet.models import DestinationSync, RobotDestination
from app.modules.fleet.schemas import DestinationKind, DestinationSyncOut, DestinationSyncStatus

logger = logging.getLogger("app.fleet.destinations")

SYNC_LOCK_ID = 4243
POSE_TOLERANCE = 1e-3  # m / rad: smaller differences are the same pose
MAX_NAME = 100  # robot_destinations.name
MAX_CONFLICTS_KEPT = 50


@dataclass
class _Listing:
    ok: list[list[Destination]]
    failed: int


async def sync_destinations(
    session: AsyncSession, gateway: RobotGateway, *, admin_id: uuid.UUID | None
) -> DestinationSyncOut:
    started = clock.now()
    sources = await _sources(session)
    await session.commit()  # no transaction open while we wait for the cloud
    if not sources:
        await _record_failure(session, started, admin_id, "no robot has a cloud token", 0)
        raise AppError(
            "no_cloud_source",
            "No robot can read the Tactile cloud (no cloud token configured, B7)",
            409,
        )
    listing = await _read(gateway, sources)
    if not listing.ok:
        await _record_failure(
            session, started, admin_id, "the Tactile cloud did not answer", listing.failed
        )
        raise AppError(
            "cloud_unavailable", "The Tactile cloud destination listing could not be read", 502
        )

    await session.execute(text("SELECT pg_advisory_xact_lock(:id)"), {"id": SYNC_LOCK_ID})
    record = await _apply(session, listing, started, admin_id)
    logger.info(
        "Destination sync %s: %d created, %d updated, %d stale, %d deleted, %d conflicts",
        record.status.value,
        record.created,
        record.updated,
        record.stale,
        record.deleted,
        len(record.conflicts),
    )
    return to_out(record)


async def latest(session: AsyncSession) -> DestinationSyncOut:
    record = await repo.latest_destination_sync(session)
    if record is None:
        raise AppError("no_sync_yet", "The destinations were never synced", 404)
    return to_out(record)


def to_out(record: DestinationSync) -> DestinationSyncOut:
    return DestinationSyncOut(
        id=record.id,
        status=record.status,
        started_at=record.started_at,
        synced_at=record.finished_at,
        created=record.created,
        updated=record.updated,
        unchanged=record.unchanged,
        stale=record.stale,
        deleted=record.deleted,
        invalid=record.invalid,
        conflicts=list(record.conflicts),
        sources_ok=record.sources_ok,
        sources_failed=record.sources_failed,
        error=record.error,
    )


# ---------- reading ----------


async def _sources(session: AsyncSession) -> list[RobotRef]:
    """Robots that can read the listing: in fake mode every fake robot; else robots with a cloud
    token (each robot's token sees its own map)."""
    fake = get_settings().robot_mode == "fake"
    refs = [await service.robot_ref(session, r) for r in await repo.list_robots(session)]
    return [r for r in refs if (r.base_url if fake else r.cloud_token is not None)]


async def _read(gateway: RobotGateway, sources: list[RobotRef]) -> _Listing:
    results = await asyncio.gather(
        *(gateway.list_destinations(ref) for ref in sources), return_exceptions=True
    )
    ok: list[list[Destination]] = []
    failed = 0
    for ref, result in zip(sources, results, strict=True):
        if isinstance(result, list):
            ok.append(result)
        elif isinstance(result, NotSupported | GatewayError):
            failed += 1
            logger.warning("Destination listing via %s failed: %s", ref.name, result)
        else:
            failed += 1
            logger.error("Destination listing via %s failed (%s)", ref.name, type(result).__name__)
    return _Listing(ok=ok, failed=failed)


# ---------- applying ----------


def _same_pose(a: Destination | RobotDestination, b: Destination | RobotDestination) -> bool:
    return (
        math.isclose(a.x, b.x, abs_tol=POSE_TOLERANCE)
        and math.isclose(a.y, b.y, abs_tol=POSE_TOLERANCE)
        and math.isclose(a.yaw, b.yaw, abs_tol=POSE_TOLERANCE)
    )


def _merge(listing: _Listing) -> tuple[dict[str, Destination], set[str], int]:
    merged: dict[str, Destination] = {}
    conflicts: set[str] = set()
    invalid = 0
    for items in listing.ok:
        seen: set[str] = set()
        for item in items:
            if not item.name or len(item.name) > MAX_NAME:
                invalid += 1
                continue
            if item.name in seen and not _same_pose(merged[item.name], item):
                conflicts.add(item.name)  # one listing with two poses for one name
            seen.add(item.name)
            known = merged.get(item.name)
            if known is None:
                merged[item.name] = item
            elif not _same_pose(known, item):
                conflicts.add(item.name)
    for name in conflicts:
        merged.pop(name, None)
    return merged, conflicts, invalid


async def _apply(
    session: AsyncSession, listing: _Listing, started: datetime, admin_id: uuid.UUID | None
) -> DestinationSync:
    now = clock.now()
    merged, conflicts, invalid = _merge(listing)
    complete = listing.failed == 0
    record = DestinationSync(
        status=DestinationSyncStatus.succeeded if complete else DestinationSyncStatus.partial,
        started_at=started,
        finished_at=now,
        created=0,
        updated=0,
        unchanged=0,
        stale=0,
        deleted=0,
        invalid=invalid,
        conflicts=sorted(conflicts)[:MAX_CONFLICTS_KEPT],
        sources_ok=len(listing.ok),
        sources_failed=listing.failed,
        triggered_by=admin_id,
    )
    existing = {d.name: d for d in await repo.all_destinations(session)}
    for name, item in merged.items():
        row = existing.get(name)
        if row is None:
            session.add(
                RobotDestination(
                    name=name,
                    x=item.x,
                    y=item.y,
                    yaw=item.yaw,
                    kind=DestinationKind.delivery,  # local: admins decide what it is for
                    synced_at=now,
                    stale=False,
                )
            )
            record.created += 1
            continue
        if _same_pose(row, item) and not row.stale:
            record.unchanged += 1
        else:
            row.x, row.y, row.yaw, row.stale = item.x, item.y, item.yaw, False
            record.updated += 1
        row.synced_at = now

    gone = [d.id for name, d in existing.items() if name not in merged and name not in conflicts]
    if complete and gone:
        # Locked first: a building mapping or a mission being stored right now waits for us,
        # and the usage read below sees everything committed before.
        rows = await repo.lock_destinations(session, gone)
        used = await repo.destinations_used_by_fleet(session, gone)
        used |= set(await customers_service.buildings_for_destinations(session, gone))
        for row in rows:
            if row.id not in used:
                try:
                    async with session.begin_nested():
                        await session.delete(row)
                    record.deleted += 1
                    continue
                except IntegrityError:
                    pass  # referenced after all (mission stop): keep it
            row.stale = True
            record.stale += 1
    session.add(record)
    await session.flush()
    return record


async def _record_failure(
    session: AsyncSession,
    started: datetime,
    admin_id: uuid.UUID | None,
    error: str,
    failed: int,
) -> None:
    session.add(
        DestinationSync(
            status=DestinationSyncStatus.failed,
            started_at=started,
            finished_at=clock.now(),
            created=0,
            updated=0,
            unchanged=0,
            stale=0,
            deleted=0,
            invalid=0,
            conflicts=[],
            sources_ok=0,
            sources_failed=failed,
            error=error,
            triggered_by=admin_id,
        )
    )
    await session.commit()  # kept although the request answers with an error
