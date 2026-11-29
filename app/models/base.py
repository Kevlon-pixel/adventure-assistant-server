import uuid
from datetime import datetime

from sqlalchemy import BigInteger, DateTime, Sequence, func
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


# Общий счётчик изменений для синхронизации. Каждая запись и каждое обновление
# синхронизируемой строки получает следующее значение; клиент хранит последнее
# увиденное и запрашивает только строки с большим номером.
sync_seq = Sequence("sync_seq", metadata=Base.metadata)


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class SyncMixin:
    """Поля строки, которая редактируется на устройстве и синхронизируется с сервером."""

    # Идентификатор выдаёт клиент: запись создаётся офлайн, до первого обращения к серверу.
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    # Момент последней правки на устройстве — по нему разрешаются конфликты.
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # Мягкое удаление: строка остаётся, чтобы удаление доехало до других устройств.
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    server_seq: Mapped[int] = mapped_column(
        BigInteger,
        server_default=sync_seq.next_value(),
        onupdate=sync_seq.next_value(),
        nullable=False,
        index=True,
    )
