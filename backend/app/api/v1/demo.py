"""Demo alarm scenarios API (staff training in server mode; DEMO_MODE=true and simulated parameters only)."""
import uuid

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_user, user_house_scope
from app.core.exceptions import AppError
from app.core.permissions import Permission, role_has
from app.db.session import get_db
from app.models.assets import BoilerHouse
from app.services import demo_scenarios as svc
from app.services.audit import add_activity, write_audit
from app.services.context import Principal, client_info
from app.services.houses import assert_house_access

router = APIRouter(prefix="/demo", tags=["demo"])


class ScenarioRunIn(BaseModel):
    scenario_id: str = Field(min_length=1, max_length=64)
    house_id: uuid.UUID


OPERATOR_ROLES = ("DISPATCHER", "SUPERVISOR")


def _require_demo_operator(principal: Principal) -> None:
    if principal.role not in OPERATOR_ROLES:
        raise AppError("Сценарии демо-аварий доступны диспетчеру и начальнику смены", status_code=403, code="FORBIDDEN")
    if not svc.demo_mode_enabled():
        # Checked before house access so that a training-mode refusal does not reveal house existence.
        raise AppError("Демо-сценарии доступны только при DEMO_MODE=true", status_code=403, code="DEMO_MODE_DISABLED")


@router.get("/scenarios", summary="Доступные сценарии демо-аварий (DEMO_MODE=true, симулированные параметры)")
async def list_demo_scenarios(house_id: uuid.UUID | None = None, principal: Principal = Depends(get_user), house_ids: list[uuid.UUID] = Depends(user_house_scope), db: AsyncSession = Depends(get_db)):
    if house_id is not None:
        await assert_house_access(db, principal, house_id)
    data = await svc.catalog(db, house_ids, house_id=house_id)
    data["can_run"] = role_has(principal.role, Permission.ACK_ALARMS) and principal.role in OPERATOR_ROLES
    return data


@router.post("/scenarios/start", status_code=201, summary="Запустить сценарий демо-аварии (только DEMO_MODE=true)")
async def start_demo_scenario(payload: ScenarioRunIn, request: Request, principal: Principal = Depends(get_user), db: AsyncSession = Depends(get_db)):
    _require_demo_operator(principal)
    await assert_house_access(db, principal, payload.house_id)
    try:
        res = await svc.start_scenario(db, scenario_id=payload.scenario_id, house_id=payload.house_id)
    except svc.DemoScenarioError as exc:
        raise AppError(exc.message, status_code=exc.status_code, code=exc.code)
    house = await db.get(BoilerHouse, payload.house_id)
    label = house.name if house is not None else str(payload.house_id)
    add_activity(
        db,
        text=f"Демо-сценарий «{res['scenario']['title']}»: {res['scenario'].get('parameter_name') or res['parameter_code']} → {res['value']} {res['unit'] or ''} (учебная тревога)".strip(),
        type="control", house_id=payload.house_id, actor=principal,
    )
    await write_audit(
        db, action="demo_scenario.start", entity_type="house_parameter", entity_id=f"{payload.house_id}:{res['parameter_code']}",
        house_id=payload.house_id,
        after={"scenario_id": payload.scenario_id, "param": res["parameter_code"], "value": res["value"], "base_value": res["base_value"], "house": label, "demo": True},
        actor=principal, info=client_info(request),
    )
    await db.commit()
    res["activity"] = f"Запущен демо-сценарий «{res['scenario']['title']}»"
    return res


@router.post("/scenarios/reset", summary="Вернуть параметр демо-сценария к базовому значению (восстановление аварии)")
async def reset_demo_scenario(payload: ScenarioRunIn, request: Request, principal: Principal = Depends(get_user), db: AsyncSession = Depends(get_db)):
    _require_demo_operator(principal)
    await assert_house_access(db, principal, payload.house_id)
    try:
        res = await svc.reset_scenario(db, scenario_id=payload.scenario_id, house_id=payload.house_id)
    except svc.DemoScenarioError as exc:
        raise AppError(exc.message, status_code=exc.status_code, code=exc.code)
    add_activity(
        db,
        text=f"Демо-сценарий «{res['scenario']['title']}» сброшен: {res['scenario'].get('parameter_name') or res['parameter_code']} → {res['value']} {res['unit'] or ''} (норма)".strip(),
        type="control", house_id=payload.house_id, actor=principal,
    )
    await write_audit(
        db, action="demo_scenario.reset", entity_type="house_parameter", entity_id=f"{payload.house_id}:{res['parameter_code']}",
        house_id=payload.house_id,
        after={"scenario_id": payload.scenario_id, "param": res["parameter_code"], "value": res["value"], "house": res.get("house_name"), "demo": True},
        actor=principal, info=client_info(request),
    )
    await db.commit()
    res["activity"] = f"Демо-сценарий «{res['scenario']['title']}» сброшен"
    return res
