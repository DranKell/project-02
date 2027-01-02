"""Authentication schemas."""
from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.common import ORMModel


class LoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_extra={"examples": [{"login": "dispatcher", "password": "example-password"}]})

    login: str = Field(min_length=1, max_length=128)
    password: str = Field(min_length=1, max_length=256)


class ChangePasswordRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    current_password: str = Field(min_length=1, max_length=256)
    new_password: str = Field(min_length=8, max_length=256)


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int
    user: "UserMe"


class UserMe(ORMModel):
    id: UUID
    login: str
    full_name: str
    role: str
    realm: str
    permissions: list[str]
    is_active: bool
    must_change_password: bool = False
    house_ids: list[UUID] = []


class WsTicketResponse(BaseModel):
    ticket: str
    expires_in: int
