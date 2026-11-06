from datetime import datetime
from enum import StrEnum
from uuid import UUID

from pydantic import BaseModel, EmailStr, Field

from app.modules.parcels.schemas import ParcelState


class VanArrivalStatus(StrEnum):
    expected = "expected"
    arrived = "arrived"


class VanArrivalCreateIn(BaseModel):
    expected_at: datetime = Field(description="Announced arrival time (UTC)")
    vehicle_plate: str | None = Field(None, max_length=20)
    note: str | None = Field(None, max_length=500)


class VanArrivalOut(BaseModel):
    id: UUID
    status: VanArrivalStatus
    expected_at: datetime
    arrived_at: datetime | None
    vehicle_plate: str | None
    note: str | None
    parcel_count: int
    created_at: datetime


class ParcelIntakeRow(BaseModel):
    """One parcel, flat so it maps 1:1 to a CSV line:
    `tracking_code,recipient_email,requires_locked,weight_kg`."""

    tracking_code: str = Field(min_length=3, max_length=64, pattern=r"^[A-Za-z0-9._-]+$")
    recipient_email: EmailStr
    requires_locked: bool = False
    weight_kg: float = Field(gt=0, le=30, description="TR3 shelf ≤ 10 kg, TR4 compartment ≤ 30 kg")


class ParcelIntakeIn(BaseModel):
    parcels: list[ParcelIntakeRow] = Field(min_length=1, max_length=200)


class IntakeParcelOut(BaseModel):
    id: UUID
    tracking_code: str
    recipient_email: EmailStr
    requires_locked: bool
    weight_kg: float
    state: ParcelState
    customer_matched: bool = Field(description="False: no customer has this email; admin alerted")


class ParcelIntakeOut(BaseModel):
    created: list[IntakeParcelOut]
    duplicates: list[str] = Field(description="Tracking codes already entered; ignored")


class VanArrivalDetailOut(VanArrivalOut):
    parcels: list[IntakeParcelOut]
