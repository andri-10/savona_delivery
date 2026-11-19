"""Admin planning endpoints and the planning.run stream event."""

import uuid
from datetime import timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.energy.models import ChargingSession
from app.modules.fleet.models import Mission, MissionStop, MissionStopParcel, RobotSample
from app.modules.fleet.schemas import MissionState, MissionType, RobotState
from app.modules.identity.schemas import Role
from app.modules.parcels.models import Parcel, ParcelEvent
from app.modules.parcels.schemas import ParcelState
from app.modules.planning.schemas import PlanningTrigger
from app.workers.dispatcher import Dispatcher
from tests.factories import headers_for, make_user
from tests.modules.notifications.helpers import drain, open_stream
from tests.modules.planning.test_orchestrator import World

PLANNING = "/api/v1/admin/planning"


@pytest.fixture
async def admin(client: AsyncClient, db_session: AsyncSession) -> dict[str, str]:
    return await headers_for(client, await make_user(db_session, Role.admin))


async def test_manual_trigger_is_queued_and_coalesced(
    client: AsyncClient, admin: dict[str, str]
) -> None:
    first = await client.post(f"{PLANNING}/trigger", headers=admin, json={"reason": "test"})
    second = await client.post(f"{PLANNING}/trigger", headers=admin, json={"dry_run": True})

    assert first.status_code == second.status_code == 202
    assert (first.json()["coalesced"], second.json()["coalesced"]) == (False, True)
    status = (await client.get(f"{PLANNING}/status", headers=admin)).json()
    assert status["pending_triggers"] == 2
    assert status["state"] == "idle" and status["planner_mode"] == "reference"
    assert status["last_run"] is None


async def test_runs_list_and_detail(
    client: AsyncClient,
    admin: dict[str, str],
    world: World,
) -> None:
    await world.robot("tr3-a")
    parcel = await world.parcel("B1")
    await world.trigger(PlanningTrigger.ParcelsArrived)
    run = await world.plan()
    run_id = run.id

    listing = await client.get(f"{PLANNING}/runs", headers=admin)
    filtered = await client.get(f"{PLANNING}/runs", headers=admin, params={"status": "FAILED"})
    detail = await client.get(f"{PLANNING}/runs/{run_id}", headers=admin)
    status = (await client.get(f"{PLANNING}/status", headers=admin)).json()

    (item,) = listing.json()["items"]
    assert (item["status"], item["missions_planned"], item["dry_run"]) == ("SUCCEEDED", 1, False)
    assert filtered.json()["total"] == 0
    body = detail.json()
    assert body["request"]["contract_version"] == "0.1"
    assert body["response"]["missions"][0]["stops"][0]["parcel_ids"] == [parcel]
    assert len(body["mission_ids"]) == 1 and body["validation_errors"] == []
    assert status["last_run"]["id"] == str(run_id) and status["last_update"] is not None
    assert (await client.get(f"{PLANNING}/runs/{uuid.uuid4()}", headers=admin)).status_code == 404


