"""API contract guard rails (phase 0.5): every route is guarded or explicitly public, anonymous
callers get 401, stubs answer 501 in the error format, and the exported contract is current."""

import re
from collections.abc import AsyncIterator
from uuid import uuid4

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.dependencies.models import Dependant
from fastapi.routing import RouteContext, iter_route_contexts
from httpx import ASGITransport, AsyncClient

from app.core.config import REPO_DIR
from app.export_openapi import REQUIREMENTS, outputs
from app.main import API_PREFIX, create_app
from app.modules.identity.deps import CurrentUser, require_role
from app.modules.identity.schemas import Role

APP = create_app()
SPEC = APP.openapi()
OPERATIONS = [
    (method.upper(), path, op)
    for path, item in SPEC["paths"].items()
    for method, op in item.items()
]


def _concrete(path: str) -> str:
    return re.sub(r"\{[^}]+\}", str(uuid4()), path)


def _marked(dependant: Dependant, attr: str) -> bool:
    if getattr(dependant.call, attr, False):
        return True
    return any(_marked(d, attr) for d in dependant.dependencies)


@pytest.fixture
async def anon() -> AsyncIterator[AsyncClient]:
    async with AsyncClient(transport=ASGITransport(app=APP), base_url="http://test") as ac:
        yield ac


def _api_routes(app: FastAPI) -> list[RouteContext]:
    # app.routes holds lazily included routers; iter_route_contexts flattens them.
    return [c for c in iter_route_contexts(app.routes) if (c.path or "").startswith(API_PREFIX)]


def _unmarked(app: FastAPI) -> list[str]:
    return [
        f"{sorted(c.methods or [])} {c.path}"
        for c in _api_routes(app)
        if _marked(c.dependant, "is_role_guard") == _marked(c.dependant, "is_public")
    ]


def test_every_api_route_is_role_guarded_or_explicitly_public() -> None:
    assert len(_api_routes(APP)) == len(OPERATIONS)
    assert _unmarked(APP) == []


def test_guard_check_flags_an_unmarked_route() -> None:
    app = create_app()
    extra = APIRouter(prefix=API_PREFIX)

    @extra.get("/forgotten")
    async def forgotten() -> None:
        return None

    app.include_router(extra)

    assert _unmarked(app) == [f"['GET'] {API_PREFIX}/forgotten"]


@pytest.mark.parametrize(
    ("method", "path"),
    [(m, p) for m, p, op in OPERATIONS if op.get("security")],
    ids=lambda v: str(v),
)
async def test_guarded_routes_reject_anonymous_callers(
    anon: AsyncClient, method: str, path: str
) -> None:
    res = await anon.request(method, _concrete(path), json={})

    assert res.status_code == 401
    assert res.json()["code"] == "unauthorized"


def test_public_routes_are_only_auth_buildings_and_health() -> None:
    public_areas = {
        path.removeprefix(API_PREFIX).split("/")[1]
        for _, path, op in OPERATIONS
        if not op.get("security")
    }

    assert public_areas == {"auth", "buildings", "health"}


async def test_public_stub_answers_501_in_error_format(anon: AsyncClient) -> None:
    res = await anon.post(
        "/api/v1/auth/login", json={"email": "giulia@example.org", "password": "secret-pass"}
    )

    assert res.status_code == 501
    assert res.json() == {
        "code": "not_implemented",
        "message": "Not implemented yet (planned for phase 1)",
        "details": {"phase": "1"},
    }


