"""Admin: boiler houses CRUD, complete /full creation, children CRUD, bulk edit, turbines."""
import uuid

from fastapi import APIRouter, Depends, Header, Query, Request
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_admin
from app.core.exceptions import ConflictError, NotFoundError, ValidationError
from app.db.session import get_db
from app.models.assets import Boiler, BoilerHouse, Turbine
from app.models.cameras import Camera
from app.models.skud import AccessController, AccessPoint
from app.models.telemetry import HouseParameter, TelemetryCurrent
from app.schemas.admin import (
    AccessControllerCreate, AccessControllerUpdate, AccessPointCreate, AccessPointUpdate, BoilerCreate, BoilerHouseFullCreate,
    BoilerHouseUpdate, BoilerUpdate, BulkEditAccessPoints, BulkEditBoilers, BulkEditParameters, CameraCreate, CameraUpdate,
    FullCreateResponse, ParameterCreate, ParameterUpdate, TurbineCreate, TurbineUpdate,
)
from app.schemas.common import Page
from app.services.audit import write_audit
from app.services.context import Principal, client_info, utcnow
from app.services.houses import bump_version, create_house_full, house_snapshot, get_house_or_404, soft_delete_house

router = APIRouter(prefix="/admin/boiler-houses", tags=["admin-boiler-houses"])


def _parse_if_match(if_match: str | None) -> int | None:
    if not if_match:
        return None
    v = if_match.strip().strip('"').removeprefix("W/").strip('"')
    if v.startswith("v"):
        v = v[1:]
    try:
        return int(v)
    except ValueError:
        raise ValidationError("Некорректный заголовок If-Match: ожидается версия объекта")


def _boiler_dict(b: Boiler) -> dict:
    return {"id": b.id, "house_id": b.house_id, "code": b.code, "name": b.name, "model": b.model, "serial_number": b.serial_number, "nominal_thermal_power_mw": b.nominal_thermal_power_mw, "nominal_electric_power_kw": b.nominal_electric_power_kw, "load_share": b.load_share, "sort_order": b.sort_order, "is_active": b.is_active}


def _param_dict(p: HouseParameter) -> dict:
    return {"id": p.id, "house_id": p.house_id, "code": p.code, "name": p.name, "unit": p.unit, "data_type": p.data_type, "decimals": p.decimals, "source_tag": p.source_tag, "min_value": p.min_value, "max_value": p.max_value, "warn_low": p.warn_low, "warn_high": p.warn_high, "alarm_low": p.alarm_low, "alarm_high": p.alarm_high, "base_value": p.base_value, "boiler_id": p.boiler_id, "sort_order": p.sort_order, "simulator_mode": p.simulator_mode}


def _camera_dict(c: Camera) -> dict:
    # Never return connection secrets or RTSP URLs with credentials
    return {"id": c.id, "house_id": c.house_id, "code": c.code, "name": c.name, "location": c.location, "protocol": c.protocol, "state": c.state, "last_seen_at": c.last_seen_at, "sort_order": c.sort_order, "is_simulated": c.is_simulated, "has_connection": bool(c.connection_encrypted or c.secret_ref)}


def _controller_dict(c: AccessController) -> dict:
    return {"id": c.id, "house_id": c.house_id, "code": c.code, "name": c.name, "vendor": c.vendor, "adapter_type": c.adapter_type, "connection_state": c.connection_state, "last_seen_at": c.last_seen_at, "has_connection": bool(c.connection_encrypted)}


def _ap_dict(a: AccessPoint) -> dict:
    return {"id": a.id, "house_id": a.house_id, "controller_id": a.controller_id, "code": a.code, "name": a.name, "kind": a.kind, "location": a.location, "remote_open_enabled": a.remote_open_enabled, "default_open_seconds": a.default_open_seconds, "connection_state": a.connection_state, "lock_state": a.lock_state, "door_state": a.door_state, "sort_order": a.sort_order, "simulated": a.is_simulated, "access_group": a.access_group or "", "remote_open_blocked": bool(a.remote_open_blocked), "remote_open_window_start": a.remote_open_window_start, "remote_open_window_end": a.remote_open_window_end}


def _turbine_dict(t: Turbine) -> dict:
    return {"id": t.id, "house_id": t.house_id, "code": t.code, "name": t.name, "rated_power_kw": t.rated_power_kw, "state": t.state, "generation_kw": t.generation_kw, "coverage_percent": t.coverage_percent, "model": t.model, "sort_order": t.sort_order}


