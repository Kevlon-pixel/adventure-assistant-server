"""trip travel profile

Revision ID: 0013
Revises: 0012
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0013"
down_revision: str | Sequence[str] | None = "0012"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # У прежних поездок способ не выбран. server_seq у них не растёт: для устройств ничего
    # не изменилось.
    op.add_column("trips", sa.Column("travel_profile", sa.String(length=10), nullable=True))


def downgrade() -> None:
    op.drop_column("trips", "travel_profile")
