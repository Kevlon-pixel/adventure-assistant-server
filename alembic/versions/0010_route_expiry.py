"""route expiry

Revision ID: 0010
Revises: 0009
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0010"
down_revision: str | Sequence[str] | None = "0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Таблица — кэш. Среди прежних маршрутов есть бессмысленные: точки вне региона
    # притягивались к его ближайшей дороге. Отличить их нельзя, поэтому кэш очищается.
    op.execute("DELETE FROM routes")
    op.add_column("routes", sa.Column("source", sa.String(length=20), nullable=False))
    op.add_column("routes", sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False))


def downgrade() -> None:
    op.drop_column("routes", "expires_at")
    op.drop_column("routes", "source")
