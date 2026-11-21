import uuid
from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True)
class NotificationCreated:
    notification_id: uuid.UUID
    user_id: uuid.UUID

    def aggregate_key(self) -> str:
        return f"user:{self.user_id}"


@dataclass(frozen=True)
class AdminAlertRaised:
    """A new stored alert (`alert_id`), shown on the admin stream. Emitted once per alert: a
    deduplicated repeat only raises its count. The text is fixed per code
    (`service.ALERT_TEXT`), never raw exception text."""

    code: str
    severity: str
    at: datetime
    parcel_id: uuid.UUID | None = None
    robot_id: uuid.UUID | None = None
    event_id: int | None = None  # outbox event that failed (code event_handler_failed)
    alert_id: uuid.UUID | None = None  # None in events stored before P6
    mission_id: uuid.UUID | None = None


@dataclass(frozen=True)
class AlertUpdated:
    """An admin acknowledged or resolved an alert."""

    alert_id: uuid.UUID
