import uuid
from datetime import datetime

from sqlalchemy import ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base, TimestampMixin, UUIDPrimaryKeyMixin, str_enum
from app.modules.logistics.schemas import VanArrivalStatus


class Courier(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "couriers"

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), unique=True
    )
    display_name: Mapped[str] = mapped_column(String(100))
    company_name: Mapped[str] = mapped_column(String(100))


class VanArrival(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "van_arrivals"

    courier_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("couriers.id", ondelete="CASCADE"), index=True
    )
    status: Mapped[VanArrivalStatus] = mapped_column(
        str_enum(VanArrivalStatus, "van_arrival_status")
    )
    expected_at: Mapped[datetime]
    arrived_at: Mapped[datetime | None]
    vehicle_plate: Mapped[str | None] = mapped_column(String(20))
    note: Mapped[str | None] = mapped_column(String(500))
