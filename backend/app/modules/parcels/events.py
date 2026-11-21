import uuid
from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True)
class ParcelStateChanged:
    parcel_id: uuid.UUID
    customer_id: uuid.UUID | None
    from_state: str | None
    to_state: str
    at: datetime
    attempts: int | None = None  # delivery attempts at that moment (None before P6)

    def aggregate_key(self) -> str:
        return f"parcel:{self.parcel_id}"


@dataclass(frozen=True)
class ParcelLinkedToCustomer:
    parcel_id: uuid.UUID
    customer_id: uuid.UUID

    def aggregate_key(self) -> str:
        return f"parcel:{self.parcel_id}"


@dataclass(frozen=True)
class ParcelRemoved:
    """Deleted by the courier before arrival (entered by mistake or arrival cancelled). The row
    is gone, so the event carries what the customer's notification needs."""

    parcel_id: uuid.UUID
    customer_id: uuid.UUID | None
    tracking_code: str | None = None  # None only in events written before P2B
    courier_company: str | None = None

    def aggregate_key(self) -> str:
        return f"parcel:{self.parcel_id}"


@dataclass(frozen=True)
class ParcelHoldChanged:
    """D18: held at the depot after the retry limit (`on_hold`), or released by an admin for
    another attempt."""

    parcel_id: uuid.UUID
    customer_id: uuid.UUID | None
    on_hold: bool
    attempts: int

    def aggregate_key(self) -> str:
        return f"parcel:{self.parcel_id}"
