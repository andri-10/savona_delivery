import uuid
from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True)
class VanArrivalAnnounced:
    van_arrival_id: uuid.UUID
    courier_id: uuid.UUID
    expected_at: datetime

    def aggregate_key(self) -> str:
        return f"van_arrival:{self.van_arrival_id}"


@dataclass(frozen=True)
class VanArrivalCancelled:
    van_arrival_id: uuid.UUID

    def aggregate_key(self) -> str:
        return f"van_arrival:{self.van_arrival_id}"


@dataclass(frozen=True)
class ParcelsArrived:
    """Parcels are physically at the depot: a planning trigger (outline §5)."""

    van_arrival_id: uuid.UUID
    parcel_ids: list[uuid.UUID]

    def aggregate_key(self) -> str:
        return f"van_arrival:{self.van_arrival_id}"
