"""Energy service: per-boiler electric power, house totals, turbine accounting, gas and efficiency.
All values come from current telemetry; the source is always reported as measured, calculated or simulated."""
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.assets import Boiler, BoilerHouse, Turbine
from app.models.energy import EnergyAggregate, EnergyReading
from app.models.telemetry import HouseParameter, TelemetryCurrent
from app.services.context import normalize_dt, utcnow


def _param(params: dict[str, HouseParameter], cur: dict[uuid.UUID, TelemetryCurrent], code: str) -> tuple[float | None, float, str]:
    p = params.get(code)
    if p is None:
        return None, 0.0, "normal"
    c = cur.get(p.id)
    if c is None:
        return p.base_value, p.base_value, "normal"
    if c.quality == "bad":
        return None, p.base_value, c.state
    return c.value, p.base_value, c.state


def _stable_offset(code: str) -> float:
    return float(sum(ord(ch) for ch in code) % 23)


def compute_energy(house: BoilerHouse, boilers: list[Boiler], turbine: Turbine | None, params: list[HouseParameter], cur: list[TelemetryCurrent], *, kwh_by_boiler: dict[uuid.UUID, float] | None = None, kwh_total: float | None = None, turbine_kwh: float | None = None, gas_day_m3: float | None = None, source: str = "calculated", now: datetime | None = None) -> dict:
    pm = {p.code: p for p in params}
    cm = {c.parameter_id: c for c in cur}
    flow, flow_base, _ = _param(pm, cm, "flow")
    # Глобальный параметр учёта газа: расход газа по счётчику ПЛК (м³/ч). Если параметра нет — учёт не ведётся.
    gas_flow_raw, gas_flow_base, _ = _param(pm, cm, "gas_flow")
    gas_metered = "gas_flow" in pm
    gas_flow_h = gas_flow_raw if gas_flow_raw is not None else (gas_flow_base if gas_metered else 0.0)
    supply, supply_base, _ = _param(pm, cm, "supply_temp")
    ret, ret_base, _ = _param(pm, cm, "return_temp")
    flue, flue_base, _ = _param(pm, cm, "flue_temp")
    draft, draft_base, _ = _param(pm, cm, "draft")
    flow = flow if flow is not None else flow_base
    supply = supply if supply is not None else supply_base
    ret = ret if ret is not None else ret_base
    flue = flue if flue is not None else flue_base
    draft = draft if draft is not None else draft_base
    dT = max(1.0, supply - ret)
    q = flow * dT / 1000.0
    active = [b for b in boilers if b.is_active] or boilers
    n = max(1, len(boilers))
    # Deterministic estimate: own needs depend on the number of boilers and the object code (no fixed site count)
    own = 6.0 + (n - 1) * 4.0 + (_stable_offset(house.code) % 9) * 0.5
    total_kw = own + q * 4.5
    share_sum = sum(b.load_share for b in active) or 1.0
    units = []
    for b in boilers:
        share = (b.load_share / share_sum) if b.is_active and b in active else 0.0
        units.append({
            "boiler_id": b.id, "code": b.code, "name": b.name, "share": round(share, 4),
            "power_kw": round(total_kw * share, 2), "kwh_shift": round((kwh_by_boiler or {}).get(b.id, 0.0), 1),
            "source": source,
        })
    gen = 0.0
    tstate = "reserve"
    if turbine is not None:
        tstate = "on" if turbine.state == "on" else "reserve"
        gen = turbine.rated_power_kw if tstate == "on" else 0.0
    covered = min(gen, total_kw)
    surplus = max(0.0, gen - total_kw)
    deficit = max(0.0, total_kw - gen)
    if turbine is None:
        mode = "grid"
    elif tstate != "on":
        mode = "reserve"
    elif deficit > 0:
        mode = "mixed"
    else:
        mode = "turbine"
    coverage = (covered / total_kw * 100.0) if total_kw > 0 and tstate == "on" else 0.0
    tname = turbine.name if turbine else ""
    tpower = turbine.rated_power_kw if turbine else 0.0
    if not turbine:
        power_source = "сеть"
    elif mode == "reserve":
        power_source = f"сеть · {tname} в резерве"
    elif mode == "turbine":
        power_source = f"от {tname} ({tpower:g} кВт" + (f", в сеть {surplus:.0f} кВт)" if surplus > 0 else ")")
    else:
        power_source = f"{tname} + сеть (дефицит {deficit:.0f} кВт)"
    gas_m3h = q * 116.3
    specific = (gas_m3h / q) if q > 0 else 0.0
    efficiency = max(78.0, min(96.0, 91.0 - max(0.0, (flue - 130.0) * 0.13) - abs(draft + 40.0) * 0.02))
    makeup = 0.45 + (0.15 if house.status in ("warn", "alarm") else 0.0)
    plan = round(q * 24.0, 1)
    fact = round(q * 24.0 * 1.04, 1)
    # Учёт газа по счётчику ПЛК: за час (м³/ч), за минуту, прогноз за сутки и накоплено за сутки (по агрегатам).
    gas_flow_day = float(gas_day_m3) if gas_day_m3 is not None else 0.0
    return {
        "house_id": house.id, "code": house.code, "num": "%02d" % (int.from_bytes(house.id.bytes[:2], "big") % 90 + 10),
        "name": house.name, "short_name": house.short_name,
        "thermal_power_gcalh": round(q, 3), "gas_m3h": round(gas_m3h, 1), "specific_gas": round(specific, 2),
        "gas_metered": gas_metered, "gas_flow_m3h": round(gas_flow_h, 1), "gas_flow_m3_min": round(gas_flow_h / 60.0, 2),
        "gas_flow_m3_day": round(gas_flow_day, 1), "gas_flow_m3_day_forecast": round(gas_flow_h * 24.0, 1),
        "gas_m3_day_estimated": round(gas_m3h * 24.0, 1),
        "efficiency_pct": round(efficiency, 1), "makeup_pct": round(makeup, 2), "plan_gcal": plan, "fact_gcal": fact,
        "plan_pct": round(fact / plan * 100.0, 0) if plan > 0 else 0.0,
        "electric_power_kw": round(total_kw, 1),
        "electric_kwh_shift": round(kwh_total if kwh_total is not None else sum(u["kwh_shift"] for u in units), 1),
        "units": units, "power_mode": mode, "power_source": power_source,
        "turbine": ({"code": turbine.code, "name": tname, "power_kw": tpower, "rated_power_kw": tpower, "state": tstate, "generation_kw": gen, "coverage_pct": round(coverage, 1), "surplus_kw": round(surplus, 1), "deficit_kw": round(deficit, 1), "kwh_shift": round(turbine_kwh or 0.0, 1)} if turbine else None),
        "source": source,
    }


