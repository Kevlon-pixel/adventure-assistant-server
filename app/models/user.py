import enum
import uuid

from sqlalchemy import Enum, String
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin


class Role(enum.StrEnum):
    user = "user"
    moderator = "moderator"
    admin = "admin"


# Каталог правят модераторы и администраторы.
CATALOG_EDITOR_ROLES = (Role.moderator, Role.admin)


class User(TimestampMixin, Base):
    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    email: Mapped[str] = mapped_column(String(320), unique=True, nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    display_name: Mapped[str] = mapped_column(String(100), nullable=False)
    role: Mapped[Role] = mapped_column(
        Enum(Role, name="user_role"), default=Role.user, server_default=Role.user.value, nullable=False
    )
    # Интересы — slug'и категорий каталога; используются в рекомендациях.
    interests: Mapped[list[str]] = mapped_column(
        ARRAY(String(50)), default=list, server_default="{}", nullable=False
    )

    @property
    def can_edit_catalog(self) -> bool:
        return self.role in CATALOG_EDITOR_ROLES
