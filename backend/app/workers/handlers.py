"""Importing this module registers every event handler (outline §5).

Add new handler modules here; the worker imports this before dispatching.
"""

from app.core import models_registry  # noqa: F401  # all mappers configured
from app.modules.notifications import handlers as notifications_handlers
from app.modules.notifications import stream as notifications_stream

__all__ = ["notifications_handlers", "notifications_stream"]