# ---------------- Full creation ----------------
@router.post("/full", response_model=FullCreateResponse, status_code=201, summary="Создать котельную целиком (одна транзакция)",
             openapi_extra={"requestBody": {"content": {"application/json": {"schema": BoilerHouseFullCreate.model_json_schema(), "examples": BoilerHouseFullCreate.model_config.get("json_schema_extra", {}).get("examples") and {"new": {"summary": "Котельная №13 «Новая»", "value": BoilerHouseFullCreate.model_config["json_schema_extra"]["examples"][0]}}}}}})
async def create_full(payload: BoilerHouseFullCreate, request: Request, admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    return await create_house_full(db, payload, actor=admin, info=client_info(request))


# ---------------- CRUD ----------------
@router.get("", response_model=Page[dict], summary="Список котельных (включая удалённые по флагу)")
async def list_houses(q: str | None = Query(default=None, max_length=128), include_deleted: bool = False, page: int = Query(default=1, ge=1), page_size: int = Query(default=50, ge=1, le=200), admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    stmt = select(BoilerHouse)
    if not include_deleted:
        stmt = stmt.where(BoilerHouse.is_deleted.is_(False))
    if q:
        like = f"%{q.lower()}%"
        stmt = stmt.where(or_(func.lower(BoilerHouse.name).like(like), func.lower(BoilerHouse.code).like(like), func.lower(BoilerHouse.short_name).like(like), func.lower(BoilerHouse.address).like(like)))
    total = int((await db.execute(select(func.count()).select_from(stmt.subquery()))).scalar_one())
    rows = list((await db.execute(stmt.order_by(BoilerHouse.code).offset((page - 1) * page_size).limit(page_size))).scalars().all())
    items = []
    for h in rows:
        d = house_snapshot(h)
        d.update({"id": h.id, "is_deleted": h.is_deleted, "last_seen_at": h.last_seen_at, "created_at": h.created_at, "updated_at": h.updated_at})
        items.append(d)
    return {"items": items, "total": total, "page": page, "page_size": page_size}


@router.get("/{house_id}", summary="Котельная с дочерними записями")
async def get_house(house_id: uuid.UUID, admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    h = await get_house_or_404(db, house_id)
    boilers = list((await db.execute(select(Boiler).where(Boiler.house_id == h.id).order_by(Boiler.sort_order, Boiler.code))).scalars().all())
    params = list((await db.execute(select(HouseParameter).where(HouseParameter.house_id == h.id).order_by(HouseParameter.sort_order, HouseParameter.code))).scalars().all())
    cams = list((await db.execute(select(Camera).where(Camera.house_id == h.id).order_by(Camera.sort_order, Camera.code))).scalars().all())
    ctrls = list((await db.execute(select(AccessController).where(AccessController.house_id == h.id).order_by(AccessController.code))).scalars().all())
    aps = list((await db.execute(select(AccessPoint).where(AccessPoint.house_id == h.id).order_by(AccessPoint.sort_order, AccessPoint.code))).scalars().all())
    turbs = list((await db.execute(select(Turbine).where(Turbine.house_id == h.id).order_by(Turbine.sort_order))).scalars().all())
    d = house_snapshot(h)
    d.update({"id": h.id, "is_deleted": h.is_deleted, "last_seen_at": h.last_seen_at, "created_at": h.created_at, "updated_at": h.updated_at, "boilers": [_boiler_dict(x) for x in boilers], "parameters": [_param_dict(x) for x in params], "cameras": [_camera_dict(x) for x in cams], "access_controllers": [_controller_dict(x) for x in ctrls], "access_points": [_ap_dict(x) for x in aps], "turbines": [_turbine_dict(x) for x in turbs]})
    return d


@router.patch("/{house_id}", summary="Изменить котельную (оптимистичная блокировка через If-Match)")
async def update_house(house_id: uuid.UUID, payload: BoilerHouseUpdate, request: Request, if_match: str | None = Header(default=None, alias="If-Match"), admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    h = await get_house_or_404(db, house_id)
    expected = _parse_if_match(if_match)
    before = house_snapshot(h)
    data = payload.model_dump(exclude_unset=True)
    for k, v in data.items():
        setattr(h, k, v)
    await bump_version(db, h, expected)
    await write_audit(db, action="boiler_house.update", entity_type="boiler_house", entity_id=h.id, house_id=h.id, before=before, after=house_snapshot(h), actor=admin, info=client_info(request))
    await db.commit()
    d = house_snapshot(h)
    d["id"] = h.id
    return d


@router.delete("/{house_id}", summary="Мягкое удаление котельной (история сохраняется)")
async def delete_house(house_id: uuid.UUID, request: Request, admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    h = await get_house_or_404(db, house_id)
    await soft_delete_house(db, h, actor=admin, info=client_info(request))
    await db.commit()
    return {"ok": True, "id": str(h.id), "is_deleted": True}


# ---------------- Boilers ----------------
@router.get("/{house_id}/boilers", summary="Котлы котельной")
async def list_boilers(house_id: uuid.UUID, admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    await get_house_or_404(db, house_id, include_deleted=True)
    rows = list((await db.execute(select(Boiler).where(Boiler.house_id == house_id).order_by(Boiler.sort_order, Boiler.code))).scalars().all())
    return [_boiler_dict(b) for b in rows]


@router.post("/{house_id}/boilers", status_code=201, summary="Добавить котёл")
async def create_boiler(house_id: uuid.UUID, payload: BoilerCreate, request: Request, admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    h = await get_house_or_404(db, house_id)
    dup = (await db.execute(select(Boiler).where(Boiler.house_id == house_id, Boiler.code == payload.code))).scalar_one_or_none()
    if dup is not None:
        raise ValidationError("Дублирующийся код котла", [{"loc": ["code"], "msg": payload.code, "type": "duplicate_code"}])
    b = Boiler(house_id=house_id, code=payload.code, name=payload.name, model=payload.model, serial_number=payload.serial_number, nominal_thermal_power_mw=payload.nominal_thermal_power_mw, nominal_electric_power_kw=payload.nominal_electric_power_kw, load_share=payload.load_share, sort_order=payload.sort_order, is_active=payload.is_active)
    db.add(b)
    await db.flush()
    await bump_version(db, h, None)
    await write_audit(db, action="boiler.create", entity_type="boiler", entity_id=b.id, house_id=house_id, after=_boiler_dict(b), actor=admin, info=client_info(request))
    await db.commit()
    return _boiler_dict(b)


async def _child_boiler(db: AsyncSession, house_id: uuid.UUID, code_or_id: str) -> Boiler:
    try:
        uid = uuid.UUID(code_or_id)
    except ValueError:
        uid = None
    stmt = select(Boiler).where(Boiler.house_id == house_id, (Boiler.id == uid) if uid else (Boiler.code == code_or_id))
    b = (await db.execute(stmt.limit(1))).scalar_one_or_none()
    if b is None:
        raise NotFoundError("Котёл не найден")
    return b


@router.patch("/{house_id}/boilers/{boiler_id}", summary="Изменить котёл")
async def update_boiler(house_id: uuid.UUID, boiler_id: str, payload: BoilerUpdate, request: Request, if_match: str | None = Header(default=None, alias="If-Match"), admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    h = await get_house_or_404(db, house_id)
    _parse_if_match(if_match)
    b = await _child_boiler(db, house_id, boiler_id)
    before = _boiler_dict(b)
    for k, v in payload.model_dump(exclude_unset=True).items():
        setattr(b, k, v)
    await db.flush()
    await bump_version(db, h, _parse_if_match(if_match))
    await write_audit(db, action="boiler.update", entity_type="boiler", entity_id=b.id, house_id=house_id, before=before, after=_boiler_dict(b), actor=admin, info=client_info(request))
    await db.commit()
    return _boiler_dict(b)


@router.delete("/{house_id}/boilers/{boiler_id}", summary="Удалить котёл")
async def delete_boiler(house_id: uuid.UUID, boiler_id: str, request: Request, admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    h = await get_house_or_404(db, house_id)
    b = await _child_boiler(db, house_id, boiler_id)
    before = _boiler_dict(b)
    await db.execute(HouseParameter.__table__.update().where(HouseParameter.boiler_id == b.id).values(boiler_id=None))
    await db.delete(b)
    await db.flush()
    await bump_version(db, h, None)
    await write_audit(db, action="boiler.delete", entity_type="boiler", entity_id=b.id, house_id=house_id, before=before, actor=admin, info=client_info(request))
    await db.commit()
    return {"ok": True}


@router.put("/{house_id}/boilers/bulk", summary="Атомарное массовое изменение котлов")
async def bulk_boilers(house_id: uuid.UUID, payload: BulkEditBoilers, request: Request, if_match: str | None = Header(default=None, alias="If-Match"), admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    h = await get_house_or_404(db, house_id)
    expected = _parse_if_match(if_match)
    rows = list((await db.execute(select(Boiler).where(Boiler.house_id == house_id))).scalars().all())
    by_code = {b.code: b for b in rows}
    before = [_boiler_dict(b) for b in rows]
    for item in payload.boilers:
        b = by_code.get(item.code)
        if b is None:
            raise ValidationError("Котёл не найден", [{"code": item.code}])
        for k, v in item.model_dump(exclude_unset=True, exclude={"code"}).items():
            setattr(b, k, v)
    await db.flush()
    await bump_version(db, h, expected)
    await write_audit(db, action="boiler.bulk_update", entity_type="boiler_house", entity_id=house_id, house_id=house_id, before={"boilers": before}, after={"boilers": [_boiler_dict(b) for b in rows]}, actor=admin, info=client_info(request))
    await db.commit()
    return [_boiler_dict(b) for b in rows]


# ---------------- Parameters ----------------
@router.get("/{house_id}/parameters", summary="Параметры котельной")
async def list_params(house_id: uuid.UUID, admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    await get_house_or_404(db, house_id, include_deleted=True)
    rows = list((await db.execute(select(HouseParameter).where(HouseParameter.house_id == house_id).order_by(HouseParameter.sort_order, HouseParameter.code))).scalars().all())
    return [_param_dict(p) for p in rows]


@router.post("/{house_id}/parameters", status_code=201, summary="Добавить параметр")
async def create_param(house_id: uuid.UUID, payload: ParameterCreate, request: Request, admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    h = await get_house_or_404(db, house_id)
    dup = (await db.execute(select(HouseParameter).where(HouseParameter.house_id == house_id, HouseParameter.code == payload.code))).scalar_one_or_none()
    if dup is not None:
        raise ValidationError("Дублирующийся код параметра", [{"loc": ["code"], "msg": payload.code, "type": "duplicate_code"}])
    tag_dup = (await db.execute(select(HouseParameter).where(HouseParameter.source_tag == payload.source_tag))).scalar_one_or_none()
    if tag_dup is not None:
        raise ConflictError("source_tag уже используется")
    boiler_id = None
    if payload.boiler_code:
        boiler_id = (await _child_boiler(db, house_id, payload.boiler_code)).id
    p = HouseParameter(house_id=house_id, boiler_id=boiler_id, code=payload.code, name=payload.name, unit=payload.unit, data_type=payload.data_type, decimals=payload.decimals, source_tag=payload.source_tag, min_value=payload.min_value, max_value=payload.max_value, warn_low=payload.warn_low, warn_high=payload.warn_high, alarm_low=payload.alarm_low, alarm_high=payload.alarm_high, base_value=payload.base_value, sort_order=payload.sort_order)
    db.add(p)
    await db.flush()
    db.add(TelemetryCurrent(parameter_id=p.id, house_id=house_id, value=p.base_value, quality="good", state="normal", source="simulator", source_ts=utcnow(), received_at=utcnow()))
    await bump_version(db, h, None)
    await write_audit(db, action="parameter.create", entity_type="parameter", entity_id=p.id, house_id=house_id, after=_param_dict(p), actor=admin, info=client_info(request))
    await db.commit()
    return _param_dict(p)


async def _child_param(db: AsyncSession, house_id: uuid.UUID, code_or_id: str) -> HouseParameter:
    try:
        uid = uuid.UUID(code_or_id)
    except ValueError:
        uid = None
    stmt = select(HouseParameter).where(HouseParameter.house_id == house_id, (HouseParameter.id == uid) if uid else (HouseParameter.code == code_or_id))
    p = (await db.execute(stmt.limit(1))).scalar_one_or_none()
    if p is None:
        raise NotFoundError("Параметр не найден")
    return p


@router.patch("/{house_id}/parameters/bulk", summary="Атомарное массовое изменение параметров")
async def bulk_params(house_id: uuid.UUID, payload: BulkEditParameters, request: Request, if_match: str | None = Header(default=None, alias="If-Match"), admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    h = await get_house_or_404(db, house_id)
    expected = _parse_if_match(if_match)
    rows = list((await db.execute(select(HouseParameter).where(HouseParameter.house_id == house_id))).scalars().all())
    by_code = {p.code: p for p in rows}
    before = [_param_dict(p) for p in rows]
    for item in payload.parameters:
        p = by_code.get(item.code)
        if p is None:
            raise ValidationError("Параметр не найден", [{"code": item.code}])
        for k, v in item.model_dump(exclude_unset=True, exclude={"code", "boiler_code"}).items():
            setattr(p, k, v)
    await db.flush()
    await bump_version(db, h, expected)
    await write_audit(db, action="parameter.bulk_update", entity_type="boiler_house", entity_id=house_id, house_id=house_id, before={"parameters": before}, after={"parameters": [_param_dict(p) for p in rows]}, actor=admin, info=client_info(request))
    await db.commit()
    return [_param_dict(p) for p in rows]


@router.patch("/{house_id}/parameters/{param_id}", summary="Изменить параметр")
async def update_param(house_id: uuid.UUID, param_id: str, payload: ParameterUpdate, request: Request, if_match: str | None = Header(default=None, alias="If-Match"), admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    h = await get_house_or_404(db, house_id)
    p = await _child_param(db, house_id, param_id)
    before = _param_dict(p)
    data = payload.model_dump(exclude_unset=True)
    boiler_code = data.pop("boiler_code", None) if "boiler_code" in data else None
    for k, v in data.items():
        setattr(p, k, v)
    if "boiler_code" in payload.model_fields_set:
        p.boiler_id = (await _child_boiler(db, house_id, boiler_code)).id if boiler_code else None
    if p.source_tag != before["source_tag"]:
        tag_dup = (await db.execute(select(HouseParameter).where(HouseParameter.source_tag == p.source_tag, HouseParameter.id != p.id))).scalar_one_or_none()
        if tag_dup is not None:
            raise ConflictError("source_tag уже используется")
    # Validate the threshold order on the resulting record values
    try:
        ParameterCreate(code=p.code, name=p.name, unit=p.unit, decimals=p.decimals, source_tag=p.source_tag, min_value=p.min_value, max_value=p.max_value, warn_low=p.warn_low, warn_high=p.warn_high, alarm_low=p.alarm_low, alarm_high=p.alarm_high, base_value=p.base_value, sort_order=p.sort_order)
    except Exception as exc:
        raise ValidationError("Некорректные пороги параметра", [{"msg": str(exc)}])
    await db.flush()
    await bump_version(db, h, _parse_if_match(if_match))
    await write_audit(db, action="parameter.update", entity_type="parameter", entity_id=p.id, house_id=house_id, before=before, after=_param_dict(p), actor=admin, info=client_info(request))
    await db.commit()
    return _param_dict(p)


@router.delete("/{house_id}/parameters/{param_id}", summary="Удалить параметр")
async def delete_param(house_id: uuid.UUID, param_id: str, request: Request, admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    h = await get_house_or_404(db, house_id)
    p = await _child_param(db, house_id, param_id)
    before = _param_dict(p)
    await db.execute(TelemetryCurrent.__table__.delete().where(TelemetryCurrent.parameter_id == p.id))
    await db.delete(p)
    await db.flush()
    await bump_version(db, h, None)
    await write_audit(db, action="parameter.delete", entity_type="parameter", entity_id=p.id, house_id=house_id, before=before, actor=admin, info=client_info(request))
    await db.commit()
    return {"ok": True}


# ---------------- Cameras ----------------
@router.get("/{house_id}/cameras", summary="Камеры котельной")
async def list_cameras(house_id: uuid.UUID, admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    await get_house_or_404(db, house_id, include_deleted=True)
    rows = list((await db.execute(select(Camera).where(Camera.house_id == house_id).order_by(Camera.sort_order, Camera.code))).scalars().all())
    return [_camera_dict(c) for c in rows]


@router.post("/{house_id}/cameras", status_code=201, summary="Добавить камеру")
async def create_camera(house_id: uuid.UUID, payload: CameraCreate, request: Request, admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    from app.core import security as sec
    h = await get_house_or_404(db, house_id)
    dup = (await db.execute(select(Camera).where(Camera.house_id == house_id, Camera.code == payload.code))).scalar_one_or_none()
    if dup is not None:
        raise ValidationError("Дублирующийся код камеры", [{"loc": ["code"], "msg": payload.code, "type": "duplicate_code"}])
    c = Camera(house_id=house_id, code=payload.code, name=payload.name, location=payload.location, protocol=payload.protocol, connection_encrypted=sec.encrypt_secret(payload.connection.model_dump_json()), state="online" if payload.is_simulated else "unknown", sort_order=payload.sort_order, is_simulated=payload.is_simulated)
    db.add(c)
    await db.flush()
    await bump_version(db, h, None)
    await write_audit(db, action="camera.create", entity_type="camera", entity_id=c.id, house_id=house_id, after=_camera_dict(c), actor=admin, info=client_info(request))
    await db.commit()
    return _camera_dict(c)


async def _child_camera(db: AsyncSession, house_id: uuid.UUID, code_or_id: str) -> Camera:
    try:
        uid = uuid.UUID(code_or_id)
    except ValueError:
        uid = None
    stmt = select(Camera).where(Camera.house_id == house_id, (Camera.id == uid) if uid else (Camera.code == code_or_id))
    c = (await db.execute(stmt.limit(1))).scalar_one_or_none()
    if c is None:
        raise NotFoundError("Камера не найдена")
    return c


@router.patch("/{house_id}/cameras/{camera_id}", summary="Изменить камеру")
async def update_camera(house_id: uuid.UUID, camera_id: str, payload: CameraUpdate, request: Request, if_match: str | None = Header(default=None, alias="If-Match"), admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    from app.core import security as sec
    h = await get_house_or_404(db, house_id)
    c = await _child_camera(db, house_id, camera_id)
    before = _camera_dict(c)
    data = payload.model_dump(exclude_unset=True)
    conn = data.pop("connection", None)
    for k, v in data.items():
        setattr(c, k, v)
    if conn is not None:
        c.connection_encrypted = sec.encrypt_secret(CameraCreate(code=c.code, name=c.name, connection=payload.connection).connection.model_dump_json())
    await db.flush()
    await bump_version(db, h, _parse_if_match(if_match))
    await write_audit(db, action="camera.update", entity_type="camera", entity_id=c.id, house_id=house_id, before=before, after=_camera_dict(c), actor=admin, info=client_info(request))
    await db.commit()
    return _camera_dict(c)


@router.delete("/{house_id}/cameras/{camera_id}", summary="Удалить камеру")
async def delete_camera(house_id: uuid.UUID, camera_id: str, request: Request, admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    h = await get_house_or_404(db, house_id)
    c = await _child_camera(db, house_id, camera_id)
    before = _camera_dict(c)
    await db.delete(c)
    await db.flush()
    await bump_version(db, h, None)
    await write_audit(db, action="camera.delete", entity_type="camera", entity_id=c.id, house_id=house_id, before=before, actor=admin, info=client_info(request))
    await db.commit()
    return {"ok": True}


# ---------------- Access controller & points ----------------
@router.get("/{house_id}/access-controller", summary="Контроллер СКУД котельной")
async def get_controller(house_id: uuid.UUID, admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    await get_house_or_404(db, house_id, include_deleted=True)
    c = (await db.execute(select(AccessController).where(AccessController.house_id == house_id).order_by(AccessController.code).limit(1))).scalar_one_or_none()
    return _controller_dict(c) if c else None


@router.put("/{house_id}/access-controller", summary="Создать или заменить контроллер СКУД")
async def put_controller(house_id: uuid.UUID, payload: AccessControllerCreate, request: Request, admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    from app.core import security as sec
    h = await get_house_or_404(db, house_id)
    c = (await db.execute(select(AccessController).where(AccessController.house_id == house_id, AccessController.code == payload.code).limit(1))).scalar_one_or_none()
    before = _controller_dict(c) if c else None
    if c is None:
        c = AccessController(house_id=house_id, code=payload.code, name=payload.name, vendor=payload.vendor, adapter_type=payload.adapter_type, connection_encrypted=sec.encrypt_secret(payload.connection.model_dump_json()), connection_state="online" if payload.adapter_type == "simulator" else "unknown", last_seen_at=utcnow() if payload.adapter_type == "simulator" else None)
        db.add(c)
    else:
        c.name, c.vendor, c.adapter_type = payload.name, payload.vendor, payload.adapter_type
        c.connection_encrypted = sec.encrypt_secret(payload.connection.model_dump_json())
        if payload.adapter_type == "simulator":
            c.connection_state = "online"
    await db.flush()
    await bump_version(db, h, None)
    await write_audit(db, action="access_controller.upsert", entity_type="access_controller", entity_id=c.id, house_id=house_id, before=before, after=_controller_dict(c), actor=admin, info=client_info(request))
    await db.commit()
    return _controller_dict(c)


@router.get("/{house_id}/access-points", summary="Точки доступа котельной")
async def list_points(house_id: uuid.UUID, admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    await get_house_or_404(db, house_id, include_deleted=True)
    rows = list((await db.execute(select(AccessPoint).where(AccessPoint.house_id == house_id).order_by(AccessPoint.sort_order, AccessPoint.code))).scalars().all())
    return [_ap_dict(a) for a in rows]


@router.post("/{house_id}/access-points", status_code=201, summary="Добавить точку доступа")
async def create_point(house_id: uuid.UUID, payload: AccessPointCreate, request: Request, admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    h = await get_house_or_404(db, house_id)
    ctrl = (await db.execute(select(AccessController).where(AccessController.house_id == house_id).order_by(AccessController.code).limit(1))).scalar_one_or_none()
    if ctrl is None:
        raise ValidationError("Сначала создайте контроллер СКУД для объекта")
    dup = (await db.execute(select(AccessPoint).where(AccessPoint.house_id == house_id, AccessPoint.code == payload.code))).scalar_one_or_none()
    if dup is not None:
        raise ValidationError("Дублирующийся код точки доступа", [{"loc": ["code"], "msg": payload.code, "type": "duplicate_code"}])
    sim = ctrl.adapter_type == "simulator"
    ap = AccessPoint(house_id=house_id, controller_id=ctrl.id, code=payload.code, name=payload.name, kind=payload.kind, location=payload.location, remote_open_enabled=payload.remote_open_enabled, default_open_seconds=payload.default_open_seconds, connection_state="online" if sim else "unknown", lock_state="locked" if sim else "unknown", door_state="closed" if sim else "unknown", sort_order=payload.sort_order, is_simulated=sim, access_group=payload.access_group or "", remote_open_blocked=bool(payload.remote_open_blocked), remote_open_window_start=payload.remote_open_window_start, remote_open_window_end=payload.remote_open_window_end)
    db.add(ap)
    await db.flush()
    await bump_version(db, h, None)
    await write_audit(db, action="access_point.create", entity_type="access_point", entity_id=ap.id, house_id=house_id, after=_ap_dict(ap), actor=admin, info=client_info(request))
    await db.commit()
    return _ap_dict(ap)


async def _child_point(db: AsyncSession, house_id: uuid.UUID, code_or_id: str) -> AccessPoint:
    try:
        uid = uuid.UUID(code_or_id)
    except ValueError:
        uid = None
    stmt = select(AccessPoint).where(AccessPoint.house_id == house_id, (AccessPoint.id == uid) if uid else (AccessPoint.code == code_or_id))
    a = (await db.execute(stmt.limit(1))).scalar_one_or_none()
    if a is None:
        raise NotFoundError("Точка доступа не найдена")
    return a


@router.patch("/{house_id}/access-points/{point_id}", summary="Изменить точку доступа")
async def update_point(house_id: uuid.UUID, point_id: str, payload: AccessPointUpdate, request: Request, if_match: str | None = Header(default=None, alias="If-Match"), admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    h = await get_house_or_404(db, house_id)
    a = await _child_point(db, house_id, point_id)
    before = _ap_dict(a)
    data = payload.model_dump(exclude_unset=True)
    # A window is stored in pairs: setting a boundary requires the other one (either in the same request or
    # already stored); clearing both boundaries is done by sending null for each.
    has_ws, has_we = "remote_open_window_start" in data, "remote_open_window_end" in data
    ws = data.get("remote_open_window_start", a.remote_open_window_start)
    we = data.get("remote_open_window_end", a.remote_open_window_end)
    if has_ws != has_we:
        if (ws is None and has_ws and we is None) or (we is None and has_we and ws is None):
            data["remote_open_window_start"] = None
            data["remote_open_window_end"] = None
        elif (has_ws and we is None) or (has_we and ws is None):
            raise ValidationError("Укажите обе границы окна удалённого открытия (или очистите обе)")
    if ws is not None and we is not None and ws == we:
        raise ValidationError("Начало и конец окна не могут совпадать")
    for k, v in data.items():
        setattr(a, k, v)
    await db.flush()
    await bump_version(db, h, _parse_if_match(if_match))
    await write_audit(db, action="access_point.update", entity_type="access_point", entity_id=a.id, house_id=house_id, before=before, after=_ap_dict(a), actor=admin, info=client_info(request))
    await db.commit()
    return _ap_dict(a)


@router.delete("/{house_id}/access-points/{point_id}", summary="Удалить точку доступа")
async def delete_point(house_id: uuid.UUID, point_id: str, request: Request, admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    h = await get_house_or_404(db, house_id)
    a = await _child_point(db, house_id, point_id)
    before = _ap_dict(a)
    await db.delete(a)
    await db.flush()
    await bump_version(db, h, None)
    await write_audit(db, action="access_point.delete", entity_type="access_point", entity_id=a.id, house_id=house_id, before=before, actor=admin, info=client_info(request))
    await db.commit()
    return {"ok": True}


@router.put("/{house_id}/access-points/bulk", summary="Атомарное массовое изменение точек доступа")
async def bulk_points(house_id: uuid.UUID, payload: BulkEditAccessPoints, request: Request, if_match: str | None = Header(default=None, alias="If-Match"), admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    h = await get_house_or_404(db, house_id)
    expected = _parse_if_match(if_match)
    rows = list((await db.execute(select(AccessPoint).where(AccessPoint.house_id == house_id))).scalars().all())
    by_code = {a.code: a for a in rows}
    before = [_ap_dict(a) for a in rows]
    for item in payload.access_points:
        a = by_code.get(item.code)
        if a is None:
            raise ValidationError("Точка доступа не найдена", [{"code": item.code}])
        for k, v in item.model_dump(exclude_unset=True, exclude={"code"}).items():
            setattr(a, k, v)
    await db.flush()
    await bump_version(db, h, expected)
    await write_audit(db, action="access_point.bulk_update", entity_type="boiler_house", entity_id=house_id, house_id=house_id, before={"access_points": before}, after={"access_points": [_ap_dict(a) for a in rows]}, actor=admin, info=client_info(request))
    await db.commit()
    return [_ap_dict(a) for a in rows]


# ---------------- Turbine ----------------
@router.get("/{house_id}/turbines", summary="Газотурбинные установки котельной")
async def list_turbines(house_id: uuid.UUID, admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    await get_house_or_404(db, house_id, include_deleted=True)
    rows = list((await db.execute(select(Turbine).where(Turbine.house_id == house_id).order_by(Turbine.sort_order, Turbine.code))).scalars().all())
    return [_turbine_dict(t) for t in rows]


@router.post("/{house_id}/turbines", status_code=201, summary="Добавить ГТУ")
async def create_turbine(house_id: uuid.UUID, payload: TurbineCreate, request: Request, admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    h = await get_house_or_404(db, house_id)
    dup = (await db.execute(select(Turbine).where(Turbine.house_id == house_id, Turbine.code == payload.code))).scalar_one_or_none()
    if dup is not None:
        raise ValidationError("Дублирующийся код ГТУ", [{"loc": ["code"], "msg": payload.code, "type": "duplicate_code"}])
    t = Turbine(house_id=house_id, code=payload.code, name=payload.name, rated_power_kw=payload.rated_power_kw, state=payload.state, model=payload.model, sort_order=payload.sort_order)
    db.add(t)
    await db.flush()
    await bump_version(db, h, None)
    await write_audit(db, action="turbine.create", entity_type="turbine", entity_id=t.id, house_id=house_id, after=_turbine_dict(t), actor=admin, info=client_info(request))
    await db.commit()
    return _turbine_dict(t)


@router.patch("/{house_id}/turbines/{turbine_id}", summary="Изменить ГТУ (только справочные данные; реальных команд нет)")
async def update_turbine(house_id: uuid.UUID, turbine_id: str, payload: TurbineUpdate, request: Request, admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    h = await get_house_or_404(db, house_id)
    try:
        uid = uuid.UUID(turbine_id)
    except ValueError:
        uid = None
    t = (await db.execute(select(Turbine).where(Turbine.house_id == house_id, (Turbine.id == uid) if uid else (Turbine.code == turbine_id)).limit(1))).scalar_one_or_none()
    if t is None:
        raise NotFoundError("ГТУ не найдена")
    before = _turbine_dict(t)
    for k, v in payload.model_dump(exclude_unset=True).items():
        setattr(t, k, v)
    await db.flush()
    await bump_version(db, h, None)
    await write_audit(db, action="turbine.update", entity_type="turbine", entity_id=t.id, house_id=house_id, before=before, after=_turbine_dict(t), actor=admin, info=client_info(request))
    await db.commit()
    return _turbine_dict(t)


@router.delete("/{house_id}/turbines/{turbine_id}", summary="Удалить ГТУ")
async def delete_turbine(house_id: uuid.UUID, turbine_id: str, request: Request, admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    h = await get_house_or_404(db, house_id)
    try:
        uid = uuid.UUID(turbine_id)
    except ValueError:
        uid = None
    t = (await db.execute(select(Turbine).where(Turbine.house_id == house_id, (Turbine.id == uid) if uid else (Turbine.code == turbine_id)).limit(1))).scalar_one_or_none()
    if t is None:
        raise NotFoundError("ГТУ не найдена")
    before = _turbine_dict(t)
    await db.delete(t)
    await db.flush()
    await bump_version(db, h, None)
    await write_audit(db, action="turbine.delete", entity_type="turbine", entity_id=t.id, house_id=house_id, before=before, actor=admin, info=client_info(request))
    await db.commit()
    return {"ok": True}
