import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, func
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class UserSession(Base):
    """Вход пользователя на одном устройстве.

    Токен обновления действует, только пока жива его запись здесь: выход из аккаунта
    удаляет запись, и токен перестаёт работать сразу, а не через месяц по сроку.
    """

    __tablename__ = "user_sessions"

    # Этот идентификатор зашит в токен обновления.
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    # Отодвигается при каждом обновлении токенов: активное устройство не разлогинивается.
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
