"""Authentication and role guards. Every non-public route depends on exactly one guard."""

from dataclasses import dataclass
from functools import lru_cache
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends
from fastapi.security import APIKeyQuery, HTTPAuthorizationCredentials, HTTPBearer

from app.core.db import SessionDep
from app.core.errors import AppError, error_responses
from app.core.security import TokenType, decode_token
from app.modules.identity import repository as repo
from app.modules.identity.models import User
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
    email: str
    user: User


def _unauthorized(message: str) -> AppError:
    return AppError("unauthorized", message, 401, headers={"WWW-Authenticate": "Bearer"})


async def _authenticate(
    session: SessionDep, token: str, type_: TokenType, roles: tuple[Role, ...]
) -> CurrentUser:
    claims = decode_token(token, type_)
    if claims is None:
        raise _unauthorized("Invalid or expired token")
    # Reload the user: deleted accounts and role changes take effect immediately.
    user = await repo.get_user(session, claims.user_id)
    if user is None or (
        user.tokens_valid_after is not None and claims.issued_at < user.tokens_valid_after
    ):
        raise _unauthorized("Invalid or expired token")
    if user.role not in roles:
        raise AppError("forbidden", "Your role may not use this endpoint", 403)
    return CurrentUser(id=user.id, role=user.role, email=user.email, user=user)


class RoleGuard:
    is_role_guard = True

    def __init__(self, roles: tuple[Role, ...]) -> None:
        self.roles = roles

    async def __call__(
        self,
        credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer_scheme)],
        session: SessionDep,
    ) -> CurrentUser:
        if credentials is None:
            raise _unauthorized("Missing bearer token")
        return await _authenticate(session, credentials.credentials, "access", self.roles)


class StreamGuard:
    """Only accepts stream tokens; access tokens in URLs would leak into logs and history."""

    is_role_guard = True

    def __init__(self, roles: tuple[Role, ...]) -> None:
        self.roles = roles

    async def __call__(
        self, token: Annotated[str | None, Depends(stream_token_scheme)], session: SessionDep
    ) -> CurrentUser:
        if not token:
            raise _unauthorized("Missing stream token")
        return await _authenticate(session, token, "stream", self.roles)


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