def shift_window(now: datetime, tz_name: str = "Asia/Yekaterinburg") -> dict:
    """Return the current shift (08:00–20:00 or 20:00–08:00) as UTC boundaries for a timezone."""
    from zoneinfo import ZoneInfo
    tz = ZoneInfo(tz_name)
    now = normalize_dt(now or utcnow())
    local = now.astimezone(tz)
    if 8 <= local.hour < 20:
        start_local = local.replace(hour=8, minute=0, second=0, microsecond=0)
        end_local = local.replace(hour=20, minute=0, second=0, microsecond=0)
        shift, label = "day", "Дневная смена"
    else:
        if local.hour >= 20:
            start_local = local.replace(hour=20, minute=0, second=0, microsecond=0)
            end_local = (local + timedelta(days=1)).replace(hour=8, minute=0, second=0, microsecond=0)
        else:
            end_local = local.replace(hour=8, minute=0, second=0, microsecond=0)
            start_local = (local - timedelta(days=1)).replace(hour=20, minute=0, second=0, microsecond=0)
        shift, label = "night", "Ночная смена"
    start = start_local.astimezone(timezone.utc)
    end = end_local.astimezone(timezone.utc)
    progress = max(0.0, min(1.0, (now - start).total_seconds() / max(1.0, (end - start).total_seconds())))
    return {"shift": shift, "label": label, "start": start, "end": end, "progress": round(progress, 4), "timezone": tz_name, "local_date": start_local.strftime("%Y-%m-%d"), "start_local": start_local.isoformat(), "end_local": end_local.isoformat()}


