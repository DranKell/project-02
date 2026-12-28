"""Admin: people, cards, grants, parameter definitions, audit log, connection tests."""
import re
import uuid
from datetime import datetime

from fastapi import APIRouter, BackgroundTasks, Depends, Query, Request
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_admin
from app.core import security as sec
from app.core.exceptions import ConflictError, NotFoundError, ValidationError
from app.db.session import get_db
from app.integrations.cameras.capture import camera_connection
from app.integrations.cameras.gateway import adapter_for_camera
from app.integrations.skud.factory import adapter_for_controller
from app.models.accounts import AuditLog
from app.models.cameras import Camera
from app.models.skud import AccessCard, AccessController, AccessGrant, AccessPoint, Person
from app.models.telemetry import ParameterDefinition
from app.schemas.admin import AccessCardCreate, AccessGrantCreate, AuditRecordOut, ParameterDefinitionCreate, PersonCreate, PersonUpdate, TestConnectionResponse
from app.schemas.common import Page
from app.services.audit import list_audit, write_audit
from app.services.context import Principal, client_info, utcnow
from app.services.skud import controller_conn

router = APIRouter(prefix="/admin", tags=["admin-misc"])


# ---------------- People ----------------
@router.get("/people", response_model=Page[dict], summary="Список людей")
async def list_people(q: str | None = None, page: int = Query(1, ge=1), page_size: int = Query(50, ge=1, le=200), admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    stmt = select(Person)
    if q:
        stmt = stmt.where(func.lower(Person.full_name).like(f"%{q.lower()}%"))
    total = int((await db.execute(select(func.count()).select_from(stmt.subquery()))).scalar_one())
    rows = list((await db.execute(stmt.order_by(Person.full_name).offset((page - 1) * page_size).limit(page_size))).scalars().all())
    return {"items": [{"id": p.id, "full_name": p.full_name, "position": p.position, "organization": p.organization, "is_active": p.is_active} for p in rows], "total": total, "page": page, "page_size": page_size}


@router.post("/people", status_code=201, summary="Создать человека")
async def create_person(payload: PersonCreate, request: Request, admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    p = Person(full_name=payload.full_name, position=payload.position, organization=payload.organization, is_active=payload.is_active)
    db.add(p)
    await db.flush()
    await write_audit(db, action="person.create", entity_type="person", entity_id=p.id, after={"full_name": p.full_name}, actor=admin, info=client_info(request))
    await db.commit()
    return {"id": p.id, "full_name": p.full_name, "position": p.position, "organization": p.organization, "is_active": p.is_active}


@router.patch("/people/{person_id}", summary="Изменить человека")
async def update_person(person_id: uuid.UUID, payload: PersonUpdate, request: Request, admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    p = await db.get(Person, person_id)
    if p is None:
        raise NotFoundError("Человек не найден")
    before = {"full_name": p.full_name, "position": p.position, "organization": p.organization, "is_active": p.is_active}
    for k, v in payload.model_dump(exclude_unset=True).items():
        setattr(p, k, v)
    await db.flush()
    await write_audit(db, action="person.update", entity_type="person", entity_id=p.id, before=before, after={"full_name": p.full_name, "position": p.position, "organization": p.organization, "is_active": p.is_active}, actor=admin, info=client_info(request))
    await db.commit()
    return {"id": p.id, "full_name": p.full_name, "position": p.position, "organization": p.organization, "is_active": p.is_active}


@router.delete("/people/{person_id}", summary="Удалить человека")
async def delete_person(person_id: uuid.UUID, request: Request, admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    p = await db.get(Person, person_id)
    if p is None:
        raise NotFoundError("Человек не найден")
    await db.delete(p)
    await write_audit(db, action="person.delete", entity_type="person", entity_id=person_id, before={"full_name": p.full_name}, actor=admin, info=client_info(request))
    await db.commit()
    return {"ok": True}


# ---------------- Cards ----------------
def _card_out(c: AccessCard) -> dict:
    # Never return the card number or its hash, only the masked form
    return {"id": c.id, "person_id": c.person_id, "card_masked": c.card_masked, "is_active": c.is_active, "expires_at": c.expires_at}


@router.get("/access-cards", response_model=Page[dict], summary="Список карт доступа (номера замаскированы)")
async def list_cards(person_id: uuid.UUID | None = None, page: int = Query(1, ge=1), page_size: int = Query(50, ge=1, le=200), admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    stmt = select(AccessCard)
    if person_id:
        stmt = stmt.where(AccessCard.person_id == person_id)
    total = int((await db.execute(select(func.count()).select_from(stmt.subquery()))).scalar_one())
    rows = list((await db.execute(stmt.order_by(AccessCard.created_at.desc()).offset((page - 1) * page_size).limit(page_size))).scalars().all())
    return {"items": [_card_out(c) for c in rows], "total": total, "page": page, "page_size": page_size}


@router.post("/access-cards", status_code=201, summary="Выпустить карту доступа")
async def create_card(payload: AccessCardCreate, request: Request, admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    person = await db.get(Person, payload.person_id)
    if person is None:
        raise ValidationError("Человек не найден")
    if not re.fullmatch(r"[A-Za-z0-9\-]+", payload.card_number):
        raise ValidationError("Номер карты должен содержать только буквы, цифры и дефис")
    card_hash = sec.hash_refresh_token(payload.card_number.upper())
    dup = (await db.execute(select(AccessCard).where(AccessCard.card_hash == card_hash))).scalar_one_or_none()
    if dup is not None:
        raise ConflictError("Карта уже существует")
    masked = "****" + payload.card_number[-2:]
    c = AccessCard(person_id=payload.person_id, card_hash=card_hash, card_masked=masked, is_active=payload.is_active)
    db.add(c)
    await db.flush()
    await write_audit(db, action="access_card.create", entity_type="access_card", entity_id=c.id, after={"person_id": str(payload.person_id), "card_masked": masked}, actor=admin, info=client_info(request))
    await db.commit()
    return _card_out(c)


@router.delete("/access-cards/{card_id}", summary="Удалить карту")
async def delete_card(card_id: uuid.UUID, request: Request, admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    c = await db.get(AccessCard, card_id)
    if c is None:
        raise NotFoundError("Карта не найдена")
    await db.delete(c)
    await write_audit(db, action="access_card.delete", entity_type="access_card", entity_id=card_id, actor=admin, info=client_info(request))
    await db.commit()
    return {"ok": True}


# ---------------- Grants ----------------
def _grant_out(g: AccessGrant) -> dict:
    return {"id": g.id, "card_id": g.card_id, "access_point_id": g.access_point_id, "valid_from": g.valid_from, "valid_to": g.valid_to, "is_active": g.is_active}


@router.get("/access-grants", response_model=Page[dict], summary="Список разрешений доступа")
async def list_grants(card_id: uuid.UUID | None = None, access_point_id: uuid.UUID | None = None, page: int = Query(1, ge=1), page_size: int = Query(50, ge=1, le=200), admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    stmt = select(AccessGrant)
    if card_id:
        stmt = stmt.where(AccessGrant.card_id == card_id)
    if access_point_id:
        stmt = stmt.where(AccessGrant.access_point_id == access_point_id)
    total = int((await db.execute(select(func.count()).select_from(stmt.subquery()))).scalar_one())
    rows = list((await db.execute(stmt.order_by(AccessGrant.created_at.desc()).offset((page - 1) * page_size).limit(page_size))).scalars().all())
    return {"items": [_grant_out(g) for g in rows], "total": total, "page": page, "page_size": page_size}


@router.post("/access-grants", status_code=201, summary="Выдать разрешение доступа")
async def create_grant(payload: AccessGrantCreate, request: Request, admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    card = await db.get(AccessCard, payload.card_id)
    point = await db.get(AccessPoint, payload.access_point_id)
    if card is None or point is None:
        raise ValidationError("Карта или точка доступа не найдены")
    dup = (await db.execute(select(AccessGrant).where(AccessGrant.card_id == payload.card_id, AccessGrant.access_point_id == payload.access_point_id))).scalar_one_or_none()
    if dup is not None:
        raise ConflictError("Разрешение уже существует")
    g = AccessGrant(card_id=payload.card_id, access_point_id=payload.access_point_id, is_active=payload.is_active)
    db.add(g)
    await db.flush()
    await write_audit(db, action="access_grant.create", entity_type="access_grant", entity_id=g.id, house_id=point.house_id, after=_grant_out(g), actor=admin, info=client_info(request))
    await db.commit()
    return _grant_out(g)


@router.delete("/access-grants/{grant_id}", summary="Отозвать разрешение")
async def delete_grant(grant_id: uuid.UUID, request: Request, admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    g = await db.get(AccessGrant, grant_id)
    if g is None:
        raise NotFoundError("Разрешение не найдено")
    await db.delete(g)
    await write_audit(db, action="access_grant.delete", entity_type="access_grant", entity_id=grant_id, actor=admin, info=client_info(request))
    await db.commit()
    return {"ok": True}


# ---------------- Parameter definitions ----------------
@router.get("/parameter-definitions", response_model=Page[dict], summary="Справочник параметров")
async def list_defs(page: int = Query(1, ge=1), page_size: int = Query(100, ge=1, le=500), admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    stmt = select(ParameterDefinition)
    total = int((await db.execute(select(func.count()).select_from(stmt.subquery()))).scalar_one())
    rows = list((await db.execute(stmt.order_by(ParameterDefinition.code).offset((page - 1) * page_size).limit(page_size))).scalars().all())
    return {"items": [{"id": d.id, "code": d.code, "name": d.name, "unit": d.unit, "data_type": d.data_type, "default_decimals": d.default_decimals, "description": d.description} for d in rows], "total": total, "page": page, "page_size": page_size}


@router.post("/parameter-definitions", status_code=201, summary="Создать определение параметра")
async def create_def(payload: ParameterDefinitionCreate, request: Request, admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    dup = (await db.execute(select(ParameterDefinition).where(ParameterDefinition.code == payload.code))).scalar_one_or_none()
    if dup is not None:
        raise ConflictError("Определение с таким кодом уже существует")
    d = ParameterDefinition(code=payload.code, name=payload.name, unit=payload.unit, data_type=payload.data_type, default_decimals=payload.default_decimals, description=payload.description)
    db.add(d)
    await db.flush()
    await write_audit(db, action="parameter_definition.create", entity_type="parameter_definition", entity_id=d.id, after={"code": d.code, "name": d.name}, actor=admin, info=client_info(request))
    await db.commit()
    return {"id": d.id, "code": d.code, "name": d.name, "unit": d.unit, "data_type": d.data_type, "default_decimals": d.default_decimals, "description": d.description}


# ---------------- Connection tests ----------------
@router.post("/cameras/{camera_id}/test-connection", response_model=TestConnectionResponse, summary="Проверить соединение с камерой (фоновая задача)")
async def test_camera(camera_id: uuid.UUID, background_tasks: BackgroundTasks, admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    cam = await db.get(Camera, camera_id)
    if cam is None:
        raise NotFoundError("Камера не найдена")
    adapter = adapter_for_camera(cam)
    conn = camera_connection(cam)
    conn.setdefault("code", cam.code)
    try:
        res = await adapter.probe(conn)
        cam.state = res.state
        cam.last_check_error = None if res.state == "online" else res.message[:255]
        if res.state == "online":
            cam.last_seen_at = utcnow()
        state, message, simulated = res.state, res.message, res.simulated
    except Exception as exc:
        cam.state = "unknown"
        cam.last_check_error = type(exc).__name__
        state, message, simulated = "unknown", f"Ошибка проверки: {type(exc).__name__}", False
    await db.commit()
    return {"id": cam.id, "state": state, "message": message, "checked_at": utcnow(), "simulated": simulated}


@router.post("/access-controllers/{controller_id}/test-connection", response_model=TestConnectionResponse, summary="Проверить соединение с контроллером СКУД")
async def test_controller(controller_id: uuid.UUID, admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    ctrl = await db.get(AccessController, controller_id)
    if ctrl is None:
        raise NotFoundError("Контроллер не найден")
    adapter = adapter_for_controller(ctrl.adapter_type)
    state, message = await adapter.health(await controller_conn(ctrl))
    ctrl.connection_state = state
    ctrl.last_error = None if state == "online" else message[:255]
    if state == "online":
        ctrl.last_seen_at = utcnow()
    await db.commit()
    return {"id": ctrl.id, "state": state, "message": message, "checked_at": utcnow(), "simulated": bool(getattr(adapter, "simulated", False))}


# ---------------- Audit log (read-only, append-only) ----------------
@router.get("/audit-log", response_model=Page[AuditRecordOut], summary="Журнал аудита (только чтение)")
async def get_audit_log(action: str | None = None, entity_type: str | None = None, entity_id: str | None = None, actor_id: uuid.UUID | None = None, house_id: uuid.UUID | None = None, date_from: datetime | None = None, date_to: datetime | None = None, q: str | None = None, page: int = Query(1, ge=1), page_size: int = Query(50, ge=1, le=200), admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    rows, total = await list_audit(db, action=action, entity_type=entity_type, entity_id=entity_id, actor_id=actor_id, house_id=house_id, date_from=date_from, date_to=date_to, page=page, page_size=page_size)
    if q:
        like = q.lower()
        rows = [r for r in rows if like in (r.action or "").lower() or like in (r.entity_type or "").lower() or like in (r.actor_login or "").lower()]
    return {"items": rows, "total": total, "page": page, "page_size": page_size}
