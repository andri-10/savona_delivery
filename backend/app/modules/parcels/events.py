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


@dataclass(frozen=True)
class ParcelLinkedToCustomer:
    parcel_id: uuid.UUID
    customer_id: uuid.UUID


@dataclass(frozen=True)
class ParcelRemoved:
    """Deleted by the courier before arrival (entered by mistake or arrival cancelled)."""

    parcel_id: uuid.UUID
    customer_id: uuid.UUID | None
