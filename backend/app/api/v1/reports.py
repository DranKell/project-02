"""Shift report and CSV exports."""
import csv
import io
import uuid
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, Query
from fastapi.responses import Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_user, user_house_scope
from app.core.config import get_settings
from app.core.exceptions import NotFoundError
from app.db.session import get_db
from app.models.alarms import ActivityLog, OperationalEvent
from app.models.assets import BoilerHouse
from app.models.skud import AccessEvent
from app.schemas.dashboard import ShiftReportOut
from app.services.context import Principal, utcnow
from app.services.houses import assert_house_access
from app.services.reports import build_shift_report, csv_str, shift_report_csv

router = APIRouter(tags=["reports"])


def _tz(requested: str | None, houses: list[BoilerHouse]) -> str:
    if requested:
        return requested
    if houses:
        return houses[0].timezone
    return get_settings().SHIFT_TIMEZONE


async def _scope(principal, house_ids, db, house_id):
    if house_id is not None:
        await assert_house_access(db, principal, house_id)
        return [house_id]
    return house_ids


@router.get("/reports/shift", response_model=ShiftReportOut, summary="Сменный отчёт за текущую смену (08:00–20:00 / 20:00–08:00)")
async def shift_report(tz: str | None = Query(default=None, description="Часовой пояс объекта (IANA)"), house_id: uuid.UUID | None = None, principal: Principal = Depends(get_user), house_ids: list[uuid.UUID] = Depends(user_house_scope), db: AsyncSession = Depends(get_db)):
    scope = await _scope(principal, house_ids, db, house_id)
    houses = [h for h in [await db.get(BoilerHouse, hid) for hid in scope] if h is not None]
    return await build_shift_report(db, principal=principal, house_ids=scope, now=utcnow(), shift_tz=_tz(tz, houses))


@router.get("/reports/shift/export", summary="Экспорт сменного отчёта в CSV")
async def shift_report_export(tz: str | None = None, house_id: uuid.UUID | None = None, principal: Principal = Depends(get_user), house_ids: list[uuid.UUID] = Depends(user_house_scope), db: AsyncSession = Depends(get_db)):
    scope = await _scope(principal, house_ids, db, house_id)
    houses = [h for h in [await db.get(BoilerHouse, hid) for hid in scope] if h is not None]
    rep = await build_shift_report(db, principal=principal, house_ids=scope, now=utcnow(), shift_tz=_tz(tz, houses))
    return Response(content=shift_report_csv(rep), media_type="text/csv; charset=utf-8", headers={"Content-Disposition": 'attachment; filename="shift-report.csv"'})


@router.get("/reports/shift/pdf", summary="PDF отчёт (формирует фронтенд через печать; требуется вход)")
async def shift_report_pdf(house_id: uuid.UUID | None = None, principal: Principal = Depends(get_user), house_ids: list[uuid.UUID] = Depends(user_house_scope), db: AsyncSession = Depends(get_db)):
    # Same access rules as the other report endpoints: a user session and the house scope are required.
    scope = await _scope(principal, house_ids, db, house_id)
    return {"detail": "PDF формируется в браузере через печать текущего документа (window.print).", "houses": [str(x) for x in scope]}


