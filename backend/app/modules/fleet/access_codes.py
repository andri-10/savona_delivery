"""TR4 access codes (D13, B1): one random code per locked mission stop.

    issued     when the mission is planned (`plan_mission`), CSPRNG, stored keyed-hashed and
               Fernet-encrypted; the plaintext lives only in memory
    sent       in `execute_mission` by dispatch, in the field the adapter knows (B1)
    shown      to the parcel's owner only, while the mission is DISPATCHED / IN_PROGRESS and the
               robot has not left the stop yet
    retired    when the stop or the mission ends: `expires_at` set, ciphertext wiped

The code never goes into logs, events, outbox payloads, stream messages, notifications, emails or
admin views. Nothing here imports another module's service, so the parcels module can use it.
"""

import secrets
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import Select, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import crypto
from app.modules.fleet.models import AccessCode, Mission, MissionStop, MissionStopParcel
from app.modules.fleet.schemas import MissionState, Shelf

# D13: random 6 digits. TODO(B1): confirm the TR4 keypad format with the TR4 developer manual.
CODE_DIGITS = 6
# The robot has the code (and drives) from the dispatch on; DISPATCHING may never have reached it.
VISIBLE_IN = (MissionState.DISPATCHED, MissionState.IN_PROGRESS)


def new_code() -> str:
    return f"{secrets.randbelow(10**CODE_DIGITS):0{CODE_DIGITS}d}"


def issue(session: AsyncSession, stop: MissionStop) -> None:
    """A fresh code for a locked stop (a re-planned parcel gets a new stop, so a new code)."""
    code = new_code()
    session.add(
        AccessCode(
            stop_id=stop.id, code_hash=crypto.keyed_hash(code), code_encrypted=crypto.encrypt(code)
        )
    )


@dataclass(frozen=True)
class MissionCode:
    """The code `execute_mission` carries. Kept out of reprs so a log line cannot show it."""

    stop_seq: int
    code: str = field(repr=False)


async def for_dispatch(session: AsyncSession, mission_id: uuid.UUID) -> list[MissionCode]:
    """Codes of the mission's locked stops that are still live and readable (a ciphertext made
    with a rotated key is dropped: validation then refuses the mission as access_code_missing)."""
    rows = await session.execute(
        select(MissionStop.seq, AccessCode.code_encrypted)
        .join(AccessCode, AccessCode.stop_id == MissionStop.id)
        .where(
            MissionStop.mission_id == mission_id,
            MissionStop.shelf == Shelf.locked,
            AccessCode.code_encrypted.is_not(None),
            AccessCode.expires_at.is_(None),
        )
        .order_by(MissionStop.seq)
    )
    out: list[MissionCode] = []
    for seq, token in rows:
        code = crypto.decrypt(token) if token else None
        if code is not None:
            out.append(MissionCode(seq, code))
    return out


async def retire(
    session: AsyncSession, mission_id: uuid.UUID, at: datetime, *, stop_seq: int | None = None
) -> int:
    """The stop (or the whole mission) is over: the code stops working for the owner. Idempotent."""
    stops = select(MissionStop.id).where(MissionStop.mission_id == mission_id)
    if stop_seq is not None:
        stops = stops.where(MissionStop.seq == stop_seq)
    result = await session.execute(
        update(AccessCode)
        .where(
            AccessCode.stop_id.in_(stops),
            or_(AccessCode.code_encrypted.is_not(None), AccessCode.expires_at.is_(None)),
        )
        .values(code_encrypted=None, expires_at=at)
        .execution_options(synchronize_session=False)
    )
    return int(result.rowcount or 0)  # type: ignore[attr-defined]


def _live_for(parcel_ids: Sequence[uuid.UUID]) -> Select[uuid.UUID, str | None]:
    return (
        select(MissionStopParcel.parcel_id, AccessCode.code_encrypted)
        .join(MissionStop, MissionStop.id == MissionStopParcel.stop_id)
        .join(Mission, Mission.id == MissionStop.mission_id)
        .join(AccessCode, AccessCode.stop_id == MissionStop.id)
        .where(
            MissionStopParcel.parcel_id.in_(parcel_ids),
            MissionStop.shelf == Shelf.locked,
            MissionStop.left_at.is_(None),
            Mission.state.in_(VISIBLE_IN),
            AccessCode.code_encrypted.is_not(None),
            AccessCode.expires_at.is_(None),
        )
    )


async def live_for_parcels(
    session: AsyncSession, parcel_ids: Sequence[uuid.UUID]
) -> set[uuid.UUID]:
    """Parcels whose owner can fetch a code right now (without decrypting anything)."""
    if not parcel_ids:
        return set()
    return {pid for pid, _ in await session.execute(_live_for(parcel_ids))}


async def for_owner(session: AsyncSession, parcel_id: uuid.UUID) -> str | None:
    """The live code of the parcel's locked stop. The caller has checked ownership and that the
    parcel is OUT_FOR_DELIVERY."""
    row = (await session.execute(_live_for([parcel_id]).limit(1))).first()
    return crypto.decrypt(row[1]) if row is not None and row[1] else None