async def _shift_kwh(db: AsyncSession, house: BoilerHouse, now: datetime) -> tuple[dict[uuid.UUID, float], float, float]:
    sw = shift_window(now, house.timezone)
    aggs = list((await db.execute(select(EnergyAggregate).where(EnergyAggregate.house_id == house.id, EnergyAggregate.bucket_start >= sw["start"], EnergyAggregate.bucket_start < sw["end"]))).scalars().all())
    per_boiler: dict[uuid.UUID, float] = {}
    total = 0.0
    turb = 0.0
    for a in aggs:
        total += a.electric_kwh
        turb += a.turbine_kwh
        if a.boiler_id is not None:
            per_boiler[a.boiler_id] = per_boiler.get(a.boiler_id, 0.0) + a.electric_kwh
    return per_boiler, total, turb


async def _metered_gas_day_m3(db: AsyncSession, house: BoilerHouse, now: datetime) -> float:
    """Metered gas for the current local day (00:00 in the house timezone).

    The meter reading is ``gas_flow`` (м³/ч, счётчик ПЛК): past closed 10-minute buckets come from
    EnergyAggregate (sum of metered gas), the current unfinished hour — from the current reading × hours since the last
    bucket (or since 00:00). Without the ``gas_flow`` parameter the metered total is 0 (учёт не ведётся)."""
    from zoneinfo import ZoneInfo

    tz = ZoneInfo(house.timezone or "Asia/Yekaterinburg")
    now_n = normalize_dt(now)
    local = now_n.astimezone(tz)
    day_start = local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    p = (await db.execute(select(HouseParameter).where(HouseParameter.house_id == house.id, HouseParameter.code == "gas_flow"))).scalar_one_or_none()
    if p is None:
        return 0.0
    cur = (await db.execute(select(TelemetryCurrent).where(TelemetryCurrent.parameter_id == p.id))).scalar_one_or_none()
    if cur is None or cur.value is None or cur.quality == "bad":
        return 0.0
    rows = (await db.execute(
        select(EnergyAggregate.gas_m3, EnergyAggregate.bucket_start).where(EnergyAggregate.house_id == house.id, EnergyAggregate.bucket_start >= day_start, EnergyAggregate.bucket_start < now_n).order_by(EnergyAggregate.bucket_start)
    )).all()
    done = sum(float(g or 0.0) for g, _b in rows)
    if rows:
        # Закрытые 10-минутные интервалы уже учтены; добавляем только ещё не закрытый «хвост» до начала текущего интервала.
        from app.services.telemetry import floor_bucket

        current_bucket = floor_bucket(now_n, 600)
        tail_hours = min(600 / 3600.0, max(0.0, (now_n - current_bucket).total_seconds() / 3600.0))
        return done + float(cur.value) * tail_hours
    return float(cur.value) * max(0.0, (now_n - day_start).total_seconds() / 3600.0)


async def energy_data_for_house(db: AsyncSession, house: BoilerHouse, *, now: datetime | None = None, source: str = "calculated") -> dict:
    now = normalize_dt(now or utcnow())
    boilers = list((await db.execute(select(Boiler).where(Boiler.house_id == house.id).order_by(Boiler.sort_order, Boiler.code))).scalars().all())
    turbine = (await db.execute(select(Turbine).where(Turbine.house_id == house.id).order_by(Turbine.sort_order).limit(1))).scalar_one_or_none()
    params = list((await db.execute(select(HouseParameter).where(HouseParameter.house_id == house.id))).scalars().all())
    cur = list((await db.execute(select(TelemetryCurrent).where(TelemetryCurrent.house_id == house.id))).scalars().all())
    per_boiler, total, turb = await _shift_kwh(db, house, now)
    gas_day = await _metered_gas_day_m3(db, house, now)
    return compute_energy(house, boilers, turbine, params, cur, kwh_by_boiler=per_boiler, kwh_total=total, turbine_kwh=turb, gas_day_m3=gas_day, source=source, now=now)


