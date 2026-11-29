"""device reminder lead

Revision ID: 0006
Revises: 0005
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0006"
down_revision: str | Sequence[str] | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Пусто — срок по умолчанию из настроек сервера.
    op.add_column("devices", sa.Column("reminder_lead_min", sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column("devices", "reminder_lead_min")
