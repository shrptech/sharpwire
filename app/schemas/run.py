import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict

from app.enums import RunStatus


class RunResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    target_id: uuid.UUID
    plan_id: uuid.UUID
    status: RunStatus
    detail: str
    log: list[str]
    baseline: dict[str, str]
    health: dict[str, str]
    health_seconds: int | None
    removed_rows: dict[str, Any]
    requested_by: str | None
    created_at: datetime
    finished_at: datetime | None
    settled_by: str | None
    settled_at: datetime | None


class RunPage(BaseModel):
    items: list[RunResponse]
    total: int


class RunExport(BaseModel):
    """The device's export before the run: large, so it has its own endpoint."""

    id: uuid.UUID
    export: str
