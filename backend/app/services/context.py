"""Request context helpers (request id, client info) and access-control helpers."""
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone

from fastapi import Request

from app.core.exceptions import ForbiddenError
from app.core.permissions import Permission, Role, role_has


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def normalize_dt(dt: datetime | None) -> datetime | None:
    """Store all timestamps in UTC; SQLite returns naive datetimes."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


@dataclass
class ClientInfo:
    ip: str | None = None
    user_agent: str | None = None
    request_id: str | None = None
    correlation_id: str | None = None


def client_info(request: Request) -> ClientInfo:
    ip = request.client.host if request.client else None
    ua = request.headers.get("user-agent")
    return ClientInfo(
        ip=ip,
        user_agent=(ua or "")[:512] or None,
        request_id=getattr(request.state, "request_id", None),
        correlation_id=request.headers.get("x-correlation-id") or getattr(request.state, "request_id", None),
    )


@dataclass
class Principal:
    id: uuid.UUID
    login: str
    full_name: str
    role: str
    realm: str
    sid: uuid.UUID
    jti: str
    house_ids: list[uuid.UUID] = field(default_factory=list)
    must_change_password: bool = False

    @property
    def role_enum(self) -> Role:
        return Role(self.role)

    def can(self, permission: Permission | str) -> bool:
        return role_has(self.role, permission)

    def require(self, permission: Permission | str) -> None:
        if not self.can(permission):
            raise ForbiddenError(f"Недостаточно прав: требуется разрешение «{Permission(permission).value}»")
