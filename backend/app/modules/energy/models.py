import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import ForeignKey, Index, String, Uuid, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base, TimestampMixin, UUIDPrimaryKeyMixin


class EnergySetting(UUIDPrimaryKeyMixin, Base):
    """One version of the fixed EMS settings: Table I thresholds per level and the daily schedule
    of L(t). Never updated: a change adds a row, so the charging-time KPI can tell which level
    applied at any past moment. The newest row is in force; none yet = the built-in default."""

    __tablename__ = "energy_settings"
    __table_args__ = (Index("ix_energy_settings_valid_from", "valid_from"),)

    # [{"level": 1, "e_min_pct": 5, "e_max_pct": 75}, ...]
    thresholds: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)
    # [{"start": "00:00", "end": "06:00", "level": 1}, ...] in campus local time
    schedule: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)
    valid_from: Mapped[datetime]
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class Equipment(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Static description of the energy equipment (charging bases, batteries, PV/EMS)."""

    __tablename__ = "equipment"

    name: Mapped[str] = mapped_column(String(80), unique=True)
    type: Mapped[str] = mapped_column(String(30))
    specs: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)


class ChargingSession(UUIDPrimaryKeyMixin, Base):
    """A robot charging (robot state CHARGING), recorded from fleet state changes."""

    __tablename__ = "charging_sessions"
    __table_args__ = (
        Index("ix_charging_sessions_robot_started", "robot_id", "started_at"),
        Index(
            "uq_charging_sessions_one_open_per_robot",
            "robot_id",
            unique=True,
            postgresql_where=text("ended_at IS NULL"),
        ),
    )

    robot_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("robots.id", ondelete="CASCADE"))
    started_at: Mapped[datetime]
    ended_at: Mapped[datetime | None]
    start_pct: Mapped[float | None]
    end_pct: Mapped[float | None]
