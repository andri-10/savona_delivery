"""HTTP PlannerClient (PLANNER_MODE=http): one request per run, never retried, every failure
a fixed message; the planner's answer is never trusted beyond the contract."""

import json
from typing import Any

import httpx
import pytest
from pydantic import SecretStr, ValidationError

from app.adapters.planner import reference
from app.adapters.planner.base import PlannerError
from app.adapters.planner.examples import example_request
from app.adapters.planner.http_client import MAX_RESPONSE_BYTES, HttpPlanner
from app.core.config import Settings, get_settings


class Recorder:
    """A mock planner service: answers with `respond(request)` and records every call."""

    def __init__(self, respond: Any) -> None:
        self.respond = respond
        self.calls: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        result = self.respond(request)
        if isinstance(result, Exception):
            raise result
        return result  # type: ignore[no-any-return]


def planner(rec: Recorder, **settings: Any) -> HttpPlanner:
    cfg = get_settings().model_copy(update={"planner_url": "http://planner.test:8100", **settings})
    return HttpPlanner(cfg, transport=httpx.MockTransport(rec))


def reference_answer(request: httpx.Request) -> httpx.Response:
    from app.adapters.planner.schemas import PlanRequest

    plan = reference.plan(PlanRequest.model_validate_json(request.content))
    return httpx.Response(200, json=plan.model_dump(mode="json"))


async def test_the_request_is_posted_to_plan_and_the_answer_parsed() -> None:
    rec = Recorder(reference_answer)
    req = example_request()

    answer = await planner(rec, planner_token=SecretStr("tok-abc")).plan(req)

    (call,) = rec.calls
    assert (call.method, str(call.url)) == ("POST", "http://planner.test:8100/plan")
    assert call.headers["authorization"] == "Bearer tok-abc"
    assert json.loads(call.content)["contract_version"] == "0.1"
    assert answer == reference.plan(req)


async def test_no_token_no_authorization_header() -> None:
    rec = Recorder(reference_answer)

    await planner(rec).plan(example_request())

    assert "authorization" not in rec.calls[0].headers


@pytest.mark.parametrize(
    ("respond", "message"),
    [
        (lambda r: httpx.Response(500, text="Traceback ... secret"), "answered HTTP 500"),
        (lambda r: httpx.Response(307, headers={"location": "http://evil.test/plan"}), "HTTP 307"),
        (lambda r: httpx.ReadTimeout("slow", request=r), "did not answer in time"),
        (lambda r: httpx.ConnectError("refused", request=r), "could not be reached"),
        (lambda r: httpx.Response(200, text="<html>oops</html>"), "not JSON"),
        (lambda r: httpx.Response(200, json=[1, 2]), "not a JSON object"),
        (
            lambda r: httpx.Response(200, json={"contract_version": "0.2", "missions": []}),
            "contract version is not 0.1",
        ),
        (
            lambda r: httpx.Response(200, json={"contract_version": "0.1", "missions": "x"}),
            "does not match the contract",
        ),
        (
            lambda r: httpx.Response(200, content=b" " * (MAX_RESPONSE_BYTES + 1)),
            "too large",
        ),
    ],
    ids=[
        "500",
        "redirect",
        "timeout",
        "unreachable",
        "html",
        "array",
        "version",
        "shape",
        "too-large",
    ],
)
async def test_every_failure_is_one_call_and_a_fixed_message(respond: Any, message: str) -> None:
    rec = Recorder(respond)

    with pytest.raises(PlannerError) as err:
        await planner(rec).plan(example_request())

    assert message in str(err.value)
    assert "secret" not in str(err.value) and "evil" not in str(err.value)
    assert len(rec.calls) == 1  # never retried, redirects never followed


async def test_health() -> None:
    ok = Recorder(lambda r: httpx.Response(200, json={"status": "ok"}))
    down = Recorder(lambda r: httpx.ConnectError("refused", request=r))

    assert await planner(ok).health() is True
    assert await planner(down).health() is False
    assert str(ok.calls[0].url) == "http://planner.test:8100/health"


@pytest.mark.parametrize(
    "url",
    [
        "ftp://planner:21",
        "planner:8100",
        "http://user:pw@planner:8100",
        "http://p:8100/?k=v",
        "http://planner:abc",
    ],
)
def test_planner_url_must_be_plain_http(url: str) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, planner_url=url)


def test_the_planner_token_is_a_redacted_secret() -> None:
    settings = Settings(_env_file=None, planner_token=SecretStr("tok-very-secret"))

    assert "tok-very-secret" not in repr(settings)
    assert "tok-very-secret" in settings.secret_values()


async def test_health_never_raises_and_never_reads_the_body() -> None:
    slow = Recorder(lambda r: httpx.ReadTimeout("slow", request=r))
    weird = Recorder(lambda r: ValueError("anything at all"))

    assert await planner(slow).health() is False
    assert await planner(weird).health() is False


async def test_the_client_ignores_proxy_settings_and_asks_for_uncompressed_answers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.test:3128")
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.test:3128")
    rec = Recorder(reference_answer)

    await planner(rec).plan(example_request())

    assert rec.calls[0].headers["accept-encoding"] == "identity"
    assert planner(rec)._client()._trust_env is False
