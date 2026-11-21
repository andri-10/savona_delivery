import uuid
from datetime import datetime

from sqlalchemy import BigInteger, ForeignKey, Identity, Index, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base, TimestampMixin, UUIDPrimaryKeyMixin, str_enum
from app.modules.parcels.schemas import ParcelCloseReason, ParcelState


class Parcel(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "parcels"
    __table_args__ = (
        # Tracking codes are unique per courier company.
        UniqueConstraint("courier_company", "tracking_code"),
        Index(
            "ix_parcels_unlinked_email", "recipient_email", postgresql_where="customer_id IS NULL"
        ),
    )

    tracking_code: Mapped[str] = mapped_column(String(64))
    courier_company: Mapped[str] = mapped_column(String(100))
    van_arrival_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("van_arrivals.id", ondelete="CASCADE"), index=True
    )
    # Null while no customer has this recipient email: such parcels are never planned.
    customer_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("customers.id", ondelete="SET NULL"), index=True
    )
    recipient_email: Mapped[str] = mapped_column(String(254))  # lowercase
    requires_locked: Mapped[bool]
    weight_kg: Mapped[float]
    state: Mapped[ParcelState] = mapped_column(str_enum(ParcelState, "parcel_state"), index=True)
    attempts: Mapped[int] = mapped_column(default=0)  # delivery attempts (D18 retry limit)
    # D18: back at the depot after PARCEL_RETRY_LIMIT attempts; not planned until an admin
    # releases it (one more attempt) or closes it.
    on_hold: Mapped[bool] = mapped_column(default=False, server_default="false")
    held_at: Mapped[datetime | None]
    closed_reason: Mapped[ParcelCloseReason | None] = mapped_column(
        str_enum(ParcelCloseReason, "parcel_close_reason", 30)
    )
    arrived_at: Mapped[datetime | None]  # at the depot
    delivered_at: Mapped[datetime | None]


class ParcelEvent(UUIDPrimaryKeyMixin, Base):
    """Timeline: one row per state the parcel entered."""

    __tablename__ = "parcel_events"

    # Insertion order: several transitions can share a timestamp (same transaction/instant).
    seq: Mapped[int] = mapped_column(BigInteger, Identity())
    parcel_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("parcels.id", ondelete="CASCADE"), index=True
    )
    state: Mapped[ParcelState] = mapped_column(str_enum(ParcelState, "parcel_state"))
    at: Mapped[datetime]
    note: Mapped[str | None] = mapped_column(String(200))