@router.get("/alarms/export", summary="Экспорт журнала аварий и квитирования в CSV (жизненный цикл, повторы, обзвон)")
async def export_alarms(
    house_id: uuid.UUID | None = None, level: str | None = None, state: str | None = None,
    date_from: datetime | None = None, date_to: datetime | None = None,
    principal: Principal = Depends(get_user), house_ids: list[uuid.UUID] = Depends(user_house_scope), db: AsyncSession = Depends(get_db),
):
    """CSV of alarms with acknowledgment, recovery, repeat state and the call journal summary.

    Filters are the same as GET /api/v1/alarms (house_id/level/state/date_from/date_to); the scope is limited to
    the user's accessible houses. The export is audited (alarm.export) with the filter set and row count."""
    import json as _json

    from app.models.alarms import Alarm
    from app.models.notifications import AlarmCall

    scope = await _scope(principal, house_ids, db, house_id)
    if not scope:
        return Response(content=csv_str([["ЖУРНАЛ АВАРИЙ И КВИТИРОВАНИЯ"], ["Нет доступных объектов"]]), media_type="text/csv; charset=utf-8", headers={"Content-Disposition": 'attachment; filename="alarms.csv"'})
    stmt = select(Alarm).where(Alarm.house_id.in_(scope))
    if level in ("warn", "alarm"):
        stmt = stmt.where(Alarm.level == level)
    if state == "active":
        stmt = stmt.where(Alarm.is_active.is_(True))
    elif state == "cleared":
        stmt = stmt.where(Alarm.is_active.is_(False))
    elif state == "unacked":
        stmt = stmt.where(Alarm.acked_at.is_(None))
    elif state == "acked":
        stmt = stmt.where(Alarm.acked_at.is_not(None))
    if date_from:
        stmt = stmt.where(Alarm.raised_at >= date_from)
    if date_to:
        stmt = stmt.where(Alarm.raised_at < date_to)
    limit = get_settings().MAX_EXPORT_ROWS
    rows = list((await db.execute(stmt.order_by(Alarm.raised_at.desc(), Alarm.id).limit(limit + 1))).scalars().all())
    truncated = len(rows) > limit
    rows = rows[:limit]
    names: dict[uuid.UUID, str] = {}
    call_by_alarm: dict[uuid.UUID, AlarmCall] = {}
    alarm_ids = [a.id for a in rows]
    if alarm_ids:
        for ac in (await db.execute(select(AlarmCall).where(AlarmCall.alarm_id.in_(alarm_ids)))).scalars().all():
            call_by_alarm[ac.alarm_id] = ac
    def _iso(v):
        if v is None:
            return ""
        return v.isoformat().replace("+00:00", "Z")
    out: list[list] = [["ЖУРНАЛ АВАРИЙ, ПРЕДУПРЕЖДЕНИЙ И КВИТИРОВАНИЯ"]]
    out.append(["ID", "Объект", "Параметр", "Уровень", "Значение", "Порог", "Сообщение", "Поднято (UTC)", "Квитировано (UTC)", "Кем", "Восстановлено (UTC)", "Причина восстановления", "Активна", "Повторов", "Следующий повтор (UTC)", "Остановка повторов", "Причина остановки", "Обзвон: состояние", "Обзвон: кругов/попыток", "Обзвон: ошибка/ответ", "Снимок"])
    for a in rows:
        if a.house_id not in names:
            h = await db.get(BoilerHouse, a.house_id)
            names[a.house_id] = h.name if h else str(a.house_id)
        ac = call_by_alarm.get(a.id)
        out.append([
            str(a.id), names[a.house_id], a.parameter_code, a.level, "" if a.value is None else a.value, "" if a.threshold is None else a.threshold, a.message,
            _iso(a.raised_at), _iso(a.acked_at), a.acked_by_name or "", _iso(a.recovered_at), a.recovery_cause or "", "да" if a.is_active else "нет",
            int(a.repeat_count or 0), _iso(a.next_repeat_at), _iso(a.repeat_stopped_at), a.repeat_stop_reason or "",
            (ac.state if ac else ""), (f"{ac.escalation_level + 1}/{ac.attempts}" if ac else ""), (ac.answered_by or (ac.close_reason or "") if ac else ""),
            ("есть" if a.snapshot_id else ("нет: " + a.snapshot_error if a.snapshot_error else "нет")),
        ])
    if truncated:
        out.append(["Список усечён по лимиту MAX_EXPORT_ROWS — примените фильтры по дате/объекту"])
    from app.services.audit import write_audit
    from app.services.context import client_info

    await write_audit(
        db, action="alarm.export", entity_type="alarm", entity_id="csv", house_id=house_id,
        after={"filters": {"house_id": str(house_id) if house_id else None, "level": level, "state": state, "date_from": date_from.isoformat() if date_from else None, "date_to": date_to.isoformat() if date_to else None}, "rows": len(rows), "truncated": truncated},
        actor=principal, info=None,
    )
    await db.commit()
    return Response(content=csv_str(out), media_type="text/csv; charset=utf-8", headers={"Content-Disposition": 'attachment; filename="alarms.csv"', "Cache-Control": "no-store"})


