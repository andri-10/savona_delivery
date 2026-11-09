from datetime import datetime

from sqlalchemy import String
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base, TimestampMixin, UUIDPrimaryKeyMixin, str_enum
from app.modules.fleet.schemas import DestinationKind


class RobotDestination(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Local mirror of the Tactile cloud destinations (read-only there). Seeded from the campus
    map file in dev; synced from the cloud in phase 5."""

    __tablename__ = "robot_destinations"

    name: Mapped[str] = mapped_column(String(100), unique=True)
    x: Mapped[float]  # meters, robot map frame
    y: Mapped[float]
    yaw: Mapped[float]  # radians
    kind: Mapped[DestinationKind] = mapped_column(str_enum(DestinationKind, "destination_kind"))
    synced_at: Mapped[datetime | None]
    stale: Mapped[bool] = mapped_column(default=False)
