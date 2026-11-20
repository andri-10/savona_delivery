"""Demo data: `uv run python -m app.seed` (idempotent; matches rows by name or email).

Loads the campus map (robot destinations + buildings) so customer sign-up works on a fresh
database, the energy equipment from the docs (charging bases, batteries, depot PV/EMS), the demo
fleet from ROBOTS_CONFIG (2 x TR3 + 1 x TR4 on the docker fake robots
unless a local robots.yaml says otherwise) and one verified demo account per role (only with
fake robots, never in prod).
Existing robots and accounts are never overwritten.

Demo passwords come from DEMO_PASSWORD in `.env`; without it each new account gets a random
password that is printed once to the console and stored nowhere else.
"""

import asyncio
import json
import secrets
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.core.db import dispose_engine, get_sessionmaker
from app.core.logging import configure_logging
from app.modules.customers import service as customers_service
from app.modules.energy import service as energy_service
from app.modules.fleet import service as fleet_service
from app.modules.fleet.robots_config import load_robots_config
from app.modules.fleet.schemas import DestinationKind
from app.modules.identity import service as identity_service
from app.modules.identity.schemas import Role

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


@dataclass(frozen=True)
class DemoAccount:
    role: Role
    email: str
    created: bool
    generated_password: str | None  # only when created without DEMO_PASSWORD


async def seed_demo_users(session: AsyncSession, settings: Settings) -> list[DemoAccount]:
    """One verified account per role; the customer lives in the first campus building.
    Needs the campus (seed_campus). Nothing in prod or with real robots."""
    if settings.app_env == "prod" or settings.robot_mode != "fake":
        return []
    building_name = load_campus_map()["buildings"][0]["name"]
    building_id = await customers_service.building_id_by_name(session, building_name)
    accounts = []
    for role, email, extra in (
        (Role.customer, settings.demo_customer_email, {"building_id": building_id}),
        (Role.courier, settings.demo_courier_email, {"company_name": "Riviera Express"}),
        (Role.admin, settings.demo_admin_email, {}),
    ):
        fixed = settings.demo_password.get_secret_value()
        password = fixed or secrets.token_urlsafe(12)
        _, created = await identity_service.ensure_demo_user(
            session, role, email, password, display_name=f"Demo {role.value}", **extra
        )
        accounts.append(
            DemoAccount(role, email, created, password if created and not fixed else None)
        )
    return accounts


async def main(demo_users: bool = True) -> None:
    settings = get_settings()
    if settings.demo_password.get_secret_value() and len(settings.demo_password) < 10:
        raise SystemExit("error: DEMO_PASSWORD needs at least 10 characters")
    async with get_sessionmaker()() as session:
        destinations, buildings = await seed_campus(session)
        created, existing = await seed_robots(session)
        equipment, _ = await energy_service.seed_equipment(session)
        accounts = await seed_demo_users(session, settings) if demo_users else []
        await session.commit()
    await dispose_engine()
    print(
        f"Seeded {destinations} robot destinations, {buildings} buildings and "
        f"{created} robots ({existing} already there), {equipment} new equipment rows."
    )
    for a in accounts:
        if not a.created:
            print(f"Demo {a.role.value}: {a.email} (already there, password unchanged)")
        elif a.generated_password:
            # Printed once, on purpose: the only copy (never logged, never stored in clear).
            print(f"Demo {a.role.value}: {a.email}  password: {a.generated_password}")
        else:
            print(f"Demo {a.role.value}: {a.email}  password: DEMO_PASSWORD from .env")


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(prog="python -m app.seed")
    parser.add_argument(
        "--no-demo-users", action="store_true", help="campus and robots only (e2e scenario)"
    )
    configure_logging(get_settings())
    asyncio.run(main(demo_users=not parser.parse_args().no_demo_users))
