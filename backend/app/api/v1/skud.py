"""Dashboard access-control API: summary, access points, events, presence, door commands."""
import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, Header, Query, Request
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_user, require_permission, user_house_scope
from app.core.permissions import Permission
from app.core.exceptions import NotFoundError
from app.db.session import get_db
from app.models.skud import AccessController, AccessEvent, AccessPoint, DoorCommand, Person
from app.schemas.skud import AccessEventOut, AccessPointOut, DoorCommandOut, DoorCommandRequest, PresenceOut, SkudSummaryOut
from app.services.context import Principal, client_info, utcnow
from app.services.houses import assert_house_access
from app.services.skud import create_door_command, presence, skud_summary
from app.core.config import get_settings

router = APIRouter(prefix="/skud", tags=["skud"])


@router.get("/door-limits", summary="Ограничения удалённого открытия дверей (график, тихое окно, лимит)")
async def door_limits(principal: Principal = Depends(get_user), db: AsyncSession = Depends(get_db)):
    """Public (no secrets) description of remote door opening restrictions: schedule requirement,
    quiet-hours window, rate limit and the current on-duty state of the user for their houses."""
    from app.services import door_limits as dl

    now = utcnow()
    s = get_settings()
    data = dl.door_limits_public_status(now=now, s=s)
    from app.models.accounts import User
    from app.models.schedule import ScheduleEntry

    user = await db.get(User, principal.id)
    data["user"] = {"id": str(principal.id), "role": principal.role, "has_schedule": bool(getattr(user, "has_schedule", False)), "access_group": (getattr(user, "access_group", "") or "") if user else ""}
    # Which houses the user is on duty/shift for right now.
    houses_on_duty: list[str] = []
    if data["require_on_duty"] and user is not None:
        has_entries = bool((await db.execute(select(ScheduleEntry.id).where(ScheduleEntry.user_id == user.id).limit(1))).scalar_one_or_none())
        if data["user"]["has_schedule"] or has_entries:
            from app.services.auth import user_house_ids

            for hid in await user_house_ids(db, user.id):
                if await dl.on_duty(db, user.id, hid, now) is not None:
                    houses_on_duty.append(str(hid))
            data["user"]["on_duty_house_ids"] = houses_on_duty
            data["user"]["schedule_enforced"] = True
        else:
            data["user"]["on_duty_house_ids"] = None
            data["user"]["schedule_enforced"] = False
    else:
        data["user"]["schedule_enforced"] = False
        data["user"]["on_duty_house_ids"] = None
    return data


@router.get("/summary", response_model=SkudSummaryOut, summary="Сводка СКУД по доступным объектам")
async def summary(principal: Principal = Depends(get_user), house_ids: list[uuid.UUID] = Depends(user_house_scope), db: AsyncSession = Depends(get_db)):
    return await skud_summary(db, house_ids, now=utcnow())


@router.get("/access-points", response_model=list[AccessPointOut], summary="Точки доступа доступных объектов")
async def list_points(house_id: uuid.UUID | None = None, principal: Principal = Depends(get_user), house_ids: list[uuid.UUID] = Depends(user_house_scope), db: AsyncSession = Depends(get_db)):
    if house_id is not None:
        await assert_house_access(db, principal, house_id)
        scope = [house_id]
    else:
        scope = house_ids
    if not scope:
        return []
    rows = list((await db.execute(select(AccessPoint).where(AccessPoint.house_id.in_(scope)).order_by(AccessPoint.house_id, AccessPoint.sort_order, AccessPoint.code))).scalars().all())
    return [{"id": a.id, "house_id": a.house_id, "controller_id": a.controller_id, "code": a.code, "name": a.name, "kind": a.kind, "location": a.location, "remote_open_enabled": a.remote_open_enabled, "default_open_seconds": a.default_open_seconds, "connection_state": a.connection_state, "lock_state": a.lock_state, "door_state": a.door_state, "lock_until": a.lock_until, "simulated": a.is_simulated, "access_group": a.access_group or "", "remote_open_blocked": bool(a.remote_open_blocked), "remote_open_window_start": a.remote_open_window_start, "remote_open_window_end": a.remote_open_window_end} for a in rows]


@router.get("/access-points/{point_id}", response_model=AccessPointOut, summary="Точка доступа")
async def get_point(point_id: uuid.UUID, principal: Principal = Depends(get_user), db: AsyncSession = Depends(get_db)):
    ap = await db.get(AccessPoint, point_id)
    if ap is None:
        raise NotFoundError("Точка доступа не найдена")
    await assert_house_access(db, principal, ap.house_id)
    return {"id": ap.id, "house_id": ap.house_id, "controller_id": ap.controller_id, "code": ap.code, "name": ap.name, "kind": ap.kind, "location": ap.location, "remote_open_enabled": ap.remote_open_enabled, "default_open_seconds": ap.default_open_seconds, "connection_state": ap.connection_state, "lock_state": ap.lock_state, "door_state": ap.door_state, "lock_until": ap.lock_until, "simulated": ap.is_simulated, "access_group": ap.access_group or "", "remote_open_blocked": bool(ap.remote_open_blocked), "remote_open_window_start": ap.remote_open_window_start, "remote_open_window_end": ap.remote_open_window_end}


