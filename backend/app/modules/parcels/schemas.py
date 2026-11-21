from datetime import datetime
from enum import StrEnum
from uuid import UUID

from pydantic import BaseModel, Field

from app.modules.fleet.schemas import RobotModel, Shelf


class ParcelState(StrEnum):
    ANNOUNCED = "ANNOUNCED"
    AT_DEPOT = "AT_DEPOT"
    ASSIGNED = "ASSIGNED"
    OUT_FOR_DELIVERY = "OUT_FOR_DELIVERY"
    DELIVERED = "DELIVERED"
    FAILED = "FAILED"
    CLOSED = "CLOSED"  # an admin ended it without a robot delivery (see ParcelCloseReason)


class ParcelCloseReason(StrEnum):
    returned_to_sender = "returned_to_sender"
    collected_at_depot = "collected_at_depot"  # handed over at the depot by the staff
    lost = "lost"  # e.g. never came back with its robot


class DeliveryMethod(StrEnum):
    open = "open"
    locked = "locked"


class TimelineEntryOut(BaseModel):
    state: ParcelState
    at: datetime
    note: str | None = Field(None, description="e.g. 'Not collected within the wait time'")


class ParcelSummaryOut(BaseModel):
    id: UUID
    tracking_code: str
    state: ParcelState
    delivery_method: DeliveryMethod
    updated_at: datetime


class AssignedRobotOut(BaseModel):
    """What a customer may see about the robot carrying their parcel (CU-2)."""

    id: UUID
    name: str
    model: RobotModel
    x: float | None = Field(description="Meters, robot map frame; null when unknown")
    y: float | None
    battery_pct: float | None
    stop_seq: int = Field(description="Position of the customer's stop in the route (1-based)")
    shelf: Shelf
    eta: datetime | None = Field(description="Estimated arrival at the building")


class CustomerParcelOut(BaseModel):
    id: UUID
    tracking_code: str
    state: ParcelState
    delivery_method: DeliveryMethod
    courier_company: str | None
    building_name: str
    arrived_at: datetime | None = Field(description="Arrival at the depot")
    delivered_at: datetime | None
    eta: datetime | None
    updated_at: datetime


class CustomerParcelDetailOut(CustomerParcelOut):
    timeline: list[TimelineEntryOut]
    robot: AssignedRobotOut | None = Field(description="Set once a robot is assigned")
    access_code_available: bool = Field(
        description="True when GET .../access-code will return a code (TR4, after departure)"
    )


class AccessCodeOut(BaseModel):
    parcel_id: UUID
    code: str = Field(
        pattern=r"^\d{6}$",
        description="6 digits (D13). TODO(B1): confirm the TR4 keypad format before field tests",
    )
    expires_at: datetime | None = Field(
        description="Null while the code is valid: it expires when the robot leaves the stop "
        "or the mission ends (the endpoint then answers 404)"
    )


class AdminParcelOut(BaseModel):
    id: UUID
    tracking_code: str
    state: ParcelState
    delivery_method: DeliveryMethod
    weight_kg: float
    customer_id: UUID | None = Field(description="Null when no customer matched the email")
    customer_name: str | None
    building_name: str | None
    robot_id: UUID | None
    robot_name: str | None
    mission_id: UUID | None
    attempts: int = Field(description="Delivery attempts so far (retry limit, D18)")
    on_hold: bool = Field(
        description="AT_DEPOT but not planned: it reached the retry limit (PARCEL_RETRY_LIMIT) "
        "and waits for an admin to release it or close it"
    )
    closed_reason: ParcelCloseReason | None = Field(description="Set when CLOSED")
    arrived_at: datetime | None
    delivered_at: datetime | None
    updated_at: datetime


class AdminParcelDetailOut(AdminParcelOut):
    recipient_email: str
    van_arrival_id: UUID
    courier_company: str | None
    shelf: Shelf | None
    stop_seq: int | None
    timeline: list[TimelineEntryOut]


class ParcelCloseIn(BaseModel):
    reason: ParcelCloseReason
