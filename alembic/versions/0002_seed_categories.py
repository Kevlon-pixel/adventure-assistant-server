"""seed categories

Revision ID: 0002
Revises: 0001
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0002"
down_revision: str | Sequence[str] | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Базовый справочник категорий: без него каталог и фильтры пусты.
# Третье значение — типовое время посещения в минутах.
CATEGORIES = [
    ("sight", "Достопримечательности", 30),
    ("museum", "Музеи", 90),
    ("castle", "Замки и форты", 60),
    ("architecture", "Архитектура", 20),
    ("religion", "Храмы", 30),
    ("monument", "Памятники", 15),
    ("history", "История", 40),
    ("art", "Искусство", 20),
    ("park", "Парки", 60),
    ("nature", "Природа", 90),
    ("beach", "Пляжи", 120),
    ("viewpoint", "Смотровые площадки", 20),
    ("entertainment", "Развлечения", 120),
]


def upgrade() -> None:
    categories = sa.table(
        "categories",
        sa.column("slug", sa.String),
        sa.column("name", sa.String),
        sa.column("default_visit_min", sa.Integer),
        sa.column("sort_order", sa.Integer),
    )
    op.bulk_insert(
        categories,
        [
            {"slug": slug, "name": name, "default_visit_min": visit_min, "sort_order": index}
            for index, (slug, name, visit_min) in enumerate(CATEGORIES)
        ],
    )


def downgrade() -> None:
    op.execute("DELETE FROM categories")