@router.get("/alarms/{alarm_id}/card", summary="Аварийная карточка: жизненный цикл, повторы, обзвон, события и действия")
async def alarm_card(alarm_id: uuid.UUID, principal: Principal = Depends(get_user), db: AsyncSession = Depends(get_db)):
    """Аварийная карточка (incident card) for a single alarm: parameter and threshold, timeline of
    operational events, call journal, repeat state, snapshot availability, related activity notes."""
    from app.models.alarms import Alarm, OperationalEvent
    from app.models.notifications import AlarmCall

    alarm = await db.get(Alarm, alarm_id)
    if alarm is None:
        raise NotFoundError("Авария не найдена")
    await assert_house_access(db, principal, alarm.house_id)
    house = await db.get(BoilerHouse, alarm.house_id)
    from app.models.telemetry import HouseParameter

    param = await db.get(HouseParameter, alarm.parameter_id)
    ac = (await db.execute(select(AlarmCall).where(AlarmCall.alarm_id == alarm.id).limit(1))).scalar_one_or_none()
    events = list((await db.execute(select(OperationalEvent).where(OperationalEvent.house_id == alarm.house_id, OperationalEvent.parameter_id == alarm.parameter_id, OperationalEvent.created_at >= alarm.raised_at - timedelta(seconds=30)).order_by(OperationalEvent.created_at.asc()).limit(100))).scalars().all())
    actions = list((await db.execute(select(ActivityLog).where(ActivityLog.house_id == alarm.house_id, ActivityLog.created_at >= alarm.raised_at - timedelta(seconds=5), ActivityLog.created_at <= (alarm.recovered_at or datetime.now(timezone.utc)) + timedelta(hours=1), ActivityLog.type.in_(["alarm", "ack", "note"])).order_by(ActivityLog.created_at.asc()).limit(50))).scalars().all())
    def _iso(v):
        return v.isoformat().replace("+00:00", "Z") if v else None
    return {
        "id": alarm.id, "house_id": alarm.house_id, "house_code": house.code if house else None, "house_name": house.name if house else None,
        "parameter_code": alarm.parameter_code, "parameter_name": param.name if param else None, "unit": param.unit if param else None,
        "level": alarm.level, "value": alarm.value, "threshold": alarm.threshold, "message": alarm.message,
        "raised_at": alarm.raised_at, "acked_at": alarm.acked_at, "acked_by": alarm.acked_by, "acked_by_name": alarm.acked_by_name,
        "recovered_at": alarm.recovered_at, "recovery_cause": alarm.recovery_cause, "is_active": alarm.is_active,
        "repeat_count": int(alarm.repeat_count or 0), "last_repeat_at": alarm.last_repeat_at, "next_repeat_at": alarm.next_repeat_at,
        "repeat_stopped_at": alarm.repeat_stopped_at, "repeat_stop_reason": alarm.repeat_stop_reason,
        "has_snapshot": bool(alarm.snapshot_id), "snapshot_error": alarm.snapshot_error,
        "call": ({"state": ac.state, "escalation_level": ac.escalation_level, "attempts": ac.attempts, "answered_by": ac.answered_by, "answered_at": ac.answered_at, "next_attempt_at": ac.next_attempt_at, "close_reason": ac.close_reason, "started_at": ac.started_at} if ac else None),
        "events": [{"id": str(e.id), "kind": e.kind, "severity": e.severity, "title": e.title, "message": e.message, "created_at": e.created_at} for e in events],
        "actions": [{"id": str(a.id), "created_at": a.created_at, "type": a.type, "actor_name": a.actor_name, "actor_role": a.actor_role, "text": a.text} for a in actions],
        "timeline": _alarm_timeline(alarm, events, actions, ac),
    }


