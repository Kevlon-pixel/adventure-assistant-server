"""Входы пользователей и выдача токенов.

Токен доступа живёт полчаса и проверяется одной подписью. Токен обновления привязан
к записи о входе: пока запись есть, по нему выдаётся новая пара токенов; выход из
аккаунта удаляет запись, и украденный токен обновления больше ничего не даёт.

Токен обновления при обмене не становится одноразовым. Приложение работает офлайн, и
ответ с новой парой может не дойти — одноразовый токен в такой момент разлогинил бы
пользователя вместе с несинхронизированными правками.
"""

from datetime import UTC, datetime

from sqlalchemy import delete, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import create_token, read_token, refresh_ttl
from app.models.session import UserSession
from app.models.user import User
from app.schemas.user import TokenPair


def _pair(user: User, session_row: UserSession) -> TokenPair:
    return TokenPair(
        access_token=create_token(user.id, "access"),
        refresh_token=create_token(user.id, "refresh", session_row.id),
    )


async def open_session(session: AsyncSession, user: User) -> TokenPair:
    """Новый вход: запись о нём и первая пара токенов. Фиксацию делает вызывающий."""
    now = datetime.now(UTC)
    # Заодно убираются истёкшие входы этого пользователя — отдельная уборка не нужна.
    await session.execute(
        delete(UserSession).where(UserSession.user_id == user.id, UserSession.expires_at < now)
    )
    row = UserSession(user_id=user.id, expires_at=now + refresh_ttl())
    session.add(row)
    await session.flush()
    return _pair(user, row)


async def refresh_session(session: AsyncSession, refresh_token: str) -> TokenPair | None:
    """Новая пара токенов по токену обновления либо None, если вход завершён или истёк."""
    claims = read_token(refresh_token, "refresh")
    if claims is None or claims.session_id is None:
        return None
    now = datetime.now(UTC)
    row = await session.scalar(
        update(UserSession)
        .where(
            UserSession.id == claims.session_id,
            UserSession.user_id == claims.user_id,
            UserSession.expires_at > now,
        )
        .values(expires_at=now + refresh_ttl())
        .returning(UserSession)
    )
    if row is None:
        return None
    user = await session.get(User, claims.user_id)
    if user is None:
        return None
    return _pair(user, row)


async def close_session(session: AsyncSession, refresh_token: str) -> None:
    """Завершает вход. Неизвестный или уже завершённый вход — не ошибка."""
    claims = read_token(refresh_token, "refresh")
    if claims is None or claims.session_id is None:
        return
    await session.execute(
        delete(UserSession).where(UserSession.id == claims.session_id, UserSession.user_id == claims.user_id)
    )
