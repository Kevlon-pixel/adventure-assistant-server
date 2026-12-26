"""removed places

Revision ID: 0012
Revises: 0011
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0012"
down_revision: str | Sequence[str] | None = "0011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("places", sa.Column("removed_at", sa.DateTime(timezone=True), nullable=True))
    # Правка места с images = null сохраняла в столбце JSON null вместо списка.
    op.execute("UPDATE places SET images = '[]' WHERE jsonb_typeof(images) <> 'array'")
    # Удаление категории оставляло её в интересах, и сервер потом не принимал весь список.
    op.execute(
        """
        UPDATE users
        SET interests = ARRAY(
            SELECT i.slug
            FROM unnest(interests) WITH ORDINALITY AS i (slug, position)
            WHERE i.slug IN (SELECT slug FROM categories)
            ORDER BY i.position
        )
        WHERE NOT interests <@ ARRAY(SELECT slug FROM categories)
        """
    )


def downgrade() -> None:
    # Без столбца убранные места остаются снятыми с публикации.
    op.drop_column("places", "removed_at")
