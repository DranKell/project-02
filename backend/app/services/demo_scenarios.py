"""Demo alarm scenarios for staff training (server mode, DEMO_MODE=true only).

A scenario injects a realistic out-of-range value into a *simulated* parameter of an accessible boiler house
and immediately ingests it as a telemetry sample: the regular pipeline (state classification -> Alarm ->
OperationalEvent -> outbox notification.requested -> e-mail/call deliveries) runs exactly as for real telemetry.
The reset returns the parameter to its base value and ingests it again: the alarm recovers (alarm.cleared).

Safety rules:
- available only with DEMO_MODE=true (403 DEMO_MODE_DISABLED otherwise);
- only simulated parameters: simulator_mode == "simulated", or (in a demo/simulator run: DEMO_MODE or
  SIMULATOR_ENABLED) parameters not marked as real PLC (simulator_mode != "real_plc"). Real PLC telemetry is never touched;
- the house must be accessible to the principal;
- the action is audited (demo_scenario.start / demo_scenario.reset) and logged in the activity journal.
"""
from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import config as app_config
from app.models.assets import BoilerHouse
from app.models.telemetry import HouseParameter, TelemetryCurrent
from app.services.context import normalize_dt, utcnow

# Scenario catalog: value is chosen between the alarm threshold and the physical limit of the parameter.
SCENARIOS: list[dict] = [
    {
        "id": "gas_pressure_low", "title": "Падение давления газа", "param": "gas_pressure", "direction": "low",
        "description": "Давление газа падает ниже аварийного порога — сработка АЗС (автоматики безопасности).",
    },
    {
        "id": "supply_temp_high", "title": "Перегрев подающей линии", "param": "supply_temp", "direction": "high",
        "description": "Температура подачи превышает аварийный предел — угроза гидравлического удара.",
    },
    {
        "id": "water_level_low", "title": "Низкий уровень воды в котле", "param": "water_level", "direction": "low",
        "description": "Уровень воды в котле опускается ниже аварийного предела — защита по уровню.",
    },
    {
        "id": "boiler_pressure_high", "title": "Повышение давления в котле", "param": "boiler_pressure", "direction": "high",
        "description": "Давление в котле растёт выше аварийного порога — защитный клапан / останов горелки.",
    },
    {
        "id": "draft_low", "title": "Потеря разрежения в топке", "param": "draft", "direction": "high",
        "description": "Разрежение в топке падает (значение приближается к нулю) — угроза загазованности.",
    },
    {
        "id": "return_temp_low", "title": "Низкая температура обратки", "param": "return_temp", "direction": "low",
        "description": "Температура обратки ниже аварийного порога — риск коррозии и разбалансировки сети.",
    },
    {
        "id": "flow_low", "title": "Падение расхода воды", "param": "flow", "direction": "low",
        "description": "Расход сетевой воды падает ниже аварийного порога — осушение / перегрев котла.",
    },
    {
        "id": "flue_temp_high", "title": "Перегрев уходящих газов", "param": "flue_temp", "direction": "high",
        "description": "Температура уходящих газов выше аварийного предела — загрязнение поверхностей нагрева.",
    },
]
SCENARIO_MAP: dict[str, dict] = {s["id"]: s for s in SCENARIOS}
# How long the simulator keeps the scenario value before fading it back to the base drift (seconds).
SCENARIO_HOLD_SECONDS = 1800


