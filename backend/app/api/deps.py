"""FastAPI dependencies: bearer authentication with realm checks and permission helpers."""
import uuid
from datetime import datetime, timezone

import jwt
from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import security as sec
from app.core.exceptions import AppError, ForbiddenError, UnauthorizedError
from app.core.permissions import Permission, role_has
from app.db.session import get_db
from app.models.accounts import AuthSession, User
from app.services.auth import REALM_ADMIN, REALM_USER, user_house_ids
from app.services.context import Principal, normalize_dt, utcnow
from app.services.houses import accessible_house_ids

bearer_optional = HTTPBearer(auto_error=False)


async def principal_from_token(db: AsyncSession, token: str, realm: str) -> Principal:
    try:
        claims = sec.decode_access_token(token, expected_realm=None)
    except jwt.ExpiredSignatureError:
        raise UnauthorizedError("Срок действия токена истёк")
    except jwt.InvalidTokenError:
        raise UnauthorizedError("Недействительный токен")
    if claims.get("realm") != realm:
        raise ForbiddenError("Токен другого контура")
    if claims.get("aud") != f"boiler-house-{realm}":
        raise UnauthorizedError("Недействительный токен")
    try:
        sid = uuid.UUID(claims["sid"])
        uid = uuid.UUID(claims["sub"])
    except Exception:
        raise UnauthorizedError("Недействительный токен")
    session = await db.get(AuthSession, sid)
    if session is None or session.revoked_at is not None:
        raise UnauthorizedError("Сессия отозвана")
    exp = normalize_dt(session.expires_at)
    if exp is not None and normalize_dt(utcnow()) > exp:
        raise UnauthorizedError("Сессия истекла")
    if session.realm != realm or session.user_id != uid:
        raise UnauthorizedError("Недействительный токен")
    user = await db.get(User, uid)
    if user is None or not user.is_active:
        raise UnauthorizedError("Учётная запись отключена или не найдена")
    if user.role != claims.get("role"):
        raise UnauthorizedError("Роль пользователя изменилась: войдите повторно")
    if realm == REALM_ADMIN and user.role != "ADMIN":
        raise ForbiddenError("Требуется роль администратора")
    house_ids = await user_house_ids(db, user.id) if realm == REALM_USER else []
    return Principal(
        id=user.id, login=user.login, full_name=user.full_name, role=user.role, realm=realm,
        sid=sid, jti=claims.get("jti", ""), house_ids=house_ids, must_change_password=bool(user.must_change_password),
    )


def _bearer_token(request: Request) -> str | None:
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip() or None
    return None


async def _realm_principal(db: AsyncSession, token: str, expected_realm: str) -> Principal:
    """Validate a token for the expected realm. A valid token of the other realm produces 403, not 401."""
    try:
        claims = sec.decode_access_token(token, expected_realm=None)
    except jwt.ExpiredSignatureError:
        raise UnauthorizedError("Срок действия токена истёк")
    except jwt.InvalidTokenError:
        raise UnauthorizedError("Недействительный токен")
    token_realm = claims.get("realm")
    if token_realm != expected_realm:
        raise ForbiddenError("Токен другого контура: используйте соответствующий вход")
    try:
        sid = uuid.UUID(claims["sid"])
        uid = uuid.UUID(claims["sub"])
    except Exception:
        raise UnauthorizedError("Недействительный токен")
    session = await db.get(AuthSession, sid)
    if session is None or session.revoked_at is not None or session.realm != expected_realm or session.user_id != uid:
        raise UnauthorizedError("Сессия отозвана")
    exp = normalize_dt(session.expires_at)
    if exp is not None and normalize_dt(utcnow()) > exp:
        raise UnauthorizedError("Сессия истекла")
    user = await db.get(User, uid)
    if user is None or not user.is_active:
        raise UnauthorizedError("Учётная запись отключена или не найдена")
    if user.role != claims.get("role"):
        raise UnauthorizedError("Роль пользователя изменилась: войдите повторно")
    if expected_realm == REALM_ADMIN and user.role != "ADMIN":
        raise ForbiddenError("Требуется роль администратора")
    house_ids = await user_house_ids(db, user.id) if expected_realm == REALM_USER else []
    return Principal(
        id=user.id, login=user.login, full_name=user.full_name, role=user.role, realm=expected_realm,
        sid=sid, jti=claims.get("jti", ""), house_ids=house_ids, must_change_password=bool(user.must_change_password),
    )


def _enforce_password_changed(p: Principal) -> None:
    if p.must_change_password:
        raise AppError(
            "Требуется смена временного пароля перед продолжением работы",
            status_code=403,
            code="PASSWORD_CHANGE_REQUIRED",
        )


async def get_admin(request: Request, db: AsyncSession = Depends(get_db)) -> Principal:
    token = _bearer_token(request)
    if not token:
        raise UnauthorizedError("Требуется токен администратора")
    p = await _realm_principal(db, token, REALM_ADMIN)
    _enforce_password_changed(p)
    p.require(Permission.MANAGE_HOUSES)
    return p


async def get_user(request: Request, db: AsyncSession = Depends(get_db)) -> Principal:
    token = _bearer_token(request)
    if not token:
        raise UnauthorizedError("Требуется токен пользователя")
    p = await _realm_principal(db, token, REALM_USER)
    _enforce_password_changed(p)
    if not role_has(p.role, Permission.VIEW_SITES):
        raise ForbiddenError("Недостаточно прав")
    return p


def require_permission(permission: Permission):
    async def _dep(principal: Principal = Depends(get_user)) -> Principal:
        if not role_has(principal.role, permission):
            raise ForbiddenError(f"Недостаточно прав: требуется разрешение «{permission.value}»")
        return principal
    return _dep


async def user_house_scope(principal: Principal = Depends(get_user), db: AsyncSession = Depends(get_db)) -> list[uuid.UUID]:
    return await accessible_house_ids(db, principal)
