"""Authentication service: login, refresh rotation with reuse detection, logout, revocation checks."""
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import security as sec
from app.core.config import get_settings
from app.core.exceptions import ForbiddenError, UnauthorizedError
from app.core.permissions import permissions_for
from app.models.accounts import AuthSession, User, UserHouseAccess
from app.services.audit import write_audit
from app.services.context import ClientInfo, Principal, normalize_dt, utcnow

REALM_ADMIN = "admin"
REALM_USER = "user"


@dataclass
class TokenPair:
    access_token: str
    refresh_token: str
    expires_in: int
    user: User
    session_id: uuid.UUID


def _realm_roles(realm: str) -> tuple[str, ...]:
    return ("ADMIN",) if realm == REALM_ADMIN else ("SUPERVISOR", "DISPATCHER", "OBSERVER")


async def user_house_ids(db: AsyncSession, user_id: uuid.UUID) -> list[uuid.UUID]:
    rows = (await db.execute(select(UserHouseAccess.house_id).where(UserHouseAccess.user_id == user_id))).scalars().all()
    return list(rows)


async def login(db: AsyncSession, *, login_name: str, password: str, realm: str, info: ClientInfo) -> TokenPair:
    s = get_settings()
    stmt = select(User).where(User.login == login_name)
    user = (await db.execute(stmt)).scalar_one_or_none()
    if user is None:
        sec.burn_password_check(password)
        await write_audit(db, action="login.failed", entity_type="auth", actor_login=login_name[:128], actor_role=None, after={"realm": realm, "reason": "invalid_credentials"}, info=info)
        raise UnauthorizedError("Неверный логин или пароль")
    if not sec.verify_password(password, user.password_hash):
        await write_audit(db, action="login.failed", entity_type="auth", actor_id=user.id, actor_login=user.login, actor_role=user.role, after={"realm": realm, "reason": "invalid_credentials"}, info=info)
        raise UnauthorizedError("Неверный логин или пароль")
    if user.role not in _realm_roles(realm):
        # Do not reveal that the account belongs to another realm
        await write_audit(db, action="login.failed", entity_type="auth", actor_id=user.id, actor_login=user.login, actor_role=user.role, after={"realm": realm, "reason": "wrong_realm"}, info=info)
        raise UnauthorizedError("Неверный логин или пароль")
    if not user.is_active:
        await write_audit(db, action="login.failed", entity_type="auth", actor_id=user.id, actor_login=user.login, actor_role=user.role, after={"realm": realm, "reason": "inactive"}, info=info)
        raise ForbiddenError("Учётная запись отключена")
    if sec.password_needs_rehash(user.password_hash):
        user.password_hash = sec.hash_password(password)
    now = utcnow()
    refresh = sec.new_refresh_token()
    fam = uuid.uuid4()
    session = AuthSession(
        user_id=user.id, realm=realm, refresh_hash=sec.hash_refresh_token(refresh), family_id=fam,
        expires_at=now + timedelta(seconds=s.REFRESH_TOKEN_TTL_SECONDS), ip_address=info.ip, user_agent=info.user_agent, created_at=now,
    )
    db.add(session)
    user.last_login_at = now
    await db.flush()
    access, jti, _ = sec.create_access_token(subject=str(user.id), role=user.role, realm=realm, sid=str(session.id))
    await write_audit(db, action="login", entity_type="auth", entity_id=user.id, actor_id=user.id, actor_login=user.login, actor_role=user.role, after={"realm": realm, "session_id": str(session.id)}, info=info)
    return TokenPair(access_token=access, refresh_token=refresh, expires_in=s.ACCESS_TOKEN_TTL_SECONDS, user=user, session_id=session.id)


