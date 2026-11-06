from fastapi.dependencies.models import Dependant
from fastapi.routing import APIRoute

from app.main import API_PREFIX, create_app

# Endpoints reachable without a role. Everything else must carry a role guard.
PUBLIC_PATHS = {f"{API_PREFIX}/health"}


def _has_role_guard(dependant: Dependant) -> bool:
    if getattr(dependant.call, "is_role_guard", False):
        return True
    return any(_has_role_guard(d) for d in dependant.dependencies)


def test_every_api_route_is_role_guarded_or_explicitly_public() -> None:
    routes = [r for r in create_app().routes if isinstance(r, APIRoute)]
    unguarded = [
        f"{sorted(r.methods)} {r.path}"
        for r in routes
        if r.path.startswith(API_PREFIX)
        and r.path not in PUBLIC_PATHS
        and not _has_role_guard(r.dependant)
    ]

    assert unguarded == []
