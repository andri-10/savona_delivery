"""Import every module's models here so `Base.metadata` is complete for Alembic autogenerate."""

from app.core import idempotency, outbox
from app.core.db import Base
from app.modules.customers import models as customers_models
from app.modules.energy import models as energy_models
from app.modules.fleet import models as fleet_models
from app.modules.identity import models as identity_models
from app.modules.logistics import models as logistics_models
from app.modules.notifications import models as notifications_models
from app.modules.parcels import models as parcels_models
from app.modules.planning import models as planning_models

__all__ = [
    "Base",
    "customers_models",
    "energy_models",
    "fleet_models",
    "idempotency",
    "identity_models",
    "logistics_models",
    "notifications_models",
    "outbox",
    "parcels_models",
    "planning_models",
]
