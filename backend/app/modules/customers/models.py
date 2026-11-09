import datetime as dt
import uuid

from sqlalchemy import ARRAY, CheckConstraint, ForeignKey, SmallInteger, String
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base, TimestampMixin, UUIDPrimaryKeyMixin


class Building(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "buildings"

    name: Mapped[str] = mapped_column(String(100), unique=True)
    campus_x: Mapped[float]
    campus_y: Mapped[float]
    destination_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("robot_destinations.id", ondelete="SET NULL")
    )
    # Robot models allowed to deliver here (outdoor routes, blocker B5).
    allowed_models: Mapped[list[str]] = mapped_column(
        ARRAY(String(3)), default=lambda: ["TR3", "TR4"], server_default="{TR3,TR4}"
    )


class Customer(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "customers"

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), unique=True
    )
    building_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("buildings.id"), index=True)
    display_name: Mapped[str] = mapped_column(String(100))
    phone: Mapped[str | None] = mapped_column(String(30))


class TimeWindow(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Preferred delivery window in local campus time: weekly (`weekday`) or one day
    (`on_date`). On a date with dated windows, those replace the weekday's windows."""

    __tablename__ = "time_windows"
    __table_args__ = (
        CheckConstraint("(weekday IS NULL) <> (on_date IS NULL)", name="weekday_xor_date"),
        CheckConstraint("start_time < end_time", name="start_before_end"),
    )

    customer_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("customers.id", ondelete="CASCADE"), index=True
    )
    weekday: Mapped[int | None] = mapped_column(SmallInteger)  # 0 = Monday
    on_date: Mapped[dt.date | None]
    start_time: Mapped[dt.time]
    end_time: Mapped[dt.time]
