"""Demo data: `uv run python -m app.seed` (idempotent; matches rows by name).

Loads the campus map (robot destinations + buildings) so customer sign-up works on a fresh
database, and the demo fleet from ROBOTS_CONFIG (2 x TR3 + 1 x TR4 on the docker fake robots
unless a local robots.yaml says otherwise). Existing robots are never overwritten.
"""

import asyncio
import json
from pathlib import Path
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.db import dispose_engine, get_sessionmaker
from app.core.logging import configure_logging
from app.modules.customers import service as customers_service
from app.modules.fleet import service as fleet_service
from app.modules.fleet.robots_config import load_robots_config
from app.modules.fleet.schemas import DestinationKind

CAMPUS_MAP = Path(__file__).parent / "seed_data" / "campus_map.json"


def load_campus_map() -> dict[str, Any]:
    data: dict[str, Any] = json.loads(CAMPUS_MAP.read_text(encoding="utf-8"))
    return data


async def seed_campus(session: AsyncSession) -> tuple[int, int]:
    campus = load_campus_map()
    destinations = {}
    for d in campus["destinations"]:
        destinations[d["name"]] = await fleet_service.upsert_destination(
            session,
            name=d["name"],
            x=d["x"],
            y=d["y"],
            yaw=d["yaw"],
            kind=DestinationKind(d["kind"]),
        )
    for b in campus["buildings"]:
        await customers_service.upsert_building(
            session,
            name=b["name"],
            campus_x=b["campus_x"],
            campus_y=b["campus_y"],
            destination_id=destinations[b["destination"]].id,
        )
    return len(campus["destinations"]), len(campus["buildings"])


async def seed_robots(session: AsyncSession) -> tuple[int, int]:
    """(created, already there). Needs the campus destinations (return/charging points)."""
    created = existing = 0
    for cfg in load_robots_config(get_settings().robots_config):
        _, new = await fleet_service.ensure_robot(session, cfg)
        created, existing = created + new, existing + (not new)
    return created, existing


async def main() -> None:
    async with get_sessionmaker()() as session:
        destinations, buildings = await seed_campus(session)
        created, existing = await seed_robots(session)
        await session.commit()
    await dispose_engine()
    print(
        f"Seeded {destinations} robot destinations, {buildings} buildings and "
        f"{created} robots ({existing} already there)."
    )


if __name__ == "__main__":
    configure_logging(get_settings())
    asyncio.run(main())