@pytest.fixture
async def courier() -> AsyncIterator[AsyncClient]:
    app = create_app()
    app.dependency_overrides[require_role(Role.courier)] = lambda: CurrentUser(
        id=uuid4(), role=Role.courier
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac


async def test_courier_posts_require_an_idempotency_key(courier: AsyncClient) -> None:
    body = {"expected_at": "2026-11-20T09:30:00Z"}

    missing = await courier.post("/api/v1/courier/van-arrivals", json=body)
    present = await courier.post(
        "/api/v1/courier/van-arrivals", json=body, headers={"Idempotency-Key": str(uuid4())}
    )

    assert missing.status_code == 422
    assert missing.json()["details"][0]["loc"] == ["header", "Idempotency-Key"]
    assert present.status_code == 501


async def test_parcel_rows_are_validated(courier: AsyncClient) -> None:
    row = {"tracking_code": "BRT-0001", "recipient_email": "giulia@example.org", "weight_kg": 45}

    res = await courier.post(
        f"/api/v1/courier/van-arrivals/{uuid4()}/parcels",
        json={"parcels": [row]},
        headers={"Idempotency-Key": str(uuid4())},
    )

    assert res.status_code == 422
    assert res.json()["details"][0]["loc"] == ["body", "parcels", 0, "weight_kg"]


async def test_page_size_is_capped_at_100(courier: AsyncClient) -> None:
    res = await courier.get("/api/v1/courier/van-arrivals?size=101")

    assert res.status_code == 422


def test_list_endpoints_use_the_page_envelope() -> None:
    schemas = SPEC["components"]["schemas"]
    for method, path, op in OPERATIONS:
        params = {p["name"] for p in op.get("parameters", [])}
        if method != "GET" or "page" not in params:
            continue
        ref = op["responses"]["200"]["content"]["application/json"]["schema"]["$ref"]
        page = schemas[ref.rsplit("/", 1)[1]]
        assert set(page["properties"]) == {"items", "total", "page", "size"}, path


def test_every_brief_requirement_is_covered_by_an_endpoint() -> None:
    brief = (REPO_DIR / "docs/context/01-project-brief.md").read_text(encoding="utf-8")
    brief_ids = set(re.findall(r"\| ((?:EV|CO|CU|AD)-\d) \|", brief))
    covered = {r for _, _, op in OPERATIONS for r in op.get("x-requirements", [])}

    assert set(REQUIREMENTS) == brief_ids
    assert brief_ids <= covered
    assert covered <= brief_ids


# Response fields that may legitimately carry a credential-like value.
_ALLOWED_SECRET_FIELDS = {
    ("TokenOut", "access_token"),
    ("TokenOut", "token_type"),
    ("StreamTokenOut", "token"),
    ("AccessCodeOut", "code"),
    ("ErrorOut", "code"),
    ("AlertOut", "code"),
    ("CustomerParcelDetailOut", "access_code_available"),
}
_FORBIDDEN = re.compile(
    r"password|secret|hash|pin$|^ip$|ip_address|cloud_token|namespace|fernet|access_code|door_code"
)


def test_response_schemas_never_expose_secrets() -> None:
    leaks = []
    for name, schema in SPEC["components"]["schemas"].items():
        if name.endswith("In") or name in {"LoginIn", "ParcelIntakeRow"}:
            continue
        for field in schema.get("properties", {}):
            suspicious = _FORBIDDEN.search(field) or "token" in field or field == "code"
            if suspicious and (name, field) not in _ALLOWED_SECRET_FIELDS:
                leaks.append(f"{name}.{field}")

    assert leaks == []


def _refs(node: object) -> set[str]:
    if isinstance(node, dict):
        found = {node["$ref"].rsplit("/", 1)[1]} if "$ref" in node else set()
        return found.union(*(_refs(v) for v in node.values()))
    if isinstance(node, list):
        return set().union(*(_refs(v) for v in node))
    return set()


def _closure(names: set[str]) -> set[str]:
    schemas = SPEC["components"]["schemas"]
    seen: set[str] = set()
    todo = list(names)
    while todo:
        name = todo.pop()
        if name not in seen:
            seen.add(name)
            todo.extend(_refs(schemas[name]))
    return seen


def test_access_code_is_returned_by_exactly_one_endpoint() -> None:
    returning = [
        f"{m} {p}"
        for m, p, op in OPERATIONS
        if "AccessCodeOut" in _closure(_refs(op.get("responses", {})))
    ]

    assert returning == [f"GET {API_PREFIX}/customer/parcels/{{parcel_id}}/access-code"]


@pytest.mark.parametrize(
    "path",
    [
        f"{API_PREFIX}/customer/parcels/{{parcel_id}}/access-code",
        f"{API_PREFIX}/auth/login",
        f"{API_PREFIX}/auth/refresh",
        f"{API_PREFIX}/auth/stream-token",
    ],
)
def test_secret_responses_are_never_cached(path: str) -> None:
    route = next(c for c in _api_routes(APP) if c.path == path)
    calls = [getattr(d.call, "__name__", "") for d in route.dependant.dependencies]

    assert "_no_store" in calls


async def test_stop_is_never_refused_because_of_our_own_records() -> None:
    op = SPEC["paths"][f"{API_PREFIX}/admin/robots/{{robot_id}}/stop"]["post"]

    assert "409" not in op["responses"]
    assert "200" in op["responses"]


def test_committed_contract_files_are_up_to_date() -> None:
    stale = [
        str(path.relative_to(REPO_DIR))
        for path, content in outputs().items()
        if not path.exists() or path.read_text(encoding="utf-8") != content
    ]

    assert stale == [], "run `cd backend && uv run python -m app.export_openapi`"
