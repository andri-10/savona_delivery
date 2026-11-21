"""The worker container's healthcheck reads the heartbeat file the worker touches."""

import time
from pathlib import Path

import pytest

from app.workers import healthcheck


def test_the_worker_is_healthy_only_with_a_recent_heartbeat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(healthcheck, "HEARTBEAT_FILE", tmp_path / "beat")
    assert not healthcheck.healthy()  # never started

    healthcheck.beat()
    now = time.time()
    assert healthcheck.healthy(now)
    assert not healthcheck.healthy(now + healthcheck.MAX_AGE_S + 1)
