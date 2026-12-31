"""Shift acceptance and handover (приём/передача смены) and the handover shift report."""
import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_user, user_house_scope
from app.db.session import get_db
from app.services import shifts as svc
from app.services.context import Principal, client_info, utcnow
from app.services.houses import assert_house_access

router = APIRouter(prefix="/shifts", tags=["shifts"])


class ShiftChecklistItem(BaseModel):
    id: str = Field(max_length=32)
    checked: bool = False
    comment: str | None = Field(default=None, max_length=500)


class ShiftRecordCreate(BaseModel):
    kind: str = Field(pattern="^(accept|handover)$")
    house_id: uuid.UUID | None = None
    comment: str | None = Field(default=None, max_length=2000)
    checklist: list[ShiftChecklistItem] = Field(default_factory=list, max_length=32)
    notes: list[str] = Field(default_factory=list, max_length=50)
    received_by_name: str | None = Field(default=None, max_length=255)
    received_by_id: uuid.UUID | None = None
    timezone: str | None = Field(default=None, max_length=64)
    force: bool = False


async def _scope(principal: Principal, house_ids: list[uuid.UUID], db: AsyncSession, house_id: uuid.UUID | None) -> list[uuid.UUID]:
    if house_id is not None:
        await assert_house_access(db, principal, house_id)
        return [house_id]
    return house_ids


@router.get("/current", summary="Текущая смена: приём, передача, чек-листы, активные аварии и заметки")
async def current_shift(house_id: uuid.UUID | None = None, tz: str | None = Query(default=None, max_length=64), principal: Principal = Depends(get_user), house_ids: list[uuid.UUID] = Depends(user_house_scope), db: AsyncSession = Depends(get_db)):
    scope = await _scope(principal, house_ids, db, house_id)
    data = await svc.current_shift(db, house_id=house_id, house_ids=scope, now=utcnow(), tz=tz)
    # A user who cannot accept/handover (OBSERVER) sees the state but not the action flags.
    can = principal.role in ("DISPATCHER", "SUPERVISOR")
    data["can_accept"] = bool(can and data["accept"] is None)
    data["can_handover"] = bool(can and data["handover"] is None)
    data["role"] = principal.role
    data["user"] = principal.full_name or principal.login
    return data


@router.post("", status_code=201, summary="Принять или передать смену (accept | handover) → запись, для handover — отчёт")
async def create_shift_record(payload: ShiftRecordCreate, request: Request, principal: Principal = Depends(get_user), house_ids: list[uuid.UUID] = Depends(user_house_scope), db: AsyncSession = Depends(get_db)):
    body = payload.model_dump()
    rec = await svc.create_record(db, principal=principal, house_ids=house_ids, payload=body, info=client_info(request))
    await db.commit()
    await db.refresh(rec)
    out = svc.record_out(rec)
    if rec.kind == "handover":
        out["report"] = await svc.handover_report(db, rec)
    return out


@router.get("", summary="Журнал смен: приёмы и передачи")
async def list_shift_records(
    house_id: uuid.UUID | None = None, kind: str | None = None, date_from: datetime | None = None, date_to: datetime | None = None,
    page: int = Query(1, ge=1), page_size: int = Query(50, ge=1, le=200),
    principal: Principal = Depends(get_user), house_ids: list[uuid.UUID] = Depends(user_house_scope), db: AsyncSession = Depends(get_db),
):
    scope = await _scope(principal, house_ids, db, house_id)
    items, total = await svc.list_records(db, principal=principal, house_ids=scope, house_id=house_id, kind=kind, date_from=date_from, date_to=date_to, page=page, page_size=page_size)
    return {"items": items, "total": total, "page": page, "page_size": page_size}


@router.get("/{record_id}", summary="Запись приёма/передачи смены")
async def get_shift_record(record_id: uuid.UUID, principal: Principal = Depends(get_user), house_ids: list[uuid.UUID] = Depends(user_house_scope), db: AsyncSession = Depends(get_db)):
    rec = await svc.get_record(db, record_id, principal=principal, house_ids=house_ids)
    out = svc.record_out(rec)
    if rec.kind == "handover":
        out["report"] = await svc.handover_report(db, rec)
    return out


@router.get("/{record_id}/report", summary="Отчёт о передаче смены (JSON)")
async def get_handover_report(record_id: uuid.UUID, principal: Principal = Depends(get_user), house_ids: list[uuid.UUID] = Depends(user_house_scope), db: AsyncSession = Depends(get_db)):
    rec = await svc.get_record(db, record_id, principal=principal, house_ids=house_ids)
    return await svc.handover_report(db, rec)


@router.get("/{record_id}/report/export", summary="Экспорт отчёта о передаче смены в CSV")
async def export_handover_report(record_id: uuid.UUID, principal: Principal = Depends(get_user), house_ids: list[uuid.UUID] = Depends(user_house_scope), db: AsyncSession = Depends(get_db)):
    rec = await svc.get_record(db, record_id, principal=principal, house_ids=house_ids)
    payload = await svc.handover_report(db, rec)
    return Response(content=svc.handover_report_csv(payload), media_type="text/csv; charset=utf-8", headers={"Content-Disposition": 'attachment; filename="shift-handover.csv"'})
