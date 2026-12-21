import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, EmailStr, Field

from nexusai.core.constants import RoleName
from nexusai.services.users import UserWithRoles


class OrganizationOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    slug: str


class UserOut(BaseModel):
    id: uuid.UUID
    org_id: uuid.UUID
    department_id: uuid.UUID | None
    email: EmailStr
    full_name: str
    is_active: bool
    roles: list[str]
    created_at: datetime

    @classmethod
    def from_service(cls, item: UserWithRoles) -> "UserOut":
        u = item.user
        return cls(
            id=u.id,
            org_id=u.org_id,
            department_id=u.department_id,
            email=u.email,
            full_name=u.full_name,
            is_active=u.is_active,
            roles=item.roles,
            created_at=u.created_at,
        )


PASSWORD_FIELD = Field(min_length=10, max_length=128)


class RegisterRequest(BaseModel):
    organization_name: str = Field(min_length=2, max_length=200)
    email: EmailStr
    password: str = PASSWORD_FIELD
    full_name: str = Field(min_length=1, max_length=200)


class RegisterResponse(BaseModel):
    organization: OrganizationOut
    user: UserOut


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int
    refresh_token: str
    refresh_expires_in: int


class RefreshRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    refresh_token: str = Field(min_length=1, max_length=512)


class LogoutRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    refresh_token: str | None = Field(default=None, min_length=1, max_length=512)


class UserCreate(BaseModel):
    email: EmailStr
    password: str = PASSWORD_FIELD
    full_name: str = Field(min_length=1, max_length=200)
    roles: list[RoleName] = Field(default_factory=lambda: [RoleName.EMPLOYEE], min_length=1)
    department_id: uuid.UUID | None = None
