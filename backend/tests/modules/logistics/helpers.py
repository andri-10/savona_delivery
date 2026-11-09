import uuid
from typing import Any

from httpx import AsyncClient

ARRIVALS = "/api/v1/courier/van-arrivals"


def key() -> dict[str, str]:
    return {"Idempotency-Key": str(uuid.uuid4())}


async def announce(client: AsyncClient, headers: dict[str, str]) -> str:
    res = await client.post(
        ARRIVALS, headers=headers | key(), json={"expected_at": "2026-11-20T10:00:00Z"}
    )
    assert res.status_code == 201, res.text
    return str(res.json()["id"])


def row(code: str, email: str = "nobody@example.org", **extra: Any) -> dict[str, Any]:
    return {"tracking_code": code, "recipient_email": email, "weight_kg": 1.5, **extra}


async def add(
    client: AsyncClient, headers: dict[str, str], arrival_id: str, rows: list[dict[str, Any]]
) -> dict[str, Any]:
    res = await client.post(
        f"{ARRIVALS}/{arrival_id}/parcels", headers=headers | key(), json={"parcels": rows}
    )
    assert res.status_code == 201, res.text
    body: dict[str, Any] = res.json()
    return body


async def arrive(client: AsyncClient, headers: dict[str, str], arrival_id: str) -> None:
    res = await client.post(f"{ARRIVALS}/{arrival_id}/arrive", headers=headers | key())
    assert res.status_code == 200, res.text
