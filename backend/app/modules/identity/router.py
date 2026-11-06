from typing import Annotated

from fastapi import APIRouter, Cookie, Response, status

from app.core.api import NO_STORE, PUBLIC, reqs
from app.core.errors import error_responses, not_implemented
from app.modules.identity.deps import ALL_ROLES, role_router
from app.modules.identity.schemas import (
    LoginIn,
    MeOut,
    MeUpdateIn,
    PasswordResetConfirmIn,
    PasswordResetIn,
    RegisterIn,
    StreamTokenOut,
    TokenOut,
    UserOut,
    VerifyEmailIn,
)

REFRESH_COOKIE = "refresh_token"
RefreshCookie = Annotated[
    str | None,
    Cookie(
        alias=REFRESH_COOKIE,
        description="httpOnly, SameSite=Lax, path /api/v1/auth; set by login and refresh",
    ),
]

public_router = APIRouter(prefix="/auth", tags=["auth"], dependencies=PUBLIC)
account_router = role_router(*ALL_ROLES, prefix="", tag="auth")


@public_router.post(
    "/register",
    response_model=UserOut,
    status_code=status.HTTP_201_CREATED,
    responses=error_responses(409),
    summary="Sign up as customer or courier; emails a verification code",
    openapi_extra=reqs(),
)
async def register(body: RegisterIn) -> UserOut:
    raise not_implemented("1")


@public_router.post(
    "/verify-email",
    status_code=status.HTTP_204_NO_CONTENT,
    responses=error_responses(400),
    summary="Confirm the email with the 6-digit code",
    openapi_extra=reqs(),
)
async def verify_email(body: VerifyEmailIn) -> None:
    raise not_implemented("1")


@public_router.post(
    "/login",
    response_model=TokenOut,
    dependencies=NO_STORE,
    responses=error_responses(401, 403, 429),
    summary="Access token in the body, refresh token as httpOnly cookie",
    description="403 `email_not_verified` until the email is confirmed. Rate limited per "
    "email and IP (429).",
    openapi_extra=reqs(),
)
async def login(body: LoginIn) -> TokenOut:
    raise not_implemented("1")


@public_router.post(
    "/refresh",
    response_model=TokenOut,
    dependencies=NO_STORE,
    responses=error_responses(401),
    summary="Rotate the refresh cookie and return a new access token",
    openapi_extra=reqs(),
)
async def refresh(refresh_token: RefreshCookie = None) -> TokenOut:
    raise not_implemented("1")


@public_router.post(
    "/logout",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Revoke the refresh token and clear the cookie",
    description="Authenticated by the refresh cookie, so it works with an expired access token.",
    openapi_extra=reqs(),
)
async def logout(refresh_token: RefreshCookie = None) -> None:
    raise not_implemented("1")


@public_router.post(
    "/password-reset",
    status_code=status.HTTP_202_ACCEPTED,
    response_class=Response,
    responses=error_responses(429),
    summary="Email a reset code (always 202, so emails cannot be probed)",
    openapi_extra=reqs(),
)
async def request_password_reset(body: PasswordResetIn) -> None:
    raise not_implemented("1")


@public_router.post(
    "/password-reset/confirm",
    status_code=status.HTTP_204_NO_CONTENT,
    responses=error_responses(400),
    summary="Set a new password with the emailed code; revokes all refresh tokens",
    openapi_extra=reqs(),
)
async def confirm_password_reset(body: PasswordResetConfirmIn) -> None:
    raise not_implemented("1")


@account_router.get(
    "/me",
    response_model=MeOut,
    summary="Profile and role of the current user",
    openapi_extra=reqs(),
)
async def get_me() -> MeOut:
    raise not_implemented("1")


@account_router.patch(
    "/me",
    response_model=MeOut,
    summary="Update own profile, building (customers) and email preference",
    openapi_extra=reqs(added="Building selection and the per-user email notification switch"),
)
async def update_me(body: MeUpdateIn) -> MeOut:
    raise not_implemented("1")


@account_router.post(
    "/auth/stream-token",
    response_model=StreamTokenOut,
    dependencies=NO_STORE,
    summary="Short-lived token for the SSE endpoints",
    openapi_extra=reqs(added="EventSource cannot send an Authorization header (frontend skill)"),
)
async def create_stream_token() -> StreamTokenOut:
    raise not_implemented("2")


routers = [public_router, account_router]
