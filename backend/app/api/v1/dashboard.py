"""Dashboard API: summary, houses, parameters, activity, events, shift notes, notifications."""
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, BackgroundTasks, Depends, Query, Request
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_user, require_permission, user_house_scope
from app.core.config import get_settings
from app.core.exceptions import NotFoundError, ValidationError
from app.core.permissions import Permission
from app.db.session import get_db
from app.models.alarms import ActivityLog, OperationalEvent, ShiftNote
from app.models.assets import BoilerHouse
from app.models.notifications import NotificationRule
from app.schemas.dashboard import ActivityOut, EventOut, HouseDetailOut, HouseListOut, ShiftNoteCreate, ShiftNoteOut
from app.schemas.skud import SkudSummaryOut
from app.services.audit import add_activity, write_audit
from app.services.context import Principal, client_info, normalize_dt, utcnow
from app.services.energy import energy_summary
from app.services.houses import assert_house_access
from app.services.houses_view import house_detail, house_list_items
from app.services.notifications import list_deliveries, miko_pbx_public_status, update_rule
from app.services.outbox import enqueue_event
from app.services.skud import skud_summary

router = APIRouter(tags=["dashboard"])


@router.get("/dashboard/summary", summary="Оперативная сводка")
async def dashboard_summary(principal: Principal = Depends(get_user), house_ids: list[uuid.UUID] = Depends(user_house_scope), db: AsyncSession = Depends(get_db)):
    now = utcnow()
    houses = [h for h in [await db.get(BoilerHouse, hid) for hid in house_ids] if h is not None and not h.is_deleted]
    houses.sort(key=lambda h: h.code)
    items = await house_list_items(db, houses, now=now)
    nrg = await energy_summary(db, [h.id for h in houses], now=now)
    sk = await skud_summary(db, [h.id for h in houses], now=now)
    events = list((await db.execute(select(OperationalEvent).where(OperationalEvent.house_id.in_([h.id for h in houses])).order_by(OperationalEvent.created_at.desc()).limit(40))).scalars().all()) if houses else []
    feed = [{"id": e.id, "house_id": e.house_id, "kind": e.kind, "severity": e.severity, "title": e.title, "message": e.message, "created_at": e.created_at} for e in events]
    return {
        "generated_at": now, "houses_total": len(items), "normal": sum(1 for h in items if h["status"] == "normal"),
        "warn": sum(1 for h in items if h["status"] == "warn"), "alarm": sum(1 for h in items if h["status"] == "alarm"),
        "offline": sum(1 for h in items if h["status"] == "offline"),
        "unacked": sum(h["counters"]["unacked"] for h in items),
        "houses": items, "energy": {"total_electric_kw": nrg["total_electric_kw"], "total_electric_kwh": nrg["total_electric_kwh"], "avg_specific_gas": nrg["avg_specific_gas"], "total_gas_flow_m3h": nrg["total_gas_flow_m3h"], "total_gas_flow_m3_min": nrg["total_gas_flow_m3_min"], "total_gas_m3_day": nrg["total_gas_m3_day"]},
        "skud": sk, "feed": feed,
    }


@router.get("/houses", response_model=list[HouseListOut], summary="Котельные, доступные пользователю (с координатами карты)")
async def list_houses(principal: Principal = Depends(get_user), house_ids: list[uuid.UUID] = Depends(user_house_scope), db: AsyncSession = Depends(get_db)):
    houses = [h for h in [await db.get(BoilerHouse, hid) for hid in house_ids] if h is not None and not h.is_deleted]
    houses.sort(key=lambda h: h.code)
    return await house_list_items(db, houses)


@router.get("/houses/{house_id}", response_model=HouseDetailOut, summary="Котельная: котлы, параметры, камеры, СКУД")
async def get_house(house_id: uuid.UUID, principal: Principal = Depends(get_user), db: AsyncSession = Depends(get_db)):
    await assert_house_access(db, principal, house_id)
    house = await db.get(BoilerHouse, house_id)
    return await house_detail(db, house)


@router.get("/events", response_model=list[EventOut], summary="Журнал событий по доступным объектам")
async def list_events(house_id: uuid.UUID | None = None, limit: int = Query(100, ge=1, le=500), principal: Principal = Depends(get_user), house_ids: list[uuid.UUID] = Depends(user_house_scope), db: AsyncSession = Depends(get_db)):
    if house_id is not None:
        await assert_house_access(db, principal, house_id)
        scope = [house_id]
    else:
        scope = house_ids
    if not scope:
        return []
    rows = list((await db.execute(select(OperationalEvent).where(OperationalEvent.house_id.in_(scope)).order_by(OperationalEvent.created_at.desc()).limit(limit))).scalars().all())
    return rows


