"""Admin: shift and duty schedule (CRUD, current on-duty lookup)."""
import uuid
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_admin
from app.core.exceptions import NotFoundError
from app.db.session import get_db
from app.models.accounts import User
from app.models.assets import BoilerHouse
from app.models.schedule import ScheduleEntry
from app.schemas.admin import ScheduleEntryCreate, ScheduleEntryUpdate
from app.schemas.common import Page
from app.services import schedule as sched
from app.services.context import Principal, client_info, utcnow

router = APIRouter(prefix="/admin/schedule", tags=["admin-schedule"])


async def _entry_out(db: AsyncSession, entry: ScheduleEntry) -> dict:
    tz = sched.schedule_tz()[0]
    user = await db.get(User, entry.user_id)
    house = await db.get(BoilerHouse, entry.house_id) if entry.house_id else None
    return sched.entry_out(entry, user=user, house=house, now=utcnow(), tz=tz)


@router.get("/now", summary="Кто сейчас на смене и дежурстве")
async def get_schedule_now(house_id: uuid.UUID | None = None, admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    return await sched.schedule_now(db, now=utcnow(), house_id=house_id)


@router.get("", response_model=Page[dict], summary="График смен и дежурств")
async def list_schedule(
    date_from: datetime | None = None,
    date_to: datetime | None = None,
    house_id: uuid.UUID | None = None,
    user_id: uuid.UUID | None = None,
    kind: str | None = None,
    active_now: bool = False,
    page: int = Query(1, ge=1),
    page_size: int = Query(100, ge=1, le=300),
    admin: Principal = Depends(get_admin),
    db: AsyncSession = Depends(get_db),
):
    tz, _tz_name = sched.schedule_tz()
    now = utcnow()
    stmt = select(ScheduleEntry)
    if date_from is not None:
        stmt = stmt.where(ScheduleEntry.ends_at >= sched.parse_input_dt(date_from, tz))
    if date_to is not None:
        stmt = stmt.where(ScheduleEntry.starts_at <= sched.parse_input_dt(date_to, tz))
    if house_id is not None:
        stmt = stmt.where(or_(ScheduleEntry.house_id == house_id, ScheduleEntry.house_id.is_(None)))
    if user_id is not None:
        stmt = stmt.where(ScheduleEntry.user_id == user_id)
    if kind:
        if kind not in sched.KINDS:
            from app.core.exceptions import ValidationError

            raise ValidationError("Тип записи должен быть shift или duty")
        stmt = stmt.where(ScheduleEntry.kind == kind)
    if active_now:
        stmt = stmt.where(ScheduleEntry.starts_at <= now, ScheduleEntry.ends_at > now)
    total = int((await db.execute(select(func.count()).select_from(stmt.subquery()))).scalar_one())
    rows = list((await db.execute(stmt.order_by(ScheduleEntry.starts_at.desc(), ScheduleEntry.id).offset((page - 1) * page_size).limit(page_size))).scalars().all())
    user_ids = {e.user_id for e in rows}
    house_ids = {e.house_id for e in rows if e.house_id is not None}
    users = {u.id: u for u in (await db.execute(select(User).where(User.id.in_(user_ids)))).scalars().all()} if user_ids else {}
    houses = {h.id: h for h in (await db.execute(select(BoilerHouse).where(BoilerHouse.id.in_(house_ids)))).scalars().all()} if house_ids else {}
    items = [sched.entry_out(e, user=users.get(e.user_id), house=houses.get(e.house_id), now=now, tz=tz) for e in rows]
    return {"items": items, "total": total, "page": page, "page_size": page_size}


@router.post("", status_code=201, summary="Добавить смену или дежурство")
async def create_schedule_entry(payload: ScheduleEntryCreate, request: Request, admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    entry = await sched.create_entry(db, payload.model_dump(), actor=admin, info=client_info(request))
    await db.commit()
    return await _entry_out(db, entry)


@router.get("/{entry_id}", summary="Запись графика")
async def get_schedule_entry(entry_id: uuid.UUID, admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    entry = await db.get(ScheduleEntry, entry_id)
    if entry is None:
        raise NotFoundError("Запись графика не найдена")
    return await _entry_out(db, entry)


@router.patch("/{entry_id}", summary="Изменить смену или дежурство")
async def update_schedule_entry(entry_id: uuid.UUID, payload: ScheduleEntryUpdate, request: Request, admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    entry = await db.get(ScheduleEntry, entry_id)
    if entry is None:
        raise NotFoundError("Запись графика не найдена")
    await sched.update_entry(db, entry, payload.model_dump(exclude_unset=True), actor=admin, info=client_info(request))
    await db.commit()
    db.expire_all()
    entry = await db.get(ScheduleEntry, entry_id)
    return await _entry_out(db, entry)


@router.delete("/{entry_id}", summary="Удалить смену или дежурство")
async def delete_schedule_entry(entry_id: uuid.UUID, request: Request, admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    entry = await db.get(ScheduleEntry, entry_id)
    if entry is None:
        raise NotFoundError("Запись графика не найдена")
    await sched.delete_entry(db, entry, actor=admin, info=client_info(request))
    await db.commit()
    return {"ok": True}
