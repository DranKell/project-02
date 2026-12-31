"""Boiler-house access and complete creation service."""
import uuid
from datetime import datetime, timezone

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core import security as sec
from app.core.exceptions import ConflictError, ForbiddenError, NotFoundError, ValidationError
from app.models.accounts import IntegrationCredential, UserHouseAccess
from app.models.assets import Boiler, BoilerHouse, Turbine
from app.models.cameras import Camera
from app.models.skud import AccessController, AccessPoint
from app.models.telemetry import HouseParameter, TelemetryCurrent
from app.schemas.admin import BoilerHouseFullCreate
from app.services.audit import write_audit
from app.services.context import ClientInfo, Principal, normalize_dt, utcnow
from app.services.outbox import enqueue_event

POSTGRES = "postgresql"


def dialect_name(db: AsyncSession) -> str:
    bind = db.get_bind()
    return bind.dialect.name if bind is not None else "postgresql"


def is_postgres(db: AsyncSession) -> bool:
    return dialect_name(db) == POSTGRES


async def accessible_house_ids(db: AsyncSession, principal: Principal, requested: uuid.UUID | None = None) -> list[uuid.UUID]:
    """Return the list of boiler houses the principal may access. An empty list means no access."""
    if principal.realm == "admin":
        return [requested] if requested else []
    q = select(UserHouseAccess.house_id).join(BoilerHouse, BoilerHouse.id == UserHouseAccess.house_id).where(
        UserHouseAccess.user_id == principal.id, BoilerHouse.is_deleted.is_(False)
    )
    ids = list((await db.execute(q)).scalars().all())
    if requested is not None:
        if requested in ids:
            return [requested]
        await assert_house_access(db, principal, requested)
    return ids


async def user_house_set(db: AsyncSession, user_id: uuid.UUID) -> set[uuid.UUID]:
    rows = (await db.execute(select(UserHouseAccess.house_id).where(UserHouseAccess.user_id == user_id))).scalars().all()
    return set(rows)


async def assert_house_access(db: AsyncSession, principal: Principal, house_id: uuid.UUID, *, include_deleted: bool = False) -> BoilerHouse:
    """Check boiler-house access before a restricted record is fetched or returned."""
    if principal.realm != "user":
        raise ForbiddenError("Доступ разрешён только пользователям панели")
    house = await db.get(BoilerHouse, house_id)
    if house is None or (house.is_deleted and not include_deleted):
        raise NotFoundError("Котельная не найдена")
    if house_id not in await user_house_set(db, principal.id):
        raise ForbiddenError("Нет доступа к котельной")
    return house


async def get_house_or_404(db: AsyncSession, house_id: uuid.UUID, *, include_deleted: bool = False) -> BoilerHouse:
    house = await db.get(BoilerHouse, house_id)
    if house is None or (house.is_deleted and not include_deleted):
        raise NotFoundError("Котельная не найдена")
    return house


def house_snapshot(h: BoilerHouse) -> dict:
    return {
        "code": h.code, "name": h.name, "short_name": h.short_name, "address": h.address, "state": h.state,
        "timezone": h.timezone, "latitude": h.latitude, "longitude": h.longitude, "map_x": h.map_x, "map_y": h.map_y,
        "description": h.description, "status": h.status, "version": h.version,
    }


def _load_static_credentials() -> dict[uuid.UUID, str]:
    return {}


