"""planner-mock: the backend's reference planner behind the planner HTTP contract (0.1).

    POST /plan     PlanRequest → PlanResponse (what the PhD student's service must do)
    GET  /health   {"status": "ok", "contract_version": "0.1"}

Debug switches (tests and demos; off with PLANNER_MOCK_DEBUG=false):
    POST /debug/mode  {"mode": "slow", "delay_s": 40, "times": 1}
        normal | slow (answers after delay_s) | error (HTTP 500) | malformed (not JSON) |
        wrong_version (contract_version "9.9") | wrong_shape (valid JSON, not the contract);
        `times`: for that many requests, then back to normal (null: until changed)
    GET  /debug/state  mode and how many /plan requests arrived
    POST /debug/reset

PLANNER_MOCK_TOKEN set: /plan needs `Authorization: Bearer <token>` (401 otherwise).
The planner code is the backend's `app/adapters/planner/` (copied into the image), so the mock
always speaks the current contract.
"""

import asyncio
import hmac
from typing import Annotated, Any, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.adapters.planner import reference
from app.adapters.planner.schemas import CONTRACT_VERSION, PlanRequest

Mode = Literal["normal", "slow", "error", "malformed", "wrong_version", "wrong_shape"]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="PLANNER_MOCK_")

    token: SecretStr = SecretStr("")
    debug: bool = True


class ModeIn(BaseModel):
    mode: Mode
    delay_s: float = Field(default=5.0, ge=0, le=600)
    times: int | None = Field(default=None, ge=1)


class State:
    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.mode: Mode = "normal"
        self.delay_s = 5.0
        self.remaining: int | None = None
        self.requests = 0

    def take(self) -> tuple[Mode, float]:
        """The behaviour for this request (and count it down)."""
        self.requests += 1
        mode, delay = self.mode, self.delay_s
        if self.remaining is not None:
            self.remaining -= 1
            if self.remaining <= 0:
                self.mode, self.remaining = "normal", None
        return mode, delay


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()
    state = State()
    app = FastAPI(title="Savona planner-mock", version=CONTRACT_VERSION)
    app.state.mock = state

    def authorized(authorization: Annotated[str | None, Header()] = None) -> None:
        token = settings.token.get_secret_value()
        if not token:
            return
        expected = f"Bearer {token}".encode()
        if not authorization or not hmac.compare_digest(authorization.encode(), expected):
            raise HTTPException(status_code=401, detail="missing or wrong bearer token")

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok", "contract_version": CONTRACT_VERSION}

    @app.post("/plan", dependencies=[Depends(authorized)])
    async def plan(request: PlanRequest) -> Response:
        mode, delay = state.take()
        if mode == "slow":
            await asyncio.sleep(delay)
        elif mode == "error":
            return JSONResponse(status_code=500, content={"detail": "simulated planner error"})
        elif mode == "malformed":
            return Response(content=b'{"missions": [', media_type="application/json")
        elif mode == "wrong_shape":
            return JSONResponse(content={"contract_version": CONTRACT_VERSION, "missions": "x"})
        answer: dict[str, Any] = (await asyncio.to_thread(reference.plan, request)).model_dump(
            mode="json"
        )
        if mode == "wrong_version":
            answer["contract_version"] = "9.9"
        answer.setdefault("meta", {})["planner"] = "planner-mock (reference)"
        return JSONResponse(content=answer)

    if settings.debug:

        @app.post("/debug/mode")
        async def set_mode(body: ModeIn) -> dict[str, Any]:
            state.mode, state.delay_s, state.remaining = body.mode, body.delay_s, body.times
            return {"mode": state.mode, "delay_s": state.delay_s, "times": state.remaining}

        @app.get("/debug/state")
        async def get_state() -> dict[str, Any]:
            return {
                "mode": state.mode,
                "delay_s": state.delay_s,
                "times": state.remaining,
                "requests": state.requests,
            }

        @app.post("/debug/reset")
        async def reset() -> dict[str, bool]:
            state.reset()
            return {"reset": True}

    return app


app = create_app()
