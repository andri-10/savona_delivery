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
    """Shown on the admin stream. The text is fixed per code (`stream.ALERT_TEXT`), never raw
    exception text."""

    code: str
    severity: str
    at: datetime
    parcel_id: uuid.UUID | None = None
    robot_id: uuid.UUID | None = None
    event_id: int | None = None  # outbox event that failed (code event_handler_failed)
