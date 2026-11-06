"""Import every module's models here so `Base.metadata` is complete for Alembic autogenerate."""

from app.core.db import Base

__all__ = ["Base"]