def _alarm_timeline(alarm, events, actions, ac) -> list[dict]:
    """Chronological timeline of an alarm: raise, ack, recovery, calls, events and notes."""
    from datetime import timezone as _tz

    def _iso(v):
        return v.isoformat().replace("+00:00", "Z") if v else None

    items: list[dict] = [{"ts": _iso(alarm.raised_at), "kind": "raised", "text": f"{alarm.message or alarm.parameter_code} — поднята авария ({alarm.level})", "actor": None}]
    for e in events:
        if e.kind in ("warn", "alarm"):
            items.append({"ts": _iso(e.created_at), "kind": e.kind, "text": e.message or e.title, "actor": None})
    if ac is not None:
        items.append({"ts": _iso(ac.started_at), "kind": "call_started", "text": f"Обзвон специалистов: круг {ac.escalation_level + 1}, попыток: {ac.attempts}", "actor": None})
        if ac.answered_at:
            items.append({"ts": _iso(ac.answered_at), "kind": "call_answered", "text": f"Ответил: {ac.answered_by or 'специалист'}", "actor": ac.answered_by})
        for e in events:
            if e.kind in ("ok", "ack"):
                items.append({"ts": _iso(e.created_at), "kind": e.kind, "text": e.message or e.title, "actor": None})
    else:
        for e in events:
            if e.kind in ("ok", "ack"):
                items.append({"ts": _iso(e.created_at), "kind": e.kind, "text": e.message or e.title, "actor": None})
    if alarm.acked_at:
        items.append({"ts": _iso(alarm.acked_at), "kind": "ack", "text": f"Квитировано: {alarm.acked_by_name or 'пользователь'}", "actor": alarm.acked_by_name})
    if alarm.recovered_at:
        items.append({"ts": _iso(alarm.recovered_at), "kind": "recovered", "text": f"Параметр вернулся в норму ({alarm.recovery_cause or 'recovered'})", "actor": None})
    for a in actions:
        if a.type == "note":
            items.append({"ts": _iso(a.created_at), "kind": "note", "text": a.text, "actor": a.actor_name})
    items.sort(key=lambda x: x["ts"] or "")
    return items


@router.get("/events/export", summary="Экспорт журнала событий в CSV")
async def export_events(house_id: uuid.UUID | None = None, principal: Principal = Depends(get_user), house_ids: list[uuid.UUID] = Depends(user_house_scope), db: AsyncSession = Depends(get_db)):
    scope = await _scope(principal, house_ids, db, house_id)
    if not scope:
        return Response(content="\ufeffОбъект;Время (UTC);Уровень;Сообщение\r\n", media_type="text/csv; charset=utf-8", headers={"Content-Disposition": 'attachment; filename="events.csv"'})
    rows = list((await db.execute(select(OperationalEvent).where(OperationalEvent.house_id.in_(scope)).order_by(OperationalEvent.created_at.desc()).limit(get_settings().MAX_EXPORT_ROWS))).scalars().all())
    out: list[list] = [["Объект", "Время (UTC)", "Уровень", "Сообщение"]]
    names: dict[uuid.UUID, str] = {}
    for e in rows:
        if e.house_id not in names:
            h = await db.get(BoilerHouse, e.house_id)
            names[e.house_id] = h.name if h else str(e.house_id)
        out.append([names[e.house_id], e.created_at.isoformat() if e.created_at else "", e.severity, e.message])
    return Response(content=csv_str(out), media_type="text/csv; charset=utf-8", headers={"Content-Disposition": 'attachment; filename="events.csv"'})


@router.get("/skud/export", summary="Экспорт событий СКУД в CSV")
async def export_skud(house_id: uuid.UUID | None = None, principal: Principal = Depends(get_user), house_ids: list[uuid.UUID] = Depends(user_house_scope), db: AsyncSession = Depends(get_db)):
    scope = await _scope(principal, house_ids, db, house_id)
    if not scope:
        return Response(content="\ufeffОбъект;Время (UTC);Направление;Результат;Метод\r\n", media_type="text/csv; charset=utf-8", headers={"Content-Disposition": 'attachment; filename="skud-events.csv"'})
    rows = list((await db.execute(select(AccessEvent).where(AccessEvent.house_id.in_(scope)).order_by(AccessEvent.event_ts.desc()).limit(get_settings().MAX_EXPORT_ROWS))).scalars().all())
    out: list[list] = [["Объект", "Время (UTC)", "Направление", "Результат", "Метод", "Аномалия"]]
    names: dict[uuid.UUID, str] = {}
    for e in rows:
        if e.house_id not in names:
            h = await db.get(BoilerHouse, e.house_id)
            names[e.house_id] = h.name if h else str(e.house_id)
        out.append([names[e.house_id], e.event_ts.isoformat() if e.event_ts else "", e.direction, e.result, e.method, "да" if e.is_anomaly else "нет"])
    return Response(content=csv_str(out), media_type="text/csv; charset=utf-8", headers={"Content-Disposition": 'attachment; filename="skud-events.csv"'})
