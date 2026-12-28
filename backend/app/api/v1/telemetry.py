"""Dashboard telemetry and parameter endpoints plus the archive CSV export."""
import csv
import io
import uuid
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, Query
from fastapi.responses import Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_user
from app.core.config import get_settings
from app.core.exceptions import ValidationError
from app.db.session import get_db
from app.models.assets import BoilerHouse
from app.models.telemetry import HouseParameter, TelemetryAggregate, TelemetryCurrent
from app.schemas.dashboard import ParameterCurrentOut, TelemetrySeriesOut
from app.services.context import Principal, normalize_dt, utcnow
from app.services.houses import assert_house_access
from app.services.houses_view import _iso, telemetry_series
from app.services.telemetry import is_stale

router = APIRouter(tags=["telemetry"])


@router.get("/houses/{house_id}/parameters/current", response_model=list[ParameterCurrentOut], summary="Текущие значения параметров котельной")
async def current_parameters(house_id: uuid.UUID, principal: Principal = Depends(get_user), db: AsyncSession = Depends(get_db)):
    await assert_house_access(db, principal, house_id)
    now = utcnow()
    params = list((await db.execute(select(HouseParameter).where(HouseParameter.house_id == house_id).order_by(HouseParameter.sort_order, HouseParameter.code))).scalars().all())
    cur = {c.parameter_id: c for c in (await db.execute(select(TelemetryCurrent).where(TelemetryCurrent.house_id == house_id))).scalars().all()}
    out = []
    for p in params:
        c = cur.get(p.id)
        stale = is_stale(c.source_ts if c else None, now)
        out.append({
            "id": p.id, "code": p.code, "name": p.name, "unit": p.unit, "decimals": p.decimals,
            "value": c.value if c and c.quality != "bad" else None, "quality": c.quality if c else None, "stale": stale,
            "state": c.state if c else "normal", "state_since": None, "source": c.source if c else None,
            "source_ts": c.source_ts if c else None, "received_at": c.received_at if c else None,
            "base_value": p.base_value, "min": p.min_value, "max": p.max_value, "warn_low": p.warn_low, "warn_high": p.warn_high,
            "alarm_low": p.alarm_low, "alarm_high": p.alarm_high, "boiler_id": p.boiler_id, "boiler_code": None,
            "source_tag": p.source_tag, "sort_order": p.sort_order, "history": [],
        })
    return out


def _validate_range(from_ts: datetime | None, to_ts: datetime | None) -> tuple[datetime, datetime]:
    now = utcnow()
    to_ts = normalize_dt(to_ts) if to_ts else now
    from_ts = normalize_dt(from_ts) if from_ts else to_ts - timedelta(hours=1)
    if from_ts >= to_ts:
        raise ValidationError("from должно быть раньше to")
    if (to_ts - from_ts) > timedelta(days=7):
        raise ValidationError("Диапазон запроса не должен превышать 7 суток")
    return from_ts, to_ts


@router.get("/houses/{house_id}/telemetry", response_model=list[TelemetrySeriesOut], summary="Архив телеметрии: сырые значения или интервальные агрегаты")
async def get_telemetry(house_id: uuid.UUID, parameter: str | None = None, parameter_id: uuid.UUID | None = None, from_ts: datetime | None = Query(default=None, alias="from"), to_ts: datetime | None = Query(default=None, alias="to"), interval: int | None = Query(default=None, description="Интервал агрегатов в секундах (минимум 60)"), principal: Principal = Depends(get_user), db: AsyncSession = Depends(get_db)):
    await assert_house_access(db, principal, house_id)
    f, t = _validate_range(from_ts, to_ts)
    if interval is not None and interval < 60:
        raise ValidationError("Интервал агрегирования должен быть не менее 60 секунд")
    return await telemetry_series(db, house_id, parameter_code=parameter, parameter_id=parameter_id, from_ts=f, to_ts=t, interval_seconds=interval)


@router.get("/houses/{house_id}/telemetry/export", summary="Экспорт архива телеметрии в CSV")
async def export_telemetry(house_id: uuid.UUID, parameter: str | None = None, from_ts: datetime | None = Query(default=None, alias="from"), to_ts: datetime | None = Query(default=None, alias="to"), interval: int | None = None, principal: Principal = Depends(get_user), db: AsyncSession = Depends(get_db)):
    s = get_settings()
    await assert_house_access(db, principal, house_id)
    f, t = _validate_range(from_ts, to_ts)
    series = await telemetry_series(db, house_id, parameter_code=parameter, parameter_id=None, from_ts=f, to_ts=t, interval_seconds=interval)
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";", lineterminator="\r\n")
    w.writerow(["Параметр", "Код", "Ед.", "Время (UTC)", "Значение"])
    rows = 0
    for sr in series:
        for pt in sr["points"]:
            if rows >= s.MAX_EXPORT_ROWS:
                break
            w.writerow([sr["name"], sr["code"], sr["unit"], pt["ts"], pt.get("value") if pt.get("value") is not None else ""])
            rows += 1
    return Response(content="\ufeff" + buf.getvalue(), media_type="text/csv; charset=utf-8", headers={"Content-Disposition": f'attachment; filename="telemetry-{house_id}.csv"'})
