import uuid

from fastapi import APIRouter, HTTPException, Query, status
from sqlalchemy import or_, select

from app.api.deps import AdminUser, CurrentUser, SessionDep
from app.models.catalog import Category
from app.models.user import Role, User
from app.schemas.text import Text
from app.schemas.trip import MAX_INTEGER
from app.schemas.user import RoleUpdate, UserOut, UserUpdate

router = APIRouter(tags=["users"])


@router.get("/users/me", response_model=UserOut)
async def get_me(user: CurrentUser) -> User:
    return user


@router.patch("/users/me", response_model=UserOut)
async def update_me(body: UserUpdate, user: CurrentUser, session: SessionDep) -> User:
    if body.display_name is not None:
        user.display_name = body.display_name.strip()
    if body.interests is not None:
        known = set(await session.scalars(select(Category.slug)))
        unknown = sorted(set(body.interests) - known)
        if unknown:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT, f"Unknown categories: {', '.join(unknown)}"
            )
        # Порядок сохраняется, дубликаты убираются.
        user.interests = list(dict.fromkeys(body.interests))
    await session.commit()
    return user


@router.get("/admin/users", response_model=list[UserOut])
async def list_users(
    _: AdminUser,
    session: SessionDep,
    q: Text | None = Query(default=None, max_length=100),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0, le=MAX_INTEGER),
) -> list[User]:
    query = select(User).order_by(User.created_at.desc()).limit(limit).offset(offset)
    if q:
        query = query.where(
            or_(User.email.icontains(q, autoescape=True), User.display_name.icontains(q, autoescape=True))
        )
    return list(await session.scalars(query))


@router.patch("/admin/users/{user_id}/role", response_model=UserOut)
async def set_role(user_id: uuid.UUID, body: RoleUpdate, admin: AdminUser, session: SessionDep) -> User:
    target = await session.get(User, user_id)
    if target is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User not found")
    # Администратор не может разжаловать сам себя: иначе система останется без администратора.
    if target.id == admin.id and body.role is not Role.admin:
        raise HTTPException(status.HTTP_409_CONFLICT, "Administrators cannot demote themselves")
    target.role = body.role
    await session.commit()
    return target
