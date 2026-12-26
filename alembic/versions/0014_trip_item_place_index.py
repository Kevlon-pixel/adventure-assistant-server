"""trip item place index

Revision ID: 0014
Revises: 0013
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0014"
down_revision: str | Sequence[str] | None = "0013"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index("ix_trip_items_place_id", "trip_items", ["place_id"])


def downgrade() -> None:
    op.drop_index("ix_trip_items_place_id", table_name="trip_items")
