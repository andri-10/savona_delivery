from datetime import datetime
from enum import StrEnum
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, Field

from app.modules.fleet.schemas import MissionOut, RobotOut, RobotState
from app.modules.parcels.schemas import AdminParcelOut, CustomerParcelOut
from app.modules.planning.schemas import PlanningRunOut


class NotificationType(StrEnum):
    parcel_at_depot = "parcel_at_depot"
    parcel_removed = "parcel_removed"  # the courier took an announced parcel off the delivery
    parcel_on_its_way = "parcel_on_its_way"  # EV-2 / CU-3 (+ access code hint for TR4)
    robot_at_stop = "robot_at_stop"
    parcel_delivered = "parcel_delivered"
    parcel_failed = "parcel_failed"
    parcel_held = "parcel_held"  # D18: retry limit reached, waits at the depot for the staff
    parcel_closed = "parcel_closed"  # returned to sender, collected at the depot, or lost


class NotificationPayload(BaseModel):
    parcel_id: UUID | None = None
    robot_id: UUID | None = None
    mission_id: UUID | None = None
    access_code_url: str | None = Field(
        default=None,
        description="TR4 deliveries: the API path where the owner fetches the door code "
        "(GET /customer/parcels/{id}/access-code). Never the code itself.",
    )


class NotificationOut(BaseModel):
    """Title, body (also used for email) and payload never contain the TR4 access code: they
    outlive it and email is not owner-authenticated. The UI links to the access-code endpoint."""

    id: UUID
    type: NotificationType
    title: str
    body: str
    payload: NotificationPayload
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


class AlertCode(StrEnum):
    robot_offline = "robot_offline"
    robot_error = "robot_error"
    battery_low = "battery_low"
    dispatch_failed = "dispatch_failed"
    plan_rejected = "plan_rejected"
    unmatched_recipient = "unmatched_recipient"
    retry_limit_reached = "retry_limit_reached"
    event_handler_failed = "event_handler_failed"  # a background step gave up after retries
    planner_failed = "planner_failed"  # the planner errored or timed out; nothing changed
    mission_aborted = "mission_aborted"  # stopped or given up; its parcels went back to the depot
    mission_stuck = "mission_stuck"  # no progress past TELEMETRY_MISSION_STUCK_SECONDS (watchdog)


class AlertState(StrEnum):
    open = "open"
    acknowledged = "acknowledged"  # an admin has seen it; still deduplicated until resolved
    resolved = "resolved"


class AlertOut(BaseModel):
    """One stored alert: at most one unresolved alert per kind and subject (the parcel, else
    the robot, else the failed event) until an admin resolves it. Raising it again raises
    `count`; it also reopens an acknowledged alert (and is pushed again), as does a repeat about
    another mission (`mission_id` then shows the latest)."""

    id: UUID
    severity: Literal["info", "warning", "critical"]
    code: AlertCode
    message: str = Field(description="Fixed text per code; never raw exception text")
    robot_id: UUID | None = None
    parcel_id: UUID | None = None
    mission_id: UUID | None = Field(None, description="The mission concerned, when there is one")
    state: AlertState
    count: int = Field(description="Times raised while unresolved")
    at: datetime = Field(description="First raised")
    last_at: datetime = Field(description="Last raised")
    acknowledged_at: datetime | None = None
    resolved_at: datetime | None = None
    resolved_by: Literal["admin", "system"] | None = Field(
        None,
        description="`system`: resolved automatically (e.g. the robot is back online and "
        "healthy, or the parcel was released/closed)",
    )


# SSE: the `event:` field equals `type`; `data:` is the whole JSON object below.


class ParcelUpdatedEvent(BaseModel):
    type: Literal["parcel.updated"] = "parcel.updated"
    parcel: CustomerParcelOut


class ParcelRemovedEvent(BaseModel):
    """The courier deleted the parcel before arrival: drop it from lists and caches."""

    type: Literal["parcel.removed"] = "parcel.removed"
    parcel_id: UUID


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
    """A new alert, or one reopened by a repeat (acknowledged before, or another mission).
    Plain repeats of an open alert are not sent: replace by `alert.id`."""

    type: Literal["alert"] = "alert"
    alert: AlertOut


class AlertUpdatedEvent(BaseModel):
    """An admin acknowledged or resolved an alert: replace it in lists by `alert.id`."""

    type: Literal["alert.updated"] = "alert.updated"
    alert: AlertOut


CustomerStreamEvent = Annotated[
    ParcelUpdatedEvent | ParcelRemovedEvent | RobotPositionEvent | NotificationCreatedEvent,
    Field(discriminator="type"),
]
AdminStreamEvent = Annotated[
    AdminParcelUpdatedEvent
    | ParcelRemovedEvent
    | RobotUpdatedEvent
    | RobotPositionEvent
    | MissionUpdatedEvent
    | PlanningRunEvent
    | AlertEvent
    | AlertUpdatedEvent,
    Field(discriminator="type"),
]