@router.get("/activity", response_model=list[ActivityOut], summary="Журнал действий диспетчера")
async def list_activity(type: str | None = None, house_id: uuid.UUID | None = None, q: str | None = None, date_from: datetime | None = None, date_to: datetime | None = None, limit: int = Query(200, ge=1, le=1000), principal: Principal = Depends(get_user), house_ids: list[uuid.UUID] = Depends(user_house_scope), db: AsyncSession = Depends(get_db)):
    if house_id is not None:
        await assert_house_access(db, principal, house_id)
        scope = [house_id]
    else:
        scope = house_ids
    if not scope:
        return []
    stmt = select(ActivityLog).where((ActivityLog.house_id.is_(None)) | (ActivityLog.house_id.in_(scope)))
    if type and type != "all":
        stmt = stmt.where(ActivityLog.type == type)
    if q:
        stmt = stmt.where(func.lower(ActivityLog.text).like(f"%{q.lower()}%"))
    if date_from:
        stmt = stmt.where(ActivityLog.created_at >= date_from)
    if date_to:
        stmt = stmt.where(ActivityLog.created_at < date_to)
    rows = list((await db.execute(stmt.order_by(ActivityLog.created_at.desc()).limit(limit))).scalars().all())
    return rows


@router.get("/activity/export", summary="Экспорт журнала действий диспетчера в CSV (с учётом фильтров)")
async def export_activity(type: str | None = None, house_id: uuid.UUID | None = None, q: str | None = None, date_from: datetime | None = None, date_to: datetime | None = None, limit: int = Query(5000, ge=1, le=200000), principal: Principal = Depends(get_user), house_ids: list[uuid.UUID] = Depends(user_house_scope), db: AsyncSession = Depends(get_db)):
    """CSV of the activity log with the same filters as GET /api/v1/activity; the export is audited (activity.export)."""
    from fastapi.responses import Response

    from app.services.reports import csv_str

    if house_id is not None:
        await assert_house_access(db, principal, house_id)
        scope = [house_id]
    else:
        scope = house_ids
    out_rows: list[list] = [["ЖУРНАЛ ДЕЙСТВИЙ ДИСПЕТЧЕРА"], ["Время (UTC)", "Тип", "Объект", "Пользователь", "Роль", "Действие"]]
    rows: list[ActivityLog] = []
    if scope:
        stmt = select(ActivityLog).where((ActivityLog.house_id.is_(None)) | (ActivityLog.house_id.in_(scope)))
        if type and type != "all":
            stmt = stmt.where(ActivityLog.type == type)
        if q:
            stmt = stmt.where(func.lower(ActivityLog.text).like(f"%{q.lower()}%"))
        if date_from:
            stmt = stmt.where(ActivityLog.created_at >= date_from)
        if date_to:
            stmt = stmt.where(ActivityLog.created_at < date_to)
        rows = list((await db.execute(stmt.order_by(ActivityLog.created_at.desc(), ActivityLog.id).limit(min(limit, get_settings().MAX_EXPORT_ROWS)))).scalars().all())
    names: dict[uuid.UUID, str] = {}
    for a in rows:
        hid_name = ""
        if a.house_id is not None:
            if a.house_id not in names:
                h = await db.get(BoilerHouse, a.house_id)
                names[a.house_id] = h.name if h else str(a.house_id)
            hid_name = names[a.house_id]
        out_rows.append([a.created_at.isoformat().replace("+00:00", "Z") if a.created_at else "", a.type, hid_name, a.actor_name, a.actor_role or "", a.text])
    await write_audit(db, action="activity.export", entity_type="activity_log", entity_id="csv", house_id=house_id, after={"filters": {"type": type, "house_id": str(house_id) if house_id else None, "q": q[:100] if q else None, "date_from": date_from.isoformat() if date_from else None, "date_to": date_to.isoformat() if date_to else None}, "rows": len(rows)}, actor=principal, info=None)
    await db.commit()
    return Response(content=csv_str(out_rows), media_type="text/csv; charset=utf-8", headers={"Content-Disposition": 'attachment; filename="actions.csv"', "Cache-Control": "no-store"})


@router.post("/shift-notes", response_model=ShiftNoteOut, status_code=201, summary="Добавить заметку смены")
async def add_note(payload: ShiftNoteCreate, request: Request, principal: Principal = Depends(require_permission(Permission.ADD_NOTES)), house_ids: list[uuid.UUID] = Depends(user_house_scope), db: AsyncSession = Depends(get_db)):
    if payload.house_id is not None:
        await assert_house_access(db, principal, payload.house_id)
    elif not house_ids:
        raise ValidationError("Нет доступных котельных")
    note = ShiftNote(house_id=payload.house_id, author_id=principal.id, author_name=principal.full_name or principal.login, author_role=principal.role, text=payload.text.strip(), created_at=utcnow())
    db.add(note)
    await db.flush()
    add_activity(db, text="Заметка смены: " + note.text[:300], type="note", house_id=payload.house_id, actor_name=note.author_name, actor_role=note.author_role, created_at=note.created_at)
    enqueue_event(db, "activity.created", payload.house_id, {"id": str(note.id), "type": "note", "text": "Заметка смены: " + note.text[:300], "actor": note.author_name, "created_at": note.created_at.isoformat()}, note.created_at)
    await write_audit(db, action="shift_note.create", entity_type="shift_note", entity_id=note.id, house_id=payload.house_id, after={"text": note.text[:200]}, actor=principal, info=client_info(request))
    await db.commit()
    return note


