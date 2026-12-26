import uuid

from pydantic import BaseModel, ConfigDict, EmailStr, Field

from app.models.user import Role
from app.schemas.text import Text


class RegisterIn(BaseModel):
    email: EmailStr
    password: str = Field(min_length=8, max_length=128)
    display_name: Text = Field(min_length=1, max_length=100)


class LoginIn(BaseModel):
    email: EmailStr
    password: str


class RefreshIn(BaseModel):
    refresh_token: str


class TokenPair(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    # Почта проверяется при записи. Проверка и здесь прятала бы весь список пользователей
    # из-за одной строки, заведённой в обход API.
    email: str = Field(json_schema_extra={"format": "email"})
    display_name: str
    role: Role
    interests: list[str]


class AuthOut(BaseModel):
    user: UserOut
    tokens: TokenPair


class UserUpdate(BaseModel):
    display_name: Text | None = Field(default=None, min_length=1, max_length=100)
    interests: list[Text] | None = Field(default=None, max_length=50)


class RoleUpdate(BaseModel):
    role: Role
