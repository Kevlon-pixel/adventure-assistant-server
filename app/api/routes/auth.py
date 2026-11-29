from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.api.deps import SessionDep, enforce_rate_limit, limit_by_address
from app.core.security import hash_password, verify_password
from app.models.user import User
from app.schemas.user import AuthOut, LoginIn, RefreshIn, RegisterIn, TokenPair, UserOut
from app.services import sessions

router = APIRouter(prefix="/auth", tags=["auth"], dependencies=[Depends(limit_by_address)])


@router.post("/register", response_model=AuthOut, status_code=status.HTTP_201_CREATED)
async def register(body: RegisterIn, session: SessionDep) -> AuthOut:
    user = User(
        email=body.email.lower(),
        password_hash=hash_password(body.password),
        display_name=body.display_name.strip(),
    )
    session.add(user)
    try:
        await session.flush()
    except IntegrityError:
        await session.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "Email is already registered") from None
    tokens = await sessions.open_session(session, user)
    await session.commit()
    return AuthOut(user=UserOut.model_validate(user), tokens=tokens)


@router.post("/login", response_model=AuthOut)
async def login(body: LoginIn, session: SessionDep) -> AuthOut:
    email = body.email.lower()
    # Перебор пароля к одной почте с разных адресов тоже упирается в ограничение.
    await enforce_rate_limit(f"login:{email}")
    user = await session.scalar(select(User).where(User.email == email))
    # Один и тот же ответ для неизвестной почты и неверного пароля: не раскрываем, кто зарегистрирован.
    if user is None or not verify_password(body.password, user.password_hash):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid email or password")
    tokens = await sessions.open_session(session, user)
    await session.commit()
    return AuthOut(user=UserOut.model_validate(user), tokens=tokens)


@router.post("/refresh", response_model=TokenPair)
async def refresh(body: RefreshIn, session: SessionDep) -> TokenPair:
    tokens = await sessions.refresh_session(session, body.refresh_token)
    if tokens is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid or expired refresh token")
    await session.commit()
    return tokens


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(body: RefreshIn, session: SessionDep) -> Response:
    """Завершает вход: токен обновления перестаёт действовать. Сам он и есть пропуск
    к этому действию, поэтому токен доступа здесь не нужен — он мог уже истечь."""
    await sessions.close_session(session, body.refresh_token)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
