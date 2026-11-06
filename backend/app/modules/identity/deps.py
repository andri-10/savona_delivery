"""Authentication and role guards. Every non-public route depends on exactly one guard."""

from dataclasses import dataclass
from functools import lru_cache
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends
from fastapi.security import APIKeyQuery, HTTPAuthorizationCredentials, HTTPBearer

from app.core.errors import AppError, error_responses, not_implemented
from app.modules.identity.schemas import Role

ALL_ROLES = (Role.customer, Role.courier, Role.admin)

bearer_scheme = HTTPBearer(
    auto_error=False,
    scheme_name="AccessToken",
    description="JWT access token from `POST /auth/login` or `/auth/refresh` (15 min).",
)
stream_token_scheme = APIKeyQuery(
    name="token",
    auto_error=False,
    scheme_name="StreamToken",
    description="Short-lived token from `POST /auth/stream-token` (EventSource cannot send "
    "headers).",
)


@dataclass(frozen=True)
class CurrentUser:
    id: UUID
    role: Role


def _unauthorized(message: str) -> AppError:
    return AppError("unauthorized", message, 401, headers={"WWW-Authenticate": "Bearer"})


class RoleGuard:
    is_role_guard = True

    def __init__(self, roles: tuple[Role, ...]) -> None:
        self.roles = roles

    async def __call__(
        self,
        credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer_scheme)],
    ) -> CurrentUser:
        if credentials is None:
            raise _unauthorized("Missing bearer token")
        # TODO(P1): verify the JWT, load the user, 403 `forbidden` if role not in self.roles.
        raise not_implemented("1")


class StreamGuard:
    is_role_guard = True

    def __init__(self, roles: tuple[Role, ...]) -> None:
        self.roles = roles

    async def __call__(
        self, token: Annotated[str | None, Depends(stream_token_scheme)]
    ) -> CurrentUser:
        if not token:
            raise _unauthorized("Missing stream token")
        # TODO(P1): verify the stream token and its role.
        raise not_implemented("1")


@lru_cache
def require_role(*roles: Role) -> RoleGuard:
    """Cached so tests can override a guard with `app.dependency_overrides[require_role(...)]`."""
    return RoleGuard(roles)


@lru_cache
def require_stream_role(*roles: Role) -> StreamGuard:
    return StreamGuard(roles)


def role_router(*roles: Role, prefix: str, tag: str) -> APIRouter:
    """Router whose routes all require one of `roles`; `tag` (the role) prefixes operation ids."""
    return APIRouter(
        prefix=prefix,
        tags=[tag],
        dependencies=[Depends(require_role(*roles))],
        responses=error_responses(401, 403),
    )
