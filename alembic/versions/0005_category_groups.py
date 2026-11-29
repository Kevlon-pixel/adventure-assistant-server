"""category groups

Revision ID: 0005
Revises: 0004
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0005"
down_revision: str | Sequence[str] | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Группы базового справочника. Категория, которой здесь нет, остаётся в «прочем».
GROUPS = {
    "city": ["sight", "castle", "architecture", "religion", "monument", "history"],
    "culture": ["museum", "art", "entertainment"],
    "nature": ["park", "nature", "beach", "viewpoint"],
}


def upgrade() -> None:
    op.add_column(
        "categories", sa.Column("group_slug", sa.String(length=20), server_default="other", nullable=False)
    )
    categories = sa.table("categories", sa.column("slug", sa.String), sa.column("group_slug", sa.String))
    for group, slugs in GROUPS.items():
        op.execute(categories.update().where(categories.c.slug.in_(slugs)).values(group_slug=group))


def downgrade() -> None:
    op.drop_column("categories", "group_slug")
