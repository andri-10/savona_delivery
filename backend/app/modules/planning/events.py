import uuid
from dataclasses import dataclass


@dataclass(frozen=True)
class PlanningRunUpdated:
    """A planning run started or finished (admin stream `planning.run`)."""

    run_id: uuid.UUID

    def aggregate_key(self) -> str:
        return f"planning_run:{self.run_id}"