@router.get("/shift-notes", response_model=list[ShiftNoteOut], summary="Заметки смены")
async def list_notes(limit: int = Query(100, ge=1, le=500), principal: Principal = Depends(get_user), house_ids: list[uuid.UUID] = Depends(user_house_scope), db: AsyncSession = Depends(get_db)):
    stmt = select(ShiftNote).where((ShiftNote.house_id.is_(None)) | (ShiftNote.house_id.in_(house_ids)))
    rows = list((await db.execute(stmt.order_by(ShiftNote.created_at.desc()).limit(limit))).scalars().all())
    return rows


# ---------------- Notification rules ----------------
def _rule_out(r: NotificationRule) -> dict:
    return {"id": r.id, "code": r.code, "name": r.name, "event_type": r.event_type, "enabled": r.enabled, "channels": list(r.channels or []), "recipients": r.recipients, "template": r.template, "throttle_seconds": r.throttle_seconds, "updated_at": r.updated_at}


@router.get("/notification-rules", summary="Правила уведомлений")
async def list_rules(principal: Principal = Depends(get_user), db: AsyncSession = Depends(get_db)):
    rows = list((await db.execute(select(NotificationRule).order_by(NotificationRule.code))).scalars().all())
    return [_rule_out(r) for r in rows]


@router.get("/notification-deliveries", summary="Журнал доставки уведомлений (включая обзвон MikoPBX)")
async def notification_deliveries(limit: int = Query(100, ge=1, le=300), channel: str | None = None, principal: Principal = Depends(get_user), house_ids: list[uuid.UUID] = Depends(user_house_scope), db: AsyncSession = Depends(get_db)):
    from app.services.quiet_hours import quiet_hours_public_status

    return {"items": await list_deliveries(db, house_ids=house_ids, limit=limit, channel=channel), "call_status": miko_pbx_public_status(), "quiet_hours": quiet_hours_public_status()}


@router.post("/notification-deliveries/test", status_code=202, summary="Тестовое уведомление из панели (e-mail или звонок)")
async def notification_delivery_test(background_tasks: BackgroundTasks, payload: dict, request: Request, principal: Principal = Depends(get_user), db: AsyncSession = Depends(get_db)):
    """Send a real test notification (e-mail via SMTP or a call via MikoPBX) from the server-mode dashboard.

    Available to DISPATCHER and SUPERVISOR (403 for OBSERVER); the delivery is created synchronously, sent in
    the background, appears in the delivery log and is audited (notification.test_send, without the recipient
    or the message body). Empty recipient for miko_pbx calls every active SPECIALIST phone."""
    from fastapi.responses import JSONResponse

    from app.services.notifications import TEST_SEND_ALLOWED_ROLES, send_test_deliveries

    res = await send_test_deliveries(
        db, payload=payload, actor=principal, info=client_info(request), background_tasks=background_tasks,
        allow_roles=TEST_SEND_ALLOWED_ROLES,
    )
    return JSONResponse(status_code=202, content=res)


def validate_rule_patch(payload: dict) -> dict:
    """Validate a notification rule patch shared by the dashboard and the admin API."""
    if not isinstance(payload, dict):
        raise ValidationError("Ожидается JSON-объект")
    allowed = {"name", "enabled", "channels", "recipients", "template", "throttle_seconds"}
    unknown = set(payload) - allowed
    if unknown:
        raise ValidationError("Недопустимые поля", [{"fields": sorted(unknown)}])
    data = {k: v for k, v in payload.items() if k in allowed}
    if "channels" in data:
        if not isinstance(data["channels"], list) or any(c not in ("email", "max", "miko_pbx") for c in data["channels"]):
            raise ValidationError("Каналы: email, max и/или miko_pbx (обзвон через MikoPBX)")
    if "enabled" in data and not isinstance(data["enabled"], bool):
        raise ValidationError("enabled должен быть true или false")
    if "throttle_seconds" in data:
        try:
            data["throttle_seconds"] = max(0, int(data["throttle_seconds"]))
        except Exception:
            raise ValidationError("throttle_seconds должен быть целым числом")
    return data


async def patch_rule_by_id(db: AsyncSession, rule_id: uuid.UUID, payload: dict, *, actor: Principal, info) -> NotificationRule:
    """Apply a validated patch to a notification rule (audited). Does not commit."""
    rule = await db.get(NotificationRule, rule_id)
    if rule is None:
        raise NotFoundError("Правило не найдено")
    data = validate_rule_patch(payload)
    await update_rule(db, rule, data, actor=actor, info=info)
    return rule


@router.patch("/notification-rules/{rule_id}", summary="Изменить правило уведомлений (только начальник смены)")
async def patch_rule(rule_id: uuid.UUID, payload: dict, request: Request, principal: Principal = Depends(require_permission(Permission.MANAGE_NOTIFICATION_RULES)), db: AsyncSession = Depends(get_db)):
    rule = await patch_rule_by_id(db, rule_id, payload, actor=principal, info=client_info(request))
    await db.commit()
    return _rule_out(rule)
