"""destinations

Revision ID: 0007
Revises: 0006
"""

from collections.abc import Sequence

import sqlalchemy as sa
from geoalchemy2 import Geography

from alembic import op

revision: str = "0007"
down_revision: str | Sequence[str] | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Таблицы остаются пустыми: их наполняет scripts/load_destinations.py.
    op.create_geospatial_table(
        "destinations",
        sa.Column("id", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("name", sa.String(length=200), nullable=False),
        sa.Column("name_ru", sa.String(length=400), nullable=True),
        sa.Column("region", sa.String(length=400), nullable=True),
        sa.Column("country_code", sa.String(length=2), nullable=True),
        sa.Column("country", sa.String(length=400), nullable=True),
        sa.Column(
            "location",
            Geography(
                geometry_type="POINT",
                srid=4326,
                dimension=2,
                spatial_index=False,
                from_text="ST_GeogFromText",
                name="geography",
                nullable=False,
            ),
            nullable=False,
        ),
        sa.Column("population", sa.Integer(), nullable=True),
        sa.Column("feature_code", sa.String(length=10), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_geospatial_index(
        "ix_destinations_location",
        "destinations",
        ["location"],
        unique=False,
        postgresql_using="gist",
        postgresql_ops={},
    )
    op.create_table(
        "destination_names",
        sa.Column("key", sa.String(length=400, collation="C"), nullable=False),
        sa.Column("destination_id", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("is_main", sa.Boolean(), nullable=False),
        sa.PrimaryKeyConstraint("key", "destination_id"),
    )


def downgrade() -> None:
    op.drop_table("destination_names")
    op.drop_geospatial_index(
        "ix_destinations_location", table_name="destinations", postgresql_using="gist", column_name="location"
    )
    op.drop_geospatial_table("destinations")
