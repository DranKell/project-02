"""Shift report and CSV exports."""
import csv
import io
import uuid

from fastapi import APIRouter, Depends, Query
from fastapi.responses import Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_user, user_house_scope
from app.core.config import get_settings
from app.db.session import get_db
from app.models.alarms import OperationalEvent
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
