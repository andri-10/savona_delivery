import datetime as dt
from typing import Self
from uuid import UUID

from pydantic import BaseModel, EmailStr, Field, field_validator, model_validator

from app.modules.fleet.schemas import RobotModel
from app.modules.parcels.schemas import ParcelSummaryOut


class BuildingOut(BaseModel):
    id: UUID
    name: str
    campus_x: float = Field(description="Position on the campus web map")
    campus_y: float


class BuildingAdminOut(BuildingOut):
    destination_id: UUID | None = Field(description="Robot destination served for this building")
    destination_name: str | None
    allowed_models: list[RobotModel] = Field(
        description="Robots allowed to deliver here (outdoor routes, blocker B5)"
    )
    customer_count: int


class BuildingCreateIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    campus_x: float
    campus_y: float
    destination_id: UUID | None = None
    allowed_models: list[RobotModel] = Field(
        default_factory=lambda: [RobotModel.TR3, RobotModel.TR4]
    )


class BuildingUpdateIn(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=100)
    campus_x: float | None = None
    campus_y: float | None = None
    destination_id: UUID | None = None
    allowed_models: list[RobotModel] | None = None


class TimeWindowIn(BaseModel):
    """Local campus time (Europe/Rome). Either a weekly `weekday` or a single `date`."""

    weekday: int | None = Field(None, ge=0, le=6, description="0 = Monday")
    date: dt.date | None = None
    start: dt.time
    end: dt.time

    @field_validator("start", "end")
    @classmethod
    def _local_time(cls, value: dt.time) -> dt.time:
        if value.tzinfo is not None:
            raise ValueError("use local campus time without a UTC offset")
        return value

    @model_validator(mode="after")
    def _weekday_xor_date(self) -> Self:
        if (self.weekday is None) == (self.date is None):
            raise ValueError("set exactly one of weekday or date")
        return self


class TimeWindowOut(TimeWindowIn):
    id: UUID


class TimeWindowSetIn(BaseModel):
    """Replaces all of the customer's windows. Rules (422 `time_window_invalid`): at most 2 per
    day, each at least 2 h, start < end, no overlaps."""

    windows: list[TimeWindowIn] = Field(max_length=14)


class TimeWindowSetOut(BaseModel):
    windows: list[TimeWindowOut]
    updated_at: dt.datetime | None


class AdminCustomerOut(BaseModel):
    id: UUID
    display_name: str
    email: EmailStr
    phone: str | None
    building_id: UUID
    building_name: str
    parcel_count: int
    active_parcel_count: int = Field(description="Parcels not yet delivered")
    time_window_count: int


class AdminCustomerDetailOut(AdminCustomerOut):
    time_windows: list[TimeWindowOut]
    parcels: list[ParcelSummaryOut] = Field(description="Most recent first, max 50")
