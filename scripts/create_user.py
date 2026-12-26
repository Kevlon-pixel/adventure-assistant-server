"""Создаёт пользователя с заданной ролью или меняет роль существующему.

Нужен, чтобы завести первого администратора: через API роль выдаёт только администратор.

Запуск:  uv run python -m scripts.create_user admin@example.com --role admin
Пароль запрашивается с клавиатуры (или берётся из переменной PLANNER_PASSWORD).
"""

import argparse
import asyncio
import getpass
import os

from pydantic import EmailStr, TypeAdapter, ValidationError
from sqlalchemy import delete, select

from app.core.db import dispose_engine, get_sessionmaker
from app.core.security import hash_password
from app.models import Role, User, UserSession


def checked_email(value: str) -> str:
    """Почта в том же виде, в каком её принимает и хранит API: с другой пользователь не войдёт."""
    try:
        return TypeAdapter(EmailStr).validate_python(value).lower()
    except ValidationError:
        raise SystemExit(f"Недопустимая почта: {value}") from None


async def create_or_update(email: str, role: Role, name: str, password: str | None) -> str:
    async with get_sessionmaker()() as session:
        user = await session.scalar(select(User).where(User.email == email))
        if user is None:
            if not password:
                raise SystemExit("Для нового пользователя нужен пароль.")
            session.add(
                User(email=email, password_hash=hash_password(password), display_name=name, role=role)
            )
            action = "создан"
        else:
            user.role = role
            if password:
                user.password_hash = hash_password(password)
                # Старый пароль могли узнать: войти заново придётся на всех устройствах.
                await session.execute(delete(UserSession).where(UserSession.user_id == user.id))
            action = "обновлён"
        await session.commit()
    return action


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("email")
    parser.add_argument("--role", choices=[r.value for r in Role], default=Role.admin.value)
    parser.add_argument("--name", default="Администратор")
    args = parser.parse_args()
    email = checked_email(args.email)

    password = os.environ.get("PLANNER_PASSWORD")
    if password is None:
        password = getpass.getpass("Пароль (пусто — не менять у существующего): ")
    if password and len(password) < 8:
        raise SystemExit("Пароль должен быть не короче 8 символов.")

    try:
        action = await create_or_update(email, Role(args.role), args.name, password or None)
    finally:
        await dispose_engine()
    print(f"Пользователь {email} {action}, роль: {args.role}")


if __name__ == "__main__":
    asyncio.run(main())
