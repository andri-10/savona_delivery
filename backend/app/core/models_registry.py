"""Import every module's models here so `Base.metadata` is complete for Alembic autogenerate."""

from app.core.db import Base
from app.modules.customers import models as customers_models
from app.modules.identity import models as identity_models
from app.modules.logistics import models as logistics_models

__all__ = ["Base", "customers_models", "identity_models", "logistics_models"]
