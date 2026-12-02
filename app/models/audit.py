import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import DateTime, Index, String, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base
from app.models._mixins import UUIDPrimaryKeyMixin


class AuditLog(UUIDPrimaryKeyMixin, Base):
    """An immutable record of every change a person asked for: sharpstack's audit_logs, without tenants.

    Written at the API layer when the request is accepted (app/api/_audit.py), so it records what was asked, with
    who asked, from where and in which session. `actor` is the person's Kanidm name; there's no users table in v1.
    action and resource_type are freeform, so a new endpoint needs no migration.
    """

    __tablename__ = "audit_logs"
    __table_args__ = (
        Index("ix_audit_logs_occurred_at", "occurred_at", "id"),
        Index("ix_audit_logs_resource", "resource_type", "resource_id"),
        Index("ix_audit_logs_actor", "actor", "occurred_at"),
    )

    actor: Mapped[str] = mapped_column(String, nullable=False)
    # The person's id at Kanidm (the token's `sub`): stable when a name changes or is reused.
    actor_subject: Mapped[str | None] = mapped_column(String)
    action: Mapped[str] = mapped_column(String, nullable=False)
    resource_type: Mapped[str] = mapped_column(String, nullable=False)
    resource_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    metadata_: Mapped[dict[str, Any]] = mapped_column(
        "metadata", JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=text("now()"))
    ip_address: Mapped[str | None] = mapped_column(String)
    user_agent: Mapped[str | None] = mapped_column(String)
    session_id: Mapped[uuid.UUID | None] = mapped_column()
