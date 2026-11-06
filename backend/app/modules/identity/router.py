from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Cookie, Depends, Request, Response, status

from app.adapters.notify.factory import NotifierDep, send_quietly
from app.core.api import NO_STORE, PUBLIC, reqs
from app.core.config import get_settings
from app.core.db import SessionDep
from app.core.errors import AppError, error_responses
from app.modules.identity import service
from app.modules.identity.deps import ALL_ROLES, CurrentUser, require_role, role_router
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
REFRESH_COOKIE_PATH = "/api/v1/auth"
RefreshCookie = Annotated[
    str | None,
    Cookie(
        alias=REFRESH_COOKIE,
        description="httpOnly, SameSite=Lax, path /api/v1/auth; set by login and refresh",
    ),
]
AnyUser = Annotated[CurrentUser, Depends(require_role(*ALL_ROLES))]

public_router = APIRouter(prefix="/auth", tags=["auth"], dependencies=PUBLIC)
account_router = role_router(*ALL_ROLES, prefix="", tag="auth")


def _client_ip(request: Request) -> str:
    # Behind nginx this is the forwarded client address (uvicorn --proxy-headers).
    return request.client.host if request.client else "unknown"


def _set_refresh_cookie(response: Response, token: str) -> None:
    settings = get_settings()
    response.set_cookie(
        REFRESH_COOKIE,
        token,
        max_age=settings.refresh_token_days * 24 * 3600,
        path=REFRESH_COOKIE_PATH,
        httponly=True,
        secure=settings.secure_cookies,
        samesite="lax",
    )


def _clear_refresh_cookie(response: Response) -> None:
    response.delete_cookie(
        REFRESH_COOKIE,
        path=REFRESH_COOKIE_PATH,
        httponly=True,
        secure=get_settings().secure_cookies,
        samesite="lax",
    )


def _token_out(tokens: service.IssuedTokens) -> TokenOut:
    return TokenOut(
        access_token=tokens.access_token, expires_in=tokens.expires_in, role=tokens.user.role
    )


@public_router.post(
    "/register",
    response_model=UserOut,
    status_code=status.HTTP_201_CREATED,
    responses=error_responses(409),
    summary="Sign up as customer or courier; emails a verification code",
    description="422 `unknown_building` if the building does not exist.",
    openapi_extra=reqs(),
)
async def register(
    body: RegisterIn, session: SessionDep, notifier: NotifierDep, background: BackgroundTasks
) -> UserOut:
    user, email = await service.register(session, body)
    background.add_task(send_quietly, notifier, email)  # after the commit
    return UserOut.model_validate(user)


@public_router.post(
    "/verify-email",
    status_code=status.HTTP_204_NO_CONTENT,
    responses=error_responses(400),
    summary="Confirm the email with the 6-digit code",
    description="400 `invalid_code` for a wrong, expired, replaced or over-tried code (5 tries). "
    "Lost code: use password reset, which also confirms the email.",
    openapi_extra=reqs(),
)
async def verify_email(body: VerifyEmailIn, session: SessionDep) -> None:
    await service.verify_email(session, body.email, body.code)


@public_router.post(
    "/login",
    response_model=TokenOut,
    dependencies=NO_STORE,
    responses=error_responses(401, 403, 429),
    summary="Access token in the body, refresh token as httpOnly cookie",
    description="403 `email_not_verified` until the email is confirmed. Rate limited per "
    "email and IP (429 `too_many_attempts` with `Retry-After`).",
    openapi_extra=reqs(),
)
async def login(
    body: LoginIn, request: Request, response: Response, session: SessionDep
) -> TokenOut:
    tokens = await service.login(session, body.email, body.password, _client_ip(request))
    _set_refresh_cookie(response, tokens.refresh_token)
    return _token_out(tokens)


@public_router.post(
    "/refresh",
    response_model=TokenOut,
    dependencies=NO_STORE,
    responses=error_responses(401),
    summary="Rotate the refresh cookie and return a new access token",
    description="401 `refresh_token_reused` when an already rotated token comes back after the "
    "grace period: every session from that login is revoked.",
    openapi_extra=reqs(),
)
async def refresh(
    response: Response, session: SessionDep, refresh_token: RefreshCookie = None
) -> TokenOut:
    try:
        tokens = await service.refresh(session, refresh_token)
    except AppError as exc:
        # Drop the dead cookie so the client stops sending it.
        cleared = Response()
        _clear_refresh_cookie(cleared)
        exc.headers = {**(exc.headers or {}), "Set-Cookie": cleared.headers["set-cookie"]}
        raise
    _set_refresh_cookie(response, tokens.refresh_token)
    return _token_out(tokens)


@public_router.post(
    "/logout",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Revoke the refresh token and clear the cookie",
    description="Authenticated by the refresh cookie, so it works with an expired access token.",
    openapi_extra=reqs(),
)
async def logout(
    response: Response, session: SessionDep, refresh_token: RefreshCookie = None
) -> None:
    await service.logout(session, refresh_token)
    _clear_refresh_cookie(response)


@public_router.post(
    "/password-reset",
    status_code=status.HTTP_202_ACCEPTED,
    response_class=Response,
    responses=error_responses(429),
    summary="Email a reset code (always 202, so emails cannot be probed)",
    openapi_extra=reqs(),
)
async def request_password_reset(
    body: PasswordResetIn,
    request: Request,
    session: SessionDep,
    notifier: NotifierDep,
    background: BackgroundTasks,
) -> Response:
    email = await service.request_password_reset(session, body.email, _client_ip(request))
    if email is not None:
        background.add_task(send_quietly, notifier, email)
    return Response(status_code=status.HTTP_202_ACCEPTED, background=background)


@public_router.post(
    "/password-reset/confirm",
    status_code=status.HTTP_204_NO_CONTENT,
    responses=error_responses(400),
    summary="Set a new password with the emailed code; revokes all refresh tokens",
    description="Also confirms the email address.",
    openapi_extra=reqs(),
)
async def confirm_password_reset(body: PasswordResetConfirmIn, session: SessionDep) -> None:
    await service.confirm_password_reset(session, body.email, body.code, body.new_password)


@account_router.get(
    "/me",
    response_model=MeOut,
    summary="Profile and role of the current user",
    openapi_extra=reqs(),
)
async def get_me(user: AnyUser, session: SessionDep) -> MeOut:
    return await service.get_me(session, user.user)


@account_router.patch(
    "/me",
    response_model=MeOut,
    summary="Update own profile, building (customers) and email preference",
    description="422 `field_not_allowed` for fields of another role, 422 `unknown_building`.",
    openapi_extra=reqs(added="Building selection and the per-user email notification switch"),
)
async def update_me(body: MeUpdateIn, user: AnyUser, session: SessionDep) -> MeOut:
    return await service.update_me(session, user.user, body)


@account_router.post(
    "/auth/stream-token",
    response_model=StreamTokenOut,
    dependencies=NO_STORE,
    summary="Short-lived token for the SSE endpoints",
    openapi_extra=reqs(added="EventSource cannot send an Authorization header (frontend skill)"),
)
async def create_stream_token(user: AnyUser) -> StreamTokenOut:
    return service.create_stream_token(user.user)


routers = [public_router, account_router]
