"""Dashboard energy summary and CSV export."""
import csv
import io
import uuid

from fastapi import APIRouter, Depends, Query
from fastapi.responses import Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_user, user_house_scope
from app.db.session import get_db
from app.schemas.dashboard import EnergySummaryOut
from app.services.context import Principal, utcnow
from app.services.energy import energy_summary
from app.services.houses import assert_house_access

router = APIRouter(prefix="/energy", tags=["energy"])


@router.get("/summary", response_model=EnergySummaryOut, summary="Энергоэффективность и электропотребление по доступным объектам")
async def energy(principal: Principal = Depends(get_user), house_ids: list[uuid.UUID] = Depends(user_house_scope), db: AsyncSession = Depends(get_db)):
    return await energy_summary(db, house_ids, now=utcnow())


@router.get("/export", summary="Экспорт энергоэффективности в CSV")
async def export_energy(house_id: uuid.UUID | None = None, principal: Principal = Depends(get_user), house_ids: list[uuid.UUID] = Depends(user_house_scope), db: AsyncSession = Depends(get_db)):
    if house_id is not None:
        await assert_house_access(db, principal, house_id)
        scope = [house_id]
    else:
        scope = house_ids
    data = await energy_summary(db, scope, now=utcnow())
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";", lineterminator="\r\n")
    w.writerow(["Объект", "Q, Гкал/ч", "Газ (оценка), м³/ч", "Уд. расход, м³/Гкал", "КПД, %", "Подпитка, %", "План, Гкал", "Факт, Гкал", "Вып., %", "Расход газа по счётчику, м³/ч", "Расход газа за минуту, м³/мин", "Прогноз газа за сутки, м³", "Газ накоплено за сутки, м³", "Электропотребление, кВт", "Электроэнергия за смену, кВт·ч", "Питание", "ГТУ, кВт", "Статус ГТУ", "Выработка ГТУ, кВт", "Отпуск в сеть, кВт", "Источник"])
    for e in data["houses"]:
        t = e["turbine"]
        w.writerow([e["name"], e["thermal_power_gcalh"], e["gas_m3h"], e["specific_gas"], e["efficiency_pct"], e["makeup_pct"], e["plan_gcal"], e["fact_gcal"], e["plan_pct"],
                    (e["gas_flow_m3h"] if e["gas_metered"] else ""), e["gas_flow_m3_min"], e["gas_flow_m3_day_forecast"], e["gas_flow_m3_day"],
                    e["electric_power_kw"], e["electric_kwh_shift"], e["power_source"], (t["power_kw"] if t else ""), (("работа" if t["state"] == "on" else "резерв") if t else ""), (t["generation_kw"] if t else ""), (t["surplus_kw"] if t else ""), e["source"]])
        w.writerow(["  " + ", ".join(f"{u['name']} — {u['power_kw']} кВт" for u in e["units"])])
    w.writerow(["Среднее / итого", "", "", data["avg_specific_gas"], "", "", "", "", data["plan_pct"], data["total_gas_flow_m3h"], data["total_gas_flow_m3_min"], data["total_gas_flow_m3_day_forecast"], data["total_gas_m3_day"], data["total_electric_kw"], data["total_electric_kwh"]])
    return Response(content="\ufeff" + buf.getvalue(), media_type="text/csv; charset=utf-8", headers={"Content-Disposition": 'attachment; filename="energy.csv"'})