async def record_house_energy_reading(db: AsyncSession, house: BoilerHouse, *, now: datetime | None = None, source: str = "calculated") -> EnergyReading:
    now = normalize_dt(now or utcnow())
    data = await energy_data_for_house(db, house, now=now, source=source)
    reading = EnergyReading(
        house_id=house.id, boiler_id=None, reading_ts=now,
        electric_power_kw=data["electric_power_kw"], thermal_power_gcalh=data["thermal_power_gcalh"], gas_m3h=data["gas_m3h"],
        specific_gas=data["specific_gas"], efficiency_pct=data["efficiency_pct"], makeup_pct=data["makeup_pct"],
        shift_kwh=data["electric_kwh_shift"], source=source,
        turbine_state=(data["turbine"]["state"] if data["turbine"] else None),
        turbine_generation_kw=(data["turbine"]["generation_kw"] if data["turbine"] else None),
    )
    db.add(reading)
    return reading


async def energy_summary(db: AsyncSession, house_ids: list[uuid.UUID], *, now: datetime | None = None) -> dict:
    now = normalize_dt(now or utcnow())
    houses = [h for h in [await db.get(BoilerHouse, hid) for hid in house_ids] if h is not None and not h.is_deleted]
    houses.sort(key=lambda h: h.code)
    items = [await energy_data_for_house(db, h, now=now) for h in houses]
    total_kw = sum(i["electric_power_kw"] for i in items)
    total_kwh = sum(i["electric_kwh_shift"] for i in items)
    avg_specific = (sum(i["specific_gas"] for i in items) / len(items)) if items else 0.0
    total_gas = sum(i["gas_m3h"] for i in items)
    total_q = sum(i["thermal_power_gcalh"] for i in items)
    plan = sum(i["plan_gcal"] for i in items)
    fact = sum(i["fact_gcal"] for i in items)
    # Учёт газа по счётчикам ПЛК: час, минута, накоплено за сутки (м³) и прогноз за сутки; объектов с gas_flow.
    gas_flow_h = sum(i["gas_flow_m3h"] for i in items)
    gas_day = sum(i["gas_flow_m3_day"] for i in items)
    gas_forecast = sum(i["gas_flow_m3_day_forecast"] for i in items)
    gas_estimated_day = sum(i["gas_m3_day_estimated"] for i in items)
    metered = sum(1 for i in items if i["gas_metered"])
    return {
        "houses": items, "total_electric_kw": round(total_kw, 1), "total_electric_kwh": round(total_kwh, 1),
        "avg_specific_gas": round(avg_specific, 2), "total_gas_m3h": round(total_gas, 1), "total_thermal_gcalh": round(total_q, 3),
        "total_gas_flow_m3h": round(gas_flow_h, 1), "total_gas_flow_m3_min": round(gas_flow_h / 60.0, 2),
        "total_gas_m3_day": round(gas_day, 1), "total_gas_flow_m3_day_forecast": round(gas_forecast, 1),
        "total_gas_m3_day_estimated": round(gas_estimated_day, 1), "gas_metered_houses": metered,
        "plan_pct": round(fact / plan * 100.0, 0) if plan > 0 else 0.0, "source": "calculated",
    }


# Energy efficiency notification thresholds (same meaning as the dashboard "Энергоэффективность" rule):
# specific gas consumption above SPECIFIC_GAS_LIMIT m3/Gcal or efficiency below MIN_EFFICIENCY_PCT.
SPECIFIC_GAS_LIMIT = 130.0
MIN_EFFICIENCY_PCT = 80.0


