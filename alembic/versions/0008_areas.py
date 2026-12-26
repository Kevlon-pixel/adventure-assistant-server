"""areas

Revision ID: 0008
Revises: 0007
"""

from collections.abc import Sequence

import sqlalchemy as sa
from geoalchemy2 import Geography

from alembic import op

revision: str = "0008"
down_revision: str | Sequence[str] | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _location() -> sa.Column:
    return sa.Column(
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
    )


def _create_link(table: str, column: str, target: str) -> None:
    op.create_table(
        table,
        sa.Column("area_id", sa.Uuid(), nullable=False),
        sa.Column(column, sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(["area_id"], ["areas.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint([column], [f"{target}.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("area_id", column),
    )
    op.create_index(f"ix_{table}_{column}", table, [column], unique=False)


def upgrade() -> None:
    op.create_geospatial_table(
        "areas",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("key", sa.String(length=700), nullable=False),
        sa.Column("destination_id", sa.Integer(), nullable=True),
        sa.Column("name", sa.String(length=400), nullable=False),
        _location(),
        sa.Column("radius_km", sa.Float(), nullable=False),
        sa.Column("is_expanded", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("stage", sa.String(length=20), nullable=True),
        sa.Column("error", sa.String(length=30), nullable=True),
        sa.Column("places_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("hotels_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("loaded_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("lease_token", sa.Uuid(), nullable=True),
        sa.Column("lease_until", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["destination_id"], ["destinations.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("key"),
    )
    op.create_index("ix_areas_next_attempt_at", "areas", ["next_attempt_at"], unique=False)
    op.create_geospatial_table(
        "hotels",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(length=300), nullable=False),
        sa.Column("kind", sa.String(length=20), nullable=False),
        _location(),
        sa.Column("address", sa.String(length=500), nullable=True),
        sa.Column("stars", sa.Integer(), nullable=True),
        sa.Column("osm_type", sa.String(length=10), nullable=False),
        sa.Column("osm_id", sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("uq_hotels_osm", "hotels", ["osm_type", "osm_id"], unique=True)
    _create_link("area_places", "place_id", "places")
    _create_link("area_hotels", "hotel_id", "hotels")
    op.create_table(
        "source_slots",
        sa.Column("source", sa.String(length=200), nullable=False),
        sa.Column("next_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("source"),
    )

    op.create_index("ix_places_wikidata", "places", ["wikidata_id"], unique=False)
    op.add_column("places", sa.Column("from_file", sa.Boolean(), server_default="false", nullable=False))
    # До сих пор места из открытых данных приходили только из файла каталога региона.
    op.execute("UPDATE places SET from_file = true WHERE source IN ('osm', 'wikidata')")


def downgrade() -> None:
    op.drop_column("places", "from_file")
    op.drop_index("ix_places_wikidata", table_name="places")
    op.drop_table("source_slots")
    op.drop_index("ix_area_hotels_hotel_id", table_name="area_hotels")
    op.drop_table("area_hotels")
    op.drop_index("ix_area_places_place_id", table_name="area_places")
    op.drop_table("area_places")
    op.drop_index("uq_hotels_osm", table_name="hotels")
    op.drop_geospatial_table("hotels")
    op.drop_index("ix_areas_next_attempt_at", table_name="areas")
    op.drop_geospatial_table("areas")
