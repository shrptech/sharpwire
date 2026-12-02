import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import DateTime, ForeignKey, Index, Integer, String, Text, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base
from app.enums import RunStatus
from app.models._constants import check_in
from app.models._mixins import CreatedAtMixin, UUIDPrimaryKeyMixin


class Run(UUIDPrimaryKeyMixin, CreatedAtMixin, Base):
    """One apply of one approved plan to one target (docs/05-apply-and-rollout.md), with what it found and did.

    The row is written before anything is changed on the device, so a worker that dies mid-run leaves it `applying`
    for crash recovery to find. The export and the removed rows are what a person needs to restore by hand.
    """

    __tablename__ = "runs"
    __table_args__ = (
        check_in("status", RunStatus, "ck_run_status"),
        Index("ix_runs_target_id_created_at", "target_id", "created_at"),
        Index("ix_runs_status", "status", postgresql_where=text("status = 'applying'")),
    )

    target_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("targets.id"), nullable=False)
    plan_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("plans.id"), nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False, default="applying", server_default=text("'applying'"))
    detail: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default=text("''"))
    log: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list, server_default=text("'[]'"))
    export: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default=text("''"))
    removed_rows: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'")
    )
    baseline: Mapped[dict[str, str]] = mapped_column(JSONB, nullable=False, default=dict, server_default=text("'{}'"))
    health: Mapped[dict[str, str]] = mapped_column(JSONB, nullable=False, default=dict, server_default=text("'{}'"))
    # Seconds from arming to the `health` reading, so the run page can apply the driver's own `regressions` rule.
    health_seconds: Mapped[int | None] = mapped_column(Integer)
    # Who asked for the apply: the plan's `apply_requested_by`, a person logged in through Kanidm.
    requested_by: Mapped[str | None] = mapped_column(String)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # A run that changed the device and didn't end kept blocks the core pair until it's settled: by the target
    # reading in sync with NetBox afterwards (`settled_by` "reconcile"), or by a person who checked the device.
    settled_by: Mapped[str | None] = mapped_column(String)
    settled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
