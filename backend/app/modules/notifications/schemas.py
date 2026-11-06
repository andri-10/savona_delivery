from datetime import datetime
from enum import StrEnum
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import BaseModel, Field

from app.modules.fleet.schemas import MissionOut, RobotOut, RobotState
from app.modules.parcels.schemas import AdminParcelOut, CustomerParcelOut
from app.modules.planning.schemas import PlanningRunOut


class NotificationType(StrEnum):
    parcel_at_depot = "parcel_at_depot"
    parcel_on_its_way = "parcel_on_its_way"  # EV-2 / CU-3 (+ access code hint for TR4)
    robot_at_stop = "robot_at_stop"
    parcel_delivered = "parcel_delivered"
    parcel_failed = "parcel_failed"


class NotificationOut(BaseModel):
    id: UUID
    type: NotificationType
    title: str
    body: str
    payload: dict[str, Any] = Field(description="e.g. {parcel_id}; never contains the code")
    read_at: datetime | None
    created_at: datetime


class RobotPositionOut(BaseModel):
    robot_id: UUID
    state: RobotState
    x: float | None
    y: float | None
    yaw: float | None
    battery_pct: float | None
    speed_mps: float | None
    ts: datetime


class AlertOut(BaseModel):
    severity: Literal["info", "warning", "critical"]
    code: str = Field(description="e.g. robot_offline, robot_error, unmatched_recipient")
    message: str
    robot_id: UUID | None = None
    parcel_id: UUID | None = None
    at: datetime


# SSE: the `event:` field equals `type`; `data:` is the whole JSON object below.


class ParcelUpdatedEvent(BaseModel):
    type: Literal["parcel.updated"] = "parcel.updated"
    parcel: CustomerParcelOut


class RobotPositionEvent(BaseModel):
    type: Literal["robot.position"] = "robot.position"
    robot: RobotPositionOut


class NotificationCreatedEvent(BaseModel):
    type: Literal["notification.created"] = "notification.created"
    notification: NotificationOut


class AdminParcelUpdatedEvent(BaseModel):
    type: Literal["admin.parcel.updated"] = "admin.parcel.updated"
    parcel: AdminParcelOut


class RobotUpdatedEvent(BaseModel):
    type: Literal["robot.updated"] = "robot.updated"
    robot: RobotOut


class MissionUpdatedEvent(BaseModel):
    type: Literal["mission.updated"] = "mission.updated"
    mission: MissionOut


class PlanningRunEvent(BaseModel):
    type: Literal["planning.run"] = "planning.run"
    run: PlanningRunOut


class AlertEvent(BaseModel):
    type: Literal["alert"] = "alert"
    alert: AlertOut


CustomerStreamEvent = Annotated[
    ParcelUpdatedEvent | RobotPositionEvent | NotificationCreatedEvent,
    Field(discriminator="type"),
]
AdminStreamEvent = Annotated[
    AdminParcelUpdatedEvent
    | RobotUpdatedEvent
    | RobotPositionEvent
    | MissionUpdatedEvent
    | PlanningRunEvent
    | AlertEvent,
    Field(discriminator="type"),
]
