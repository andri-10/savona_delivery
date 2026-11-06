"""API contract guard rails (phase 0.5): every route is guarded or explicitly public, anonymous
callers get 401, stubs answer 501 in the error format, and the exported contract is current."""

import re
from collections.abc import AsyncIterator
from uuid import uuid4

import pytest
from fastapi.dependencies.models import Dependant
from fastapi.routing import APIRoute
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


def test_every_api_route_is_role_guarded_or_explicitly_public() -> None:
    routes = [r for r in APP.routes if isinstance(r, APIRoute) and r.path.startswith(API_PREFIX)]
    unmarked = [
        f"{sorted(r.methods)} {r.path}"
        for r in routes
        if not (_marked(r.dependant, "is_role_guard") or _marked(r.dependant, "is_public"))
    ]
    both = [
        r.path
        for r in routes
        if _marked(r.dependant, "is_role_guard") and _marked(r.dependant, "is_public")
    ]

    assert unmarked == []
    assert both == []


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
}
_FORBIDDEN = re.compile(r"password|secret|hash|pin$|^ip$|ip_address|cloud_token|namespace|fernet")


def test_response_schemas_never_expose_secrets() -> None:
    leaks = []
    for name, schema in SPEC["components"]["schemas"].items():
        if name.endswith("In") or name in {"LoginIn", "ParcelIntakeRow"}:
            continue
        for field in schema.get("properties", {}):
            if _FORBIDDEN.search(field) or (
                "token" in field and (name, field) not in _ALLOWED_SECRET_FIELDS
            ):
                leaks.append(f"{name}.{field}")

    assert leaks == []


def test_committed_contract_files_are_up_to_date() -> None:
    stale = [
        str(path.relative_to(REPO_DIR))
        for path, content in outputs().items()
        if not path.exists() or path.read_text(encoding="utf-8") != content
    ]

    assert stale == [], "run `cd backend && uv run python -m app.export_openapi`"
