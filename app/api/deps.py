from typing import Annotated

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.cache import get_cache
from app.core.config import get_settings
from app.core.db import get_session
from app.core.security import decode_token
from app.models.user import CATALOG_EDITOR_ROLES, Role, User

_bearer = HTTPBearer(auto_error=False)

SessionDep = Annotated[AsyncSession, Depends(get_session)]


Credentials = Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)]


async def _get_token_user(session: SessionDep, credentials: Credentials) -> User | None:
    """Пользователь по токену доступа либо None, если токена нет или он не действует."""
    if credentials is None:
        return None
    user_id = decode_token(credentials.credentials, "access")
    if user_id is None:
        return None
    user = await session.get(User, user_id)
    if user is None:
        # Дальше такой запрос ждёт счётчик в Redis, и соединение с базой ему уже не нужно.
        await session.commit()
    return user


TokenUser = Annotated[User | None, Depends(_get_token_user)]


def invalid_token() -> HTTPException:
    return HTTPException(
        status.HTTP_401_UNAUTHORIZED,
        "Invalid or expired token",
        headers={"WWW-Authenticate": "Bearer"},
    )


async def get_optional_user(request: Request, user: TokenUser) -> User | None:
    """Пользователь по токену доступа либо None для гостя.
    Гость — это запрос без заголовка Authorization. Недействующий токен — отказ, а не гость:
    иначе приложение не узнает, что токен пора обновить, а модератор потеряет скрытые места."""
    if user is None and "Authorization" in request.headers:
        raise invalid_token()
    return user


OptionalUser = Annotated[User | None, Depends(get_optional_user)]


async def get_current_user(user: OptionalUser) -> User:
    if user is None:
        raise invalid_token()
    return user


CurrentUser = Annotated[User, Depends(get_current_user)]


def require_roles(*roles: Role):
    async def checker(user: CurrentUser) -> User:
        if user.role not in roles:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Insufficient permissions")
        return user

    return checker


# Каталог правят модераторы и администраторы; пользователями управляет только администратор.
CatalogEditor = Annotated[User, Depends(require_roles(*CATALOG_EDITOR_ROLES))]
AdminUser = Annotated[User, Depends(require_roles(Role.admin))]

RATE_WINDOW_S = 60


async def enforce_rate_limit(key: str, limit: int | None = None) -> None:
    """Отказывает, если по этому ключу за минуту набралось больше разрешённого.
    [limit] по умолчанию — предел для входа и регистрации."""
    if limit is None:
        limit = get_settings().auth_rate_limit_per_min
    if limit <= 0:
        return
    if await get_cache().hit(f"rate:{key}", RATE_WINDOW_S) > limit:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            "Too many attempts, try again in a minute",
            headers={"Retry-After": str(RATE_WINDOW_S)},
        )


def client_address(request: Request) -> str:
    return request.client.host if request.client else "unknown"


async def limit_by_address(request: Request) -> None:
    """Ограничение частоты по адресу клиента — от перебора паролей и массовой регистрации."""
    await enforce_rate_limit(f"ip:{client_address(request)}")


async def limit_guests(request: Request, user: TokenUser) -> None:
    """Ограничение частоты для запросов без входа: гость пользуется маршрутами и подбором
    плана наравне с вошедшим, но безымянных запросов с одного адреса не должно быть сколько угодно.
    Запрос с недействующим токеном считается гостевым, поэтому здесь TokenUser, а не OptionalUser:
    тот отказал бы раньше, чем запрос попадёт в счётчик."""
    if user is None:
        await enforce_rate_limit(f"guest:{client_address(request)}", get_settings().guest_rate_limit_per_min)
