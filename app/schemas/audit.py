import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class AuditLogResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True, populate_by_name=True)

    id: uuid.UUID
    actor: str
    actor_subject: str | None
    action: str
    resource_type: str
    resource_id: uuid.UUID
    metadata: dict[str, Any] = Field(validation_alias="metadata_")
    occurred_at: datetime
    ip_address: str | None
    user_agent: str | None
    session_id: uuid.UUID | None


class AuditLogPage(BaseModel):
    items: list[AuditLogResponse]
    total: int