class DemoScenarioError(Exception):
    def __init__(self, status_code: int, code: str, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


def demo_mode_enabled() -> bool:
    """Read the live setting (tests may change the Settings object attribute without clearing the cache)."""
    return bool(getattr(app_config.settings, "DEMO_MODE", False))


def scenario_value(p: HouseParameter, direction: str) -> float | None:
    """A value strictly beyond the alarm threshold (but inside the physical range when it is defined)."""
    if direction == "low":
        thr = p.alarm_low
        if thr is None:
            return None
        if p.min_value is not None and p.min_value < thr:
            return round((thr + p.min_value) / 2, 4)
        return round(thr - 0.05 * max(abs(thr), 1.0), 4)
    thr = p.alarm_high
    if thr is None:
        return None
    if p.max_value is not None and p.max_value > thr:
        return round((thr + p.max_value) / 2, 4)
    return round(thr + 0.05 * max(abs(thr), 1.0), 4)


def _fmt(v: float | None) -> str:
    if v is None:
        return "—"
    return f"{v:.2f}".rstrip("0").rstrip(".")


def simulated_parameters_enabled() -> bool:
    """Training scenarios are meant for the demo stand (DEMO_MODE=true) or when the simulator is switched on
    (SIMULATOR_ENABLED=true, e.g. start.bat --demo). In a normal equipment run (both flags false) only parameters
    explicitly marked simulator_mode="simulated" would be offered — none by default."""
    s = app_config.settings
    return bool(getattr(s, "DEMO_MODE", False) or getattr(s, "SIMULATOR_ENABLED", False))


def _scenario_out(s: dict, p: HouseParameter | None = None, house_id: uuid.UUID | None = None) -> dict:
    out = {"id": s["id"], "title": s["title"], "param": s["param"], "direction": s["direction"], "description": s["description"]}
    if p is not None:
        thr = p.alarm_low if s["direction"] == "low" else p.alarm_high
        out.update({
            "parameter_name": p.name, "unit": p.unit, "target_value": scenario_value(p, s["direction"]),
            "threshold": thr, "base_value": p.base_value, "alarm_low": p.alarm_low, "alarm_high": p.alarm_high,
            "warn_low": p.warn_low, "warn_high": p.warn_high,
        })
        if house_id is not None:
            out["house_id"] = house_id
    return out


def _is_scenario_parameter(p: HouseParameter) -> bool:
    # Explicitly simulated parameters are always allowed; in a demo/simulator run the demo parameters (not real PLC)
    # may be switched to the simulator for training.
    return (p.simulator_mode or "") == "simulated" or (simulated_parameters_enabled() and (p.simulator_mode or "real") != "real_plc")


async def _simulated_params(db: AsyncSession, house_ids: list[uuid.UUID]) -> dict[str, HouseParameter]:
    if not house_ids:
        return {}
    rows = list((await db.execute(
        select(HouseParameter).where(HouseParameter.house_id.in_(house_ids), HouseParameter.simulator_mode != "real_plc")
    )).scalars().all())
    return {p.code: p for p in rows if _is_scenario_parameter(p)}


def _house_scenarios(params: dict[str, HouseParameter], house_id: uuid.UUID) -> list[dict]:
    out: list[dict] = []
    for s in SCENARIOS:
        p = params.get(s["param"])
        if p is None:
            continue
        if scenario_value(p, s["direction"]) is None:
            continue
        out.append(_scenario_out(s, p, house_id))
    return out


async def catalog(db: AsyncSession, house_ids: list[uuid.UUID], house_id: uuid.UUID | None = None) -> dict:
    """Scenarios available for the accessible houses (and per-house parameter details)."""
    enabled = demo_mode_enabled()
    if not enabled:
        return {"enabled": False, "scenarios": [], "houses": [], "note": "Демо-режим выключен (DEMO_MODE=false): сценарии демо-аварий недоступны."}
    houses = [h for h in [await db.get(BoilerHouse, hid) for hid in house_ids] if h is not None and not h.is_deleted]
    if house_id is not None:
        houses = [h for h in houses if h.id == house_id]
    houses.sort(key=lambda h: h.code)
    out_houses = []
    common: dict[str, dict] = {}
    for h in houses:
        params = await _simulated_params(db, [h.id])
        scs = _house_scenarios(params, h.id)
        for item in scs:
            common.setdefault(item["id"], {k: v for k, v in item.items() if k in ("id", "title", "param", "direction", "description")})
        out_houses.append({
            "house_id": h.id, "house_code": h.code, "house_name": h.name, "house_short": h.short_name or h.name,
            "scenarios": scs,
        })
    scenarios = [common[s["id"]] for s in SCENARIOS if s["id"] in common]
    return {"enabled": True, "scenarios": scenarios, "houses": out_houses}


async def _ensure_demo_mode() -> None:
    if not demo_mode_enabled():
        raise DemoScenarioError(403, "DEMO_MODE_DISABLED", "Демо-сценарии доступны только при DEMO_MODE=true")


async def start_scenario(
    db: AsyncSession, *, scenario_id: str, house_id: uuid.UUID | None, now: datetime | None = None,
) -> dict:
    """Inject the scenario value into the simulated parameter and ingest it right away."""
    from app.services.telemetry import ingest_samples

    await _ensure_demo_mode()
    sc = SCENARIO_MAP.get(scenario_id)
    if sc is None:
        raise DemoScenarioError(404, "SCENARIO_NOT_FOUND", "Сценарий не найден")
    if house_id is None:
        raise DemoScenarioError(422, "VALIDATION_ERROR", "Укажите объект (house_id)")
    house = await db.get(BoilerHouse, house_id)
    if house is None or house.is_deleted:
        raise DemoScenarioError(404, "NOT_FOUND", "Объект не найден")
    p = (await db.execute(select(HouseParameter).where(HouseParameter.house_id == house_id, HouseParameter.code == sc["param"]))).scalar_one_or_none()
    if p is None:
        raise DemoScenarioError(404, "SCENARIO_UNAVAILABLE", "У объекта нет параметра для этого сценария")
    if not _is_scenario_parameter(p):
        raise DemoScenarioError(409, "SCENARIO_REAL_PARAMETER", "Параметр получает данные с реального ПЛК: демо-сценарий недоступен")
    target = scenario_value(p, sc["direction"])
    if target is None:
        raise DemoScenarioError(409, "SCENARIO_UNAVAILABLE", "У параметра не заданы аварийные пороги")
    # A scenario only sets a simulated value for the demo stand: keep the parameter in simulator mode (if the admin
    # left the default "real") and pin the value for a while, so that the simulator's periodic ticks do not revert
    # the training alarm to the base drift before staff acknowledge it (the reset button or the hold expiry reverts it).
    p.simulator_mode = "simulated"
    await db.commit()
    now = normalize_dt(now or utcnow())
    from app.integrations.telemetry.simulator import simulator

    simulator.inject(str(house_id), p.code, "alarm_low" if sc["direction"] == "low" else "alarm_high", now, duration=SCENARIO_HOLD_SECONDS)
    # The sample is accepted for the house of the parameter (the batch contains only this parameter's tag).
    res = await ingest_samples(
        db,
        samples=[{"source_tag": p.source_tag, "value": target, "quality": "good", "source_ts": now, "source": "simulator"}],
        source_code="simulator",
        bound_house_ids={house_id},
        now=now,
    )
    if not res.get("accepted"):
        raise DemoScenarioError(409, "SCENARIO_UNCHANGED", "Значение не принято телеметрией")
    fresh_p = (await db.execute(select(HouseParameter).where(HouseParameter.id == p.id))).scalar_one_or_none() or p
    cur = (await db.execute(select(TelemetryCurrent).where(TelemetryCurrent.parameter_id == p.id))).scalar_one_or_none()
    return {
        "scenario": _scenario_out(sc, fresh_p),
        "house_id": house_id, "house_code": house.code, "house_name": house.name,
        "parameter_code": p.code, "value": target, "base_value": fresh_p.base_value, "unit": fresh_p.unit,
        "state": cur.state if cur is not None else None,
        "accepted": res.get("accepted", 0), "rejected": res.get("rejected", 0),
        "demo": True,
    }


async def reset_scenario(
    db: AsyncSession, *, scenario_id: str, house_id: uuid.UUID | None, now: datetime | None = None,
) -> dict:
    """Return the simulated parameter to its base value and ingest it: the alarm recovers."""
    from app.services.telemetry import ingest_samples

    await _ensure_demo_mode()
    sc = SCENARIO_MAP.get(scenario_id)
    if sc is None:
        raise DemoScenarioError(404, "SCENARIO_NOT_FOUND", "Сценарий не найден")
    if house_id is None:
        raise DemoScenarioError(422, "VALIDATION_ERROR", "Укажите объект (house_id)")
    house = await db.get(BoilerHouse, house_id)
    if house is None or house.is_deleted:
        raise DemoScenarioError(404, "NOT_FOUND", "Объект не найден")
    p = (await db.execute(select(HouseParameter).where(HouseParameter.house_id == house_id, HouseParameter.code == sc["param"]))).scalar_one_or_none()
    if p is None:
        raise DemoScenarioError(404, "SCENARIO_UNAVAILABLE", "У объекта нет параметра для этого сценария")
    if not _is_scenario_parameter(p):
        raise DemoScenarioError(409, "SCENARIO_REAL_PARAMETER", "Параметр получает данные с реального ПЛК: демо-сценарий недоступен")
    p.simulator_mode = "simulated"
    await db.commit()
    now = normalize_dt(now or utcnow())
    from app.integrations.telemetry.simulator import simulator

    # No hold entry after the reset: the simulator returns to its normal base drift (alarm cannot re-raise from it).
    simulator.clear(str(house_id), p.code)
    res = await ingest_samples(
        db,
        samples=[{"source_tag": p.source_tag, "value": float(p.base_value), "quality": "good", "source_ts": now, "source": "simulator"}],
        source_code="simulator",
        bound_house_ids={house_id},
        now=now,
    )
    cur = (await db.execute(select(TelemetryCurrent).where(TelemetryCurrent.parameter_id == p.id))).scalar_one_or_none()
    return {
        "scenario": _scenario_out(sc, p),
        "house_id": house_id, "house_code": house.code, "house_name": house.name,
        "parameter_code": p.code, "value": float(p.base_value), "base_value": float(p.base_value), "unit": p.unit,
        "state": cur.state if cur is not None else None,
        "accepted": res.get("accepted", 0), "rejected": res.get("rejected", 0),
        "demo": True,
    }
