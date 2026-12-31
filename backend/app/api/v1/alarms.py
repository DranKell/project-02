"""Dashboard alarms: list, acknowledge (single and batch), snapshot download."""
import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_user, require_permission, user_house_scope
from app.core.exceptions import ForbiddenError, NotFoundError
from app.core.permissions import Permission
from app.db.session import get_db
from app.models.accounts import User
from app.models.alarms import Alarm, OperationalEvent
from app.models.cameras import CameraSnapshot
from app.schemas.dashboard import AckBatchRequest, AlarmOut
from app.schemas.common import Page
from app.services.audit import add_activity, write_audit
from app.services.context import Principal, client_info, utcnow
from app.services.houses import assert_house_access
from app.services.houses_view import get_alarms
from app.services.outbox import enqueue_event
from app.services.telemetry import ack_alarm

router = APIRouter(tags=["alarms"])


@router.get("/alarms", response_model=Page[AlarmOut], summary="Аварии и предупреждения по доступным объектам")
async def list_alarms(house_id: uuid.UUID | None = None, level: str | None = None, state: str | None = None, date_from: datetime | None = None, date_to: datetime | None = None, page: int = Query(1, ge=1), page_size: int = Query(100, ge=1, le=500), principal: Principal = Depends(get_user), house_ids: list[uuid.UUID] = Depends(user_house_scope), db: AsyncSession = Depends(get_db)):
    if house_id is not None:
        await assert_house_access(db, principal, house_id)
        scope = [house_id]
    else:
        scope = house_ids
    if not scope:
        return {"items": [], "total": 0, "page": page, "page_size": page_size}
    items, total = await get_alarms(db, scope, house_id=None, level=level, state=state, date_from=date_from, date_to=date_to, page=page, page_size=page_size)
    return {"items": items, "total": total, "page": page, "page_size": page_size}


@router.post("/alarms/{alarm_id}/ack", response_model=AlarmOut, summary="Квитировать аварию (не сбрасывает активную аварию)")
async def ack(alarm_id: uuid.UUID, request: Request, principal: Principal = Depends(require_permission(Permission.ACK_ALARMS)), db: AsyncSession = Depends(get_db)):
    alarm = await db.get(Alarm, alarm_id)
    if alarm is None:
        raise NotFoundError("Авария не найдена")
    await assert_house_access(db, principal, alarm.house_id)
    info = client_info(request)
    changed = await ack_alarm(alarm, by_id=principal.id, by_name=principal.full_name or principal.login)
    if changed:
        now = utcnow()
        # Acknowledgment = confirmation of receipt: stop the call escalation and further repeat reminders.
        from app.services.alarm_repeats import stop_alarm_notifications

        await stop_alarm_notifications(db, alarm, reason="acked", now=now)
        db.add(OperationalEvent(house_id=alarm.house_id, parameter_id=alarm.parameter_id, kind="ack", severity="info", title="Квитирование", message=f"{alarm.message} — принято {principal.full_name or principal.login}", created_at=now))
        enqueue_event(db, "alarm.acknowledged", alarm.house_id, {"alarm_id": str(alarm.id), "acked_by": str(principal.id), "acked_by_name": alarm.acked_by_name, "acked_at": alarm.acked_at.isoformat()}, now)
        add_activity(db, text=f"Квитировано: {alarm.message}", type="ack", house_id=alarm.house_id, actor=principal, created_at=now)
        enqueue_event(db, "activity.created", alarm.house_id, {"type": "ack", "text": f"Квитировано: {alarm.message}", "actor": principal.full_name or principal.login}, now)
        await write_audit(db, action="alarm.ack", entity_type="alarm", entity_id=alarm.id, house_id=alarm.house_id, after={"level": alarm.level, "parameter_code": alarm.parameter_code, "message": alarm.message}, actor=principal, info=info)
        await db.commit()
    return {"id": alarm.id, "house_id": alarm.house_id, "parameter_id": alarm.parameter_id, "parameter_code": alarm.parameter_code, "level": alarm.level, "value": alarm.value, "threshold": alarm.threshold, "message": alarm.message, "raised_at": alarm.raised_at, "acked_at": alarm.acked_at, "acked_by": alarm.acked_by, "acked_by_name": alarm.acked_by_name, "recovered_at": alarm.recovered_at, "recovery_cause": alarm.recovery_cause, "is_active": alarm.is_active, "has_snapshot": bool(alarm.snapshot_id), "snapshot_error": alarm.snapshot_error, "repeat_count": int(alarm.repeat_count or 0), "next_repeat_at": alarm.next_repeat_at, "last_repeat_at": alarm.last_repeat_at, "repeat_stopped_at": alarm.repeat_stopped_at, "repeat_stop_reason": alarm.repeat_stop_reason}


