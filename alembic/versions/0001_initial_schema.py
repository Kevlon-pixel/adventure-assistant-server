"""initial schema

Revision ID: de6422f98b4b
Revises:
Create Date: 2026-11-28 18:55:08.616398

"""

from collections.abc import Sequence

import sqlalchemy as sa
from geoalchemy2 import Geography
from sqlalchemy.dialects import postgresql

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0001"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS postgis")
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
    # Общий счётчик изменений для синхронизации (см. app/models/base.py).
    op.execute(sa.schema.CreateSequence(sa.Sequence("sync_seq")))

    op.create_table(
        "categories",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("slug", sa.String(length=50), nullable=False),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column("default_visit_min", sa.Integer(), server_default="60", nullable=False),
        sa.Column("sort_order", sa.Integer(), server_default="0", nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("slug"),
    )
    op.create_geospatial_table(
        "routes",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("profile", sa.String(length=10), nullable=False),
        sa.Column("waypoints_hash", sa.String(length=64), nullable=False),
        sa.Column("distance_m", sa.Float(), nullable=False),
        sa.Column("duration_s", sa.Float(), nullable=False),
        sa.Column(
            "geometry",
            Geography(
                geometry_type="LINESTRING",
                srid=4326,
                dimension=2,
                spatial_index=False,
                from_text="ST_GeogFromText",
                name="geography",
                nullable=False,
            ),
            nullable=False,
        ),
        sa.Column("legs", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("uq_routes_profile_hash", "routes", ["profile", "waypoints_hash"], unique=True)
    op.create_table(
        "users",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("email", sa.String(length=320), nullable=False),
        sa.Column("password_hash", sa.String(length=255), nullable=False),
        sa.Column("display_name", sa.String(length=100), nullable=False),
        sa.Column(
            "role",
            sa.Enum("user", "moderator", "admin", name="user_role"),
            server_default="user",
            nullable=False,
        ),
        sa.Column("interests", postgresql.ARRAY(sa.String(length=50)), server_default="{}", nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("email"),
    )
    op.create_geospatial_table(
        "places",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(length=300), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("category_id", sa.Integer(), nullable=False),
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
        sa.Column("address", sa.String(length=500), nullable=True),
        sa.Column("city", sa.String(length=200), nullable=True),
        sa.Column("opening_hours", sa.String(length=500), nullable=True),
        sa.Column("website", sa.String(length=1000), nullable=True),
        sa.Column("phone", sa.String(length=100), nullable=True),
        sa.Column("wikipedia_url", sa.String(length=1000), nullable=True),
        sa.Column("visit_duration_min", sa.Integer(), nullable=True),
        sa.Column("popularity", sa.Float(), server_default="0", nullable=False),
        sa.Column("image_url", sa.String(length=1000), nullable=True),
        sa.Column("images", postgresql.JSONB(astext_type=sa.Text()), server_default="[]", nullable=False),
        sa.Column("is_published", sa.Boolean(), server_default="true", nullable=False),
        sa.Column("source", sa.String(length=20), server_default="manual", nullable=False),
        sa.Column("osm_type", sa.String(length=10), nullable=True),
        sa.Column("osm_id", sa.BigInteger(), nullable=True),
        sa.Column("wikidata_id", sa.String(length=20), nullable=True),
        sa.Column("created_by", sa.Uuid(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(["category_id"], ["categories.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["created_by"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_places_category", "places", ["category_id"], unique=False)
    op.create_geospatial_index(
        "ix_places_location", "places", ["location"], unique=False, postgresql_using="gist", postgresql_ops={}
    )
    op.create_index(
        "ix_places_name_trgm",
        "places",
        ["name"],
        unique=False,
        postgresql_using="gin",
        postgresql_ops={"name": "gin_trgm_ops"},
    )
    op.create_index("uq_places_osm", "places", ["osm_type", "osm_id"], unique=True)
    op.create_table(
        "trips",
        sa.Column("owner_id", sa.Uuid(), nullable=False),
        sa.Column("title", sa.String(length=200), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("start_date", sa.Date(), nullable=False),
        sa.Column("end_date", sa.Date(), nullable=False),
        sa.Column("cover_url", sa.String(length=1000), nullable=True),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "server_seq", sa.BigInteger(), server_default=sa.text("nextval('sync_seq')"), nullable=False
        ),
        sa.ForeignKeyConstraint(["owner_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_trips_owner_id"), "trips", ["owner_id"], unique=False)
    op.create_index(op.f("ix_trips_server_seq"), "trips", ["server_seq"], unique=False)
    op.create_table(
        "trip_items",
        sa.Column("trip_id", sa.Uuid(), nullable=False),
        sa.Column("place_id", sa.Uuid(), nullable=True),
        sa.Column("custom_title", sa.String(length=300), nullable=True),
        sa.Column("custom_lat", sa.Float(), nullable=True),
        sa.Column("custom_lon", sa.Float(), nullable=True),
        sa.Column("day_index", sa.Integer(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("start_time", sa.Time(), nullable=True),
        sa.Column("duration_min", sa.Integer(), nullable=True),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "server_seq", sa.BigInteger(), server_default=sa.text("nextval('sync_seq')"), nullable=False
        ),
        sa.ForeignKeyConstraint(["place_id"], ["places.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["trip_id"], ["trips.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_trip_items_server_seq"), "trip_items", ["server_seq"], unique=False)
    op.create_index(op.f("ix_trip_items_trip_id"), "trip_items", ["trip_id"], unique=False)
    op.create_table(
        "trip_notes",
        sa.Column("trip_id", sa.Uuid(), nullable=False),
        sa.Column("item_id", sa.Uuid(), nullable=True),
        sa.Column("text", sa.Text(), server_default="", nullable=False),
        sa.Column("photos", postgresql.JSONB(astext_type=sa.Text()), server_default="[]", nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "server_seq", sa.BigInteger(), server_default=sa.text("nextval('sync_seq')"), nullable=False
        ),
        sa.ForeignKeyConstraint(["item_id"], ["trip_items.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["trip_id"], ["trips.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_trip_notes_server_seq"), "trip_notes", ["server_seq"], unique=False)
    op.create_index(op.f("ix_trip_notes_trip_id"), "trip_notes", ["trip_id"], unique=False)


def downgrade() -> None:
    op.drop_index(op.f("ix_trip_notes_trip_id"), table_name="trip_notes")
    op.drop_index(op.f("ix_trip_notes_server_seq"), table_name="trip_notes")
    op.drop_table("trip_notes")
    op.drop_index(op.f("ix_trip_items_trip_id"), table_name="trip_items")
    op.drop_index(op.f("ix_trip_items_server_seq"), table_name="trip_items")
    op.drop_table("trip_items")
    op.drop_index(op.f("ix_trips_server_seq"), table_name="trips")
    op.drop_index(op.f("ix_trips_owner_id"), table_name="trips")
    op.drop_table("trips")
    op.drop_index("uq_places_osm", table_name="places")
    op.drop_index(
        "ix_places_name_trgm",
        table_name="places",
        postgresql_using="gin",
        postgresql_ops={"name": "gin_trgm_ops"},
    )
    op.drop_geospatial_index(
        "ix_places_location", table_name="places", postgresql_using="gist", column_name="location"
    )
    op.drop_index("ix_places_category", table_name="places")
    op.drop_geospatial_table("places")
    op.drop_table("users")
    op.drop_index("uq_routes_profile_hash", table_name="routes")
    op.drop_geospatial_table("routes")
    op.drop_table("categories")
    op.execute("DROP TYPE user_role")
    op.execute(sa.schema.DropSequence(sa.Sequence("sync_seq")))
