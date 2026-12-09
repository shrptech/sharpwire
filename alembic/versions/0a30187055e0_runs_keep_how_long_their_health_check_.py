"""runs keep how long their health check took

Revision ID: 0a30187055e0
Revises: 593ee0749c67
Create Date: 2026-12-02 15:56:35.094531

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0a30187055e0"
down_revision: str | Sequence[str] | None = "593ee0749c67"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("runs", sa.Column("health_seconds", sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column("runs", "health_seconds")