async def create_house_full(db: AsyncSession, payload: BoilerHouseFullCreate, *, actor: Principal, info: ClientInfo) -> dict:
    """Create a boiler house with all child records in one transaction."""
    errors: list[dict] = []
    warnings: list[str] = []

    # Duplicate house code
    existing = (await db.execute(select(BoilerHouse).where(BoilerHouse.code == payload.code))).scalar_one_or_none()
    if existing is not None:
        raise ConflictError(f"Код котельной уже существует: {payload.code}")

    # Access-point codes unique across the boiler house (already validated in schema)
    if payload.skud:
        ctrl = payload.skud.controller
        if ctrl.adapter_type == "perco" and not get_settings_perco_enabled():
            warnings.append("Адаптер PERCo отключён: официальная документация API недоступна. Укажите adapter_type=simulator или webhook.")
        elif ctrl.adapter_type == "perco":
            warnings.append("Адаптер PERCo включён, но реальное соединение не проверялось.")
    else:
        warnings.append("Контроллер СКУД не указан: точки доступа не созданы.")

    if errors:
        raise ValidationError("Ошибка валидации котельной", errors)

    try:
        house = BoilerHouse(
            code=payload.code, name=payload.name, short_name=payload.short_name, address=payload.address or "",
            latitude=payload.latitude, longitude=payload.longitude, map_x=payload.map_x, map_y=payload.map_y,
            timezone=payload.timezone, description=payload.description, state="normal", status="normal", version=1,
        )
        db.add(house)
        await db.flush()

        boilers_by_code: dict[str, Boiler] = {}
        boiler_ids: list[dict] = []
        for i, b in enumerate(payload.boilers):
            boiler = Boiler(
                house_id=house.id, code=b.code, name=b.name, model=b.model, serial_number=b.serial_number,
                nominal_thermal_power_mw=b.nominal_thermal_power_mw, nominal_electric_power_kw=b.nominal_electric_power_kw,
                load_share=b.load_share, sort_order=b.sort_order or i, is_active=b.is_active,
            )
            db.add(boiler)
            await db.flush()
            boilers_by_code[b.code] = boiler
            boiler_ids.append({"id": str(boiler.id), "code": boiler.code})

        param_ids: list[dict] = []
        for p in payload.parameters:
            target_boiler = boilers_by_code.get(p.boiler_code) if p.boiler_code else None
            if p.boiler_code and target_boiler is None:
                raise ValidationError("Ошибка валидации параметров", [{"loc": ["parameters", "boiler_code"], "msg": f"Котёл не найден: {p.boiler_code}"}])
            hp = HouseParameter(
                house_id=house.id, boiler_id=target_boiler.id if target_boiler else None, code=p.code, name=p.name,
                unit=p.unit, data_type=p.data_type, decimals=p.decimals, source_tag=p.source_tag,
                min_value=p.min_value, max_value=p.max_value, warn_low=p.warn_low, warn_high=p.warn_high,
                alarm_low=p.alarm_low, alarm_high=p.alarm_high, base_value=p.base_value, sort_order=p.sort_order,
            )
            db.add(hp)
            await db.flush()
            db.add(TelemetryCurrent(parameter_id=hp.id, house_id=house.id, value=p.base_value, quality="good", state="normal", source="simulator", source_ts=utcnow(), received_at=utcnow()))
            param_ids.append({"id": str(hp.id), "code": hp.code})

        cam_ids: list[dict] = []
        for c in payload.cameras:
            cam = Camera(
                house_id=house.id, code=c.code, name=c.name, location=c.location, protocol=c.protocol,
                connection_encrypted=sec.encrypt_secret(c.connection.model_dump_json()), state="unknown",
                sort_order=c.sort_order, is_simulated=c.is_simulated,
            )
            db.add(cam)
            await db.flush()
            cam_ids.append({"id": str(cam.id), "code": cam.code})

        controller_out = None
        ap_ids: list[dict] = []
        if payload.skud:
            sc = payload.skud.controller
            controller = AccessController(
                house_id=house.id, code=sc.code, name=sc.name, vendor=sc.vendor, adapter_type=sc.adapter_type,
                connection_encrypted=sec.encrypt_secret(sc.connection.model_dump_json()),
                connection_state="online" if sc.adapter_type == "simulator" else "unknown",
                last_seen_at=utcnow() if sc.adapter_type == "simulator" else None,
            )
            db.add(controller)
            await db.flush()
            controller_out = {"id": str(controller.id), "code": controller.code}
            for i, ap in enumerate(payload.skud.access_points):
                point = AccessPoint(
                    house_id=house.id, controller_id=controller.id, code=ap.code, name=ap.name, kind=ap.kind,
                    location=ap.location, remote_open_enabled=ap.remote_open_enabled, default_open_seconds=ap.default_open_seconds,
                    connection_state=controller.connection_state, lock_state="locked" if sc.adapter_type == "simulator" else "unknown",
                    door_state="closed" if sc.adapter_type == "simulator" else "unknown",
                    sort_order=ap.sort_order or i, is_simulated=sc.adapter_type == "simulator",
                    access_group=ap.access_group or "", remote_open_blocked=bool(ap.remote_open_blocked),
                    remote_open_window_start=ap.remote_open_window_start, remote_open_window_end=ap.remote_open_window_end,
                )
                db.add(point)
                await db.flush()
                ap_ids.append({"id": str(point.id), "code": point.code})

        turbine_out = None
        if payload.turbine:
            t = payload.turbine
            tu = Turbine(house_id=house.id, code=t.code, name=t.name or t.code, rated_power_kw=t.rated_power_kw, state=t.state, model=t.model, sort_order=t.sort_order)
            db.add(tu)
            await db.flush()
            turbine_out = {"id": str(tu.id), "code": tu.code}

        await write_audit(
            db, action="boiler_house.full_create", entity_type="boiler_house", entity_id=house.id, house_id=house.id,
            after={
                "code": house.code, "name": house.name, "short_name": house.short_name,
                "boilers": [b["code"] for b in boiler_ids], "parameters": [p["code"] for p in param_ids],
                "cameras": [c["code"] for c in cam_ids],
                "access_points": [a["code"] for a in ap_ids],
                "controller": controller_out["code"] if controller_out else None,
                "turbine": turbine_out["code"] if turbine_out else None,
            },
            actor=actor, info=info,
        )
        enqueue_event(db, "house.status_changed", house.id, {"status": house.status, "state": house.state, "created": True})
        await db.commit()
    except Exception:
        await db.rollback()
        raise

    return {
        "id": house.id, "code": house.code, "version": house.version,
        "boilers": boiler_ids, "parameters": param_ids, "cameras": cam_ids,
        "access_controller": controller_out, "access_points": ap_ids, "turbine": turbine_out,
        "warnings": warnings,
    }


def get_settings_perco_enabled() -> bool:
    from app.core.config import get_settings
    s = get_settings()
    return s.SKUD_ADAPTER == "perco" and s.SKUD_REAL_COMMANDS_ENABLED and bool(s.SKUD_PERCO_BASE_URL)


async def soft_delete_house(db: AsyncSession, house: BoilerHouse, *, actor: Principal, info: ClientInfo) -> None:
    before = house_snapshot(house)
    house.is_deleted = True
    house.deleted_at = utcnow()
    house.version += 1
    await db.flush()
    await write_audit(db, action="boiler_house.delete", entity_type="boiler_house", entity_id=house.id, house_id=house.id, before=before, after=house_snapshot(house), actor=actor, info=info)


async def bump_version(db: AsyncSession, house: BoilerHouse, expected_version: int | None) -> None:
    if expected_version is not None and house.version != expected_version:
        raise ConflictError("Версия объекта устарела: обновите данные")
    house.version += 1
    await db.flush()