async def test_planning_endpoints_are_admin_only(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    courier = await headers_for(client, await make_user(db_session, Role.courier))
    for method, path in (
        ("GET", "/status"),
        ("GET", "/runs"),
        ("POST", "/trigger"),
        ("GET", "/kpis"),
    ):
        res = await client.request(method, f"{PLANNING}{path}", headers=courier, json={})
        assert res.status_code == 403, path


async def test_admins_see_planning_runs_on_the_live_stream(
    client: AsyncClient,
    db_session: AsyncSession,
    world: World,
    dispatcher: Dispatcher,
) -> None:
    await world.robot("tr3-a")
    await world.trigger()
    await world.plan()
    await drain(dispatcher)
    admin_user = await make_user(db_session, Role.admin)

    events = await open_stream(client, admin_user, last_event_id=0)

    runs = [e["data"]["run"] for e in events if e["event"] == "planning.run"]
    assert [r["status"] for r in runs][-1] in ("SUCCEEDED", "SKIPPED")


# ---------- KPIs ----------


async def test_kpis_from_our_records(
    client: AsyncClient,
    admin: dict[str, str],
    world: World,
) -> None:
    robot_id = await world.robot("tr3-a")
    now = world.clock.now()
    delivered = await world.parcel("B1")
    failed = await world.parcel("B2")
    session = world.session
    for pid, minutes in ((delivered, 40), (failed, 30)):
        parcel = await session.get(Parcel, uuid.UUID(pid))
        assert parcel is not None
        parcel.arrived_at = now - timedelta(minutes=minutes)
    (await session.get(Parcel, uuid.UUID(delivered))).state = ParcelState.DELIVERED  # type: ignore[union-attr]
    session.add(
        ParcelEvent(
            parcel_id=uuid.UUID(failed), state=ParcelState.FAILED, at=now - timedelta(minutes=1)
        )
    )
    mission = Mission(
        robot_id=robot_id,
        type=MissionType.delivery,
        state=MissionState.COMPLETED,
        started_at=now - timedelta(minutes=30),
        finished_at=now - timedelta(minutes=10),
    )
    session.add(mission)
    await session.flush()
    b1 = await world._dest("B1_ENTRANCE")
    stop = MissionStop(
        mission_id=mission.id, seq=1, destination_id=b1.id, arrived_at=now - timedelta(minutes=25)
    )
    session.add(stop)
    await session.flush()
    session.add(MissionStopParcel(stop_id=stop.id, parcel_id=uuid.UUID(delivered)))
    # Online 40 min (a sample every 10 s), then offline for 10 min: that part does not count.
    for i in range(241):
        session.add(
            RobotSample(
                robot_id=robot_id,
                ts=now - timedelta(minutes=50, seconds=-10 * i),
                state=RobotState.IDLE,
            )
        )
    for i in range(1, 60):
        session.add(
            RobotSample(
                robot_id=robot_id,
                ts=now - timedelta(minutes=10, seconds=-10 * i),
                state=RobotState.OFFLINE,
            )
        )
    session.add(
        ChargingSession(
            robot_id=robot_id,
            started_at=now - timedelta(minutes=55),
            ended_at=now - timedelta(minutes=45),
        )
    )
    await session.commit()

    body = (
        await client.get(
            f"{PLANNING}/kpis",
            headers=admin,
            params={"from": (now - timedelta(hours=1)).isoformat(), "to": now.isoformat()},
        )
    ).json()

    assert (body["parcels_total"], body["parcels_delivered"], body["parcels_failed"]) == (2, 1, 1)
    assert body["undelivered_pct"] == 50.0
    assert body["completion_rate"] == 1.0
    assert body["avg_waiting_time"] == {"overall_s": 900.0, "open_s": 900.0, "locked_s": None}
    assert body["fleet_travel_time_s"] == 1200.0
    (robot,) = body["robots"]
    # Mission time / online time: 40 min of samples plus the 10 s up to the first offline
    # reading; the offline stretch itself does not count.
    assert robot["missions"] == 1 and robot["utilization"] == pytest.approx(1200 / 2410, abs=1e-3)
    # 08:05-08:15 UTC = 09:05-09:15 in Savona: level 3 in the default schedule.
    assert body["charging_per_level"] == [
        {"level": 1, "charging_time_s": 0.0},
        {"level": 2, "charging_time_s": 0.0},
        {"level": 3, "charging_time_s": 600.0},
        {"level": 4, "charging_time_s": 0.0},
    ]
    assert body["avg_delivery_delay_s"] is None  # nobody had time windows


async def test_kpis_default_to_today_and_refuse_long_ranges(
    client: AsyncClient, admin: dict[str, str]
) -> None:
    today = await client.get(f"{PLANNING}/kpis", headers=admin)
    assert today.status_code == 200 and today.json()["parcels_total"] == 0
    too_long = await client.get(
        f"{PLANNING}/kpis", headers=admin, params={"from": "2026-01-01T00:00:00Z"}
    )
    assert too_long.status_code == 422


@pytest.mark.parametrize("path", ["/api/v1/admin/planning/kpis", "TELEMETRY"])
async def test_times_without_an_offset_are_refused_not_a_500(
    client: AsyncClient, db_session: AsyncSession, admin: dict[str, str], path: str
) -> None:
    from tests.factories import make_robot

    if path == "TELEMETRY":
        path = f"/api/v1/admin/robots/{(await make_robot(db_session)).id}/telemetry"

    res = await client.get(path, headers=admin, params={"from": "2026-11-17T00:00:00"})

    assert res.status_code == 422 and res.json()["code"] == "invalid_datetime"


async def test_delivery_delay_against_the_customers_time_windows(
    client: AsyncClient, admin: dict[str, str], world: World
) -> None:
    """Window 10:00-11:00 Savona time (09:00-10:00 UTC). One parcel is collected inside it,
    the other 30 min after it closed: mean delay 15 min."""
    import datetime as dt

    from app.modules.customers.models import TimeWindow
    from app.modules.fleet.schemas import StopOutcome

    robot_id = await world.robot("tr3-a")
    now = world.clock.now()  # 09:00 UTC
    session = world.session
    on_time, late = await world.parcel("B1"), await world.parcel("B1")
    for pid in (on_time, late):
        parcel = await session.get(Parcel, uuid.UUID(pid))
        assert parcel is not None and parcel.customer_id is not None
        session.add(
            TimeWindow(
                customer_id=parcel.customer_id,
                on_date=dt.date(2026, 11, 20),
                start_time=dt.time(10),
                end_time=dt.time(11),
            )
        )
    mission = Mission(robot_id=robot_id, type=MissionType.delivery, state=MissionState.COMPLETED)
    session.add(mission)
    await session.flush()
    b1 = await world._dest("B1_ENTRANCE")
    for seq, (pid, at) in enumerate(
        ((on_time, now + timedelta(minutes=20)), (late, now + timedelta(minutes=90))), 1
    ):
        stop = MissionStop(
            mission_id=mission.id,
            seq=seq,
            destination_id=b1.id,
            arrived_at=at,
            outcome=StopOutcome.CONFIRMED,
        )
        session.add(stop)
        await session.flush()
        session.add(MissionStopParcel(stop_id=stop.id, parcel_id=uuid.UUID(pid)))
    await session.commit()

    body = (
        await client.get(
            f"{PLANNING}/kpis",
            headers=admin,
            params={"from": now.isoformat(), "to": (now + timedelta(hours=2)).isoformat()},
        )
    ).json()

    assert body["avg_delivery_delay_s"] == 900.0
