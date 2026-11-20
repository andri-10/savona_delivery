import uuid
from dataclasses import dataclass


@dataclass(frozen=True)
class EnergySettingsChanged:
    """An admin replaced the EMS thresholds/schedule: charging decisions may change."""

    setting_id: uuid.UUID

    def aggregate_key(self) -> str:
        return "energy"
