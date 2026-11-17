"""Uniform error format `{code, message, details}` (D15)."""

import logging
from datetime import datetime
from typing import Any

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from starlette.exceptions import HTTPException as StarletteHTTPException

logger = logging.getLogger(__name__)


class ErrorOut(BaseModel):
    code: str
    message: str
    details: Any = None


class AppError(Exception):
    def __init__(
        self,
        code: str,
        message: str,
        status: int = 400,
        details: Any = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.details = details
        self.headers = headers


def not_implemented(phase: str) -> AppError:
    """Contract stub: the route exists with its final shape; the body arrives in `phase`."""
    return AppError(
        "not_implemented", f"Not implemented yet (planned for phase {phase})", 501, {"phase": phase}
    )


_ERROR_DESCRIPTIONS = {
    400: "Bad request",
    401: "Missing, invalid or expired credentials",
    403: "Authenticated, but this role may not use the endpoint",
    404: "Not found (also returned for objects that belong to someone else)",
    409: "Conflicts with the current state of the resource",
    429: "Too many attempts; retry later",
    502: "Upstream service (Tactile cloud, planner) unavailable",
}


def error_responses(*codes: int) -> dict[int | str, dict[str, Any]]:
    """OpenAPI `responses=` entries in the `{code, message, details}` format."""
    return {c: {"model": ErrorOut, "description": _ERROR_DESCRIPTIONS[c]} for c in codes}


def stream_error_responses(*codes: int) -> dict[int | str, dict[str, Any]]:
    """Like `error_responses`, for routes whose success media type is not JSON (SSE).

    FastAPI documents `model=` responses with the route's media type; errors are JSON, so
    these entries spell the content out and also replace the app-wide 4XX/5XX/422 entries.
    """
    content = {"application/json": {"schema": {"$ref": "#/components/schemas/ErrorOut"}}}
    keys: dict[int | str, str] = {c: _ERROR_DESCRIPTIONS[c] for c in codes}
    keys |= {422: "Validation error", "4XX": "Client error", "5XX": "Server error"}
    return {k: {"description": d, "content": content} for k, d in keys.items()}


def _error_response(status: int, code: str, message: str, details: Any = None) -> JSONResponse:
    body = ErrorOut(code=code, message=message, details=jsonable_encoder(details))
    return JSONResponse(status_code=status, content=body.model_dump())


_HTTP_CODES = {
    400: "bad_request",
    401: "unauthorized",
    403: "forbidden",
    404: "not_found",
    405: "method_not_allowed",
    409: "conflict",
    429: "too_many_requests",
}


async def _app_error_handler(_: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, AppError)
    response = _error_response(exc.status, exc.code, exc.message, exc.details)
    if exc.headers:
        response.headers.update(exc.headers)
    return response


async def _validation_error_handler(_: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, RequestValidationError)
    details = [
        {"loc": list(e.get("loc", ())), "msg": e.get("msg", ""), "type": e.get("type", "")}
        for e in exc.errors()
    ]
    return _error_response(422, "validation_error", "Request validation failed", details)


async def _http_error_handler(_: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, StarletteHTTPException)
    code = _HTTP_CODES.get(exc.status_code, "http_error")
    message = exc.detail if isinstance(exc.detail, str) else code.replace("_", " ")
    response = _error_response(exc.status_code, code, message)
    if exc.headers:
        response.headers.update(exc.headers)
    return response


async def _unhandled_error_handler(request: Request, exc: Exception) -> JSONResponse:
    logger.exception("Unhandled error on %s %s", request.method, request.url.path)
    return _error_response(500, "internal_error", "Internal server error")


def install_error_handlers(app: FastAPI) -> None:
    app.add_exception_handler(AppError, _app_error_handler)
    app.add_exception_handler(RequestValidationError, _validation_error_handler)
    app.add_exception_handler(StarletteHTTPException, _http_error_handler)
    app.add_exception_handler(Exception, _unhandled_error_handler)


def require_aware(*values: "datetime | None") -> None:
    """Query times must carry a UTC offset: a bare `2026-11-20T10:00` is ambiguous (campus local
    or UTC?) and cannot be compared with the server's aware clock."""
    if any(v is not None and v.tzinfo is None for v in values):
        raise AppError(
            "invalid_datetime", "Times need a UTC offset, e.g. 2026-11-20T10:00:00Z", 422
        )
