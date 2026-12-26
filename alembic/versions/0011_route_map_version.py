"""route map version

Revision ID: 0011
Revises: 0010
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0011"
down_revision: str | Sequence[str] | None = "0010"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Пусто у маршрутов внешнего сервера. Маршрут своего OSRM без версии строится заново.
    op.add_column("routes", sa.Column("map_version", sa.String(), nullable=True))


def downgrade() -> None:
    op.drop_column("routes", "map_version")