@router.post("/alarms/ack-batch", summary="Квитировать несколько аварий (явный список идентификаторов)")
async def ack_batch(payload: AckBatchRequest, request: Request, principal: Principal = Depends(require_permission(Permission.ACK_ALARMS)), db: AsyncSession = Depends(get_db)):
    from app.services.auth import user_house_ids
    allowed = set(await user_house_ids(db, principal.id)) if principal.realm == "user" else set()
    if not allowed:
        raise ForbiddenError("Нет доступа к котельным")
    rows = list((await db.execute(select(Alarm).where(Alarm.id.in_(payload.alarm_ids)))).scalars().all())
    if any(a.house_id not in allowed for a in rows):
        raise ForbiddenError("Нет доступа к котельной")
    info = client_info(request)
    acked, skipped = [], []
    calls_cancelled = 0
    now = utcnow()
    from app.services.alarm_repeats import stop_alarm_notifications

    for a in rows:
        if await ack_alarm(a, by_id=principal.id, by_name=principal.full_name or principal.login, now=now):
            acked.append(str(a.id))
            stopped = await stop_alarm_notifications(db, a, reason="acked", now=now)
            calls_cancelled += int(stopped.get("calls_cancelled") or 0)
            db.add(OperationalEvent(house_id=a.house_id, parameter_id=a.parameter_id, kind="ack", severity="info", title="Квитирование", message=f"{a.message} — принято {principal.full_name or principal.login}", created_at=now))
            enqueue_event(db, "alarm.acknowledged", a.house_id, {"alarm_id": str(a.id), "acked_by": str(principal.id), "acked_by_name": a.acked_by_name, "acked_at": now.isoformat()}, now)
        else:
            skipped.append(str(a.id))
    if acked:
        add_activity(db, text=f"Квитирование: принято {len(acked)} событий", type="ack", house_id=None, actor=principal, created_at=now)
        enqueue_event(db, "activity.created", None, {"type": "ack", "text": f"Квитирование: принято {len(acked)} событий", "actor": principal.full_name or principal.login}, now)
        await write_audit(db, action="alarm.ack_batch", entity_type="alarm", entity_id="batch", after={"acked": acked, "skipped": skipped}, actor=principal, info=info)
    await db.commit()
    return {"acked": acked, "skipped": skipped, "not_found": [str(x) for x in payload.alarm_ids if str(x) not in {str(a.id) for a in rows}], "calls_cancelled": calls_cancelled}


@router.get("/alarms/{alarm_id}/snapshot", summary="Снимок камеры, сохранённый при аварии")
async def get_snapshot(alarm_id: uuid.UUID, principal: Principal = Depends(get_user), db: AsyncSession = Depends(get_db)):
    from app.integrations.cameras.storage import get_snapshot_storage
    from app.integrations.cameras.capture import camera_connection
    from app.models.cameras import Camera
    alarm = await db.get(Alarm, alarm_id)
    if alarm is None:
        raise NotFoundError("Авария не найдена")
    await assert_house_access(db, principal, alarm.house_id)
    if alarm.snapshot_id is None:
        raise NotFoundError("Снимок отсутствует" + (f": {alarm.snapshot_error}" if alarm.snapshot_error else ""))
    snap = await db.get(CameraSnapshot, alarm.snapshot_id)
    if snap is None:
        raise NotFoundError("Снимок не найден")
    data = await get_snapshot_storage().get(snap.object_key)
    if data is None:
        if snap.simulated:
            # Simulated snapshot lost from the volume: regenerate deterministically for the demo
            from app.integrations.cameras.simulated import simulated_snapshot_svg
            data = simulated_snapshot_svg(snap.caption or "Камера", snap.caption).encode("utf-8")
        else:
            raise NotFoundError("Файл снимка недоступен")
    return Response(content=data, media_type=snap.media_type, headers={"X-Simulated": "true" if snap.simulated else "false", "Cache-Control": "private, max-age=60"})
