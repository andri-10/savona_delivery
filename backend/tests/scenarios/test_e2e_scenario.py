"""The end-to-end delivery scenario (scripts/e2e_scenario.py) as a test against the docker stack.

Opt-in, never against real robots:

    docker compose up -d --build
    cd backend && E2E_API_URL=http://localhost:8000 \
        uv run pytest -q tests/scenarios/test_e2e_scenario.py

It needs a clean database (no open mission, no parcel waiting) and the fake robots on
localhost:18081-18083 (E2E_FAKE_ROBOT_URLS to change them: the whole fleet, unlike the
FAKE_ROBOT_URLS of the other scenario tests). Do not run it together with
tests/scenarios/test_fake_robot_scenarios.py: those freeze the fake robots' clocks.
"""

import os

import pytest

from scripts.e2e_scenario import Config, run

API = os.environ.get("E2E_API_URL")

pytestmark = pytest.mark.skipif(not API, reason="set E2E_API_URL to run against the docker stack")


async def test_courier_to_customer_with_a_timeout_a_replan_and_a_charging_decision() -> None:
    assert API is not None
    fakes = os.environ.get("E2E_FAKE_ROBOT_URLS")
    cfg = Config(
        api=API.rstrip("/"),
        mailpit=os.environ.get("E2E_MAILPIT_URL", Config.mailpit),
        fake_robots=tuple(u.strip() for u in fakes.split(",")) if fakes else Config.fake_robots,
        log=lambda _: None,
        planner=os.environ.get("E2E_PLANNER") or None,
    )

    passed = await run(cfg)

    assert len(passed) == 17, passed
