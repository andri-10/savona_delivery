"""Importing this module registers every event handler (outline §5).

Add new handler modules here; the worker imports this before dispatching.
"""

from app.core import models_registry  # noqa: F401  # all mappers configured
from app.modules.energy import handlers as energy_handlers
from app.modules.fleet import handlers as fleet_handlers
from app.modules.notifications import handlers as notifications_handlers
from app.modules.notifications import stream as notifications_stream
from app.modules.parcels import handlers as parcels_handlers
from app.modules.planning import handlers as planning_handlers

__all__ = [
    "energy_handlers",
    "fleet_handlers",
    "notifications_handlers",
    "notifications_stream",
    "parcels_handlers",
    "planning_handlers",
]
