"""Admin: user accounts, roles, deactivation and boiler-house access assignment."""
import uuid

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import func, or_, select, delete
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_admin
from app.core import security as sec
from app.core.exceptions import ConflictError, NotFoundError, ValidationError
from app.db.session import get_db
from app.integrations.notifications.mikopbx import normalize_phone
from app.models.accounts import User, UserHouseAccess
from app.models.assets import BoilerHouse
from app.schemas.admin import HouseAccessBulkRequest, HouseAccessPut, PasswordResetRequest, UserCreateRequest, UserOut, UserUpdateRequest
from app.schemas.common import Page
from app.services import auth as auth_svc
from app.services.audit import write_audit
from app.services.context import Principal, client_info

router = APIRouter(prefix="/admin/users", tags=["admin-users"])


def _clean_access_group(value: str | None) -> str:
    return str(value or "").strip()[:64]


def _clean_phone(value: str | None) -> str | None:
    """Normalize an optional phone; reject non-empty garbage instead of silently dropping it."""
    if value is None:
        return None
    raw = str(value).strip()
    if raw == "":
        return None
    norm = normalize_phone(raw)
    if norm is None:
        raise ValidationError("Некорректный номер телефона (допустимы цифры, пробелы, дефисы, скобки и ведущий +)")
    return norm


async def _user_out(db: AsyncSession, user: User) -> dict:
    house_ids = list((await db.execute(select(UserHouseAccess.house_id).where(UserHouseAccess.user_id == user.id))).scalars().all())
    return {
        "id": user.id, "login": user.login, "full_name": user.full_name, "role": user.role, "is_active": user.is_active,
        "must_change_password": bool(getattr(user, "must_change_password", False)),
        "phone": user.phone, "alarm_call_enabled": bool(user.alarm_call_enabled), "call_level": getattr(user, "call_level", None) or "main",
        "has_schedule": bool(getattr(user, "has_schedule", False)), "access_group": getattr(user, "access_group", "") or "",
        "last_login_at": user.last_login_at, "created_at": user.created_at, "updated_at": user.updated_at, "house_ids": house_ids,
    }