async def refresh(db: AsyncSession, *, refresh_token: str, realm: str, info: ClientInfo) -> TokenPair:
    s = get_settings()
    th = sec.hash_refresh_token(refresh_token)
    session = (await db.execute(select(AuthSession).where(AuthSession.refresh_hash == th))).scalar_one_or_none()
    now = utcnow()
    if session is None:
        raise UnauthorizedError("Недействительный refresh-токен")
    if session.realm != realm:
        raise UnauthorizedError("Недействительный refresh-токен")
    exp = normalize_dt(session.expires_at)
    if session.revoked_at is not None:
        # Reuse of a rotated/revoked token: revoke the whole family
        await revoke_family(db, session.family_id, "refresh_reuse")
        await write_audit(db, action="auth.refresh_reuse", entity_type="auth", entity_id=session.user_id, actor_id=session.user_id, after={"realm": realm, "family_id": str(session.family_id)}, info=info)
        raise UnauthorizedError("Сессия отозвана: повторное использование refresh-токена")
    if exp is not None and normalize_dt(now) > exp:
        session.revoked_at = now
        session.revoked_reason = "expired"
        raise UnauthorizedError("Сессия истекла")
    user = await db.get(User, session.user_id)
    if user is None or not user.is_active:
        session.revoked_at = now
        session.revoked_reason = "inactive"
        raise UnauthorizedError("Учётная запись отключена")
    if user.role not in _realm_roles(realm):
        raise UnauthorizedError("Недействительный refresh-токен")
    # Rotate
    session.revoked_at = now
    session.revoked_reason = "rotated"
    new_refresh = sec.new_refresh_token()
    new_session = AuthSession(
        user_id=user.id, realm=realm, refresh_hash=sec.hash_refresh_token(new_refresh), family_id=session.family_id,
        expires_at=now + timedelta(seconds=s.REFRESH_TOKEN_TTL_SECONDS), ip_address=info.ip, user_agent=info.user_agent,
        created_at=now, rotated_from_id=session.id,
    )
    db.add(new_session)
    await db.flush()
    access, jti, _ = sec.create_access_token(subject=str(user.id), role=user.role, realm=realm, sid=str(new_session.id))
    return TokenPair(access_token=access, refresh_token=new_refresh, expires_in=s.ACCESS_TOKEN_TTL_SECONDS, user=user, session_id=new_session.id)


async def revoke_family(db: AsyncSession, family_id: uuid.UUID, reason: str = "revoked") -> None:
    await db.execute(
        update(AuthSession).where(AuthSession.family_id == family_id, AuthSession.revoked_at.is_(None)).values(revoked_at=utcnow(), revoked_reason=reason)
    )


async def revoke_session(db: AsyncSession, session_id: uuid.UUID, reason: str = "logout") -> None:
    await db.execute(update(AuthSession).where(AuthSession.id == session_id, AuthSession.revoked_at.is_(None)).values(revoked_at=utcnow(), revoked_reason=reason))


async def revoke_user_sessions(db: AsyncSession, user_id: uuid.UUID, reason: str = "revoked") -> None:
    await db.execute(update(AuthSession).where(AuthSession.user_id == user_id, AuthSession.revoked_at.is_(None)).values(revoked_at=utcnow(), revoked_reason=reason))


async def logout(db: AsyncSession, *, refresh_token: str | None, realm: str, info: ClientInfo, actor: Principal | None = None) -> None:
    if refresh_token:
        th = sec.hash_refresh_token(refresh_token)
        session = (await db.execute(select(AuthSession).where(AuthSession.refresh_hash == th, AuthSession.realm == realm))).scalar_one_or_none()
        if session is not None:
            await revoke_family(db, session.family_id, "logout")
            await write_audit(db, action="logout", entity_type="auth", entity_id=session.user_id, actor=actor, actor_id=session.user_id if not actor else None, info=info)
    elif actor is not None:
        await revoke_session(db, actor.sid, "logout")
        await write_audit(db, action="logout", entity_type="auth", entity_id=actor.id, actor=actor, info=info)


async def change_password(db: AsyncSession, *, user: User, current_password: str, new_password: str, info: ClientInfo, actor: Principal) -> None:
    from app.core.exceptions import ValidationError

    if not sec.verify_password(current_password, user.password_hash):
        raise UnauthorizedError("Неверный текущий пароль")
    if new_password == current_password:
        raise ValidationError("Новый пароль должен отличаться от текущего")
    was_forced = bool(user.must_change_password)
    user.password_hash = sec.hash_password(new_password)
    user.must_change_password = False
    await revoke_user_sessions(db, user.id, "password_changed")
    await write_audit(db, action="auth.password_changed", entity_type="user", entity_id=user.id, after={"was_mandatory": was_forced}, actor=actor, info=info)


async def session_is_active(db: AsyncSession, session_id: uuid.UUID) -> bool:
    s = await db.get(AuthSession, session_id)
    return bool(s and s.revoked_at is None)


async def build_me(db: AsyncSession, user: User, realm: str) -> dict:
    return {
        "id": user.id,
        "login": user.login,
        "full_name": user.full_name,
        "role": user.role,
        "realm": realm,
        "permissions": permissions_for(user.role),
        "is_active": user.is_active,
        "must_change_password": bool(user.must_change_password),
        "house_ids": await user_house_ids(db, user.id) if realm == REALM_USER else [],
    }
