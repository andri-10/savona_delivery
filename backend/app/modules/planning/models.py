import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import BigInteger, ForeignKey, Identity, Index, String, Uuid, text
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base, UUIDPrimaryKeyMixin, str_enum
from app.modules.planning.schemas import PlanningRunStatus, PlanningTrigger


class PlanningRun(UUIDPrimaryKeyMixin, Base):
    """One planner call: what it was asked, what it answered, what we did with it."""

    __tablename__ = "planning_runs"
    __table_args__ = (Index("ix_planning_runs_started_at", "started_at"),)

    status: Mapped[PlanningRunStatus] = mapped_column(
        str_enum(PlanningRunStatus, "planning_run_status")
    )
    trigger_event: Mapped[PlanningTrigger] = mapped_column(
        str_enum(PlanningTrigger, "planning_trigger", 30)
    )
    coalesced_triggers: Mapped[int]
    dry_run: Mapped[bool] = mapped_column(default=False)
    planner: Mapped[str] = mapped_column(String(20))
    started_at: Mapped[datetime]
    finished_at: Mapped[datetime | None]
    duration_ms: Mapped[int | None]
    request: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    response: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    validation_errors: Mapped[list[str]] = mapped_column(JSONB, default=list)
    mission_ids: Mapped[list[uuid.UUID]] = mapped_column(ARRAY(Uuid), default=list)
    unassigned_parcel_ids: Mapped[list[uuid.UUID]] = mapped_column(ARRAY(Uuid), default=list)
    missions_planned: Mapped[int] = mapped_column(default=0)
    parcels_assigned: Mapped[int] = mapped_column(default=0)
    charging_decisions: Mapped[int] = mapped_column(default=0)
    error: Mapped[str | None] = mapped_column(String(200))


class PlanningTriggerRow(Base):
    """A reason to plan. Event handlers (worker) and the admin trigger (API) insert rows; the
    orchestrator consumes every pending row into one run (coalescing)."""

    __tablename__ = "planning_triggers"
    __table_args__ = (
        Index("ix_planning_triggers_pending", "id", postgresql_where=text("run_id IS NULL")),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    kind: Mapped[PlanningTrigger] = mapped_column(str_enum(PlanningTrigger, "planning_trigger", 30))
    dry_run: Mapped[bool] = mapped_column(default=False)
    reason: Mapped[str | None] = mapped_column(String(200))
    created_at: Mapped[datetime]
    run_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("planning_runs.id", ondelete="SET NULL")
    )
