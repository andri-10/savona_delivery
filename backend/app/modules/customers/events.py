import uuid
from dataclasses import dataclass


@dataclass(frozen=True)
class TimeWindowUpdated:
    customer_id: uuid.UUID

    def aggregate_key(self) -> str:
        return f"customer:{self.customer_id}"
