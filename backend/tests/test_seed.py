from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.customers.models import Building
from app.modules.fleet.models import RobotDestination
from app.seed import load_campus_map, seed_campus


def test_every_seed_building_points_to_a_seed_destination() -> None:
    campus = load_campus_map()
    names = {d["name"] for d in campus["destinations"]}

    assert {b["destination"] for b in campus["buildings"]} <= names
    assert {d["kind"] for d in campus["destinations"]} == {"parking", "charging", "delivery"}


async def test_seed_is_idempotent_and_maps_buildings(db_session: AsyncSession) -> None:
    await seed_campus(db_session)
    await seed_campus(db_session)

    buildings = await db_session.scalar(select(func.count()).select_from(Building))
    unmapped = await db_session.scalar(
        select(func.count()).select_from(Building).where(Building.destination_id.is_(None))
    )
    destinations = await db_session.scalar(select(func.count()).select_from(RobotDestination))

    assert buildings == 5
    assert unmapped == 0
    assert destinations == 9