@router.get("", response_model=Page[UserOut], summary="Список пользователей")
async def list_users(q: str | None = Query(default=None, max_length=128), role: str | None = None, is_active: bool | None = None, house_id: uuid.UUID | None = Query(default=None, description="Только пользователи, назначенные на указанную котельную («Мои объекты»)"), page: int = Query(default=1, ge=1), page_size: int = Query(default=50, ge=1, le=200), admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    stmt = select(User)
    if q:
        like = f"%{q.lower()}%"
        stmt = stmt.where(or_(func.lower(User.login).like(like), func.lower(User.full_name).like(like)))
    if role:
        stmt = stmt.where(User.role == role)
    if is_active is not None:
        stmt = stmt.where(User.is_active.is_(is_active))
    if house_id is not None:
        stmt = stmt.where(User.id.in_(select(UserHouseAccess.user_id).where(UserHouseAccess.house_id == house_id)))
    total = int((await db.execute(select(func.count()).select_from(stmt.subquery()))).scalar_one())
    rows = list((await db.execute(stmt.order_by(User.login).offset((page - 1) * page_size).limit(page_size))).scalars().all())
    return {"items": [await _user_out(db, u) for u in rows], "total": total, "page": page, "page_size": page_size}


@router.post("/bulk-house-access", summary="Массовое назначение котельных пользователям (add / remove / replace)")
async def bulk_house_access(payload: HouseAccessBulkRequest, request: Request, admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    """One transaction for many users: add/remove/replace house access lists.

    ADMIN and SPECIALIST never get boiler-house access (skipped with a reason); deleted/unknown houses are rejected
    with 422 before any change is applied. Every user gets an audit record (user.house_access.update, source=bulk)
    and one summary record (user.house_access.bulk) is written."""
    wanted = list(dict.fromkeys(payload.house_ids))
    if wanted:
        found = set((await db.execute(select(BoilerHouse.id).where(BoilerHouse.id.in_(wanted), BoilerHouse.is_deleted.is_(False)))).scalars().all())
        missing = [str(w) for w in wanted if w not in found]
        if missing:
            raise ValidationError("Котельные не найдены", [{"house_id": m} for m in missing])
    user_ids = list(dict.fromkeys(payload.user_ids))
    users = list((await db.execute(select(User).where(User.id.in_(user_ids)))).scalars().all())
    by_id = {u.id: u for u in users}
    missing_users = [str(uid) for uid in user_ids if uid not in by_id]
    if missing_users:
        raise NotFoundError(f"Пользователи не найдены: {len(missing_users)}")
    info = client_info(request)
    results: list[dict] = []
    changed = 0
    skipped: list[dict] = []
    for uid in user_ids:
        user = by_id[uid]
        if user.role in ("ADMIN", "SPECIALIST"):
            skipped.append({"user_id": str(uid), "login": user.login, "role": user.role, "reason": "role_has_no_house_access"})
            continue
        before_ids = set((await db.execute(select(UserHouseAccess.house_id).where(UserHouseAccess.user_id == uid))).scalars().all())
        if payload.mode == "add":
            after_ids = before_ids | set(wanted)
        elif payload.mode == "remove":
            after_ids = before_ids - set(wanted)
        else:
            after_ids = set(wanted)
        if after_ids != before_ids:
            await db.execute(delete(UserHouseAccess).where(UserHouseAccess.user_id == uid))
            for hid in sorted(after_ids, key=str):
                db.add(UserHouseAccess(user_id=uid, house_id=hid, created_by=admin.id))
            await db.flush()
            await write_audit(db, action="user.house_access.update", entity_type="user", entity_id=uid,
                              before={"house_ids": sorted(str(x) for x in before_ids)}, after={"house_ids": sorted(str(x) for x in after_ids), "source": "bulk"},
                              actor=admin, info=info)
            changed += 1
        results.append({"user_id": str(uid), "login": user.login, "house_ids": sorted(str(x) for x in after_ids), "changed": after_ids != before_ids})
    after_by_user = {r["user_id"]: r["house_ids"] for r in results}
    await write_audit(db, action="user.house_access.bulk", entity_type="user", entity_id=None,
                      after={"mode": payload.mode, "house_ids": sorted(str(x) for x in wanted), "users": len(results), "changed": changed,
                             "skipped": len(skipped), "access": after_by_user}, actor=admin, info=info)
    await db.commit()
    return {"mode": payload.mode, "updated": changed, "users": results, "skipped": skipped}


@router.post("", response_model=UserOut, status_code=201, summary="Создать пользователя")
async def create_user(payload: UserCreateRequest, request: Request, admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    existing = (await db.execute(select(User).where(User.login == payload.login))).scalar_one_or_none()
    if existing is not None:
        raise ConflictError("Пользователь с таким логином уже существует")
    phone = _clean_phone(payload.phone)
    if payload.alarm_call_enabled and not phone:
        raise ValidationError("Для обзвона укажите номер телефона специалиста")
    # A SPECIALIST never signs in, so without a password store an unguessable random hash (not shown anywhere).
    raw_password = payload.password or sec.new_refresh_token()
    force_pwd = bool(payload.must_change_password) if payload.role != "SPECIALIST" else False
    user = User(
        login=payload.login, password_hash=sec.hash_password(raw_password), full_name=payload.full_name, role=payload.role,
        is_active=payload.is_active, must_change_password=force_pwd,
        phone=phone, alarm_call_enabled=bool(payload.alarm_call_enabled),
        call_level=(payload.call_level or "main").strip().lower()[:32] or "main",
        has_schedule=bool(payload.has_schedule), access_group=_clean_access_group(payload.access_group),
    )
    db.add(user)
    await db.flush()
    await write_audit(db, action="user.create", entity_type="user", entity_id=user.id, after={"login": user.login, "full_name": user.full_name, "role": user.role, "is_active": user.is_active, "force_pwd_change": user.must_change_password, "phone": user.phone, "alarm_call_enabled": user.alarm_call_enabled, "call_level": getattr(user, "call_level", None) or "main", "has_schedule": user.has_schedule, "access_group": user.access_group}, actor=admin, info=client_info(request))
    await db.commit()
    return await _user_out(db, user)


@router.get("/{user_id}", response_model=UserOut, summary="Пользователь")
async def get_user(user_id: uuid.UUID, admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    user = await db.get(User, user_id)
    if user is None:
        raise NotFoundError("Пользователь не найден")
    return await _user_out(db, user)


@router.patch("/{user_id}", response_model=UserOut, summary="Изменить пользователя (ФИО, роль, активность)")
async def update_user(user_id: uuid.UUID, payload: UserUpdateRequest, request: Request, admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    user = await db.get(User, user_id)
    if user is None:
        raise NotFoundError("Пользователь не найден")
    info = client_info(request)
    before = {"full_name": user.full_name, "role": user.role, "is_active": user.is_active, "phone": user.phone, "alarm_call_enabled": user.alarm_call_enabled, "call_level": getattr(user, "call_level", None) or "main", "has_schedule": bool(getattr(user, "has_schedule", False)), "access_group": getattr(user, "access_group", "") or ""}
    role_changed = payload.role is not None and payload.role != user.role
    if role_changed:
        if user.id == admin.id:
            raise ValidationError("Нельзя изменить собственную роль")
        user.role = payload.role
        await auth_svc.revoke_user_sessions(db, user.id, "role_changed")
        if payload.role in ("ADMIN", "SPECIALIST"):
            # Neither administrators nor notification-only specialists use boiler-house access.
            await db.execute(delete(UserHouseAccess).where(UserHouseAccess.user_id == user.id))
    if payload.full_name is not None:
        user.full_name = payload.full_name
    if payload.phone is not None:
        user.phone = _clean_phone(payload.phone)
    if payload.alarm_call_enabled is not None:
        user.alarm_call_enabled = bool(payload.alarm_call_enabled)
    if payload.call_level is not None:
        user.call_level = (payload.call_level or "main").strip().lower()[:32] or "main"
    if payload.has_schedule is not None:
        user.has_schedule = bool(payload.has_schedule)
    if payload.access_group is not None:
        user.access_group = _clean_access_group(payload.access_group)
    if user.alarm_call_enabled and not user.phone:
        raise ValidationError("Для обзвона укажите номер телефона специалиста")
    if payload.is_active is not None and payload.is_active != user.is_active:
        if user.id == admin.id and not payload.is_active:
            raise ValidationError("Нельзя отключить собственную учётную запись")
        user.is_active = payload.is_active
        if not payload.is_active:
            await auth_svc.revoke_user_sessions(db, user.id, "deactivated")
    await db.flush()
    after = {"full_name": user.full_name, "role": user.role, "is_active": user.is_active, "phone": user.phone, "alarm_call_enabled": user.alarm_call_enabled, "call_level": getattr(user, "call_level", None) or "main", "has_schedule": bool(getattr(user, "has_schedule", False)), "access_group": getattr(user, "access_group", "") or ""}
    await write_audit(db, action="user.update", entity_type="user", entity_id=user.id, before=before, after=after, actor=admin, info=info)
    if role_changed:
        await write_audit(db, action="user.role_change", entity_type="user", entity_id=user.id, before={"role": before["role"]}, after={"role": user.role}, actor=admin, info=info)
    if before["is_active"] and not user.is_active:
        await write_audit(db, action="user.deactivate", entity_type="user", entity_id=user.id, before=before, after=after, actor=admin, info=info)
    await db.commit()
    return await _user_out(db, user)


@router.post("/{user_id}/deactivate", response_model=UserOut, summary="Отключить пользователя")
async def deactivate_user(user_id: uuid.UUID, request: Request, admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    user = await db.get(User, user_id)
    if user is None:
        raise NotFoundError("Пользователь не найден")
    if user.id == admin.id:
        raise ValidationError("Нельзя отключить собственную учётную запись")
    before = {"is_active": user.is_active}
    user.is_active = False
    await auth_svc.revoke_user_sessions(db, user.id, "deactivated")
    await db.flush()
    await write_audit(db, action="user.deactivate", entity_type="user", entity_id=user.id, before=before, after={"is_active": False}, actor=admin, info=client_info(request))
    await db.commit()
    return await _user_out(db, user)


@router.post("/{user_id}/reset-password", summary="Сбросить пароль пользователя")
async def reset_password(user_id: uuid.UUID, payload: PasswordResetRequest, request: Request, admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    user = await db.get(User, user_id)
    if user is None:
        raise NotFoundError("Пользователь не найден")
    user.password_hash = sec.hash_password(payload.new_password)
    user.must_change_password = bool(payload.must_change_password) if user.role != "SPECIALIST" else False
    await auth_svc.revoke_user_sessions(db, user.id, "password_reset")
    await write_audit(db, action="user.password_reset", entity_type="user", entity_id=user.id, after={"force_pwd_change": user.must_change_password}, actor=admin, info=client_info(request))
    await db.commit()
    return {"ok": True, "user_id": str(user.id), "must_change_password": user.must_change_password}


@router.get("/{user_id}/house-access", response_model=list[uuid.UUID], summary="Доступные котельные пользователя")
async def get_house_access(user_id: uuid.UUID, admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    user = await db.get(User, user_id)
    if user is None:
        raise NotFoundError("Пользователь не найден")
    return list((await db.execute(select(UserHouseAccess.house_id).where(UserHouseAccess.user_id == user_id))).scalars().all())


@router.put("/{user_id}/house-access", response_model=list[uuid.UUID], summary="Назначить котельные пользователю")
async def put_house_access(user_id: uuid.UUID, payload: HouseAccessPut, request: Request, admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    user = await db.get(User, user_id)
    if user is None:
        raise NotFoundError("Пользователь не найден")
    if user.role == "ADMIN":
        raise ValidationError("Администратору назначение котельных не требуется")
    if user.role == "SPECIALIST":
        raise ValidationError("Специалист оповещения не участвует в мониторинге: доступ к котельным не назначается")
    wanted = list(dict.fromkeys(payload.house_ids))
    if wanted:
        found = set((await db.execute(select(BoilerHouse.id).where(BoilerHouse.id.in_(wanted), BoilerHouse.is_deleted.is_(False)))).scalars().all())
        missing = [str(w) for w in wanted if w not in found]
        if missing:
            raise ValidationError("Котельные не найдены", [{"house_id": m} for m in missing])
    before = sorted(str(x) for x in (await db.execute(select(UserHouseAccess.house_id).where(UserHouseAccess.user_id == user_id))).scalars().all())
    await db.execute(delete(UserHouseAccess).where(UserHouseAccess.user_id == user_id))
    for hid in wanted:
        db.add(UserHouseAccess(user_id=user_id, house_id=hid, created_by=admin.id))
    await db.flush()
    after = sorted(str(x) for x in wanted)
    await write_audit(db, action="user.house_access.update", entity_type="user", entity_id=user_id, before={"house_ids": before}, after={"house_ids": after}, actor=admin, info=client_info(request))
    await db.commit()
    return wanted