@router.get("/events", response_model=list[AccessEventOut], summary="События доступа")
async def list_events(house_id: uuid.UUID | None = None, limit: int = Query(100, ge=1, le=500), date_from: datetime | None = None, date_to: datetime | None = None, principal: Principal = Depends(get_user), house_ids: list[uuid.UUID] = Depends(user_house_scope), db: AsyncSession = Depends(get_db)):
    if house_id is not None:
        await assert_house_access(db, principal, house_id)
        scope = [house_id]
    else:
        scope = house_ids
    if not scope:
        return []
    stmt = select(AccessEvent).where(AccessEvent.house_id.in_(scope))
    if date_from:
        stmt = stmt.where(AccessEvent.event_ts >= date_from)
    if date_to:
        stmt = stmt.where(AccessEvent.event_ts < date_to)
    rows = list((await db.execute(stmt.order_by(AccessEvent.event_ts.desc()).limit(limit))).scalars().all())
    return rows


@router.get("/presence", response_model=list[PresenceOut], summary="Сейчас внутри (по открытым визитам)")
async def get_presence(house_id: uuid.UUID | None = None, principal: Principal = Depends(get_user), house_ids: list[uuid.UUID] = Depends(user_house_scope), db: AsyncSession = Depends(get_db)):
    if house_id is not None:
        await assert_house_access(db, principal, house_id)
        scope = [house_id]
    else:
        scope = house_ids
    return [await presence(db, hid) for hid in scope]


async def _command(request: Request, point_id: uuid.UUID, command: str, payload: DoorCommandRequest, idempotency_key: str | None, principal: Principal, db: AsyncSession):
    from fastapi.responses import JSONResponse
    from fastapi.encoders import jsonable_encoder
    from app.core.exceptions import ConflictError
    try:
        cmd, created = await create_door_command(db, principal=principal, point_id=point_id, command=command, payload=payload.model_dump(), idempotency_key=idempotency_key or "", info=client_info(request), now=utcnow())
    except ConflictError as exc:
        # Concurrent command for the same access point: the loser receives 409 and sends nothing
        return JSONResponse(status_code=409, content={"error": {"code": exc.code, "message": exc.message, "details": [], "request_id": getattr(request.state, "request_id", None)}})
    body = {"id": cmd.id, "house_id": cmd.house_id, "access_point_id": cmd.access_point_id, "command": cmd.command, "state": cmd.state, "requested_by": cmd.requested_by, "requested_by_name": cmd.requested_by_name, "reason": cmd.reason, "open_seconds": cmd.open_seconds, "idempotency_key": cmd.idempotency_key, "external_command_id": cmd.external_command_id, "error_message": cmd.error_message, "simulated": cmd.simulated, "sent_at": cmd.sent_at, "acked_at": cmd.acked_at, "finished_at": cmd.finished_at, "created_at": cmd.created_at, "updated_at": cmd.updated_at, "replayed": not created}
    return JSONResponse(status_code=(200 if not created else 201), content=jsonable_encoder(body))


@router.post("/access-points/{point_id}/remote-open", response_model=DoorCommandOut, summary="Удалённое открытие точки доступа (Idempotency-Key, причина, confirm, пароль, состояние контроллера)")
async def remote_open(point_id: uuid.UUID, payload: DoorCommandRequest, request: Request, idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"), principal: Principal = Depends(require_permission(Permission.OPERATE_ACCESS_POINTS)), db: AsyncSession = Depends(get_db)):
    return await _command(request, point_id, "open", payload, idempotency_key, principal, db)


@router.post("/access-points/{point_id}/remote-close", response_model=DoorCommandOut, summary="Досрочное закрытие точки доступа")
async def remote_close(point_id: uuid.UUID, payload: DoorCommandRequest, request: Request, idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"), principal: Principal = Depends(require_permission(Permission.OPERATE_ACCESS_POINTS)), db: AsyncSession = Depends(get_db)):
    return await _command(request, point_id, "close", payload, idempotency_key, principal, db)


@router.get("/commands/{command_id}", response_model=DoorCommandOut, summary="Состояние команды СКУД")
async def get_command(command_id: uuid.UUID, principal: Principal = Depends(get_user), db: AsyncSession = Depends(get_db)):
    cmd = await db.get(DoorCommand, command_id)
    if cmd is None:
        raise NotFoundError("Команда не найдена")
    await assert_house_access(db, principal, cmd.house_id)
    return cmd


@router.get("/commands", response_model=list[DoorCommandOut], summary="Журнал команд СКУД")
async def list_commands(house_id: uuid.UUID | None = None, limit: int = Query(100, ge=1, le=500), principal: Principal = Depends(get_user), house_ids: list[uuid.UUID] = Depends(user_house_scope), db: AsyncSession = Depends(get_db)):
    if house_id is not None:
        await assert_house_access(db, principal, house_id)
        scope = [house_id]
    else:
        scope = house_ids
    if not scope:
        return []
    rows = list((await db.execute(select(DoorCommand).where(DoorCommand.house_id.in_(scope)).order_by(DoorCommand.created_at.desc()).limit(limit))).scalars().all())
    return rows
