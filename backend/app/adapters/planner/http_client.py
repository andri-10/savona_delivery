"""PlannerClient for the PhD student's planner service (PLANNER_MODE=http, blocker B2).

    POST {PLANNER_URL}/plan    body: PlanRequest (contract 0.1)  →  PlanResponse
    GET  {PLANNER_URL}/health  optional, logged at worker start

- One request per planning run, never retried here or by httpx: a failure ends the run as FAILED
  with a `planner_failed` alert and nothing changes (parcels stay AT_DEPOT). The next trigger
  (an event, an admin, the periodic rescan) plans again.
- PLANNER_TIMEOUT_S bounds the whole call; the orchestrator also cancels a run past it.
- Optional `Authorization: Bearer <PLANNER_TOKEN>` (from .env, never logged). Redirects are not
  followed, so the token only goes to PLANNER_URL.
- The answer must be JSON in the contract (`contract_version` "0.1") and at most 5 MB. Error
  messages are fixed texts: nothing from the planner's answer is stored or logged.
- A valid answer is still only a proposal: planning checks it and every mission passes
  `validate_mission()` before it can reach a robot.
"""

import json
import logging
from typing import Any

import httpx
from pydantic import ValidationError

from app.adapters.planner.base import PlannerError
from app.adapters.planner.schemas import CONTRACT_VERSION, PlanRequest, PlanResponse
from app.core.config import Settings

logger = logging.getLogger("app.planner.http")

MAX_RESPONSE_BYTES = 5 * 1024 * 1024


class HttpPlanner:
    name = "http"

    def __init__(self, settings: Settings, transport: httpx.AsyncBaseTransport | None = None):
        self._url = settings.planner_url.rstrip("/")
        self._timeout = settings.planner_timeout_s
        token = settings.planner_token.get_secret_value()
        self._headers = {"Authorization": f"Bearer {token}"} if token else {}
        self._transport = transport

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            timeout=self._timeout,
            transport=self._transport,
            follow_redirects=False,
            headers=self._headers,
        )

    async def plan(self, request: PlanRequest) -> PlanResponse:
        body = request.model_dump(mode="json")
        try:
            async with self._client() as client:
                async with client.stream("POST", f"{self._url}/plan", json=body) as res:
                    status = res.status_code
                    raw = await _read_limited(res)
        except httpx.TimeoutException as exc:
            raise PlannerError("the planner did not answer in time") from exc
        except httpx.HTTPError as exc:
            raise PlannerError("the planner could not be reached") from exc
        if status != 200:
            raise PlannerError(f"the planner answered HTTP {status}")
        return parse_response(raw)

    async def health(self) -> bool:
        try:
            async with self._client() as client:
                res = await client.get(f"{self._url}/health")
        except httpx.HTTPError:
            return False
        return res.status_code == 200


async def _read_limited(res: httpx.Response) -> bytes:
    chunks: list[bytes] = []
    size = 0
    async for chunk in res.aiter_bytes():
        size += len(chunk)
        if size > MAX_RESPONSE_BYTES:
            raise PlannerError("the planner's answer is too large")
        chunks.append(chunk)
    return b"".join(chunks)


def parse_response(raw: bytes) -> PlanResponse:
    try:
        data: Any = json.loads(raw)
    except ValueError as exc:
        raise PlannerError("the planner's answer is not JSON") from exc
    if not isinstance(data, dict):
        raise PlannerError("the planner's answer is not a JSON object")
    version = data.get("contract_version")
    if version != CONTRACT_VERSION:
        shown = version[:10] if isinstance(version, str) else type(version).__name__
        raise PlannerError(f"planner contract version {shown!r}, expected {CONTRACT_VERSION!r}")
    try:
        return PlanResponse.model_validate(data)
    except ValidationError as exc:
        raise PlannerError("the planner's answer does not match the contract") from exc
