from datetime import datetime
from enum import StrEnum
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, EmailStr, Field, model_validator


class Role(StrEnum):
    customer = "customer"
    courier = "courier"
    admin = "admin"


Password = Annotated[str, Field(min_length=10, max_length=128)]
EmailCode = Annotated[str, Field(pattern=r"^\d{6}$", description="6-digit code sent by email")]


class RegisterIn(BaseModel):
    email: EmailStr
    password: Password
    role: Literal["customer", "courier"] = Field(description="Admins are created by CLI only")
    display_name: str = Field(min_length=1, max_length=100)
    building_id: UUID | None = Field(None, description="Required for customers")
    phone: str | None = Field(None, max_length=30)
    company_name: str | None = Field(None, max_length=100, description="Required for couriers")

    @model_validator(mode="after")
    def _role_fields(self) -> Self:
        if self.role == "customer" and self.building_id is None:
            raise ValueError("building_id is required for customers")
        if self.role == "courier" and not self.company_name:
            raise ValueError("company_name is required for couriers")
        return self


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    email: EmailStr
    role: Role
    email_verified: bool
    created_at: datetime


class VerifyEmailIn(BaseModel):
    email: EmailStr
    code: EmailCode


class LoginIn(BaseModel):
    email: EmailStr
    password: str = Field(max_length=128)


class TokenOut(BaseModel):
    access_token: str
    token_type: Literal["bearer"] = "bearer"  # noqa: S105 (OAuth2 token type, not a secret)
    expires_in: int = Field(description="Access token lifetime in seconds")
    role: Role


class PasswordResetIn(BaseModel):
    email: EmailStr


class PasswordResetConfirmIn(BaseModel):
    email: EmailStr
    code: EmailCode
    new_password: Password


class CustomerProfileOut(BaseModel):
    display_name: str
    building_id: UUID
    building_name: str
    phone: str | None


class CourierProfileOut(BaseModel):
    display_name: str
    company_name: str


NOTIFY_EMAIL_DOC = (
    "Also send notifications by email (off by default). Customers: every inbox notification "
    "(parcel at the depot, removed, on its way, robot at the stop, delivered, failed, held, "
    "closed). Admins: each new or reopened admin alert. Couriers: none yet. Never the TR4 "
    "door code: it is only shown by GET /customer/parcels/{id}/access-code."
)


class MeOut(BaseModel):
    id: UUID
    email: EmailStr
    role: Role
    email_verified: bool
    notify_email: bool = Field(description=NOTIFY_EMAIL_DOC)
    customer: CustomerProfileOut | None = None
    courier: CourierProfileOut | None = None
    created_at: datetime


class MeUpdateIn(BaseModel):
    display_name: str | None = Field(None, min_length=1, max_length=100)
    phone: str | None = Field(None, max_length=30)
    building_id: UUID | None = Field(None, description="Customers only")
    company_name: str | None = Field(None, max_length=100, description="Couriers only")
    notify_email: bool | None = Field(None, description=NOTIFY_EMAIL_DOC)


class StreamTokenOut(BaseModel):
    """Separate token type (rejected as a Bearer token; access tokens are rejected by the
    streams). Checked when the stream opens; the server closes streams after at most the
    access-token lifetime and on logout, and the client reconnects with a fresh token."""

    token: str = Field(description="Pass as `?token=` to the SSE endpoint")
    expires_in: int = Field(description="Seconds until the token can no longer open a stream")
