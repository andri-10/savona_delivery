import uuid
from dataclasses import dataclass


@dataclass(frozen=True)
class TimeWindowUpdated:
    customer_id: uuid.UUID