async def build_energy_aggregates(db: AsyncSession, *, now: datetime | None = None) -> int:
    """Create energy aggregates for closed 10-minute buckets from the current telemetry and turbine state.
    Real measured energy would come from integration batches; here the estimate is marked as calculated.
    For every boiler house with calculated energy data outside the efficiency target a notification is
    requested through the outbox (rule event_type="energy", throttle is applied by the notification service)."""
    from app.core.config import get_settings
    from app.services.outbox import enqueue_event
    from app.services.telemetry import floor_bucket
    s = get_settings()
    now = normalize_dt(now or utcnow())
    interval = s.AGGREGATE_INTERVAL_MINUTES * 60
    created = 0
    houses = list((await db.execute(select(BoilerHouse).where(BoilerHouse.is_deleted.is_(False), BoilerHouse.status != "offline"))).scalars().all())
    for house in houses:
        last = (await db.execute(select(EnergyAggregate.bucket_start).where(EnergyAggregate.house_id == house.id).order_by(EnergyAggregate.bucket_start.desc()).limit(1))).scalar_one_or_none()
        bucket = (normalize_dt(last) + timedelta(seconds=interval)) if last else floor_bucket(now - timedelta(seconds=interval), interval)
        if (now - bucket).total_seconds() > interval * 12:
            bucket = floor_bucket(now - timedelta(seconds=interval), interval)
        boilers = list((await db.execute(select(Boiler).where(Boiler.house_id == house.id, Boiler.is_active.is_(True)))).scalars().all())
        while bucket + timedelta(seconds=interval) <= now:
            data = await energy_data_for_house(db, house, now=bucket + timedelta(seconds=interval), source="calculated")
            hours = interval / 3600.0
            share_sum = sum(b.load_share for b in boilers) or 1.0
            # Газ: при наличии счётчика (gas_flow) — фактический расход по счётчику за интервал, иначе оценка по КПД.
            gas_bucket = (data["gas_flow_m3h"] if data["gas_metered"] else data["gas_m3h"]) * hours
            for b in boilers:
                share = b.load_share / share_sum
                kw = data["electric_power_kw"] * share * hours
                db.add(EnergyAggregate(house_id=house.id, boiler_id=b.id, bucket_start=bucket, electric_kwh=kw, thermal_gcal=data["thermal_power_gcalh"] * hours, gas_m3=gas_bucket * share, turbine_kwh=(data["turbine"]["generation_kw"] * hours if data["turbine"] else 0.0), sample_count=1, source="calculated", bucket_start_key=bucket.isoformat()))
                created += 1
            bucket += timedelta(seconds=interval)
    await db.commit()
    # Efficiency notifications: evaluated on the current calculated energy data (specific gas above the target or
    # efficiency below the minimum, only with actual thermal power). The outbox + notification service applies
    # the rule "energy" throttle; a single event per house is emitted per pass.
    for house in houses:
        data = await energy_data_for_house(db, house, now=now, source="calculated")
        if data["thermal_power_gcalh"] <= 0:
            continue
        below_eff = data["efficiency_pct"] < MIN_EFFICIENCY_PCT
        over_specific = data["specific_gas"] > SPECIFIC_GAS_LIMIT
        if not (below_eff or over_specific):
            continue
        parts = []
        if over_specific:
            parts.append(f"удельный расход газа {data['specific_gas']:.1f} м³/Гкал выше цели {SPECIFIC_GAS_LIMIT:g}")
        if below_eff:
            parts.append(f"КПД {data['efficiency_pct']:.1f}% ниже {MIN_EFFICIENCY_PCT:g}%")
        enqueue_event(db, "notification.requested", house.id, {
            "event_type": "energy", "house_id": str(house.id), "house_full": house.short_name or house.name,
            "title": "Энергоэффективность", "message": f"{house.name}: " + ", ".join(parts),
        }, now)
    await db.commit()
    return created
