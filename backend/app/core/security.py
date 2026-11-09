"""Password hashing, JWTs, one-time codes and opaque tokens."""

import hashlib
import hmac
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import lru_cache
from typing import Any, Literal
from uuid import UUID

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError

from app.core.clock import clock
from app.core.config import get_settings

TokenType = Literal["access", "stream"]
_ISSUER = "savona-delivery"
_ALGORITHM = "HS256"


@lru_cache
def _hasher() -> PasswordHasher:
    if get_settings().app_env == "test":
        # Cheap parameters keep the test suite fast; never used outside APP_ENV=test.
        return PasswordHasher(time_cost=1, memory_cost=1024, parallelism=1)
    return PasswordHasher()


def hash_password(password: str) -> str:
    return _hasher().hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    try:
        return _hasher().verify(password_hash, password)
    except (VerificationError, InvalidHashError):
        return False


@lru_cache
def dummy_password_hash() -> str:
    """Verified against when the email is unknown, so login timing does not reveal accounts."""
    return hash_password(secrets.token_urlsafe(16))


def _secret() -> bytes:
    secret = get_settings().jwt_secret.get_secret_value()
    if not secret:
        raise RuntimeError("JWT_SECRET is not set")
    return secret.encode()


@dataclass(frozen=True)
class TokenClaims:
    user_id: UUID
    role: str
    type: TokenType
    issued_at: datetime
    version: int
    expires_at: datetime


def create_token(
    user_id: UUID, role: str, type_: TokenType, lifetime: timedelta, version: int = 0
) -> str:
    now = clock.now()
    payload: dict[str, Any] = {
        "iss": _ISSUER,
        "sub": str(user_id),
        "role": role,
        "typ": type_,
        "ver": version,
        "iat": int(now.timestamp()),
        "exp": int((now + lifetime).timestamp()),
        "jti": secrets.token_hex(8),
    }
    return jwt.encode(payload, _secret(), algorithm=_ALGORITHM)


def decode_token(token: str, expected_type: TokenType) -> TokenClaims | None:
    """None for anything invalid: bad signature, wrong type or issuer, expired (by `Clock`)."""
    try:
        payload = jwt.decode(
            token,
            _secret(),
            algorithms=[_ALGORITHM],
            issuer=_ISSUER,
            # Time claims are checked against the injectable Clock below (D17), not system time.
            options={
                "verify_exp": False,
                "verify_iat": False,
                "verify_nbf": False,
                "require": ["exp", "iat", "sub", "typ", "role", "ver"],
            },
        )
    except jwt.PyJWTError:
        return None
    now = clock.now().timestamp()
    if payload["typ"] != expected_type or payload["exp"] <= now or payload["iat"] > now + 60:
        return None
    try:
        user_id = UUID(payload["sub"])
    except ValueError:
        return None
    return TokenClaims(
        user_id=user_id,
        role=payload["role"],
        type=expected_type,
        issued_at=datetime.fromtimestamp(payload["iat"], tz=clock.now().tzinfo),
        version=int(payload["ver"]),
        expires_at=datetime.fromtimestamp(payload["exp"], tz=clock.now().tzinfo),
    )


def new_email_code() -> str:
    return f"{secrets.randbelow(1_000_000):06d}"


def hash_email_code(user_id: UUID, purpose: str, code: str) -> str:
    """Keyed hash: a leaked table does not allow brute-forcing 6-digit codes offline."""
    message = f"{user_id}:{purpose}:{code}".encode()
    return hmac.new(_secret(), message, hashlib.sha256).hexdigest()


def new_opaque_token() -> str:
    return secrets.token_urlsafe(32)


def hash_opaque_token(token: str) -> str:
    # High-entropy random token: a fast hash is enough.
    return hashlib.sha256(token.encode()).hexdigest()
