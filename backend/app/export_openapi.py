"""Export the API contract: `docs/openapi.json` and the generated `docs/api-contract.md`.

uv run python -m app.export_openapi          # write both files
uv run python -m app.export_openapi --check  # exit 1 if either file is stale (CI)
"""

import json
import sys
from pathlib import Path
from typing import Any

from app.core.config import REPO_DIR
from app.main import API_PREFIX, create_app

OPENAPI_PATH = REPO_DIR / "docs" / "openapi.json"
CONTRACT_PATH = REPO_DIR / "docs" / "api-contract.md"

# Requirement IDs of docs/context/01-project-brief.md (a test keeps this list in sync).
REQUIREMENTS = {
    "EV-1": "Delivery van arrival: courier announces expected/actual arrival and parcels",
    "EV-2": "Robot departure: customer notified, plus the code for a closed compartment",
    "CO-1": "Courier notifies they are about to arrive / have arrived at the depot",
    "CO-2": "Courier enters the parcels they carry",
    "CU-1": "Customer views own parcels and delivery status",
    "CU-2": "Customer views robot delivery info once a robot is assigned",
    "CU-3": "Customer is notified when the robot is about to depart",
    "CU-4": "Customer receives the access code for a closed compartment",
    "CU-5": "Customer enters/updates preferred delivery time windows",
    "AD-1": "Parcel monitoring",
    "AD-2": "Customer monitoring",
    "AD-3": "Energy (EMS) monitoring",
    "AD-4": "Fleet monitoring",
    "AD-5": "Planning monitoring",
}

SECTIONS = [
    ("auth", "Auth and account (all roles)"),
    ("public", "Public"),
    ("config", "Shared configuration (any signed-in role)"),
    ("courier", "Courier"),
    ("customer", "Customer"),
    ("admin", "Admin"),
    ("system", "System"),
]

_INTRO = """\
# API contract

> **Generated** by `cd backend && uv run python -m app.export_openapi` from the FastAPI app.
> Do not edit by hand: change the routes/schemas and re-export. CI fails when this file or
> `docs/openapi.json` is stale. Frontend types: `cd frontend && pnpm gen:api:file`.

Phase 0.5: every route exists with its final shape but answers **501 `not_implemented`** (the
`details.phase` says when it is built). Mock data for the frontend: `frontend/src/test/mocks/`
(`pnpm dev:mock`).

## Conventions (D15)
- Base path `/api/v1`, JSON in snake_case, timestamps ISO-8601 UTC (`2026-11-20T10:15:00Z`).
  Time-window times are local campus time (Europe/Rome).
- Errors: always `{"code", "message", "details"}`. `401 unauthorized`, `403 forbidden`,
  `404 not_found` (also for objects owned by someone else), `409` state conflicts,
  `422 validation_error` (`details` = list of `{loc, msg, type}`), `429` rate limit.
- Lists: `?page=1&size=20` (size ≤ 100) → `{"items", "total", "page", "size"}`. Exception:
  `GET /buildings` returns a plain array (small public list for the sign-up form).
- `GET /health` answers 503 with the same `HealthOut` body (not `ErrorOut`) when the database
  is down, so monitors see which part failed.
- Auth: `Authorization: Bearer <access token>` (15 min). The refresh token is an httpOnly
  cookie (path `/api/v1/auth`), rotated by `POST /auth/refresh`.
- SSE (`/customer/stream`, `/admin/stream`): `?token=` from `POST /auth/stream-token`. The SSE
  `event:` equals the payload's `type`; `data:` is the JSON event object.
- Courier POSTs require an `Idempotency-Key` header; a retry with the same key returns the
  first response.
- Responses with secrets (tokens, TR4 access code) carry `Cache-Control: no-store`. The access
  code is returned only by `GET /customer/parcels/{id}/access-code`.
- Robots never receive anything from these endpoints directly: admin robot actions go through
  the fleet service (`stop_mission`, `say`, a validated parking mission to charge). Nothing is
  retried automatically; nothing writes to the Tactile cloud.
"""


def build_spec() -> dict[str, Any]:
    return create_app().openapi()


def render_openapi(spec: dict[str, Any]) -> str:
    return json.dumps(spec, indent=2, ensure_ascii=False) + "\n"


def _operations(spec: dict[str, Any]) -> list[tuple[str, str, dict[str, Any]]]:
    ops = []
    for path, item in spec["paths"].items():
        for method, op in item.items():
            ops.append((method.upper(), path.removeprefix(API_PREFIX), op))
    return ops


def _auth(op: dict[str, Any]) -> str:
    security = op.get("security")
    if not security:
        return "public"
    scheme = next(iter(security[0]))
    return "stream token" if scheme == "StreamToken" else "bearer"


def _success(op: dict[str, Any]) -> str:
    codes = sorted(c for c in op["responses"] if c.startswith("2"))
    return ", ".join(codes)


def _errors(op: dict[str, Any]) -> str:
    codes = sorted(c for c in op["responses"] if c[0] in "45" and c[1:] != "XX")
    return ", ".join(codes)


def _reqs(op: dict[str, Any]) -> str:
    return ", ".join(op.get("x-requirements", [])) or "-"


def render_contract(spec: dict[str, Any]) -> str:
    ops = _operations(spec)
    lines = [_INTRO]
    for tag, title in SECTIONS:
        section = [o for o in ops if o[2].get("tags", [None])[0] == tag]
        if not section:
            continue
        lines += [
            f"## {title}",
            "",
            "| Method | Path | Summary | Auth | Success | Errors | Requirements |",
            "|---|---|---|---|---|---|---|",
        ]
        for method, path, op in section:
            lines.append(
                f"| {method} | `{path}` | {op.get('summary', '')} | {_auth(op)} | "
                f"{_success(op)} | {_errors(op)} | {_reqs(op)} |"
            )
        lines.append("")

    lines += [
        "## Requirement coverage",
        "",
        "| ID | Requirement | Endpoints |",
        "|---|---|---|",
    ]
    for req_id, text in REQUIREMENTS.items():
        covering = [f"`{m} {p}`" for m, p, op in ops if req_id in op.get("x-requirements", [])]
        lines.append(f"| {req_id} | {text} | {'<br>'.join(covering) or '**none**'} |")
    lines.append("")

    added = [(m, p, op["x-added"]) for m, p, op in ops if "x-added" in op]
    lines += [
        "## Additions beyond the outline §4 table",
        "",
        "| Method | Path | Why |",
        "|---|---|---|",
        *[f"| {m} | `{p}` | {why} |" for m, p, why in added],
        "",
    ]
    return "\n".join(lines)


def outputs() -> dict[Path, str]:
    spec = build_spec()
    return {OPENAPI_PATH: render_openapi(spec), CONTRACT_PATH: render_contract(spec)}


def main(argv: list[str]) -> int:
    check = "--check" in argv
    stale = []
    for path, content in outputs().items():
        current = path.read_text(encoding="utf-8") if path.exists() else None
        if current == content:
            continue
        if check:
            stale.append(path.relative_to(REPO_DIR))
        else:
            path.write_text(content, encoding="utf-8")
            print(f"wrote {path.relative_to(REPO_DIR)}")
    if stale:
        names = ", ".join(str(p) for p in stale)
        print(f"Stale: {names}. Run `cd backend && uv run python -m app.export_openapi`.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
