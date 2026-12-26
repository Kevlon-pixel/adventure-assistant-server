import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError

from app.core.config import get_settings

TokenType = Literal["access", "refresh"]

_hasher = PasswordHasher()


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password: str, password_hash: str) -> bool:
    try:
        return _hasher.verify(password_hash, password)
    # Пароль с половиной суррогатной пары не кодируется в UTF-8 — такого ни у кого нет.
    except (VerificationError, InvalidHashError, UnicodeEncodeError):
        return False


@dataclass(frozen=True)
class TokenClaims:
    user_id: uuid.UUID
    # Вход, к которому относится токен обновления; у токена доступа его нет.
    session_id: uuid.UUID | None


def refresh_ttl() -> timedelta:
    return timedelta(days=get_settings().refresh_ttl_days)


def create_token(user_id: uuid.UUID, token_type: TokenType, session_id: uuid.UUID | None = None) -> str:
    settings = get_settings()
    now = datetime.now(UTC)
    ttl = timedelta(minutes=settings.access_ttl_min) if token_type == "access" else refresh_ttl()
    payload = {"sub": str(user_id), "type": token_type, "iat": now, "exp": now + ttl}
    if session_id is not None:
        payload["sid"] = str(session_id)
    return jwt.encode(payload, settings.jwt_secret, algorithm=settings.jwt_algorithm)


def read_token(token: str, expected_type: TokenType) -> TokenClaims | None:
    """Содержимое токена или None, если он невалиден, просрочен или не того типа."""
    settings = get_settings()
    try:
        payload = jwt.decode(token, settings.jwt_secret, algorithms=[settings.jwt_algorithm])
        if payload.get("type") != expected_type:
            return None
        session_id = payload.get("sid")
        return TokenClaims(uuid.UUID(payload["sub"]), uuid.UUID(session_id) if session_id else None)
    except (jwt.PyJWTError, KeyError, ValueError):
        return None


def decode_token(token: str, expected_type: TokenType) -> uuid.UUID | None:
    """Возвращает id пользователя или None, если токен невалиден, просрочен или не того типа."""
    claims = read_token(token, expected_type)
    return claims.user_id if claims else None
