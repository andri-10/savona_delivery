import uuid
from datetime import datetime
from enum import StrEnum

from sqlalchemy import Enum, ForeignKey, Index, String
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base, TimestampMixin, UUIDPrimaryKeyMixin
from app.modules.identity.schemas import Role


def _enum(cls: type[StrEnum], name: str) -> Enum:
    # VARCHAR + CHECK instead of a native PG enum: adding a value later is a simple migration.
    return Enum(
        cls, name=name, native_enum=False, length=20, values_callable=lambda e: [m.value for m in e]
    )


class CodePurpose(StrEnum):
    verify = "verify"
    reset = "reset"


class AuthEventKind(StrEnum):
    login_failed = "login_failed"
    reset_requested = "reset_requested"


class User(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "users"

    email: Mapped[str] = mapped_column(String(254), unique=True)  # stored lowercase
    password_hash: Mapped[str] = mapped_column(String(255))
    role: Mapped[Role] = mapped_column(_enum(Role, "user_role"))
    email_verified: Mapped[bool] = mapped_column(default=False)
    notify_email: Mapped[bool] = mapped_column(default=False)
    # Access tokens issued before this instant are rejected (set by a password reset).
    tokens_valid_after: Mapped[datetime | None]


class EmailCode(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "email_codes"
    __table_args__ = (Index("ix_email_codes_user_purpose", "user_id", "purpose"),)

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    purpose: Mapped[CodePurpose] = mapped_column(_enum(CodePurpose, "code_purpose"))
    code_hash: Mapped[str] = mapped_column(String(64))
    attempts: Mapped[int] = mapped_column(default=0)
    created_at: Mapped[datetime]
    expires_at: Mapped[datetime]
    used_at: Mapped[datetime | None]


class RefreshToken(UUIDPrimaryKeyMixin, Base):
    """Rotating refresh tokens. All tokens descending from one login share a `family_id`;
    reuse of a rotated token revokes the family."""

    __tablename__ = "refresh_tokens"

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    family_id: Mapped[uuid.UUID] = mapped_column(index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    created_at: Mapped[datetime]
    expires_at: Mapped[datetime]
    rotated_at: Mapped[datetime | None]
    revoked_at: Mapped[datetime | None]


class AuthEvent(UUIDPrimaryKeyMixin, Base):
    """Failed logins and reset requests, counted per email and IP for rate limiting."""

    __tablename__ = "auth_events"
    __table_args__ = (
        Index("ix_auth_events_kind_email_at", "kind", "email", "at"),
        Index("ix_auth_events_kind_ip_at", "kind", "ip", "at"),
    )

    kind: Mapped[AuthEventKind] = mapped_column(_enum(AuthEventKind, "auth_event_kind"))
    email: Mapped[str] = mapped_column(String(254))
    ip: Mapped[str] = mapped_column(String(64))
    at: Mapped[datetime]
