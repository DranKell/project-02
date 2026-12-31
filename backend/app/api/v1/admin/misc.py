"""Admin: people, cards, grants, parameter definitions, audit log, connection tests."""
import re
import uuid
from datetime import datetime

from fastapi import APIRouter, BackgroundTasks, Depends, Query, Request
from fastapi.responses import JSONResponse
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_admin
from app.core import security as sec
from app.core.config import get_settings
from app.core.exceptions import ConflictError, NotFoundError, ValidationError
from app.db.session import get_db
from app.integrations.cameras.capture import camera_connection
from app.integrations.cameras.gateway import adapter_for_camera
from app.integrations.skud.factory import adapter_for_controller
from app.models.accounts import AuditLog
from app.models.cameras import Camera
from app.models.notifications import NotificationRule
from app.models.skud import AccessCard, AccessController, AccessGrant, AccessPoint, Person
from app.models.telemetry import ParameterDefinition
from app.schemas.admin import AccessCardCreate, AccessGrantCreate, AuditRecordOut, ParameterDefinitionCreate, PersonCreate, PersonUpdate, TestConnectionResponse
from app.schemas.common import Page
from app.services.audit import list_audit, write_audit
from app.services.context import Principal, client_info, utcnow
from app.services.skud import controller_conn

router = APIRouter(prefix="/admin", tags=["admin-misc"])


# ---------------- People ----------------
@router.get("/people", response_model=Page[dict], summary="Список людей")
async def list_people(q: str | None = None, page: int = Query(1, ge=1), page_size: int = Query(50, ge=1, le=200), admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    stmt = select(Person)
    if q:
        stmt = stmt.where(func.lower(Person.full_name).like(f"%{q.lower()}%"))
    total = int((await db.execute(select(func.count()).select_from(stmt.subquery()))).scalar_one())
    rows = list((await db.execute(stmt.order_by(Person.full_name).offset((page - 1) * page_size).limit(page_size))).scalars().all())
    return {"items": [{"id": p.id, "full_name": p.full_name, "position": p.position, "organization": p.organization, "is_active": p.is_active} for p in rows], "total": total, "page": page, "page_size": page_size}


@router.post("/people", status_code=201, summary="Создать человека")
async def create_person(payload: PersonCreate, request: Request, admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    p = Person(full_name=payload.full_name, position=payload.position, organization=payload.organization, is_active=payload.is_active)
    db.add(p)
    await db.flush()
    await write_audit(db, action="person.create", entity_type="person", entity_id=p.id, after={"full_name": p.full_name}, actor=admin, info=client_info(request))
    await db.commit()
    return {"id": p.id, "full_name": p.full_name, "position": p.position, "organization": p.organization, "is_active": p.is_active}


@router.patch("/people/{person_id}", summary="Изменить человека")
async def update_person(person_id: uuid.UUID, payload: PersonUpdate, request: Request, admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    p = await db.get(Person, person_id)
    if p is None:
        raise NotFoundError("Человек не найден")
    before = {"full_name": p.full_name, "position": p.position, "organization": p.organization, "is_active": p.is_active}
    for k, v in payload.model_dump(exclude_unset=True).items():
        setattr(p, k, v)
    await db.flush()
    await write_audit(db, action="person.update", entity_type="person", entity_id=p.id, before=before, after={"full_name": p.full_name, "position": p.position, "organization": p.organization, "is_active": p.is_active}, actor=admin, info=client_info(request))
    await db.commit()
    return {"id": p.id, "full_name": p.full_name, "position": p.position, "organization": p.organization, "is_active": p.is_active}


@router.delete("/people/{person_id}", summary="Удалить человека")
async def delete_person(person_id: uuid.UUID, request: Request, admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    p = await db.get(Person, person_id)
    if p is None:
        raise NotFoundError("Человек не найден")
    await db.delete(p)
    await write_audit(db, action="person.delete", entity_type="person", entity_id=person_id, before={"full_name": p.full_name}, actor=admin, info=client_info(request))
    await db.commit()
    return {"ok": True}


# ---------------- Cards ----------------
def _card_out(c: AccessCard) -> dict:
    # Never return the card number or its hash, only the masked form
    return {"id": c.id, "person_id": c.person_id, "card_masked": c.card_masked, "is_active": c.is_active, "expires_at": c.expires_at}


@router.get("/access-cards", response_model=Page[dict], summary="Список карт доступа (номера замаскированы)")
async def list_cards(person_id: uuid.UUID | None = None, page: int = Query(1, ge=1), page_size: int = Query(50, ge=1, le=200), admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    stmt = select(AccessCard)
    if person_id:
        stmt = stmt.where(AccessCard.person_id == person_id)
    total = int((await db.execute(select(func.count()).select_from(stmt.subquery()))).scalar_one())
    rows = list((await db.execute(stmt.order_by(AccessCard.created_at.desc()).offset((page - 1) * page_size).limit(page_size))).scalars().all())
    return {"items": [_card_out(c) for c in rows], "total": total, "page": page, "page_size": page_size}


@router.post("/access-cards", status_code=201, summary="Выпустить карту доступа")
async def create_card(payload: AccessCardCreate, request: Request, admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    person = await db.get(Person, payload.person_id)
    if person is None:
        raise ValidationError("Человек не найден")
    if not re.fullmatch(r"[A-Za-z0-9\-]+", payload.card_number):
        raise ValidationError("Номер карты должен содержать только буквы, цифры и дефис")
    card_hash = sec.hash_refresh_token(payload.card_number.upper())
    dup = (await db.execute(select(AccessCard).where(AccessCard.card_hash == card_hash))).scalar_one_or_none()
    if dup is not None:
        raise ConflictError("Карта уже существует")
    masked = "****" + payload.card_number[-2:]
    c = AccessCard(person_id=payload.person_id, card_hash=card_hash, card_masked=masked, is_active=payload.is_active)
    db.add(c)
    await db.flush()
    await write_audit(db, action="access_card.create", entity_type="access_card", entity_id=c.id, after={"person_id": str(payload.person_id), "card_masked": masked}, actor=admin, info=client_info(request))
    await db.commit()
    return _card_out(c)


@router.delete("/access-cards/{card_id}", summary="Удалить карту")
async def delete_card(card_id: uuid.UUID, request: Request, admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    c = await db.get(AccessCard, card_id)
    if c is None:
        raise NotFoundError("Карта не найдена")
    await db.delete(c)
    await write_audit(db, action="access_card.delete", entity_type="access_card", entity_id=card_id, actor=admin, info=client_info(request))
    await db.commit()
    return {"ok": True}


# ---------------- Grants ----------------
def _grant_out(g: AccessGrant) -> dict:
    return {"id": g.id, "card_id": g.card_id, "access_point_id": g.access_point_id, "valid_from": g.valid_from, "valid_to": g.valid_to, "is_active": g.is_active}


@router.get("/access-grants", response_model=Page[dict], summary="Список разрешений доступа")
async def list_grants(card_id: uuid.UUID | None = None, access_point_id: uuid.UUID | None = None, page: int = Query(1, ge=1), page_size: int = Query(50, ge=1, le=200), admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    stmt = select(AccessGrant)
    if card_id:
        stmt = stmt.where(AccessGrant.card_id == card_id)
    if access_point_id:
        stmt = stmt.where(AccessGrant.access_point_id == access_point_id)
    total = int((await db.execute(select(func.count()).select_from(stmt.subquery()))).scalar_one())
    rows = list((await db.execute(stmt.order_by(AccessGrant.created_at.desc()).offset((page - 1) * page_size).limit(page_size))).scalars().all())
    return {"items": [_grant_out(g) for g in rows], "total": total, "page": page, "page_size": page_size}


@router.post("/access-grants", status_code=201, summary="Выдать разрешение доступа")
async def create_grant(payload: AccessGrantCreate, request: Request, admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    card = await db.get(AccessCard, payload.card_id)
    point = await db.get(AccessPoint, payload.access_point_id)
    if card is None or point is None:
        raise ValidationError("Карта или точка доступа не найдены")
    dup = (await db.execute(select(AccessGrant).where(AccessGrant.card_id == payload.card_id, AccessGrant.access_point_id == payload.access_point_id))).scalar_one_or_none()
    if dup is not None:
        raise ConflictError("Разрешение уже существует")
    g = AccessGrant(card_id=payload.card_id, access_point_id=payload.access_point_id, is_active=payload.is_active)
    db.add(g)
    await db.flush()
    await write_audit(db, action="access_grant.create", entity_type="access_grant", entity_id=g.id, house_id=point.house_id, after=_grant_out(g), actor=admin, info=client_info(request))
    await db.commit()
    return _grant_out(g)


@router.delete("/access-grants/{grant_id}", summary="Отозвать разрешение")
async def delete_grant(grant_id: uuid.UUID, request: Request, admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    g = await db.get(AccessGrant, grant_id)
    if g is None:
        raise NotFoundError("Разрешение не найдено")
    await db.delete(g)
    await write_audit(db, action="access_grant.delete", entity_type="access_grant", entity_id=grant_id, actor=admin, info=client_info(request))
    await db.commit()
    return {"ok": True}


# ---------------- Parameter definitions ----------------
@router.get("/parameter-definitions", response_model=Page[dict], summary="Справочник параметров")
async def list_defs(page: int = Query(1, ge=1), page_size: int = Query(100, ge=1, le=500), admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    stmt = select(ParameterDefinition)
    total = int((await db.execute(select(func.count()).select_from(stmt.subquery()))).scalar_one())
    rows = list((await db.execute(stmt.order_by(ParameterDefinition.code).offset((page - 1) * page_size).limit(page_size))).scalars().all())
    return {"items": [{"id": d.id, "code": d.code, "name": d.name, "unit": d.unit, "data_type": d.data_type, "default_decimals": d.default_decimals, "description": d.description} for d in rows], "total": total, "page": page, "page_size": page_size}


@router.post("/parameter-definitions", status_code=201, summary="Создать определение параметра")
async def create_def(payload: ParameterDefinitionCreate, request: Request, admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    dup = (await db.execute(select(ParameterDefinition).where(ParameterDefinition.code == payload.code))).scalar_one_or_none()
    if dup is not None:
        raise ConflictError("Определение с таким кодом уже существует")
    d = ParameterDefinition(code=payload.code, name=payload.name, unit=payload.unit, data_type=payload.data_type, default_decimals=payload.default_decimals, description=payload.description)
    db.add(d)
    await db.flush()
    await write_audit(db, action="parameter_definition.create", entity_type="parameter_definition", entity_id=d.id, after={"code": d.code, "name": d.name}, actor=admin, info=client_info(request))
    await db.commit()
    return {"id": d.id, "code": d.code, "name": d.name, "unit": d.unit, "data_type": d.data_type, "default_decimals": d.default_decimals, "description": d.description}


# ---------------- Notification rules ----------------
def _rule_out(r: NotificationRule) -> dict:
    return {"id": r.id, "code": r.code, "name": r.name, "event_type": r.event_type, "enabled": r.enabled, "channels": list(r.channels or []), "recipients": r.recipients, "template": r.template, "throttle_seconds": r.throttle_seconds, "updated_at": r.updated_at}


@router.get("/notification-rules", summary="Правила уведомлений (админ-панель)")
async def admin_list_rules(admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    rows = list((await db.execute(select(NotificationRule).order_by(NotificationRule.code))).scalars().all())
    return [_rule_out(r) for r in rows]


@router.patch("/notification-rules/{rule_id}", summary="Изменить правило уведомлений (админ-панель)")
async def admin_patch_rule(rule_id: uuid.UUID, payload: dict, request: Request, admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    from app.api.v1.dashboard import patch_rule_by_id

    rule = await patch_rule_by_id(db, rule_id, payload, actor=admin, info=client_info(request))
    await db.commit()
    return _rule_out(rule)


# ---------------- Alarm calls (sequential escalation journal) ----------------
@router.get("/alarm-calls", summary="Журнал обзвона по авариям (статус, попытки, кто ответил)")
async def admin_alarm_calls(state: str | None = None, limit: int = Query(100, ge=1, le=300), admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    from app.models.alarms import Alarm
    from app.models.notifications import AlarmCall

    stmt = select(AlarmCall).order_by(AlarmCall.started_at.desc()).limit(limit)
    if state:
        stmt = stmt.where(AlarmCall.state == state)
    rows = list((await db.execute(stmt)).scalars().all())
    items = []
    for r in rows:
        alarm = await db.get(Alarm, r.alarm_id)
        items.append({
            "id": r.id, "alarm_id": r.alarm_id, "house_id": r.house_id, "state": r.state, "escalation_level": r.escalation_level,
            "level_name": (get_settings().call_escalation_list[r.escalation_level] if r.escalation_level < len(get_settings().call_escalation_list) else f"ring-{r.escalation_level}"),
            "attempts": r.attempts, "started_at": r.started_at, "last_attempt_at": r.last_attempt_at, "next_attempt_at": r.next_attempt_at,
            "answered_by": r.answered_by, "answered_at": r.answered_at, "closed_at": r.closed_at, "close_reason": r.close_reason,
            "alarm_parameter": alarm.parameter_code if alarm else None, "alarm_message": alarm.message if alarm else None,
            "alarm_raised_at": alarm.raised_at if alarm else None, "alarm_active": alarm.is_active if alarm else None,
            "alarm_acked_at": alarm.acked_at if alarm else None,
            "repeat_count": int(alarm.repeat_count or 0) if alarm else 0, "last_repeat_at": alarm.last_repeat_at if alarm else None,
            "next_repeat_at": alarm.next_repeat_at if alarm else None,
            "repeat_stopped_at": alarm.repeat_stopped_at if alarm else None, "repeat_stop_reason": alarm.repeat_stop_reason if alarm else None,
        })
    return {"items": items, "total": len(items), "levels": get_settings().call_escalation_list}


# ---------------- Notification deliveries (admin view) ----------------
@router.get("/notification-deliveries", summary="Журнал доставок уведомлений (админ-панель)")
async def admin_notification_deliveries(limit: int = Query(100, ge=1, le=300), channel: str | None = None, admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    from app.services.notifications import list_deliveries, miko_pbx_public_status
    from app.services.quiet_hours import quiet_hours_public_status

    return {"items": await list_deliveries(db, house_ids=[], limit=limit, channel=channel, all_houses=True), "call_status": miko_pbx_public_status(), "quiet_hours": quiet_hours_public_status()}


@router.post("/notification-deliveries/test", status_code=202, summary="Тестовое уведомление (e-mail или звонок)")
async def admin_notification_delivery_test(background_tasks: BackgroundTasks, payload: dict, request: Request, admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    """Queue a real test delivery through the selected channel (email or miko_pbx) to check the adapter settings.

    The delivery is created synchronously (status pending), sent in a background task and then visible in the
    delivery log. Recipient: explicit payload['recipient']; for miko_pbx empty -> calls all active SPECIALIST phones."""
    from app.integrations.notifications.mikopbx import normalize_phone
    from app.models.notifications import NotificationDelivery
    from app.services.notifications import attempt_delivery, create_delivery, miko_pbx_public_status

    channel = str(payload.get("channel") or "email")
    if channel not in ("email", "miko_pbx"):
        raise ValidationError("Неверный канал: email или miko_pbx")
    recipient = str(payload.get("recipient") or "").strip()
    title = str(payload.get("title") or "Тестовое уведомление диспетчерской").strip()[:200]
    message = str(payload.get("message") or "Проверка канала уведомлений").strip()[:500]
    targets: list[str] = []
    if channel == "email":
        if not recipient or "@" not in recipient:
            raise ValidationError("Адрес e-mail указан неверно")
        targets = [recipient]
    else:
        norm = normalize_phone(recipient) if recipient else None
        if recipient and not norm:
            raise ValidationError("Неверный номер телефона для звонка")
        if norm:
            targets = [norm]
        else:
            from app.services.notifications import alarm_call_phones

            targets = await alarm_call_phones(db)
            if not targets:
                raise ValidationError("Нет специалистов с телефоном и флагом обзвона; укажите номер вручную")
    created: list[uuid.UUID] = []
    for tgt in targets:
        d = await create_delivery(db, rule=None, house_id=None, channel=channel, recipient=tgt, subject=title, body=message)
        if channel == "miko_pbx":
            from app.integrations.notifications.mikopbx import tts_phrase_text

            d.tts_text = tts_phrase_text(title=title, message=message)
        await db.flush()
        created.append(d.id)
    await write_audit(db, action="notification.test_send", entity_type="notification_delivery", entity_id=created[0] if created else None, after={"channel": channel, "count": len(created), "title": title}, actor=admin, info=client_info(request))
    await db.commit()

    async def _send(ids: list[uuid.UUID]) -> None:
        from app.db.session import get_sessionmaker

        async with get_sessionmaker()() as bg_db:
            for did in ids:
                d = await bg_db.get(NotificationDelivery, did)
                if d is None:
                    continue
                await attempt_delivery(bg_db, d)
            await bg_db.commit()

    background_tasks.add_task(_send, created)
    from app.services.quiet_hours import quiet_hours_public_status

    return JSONResponse(status_code=202, content={"queued": len(created), "channel": channel, "call_status": miko_pbx_public_status(), "quiet_hours": quiet_hours_public_status(), "delivery_ids": [str(x) for x in created]})


# ---------------- Connection tests ----------------
# Both probes run as FastAPI background tasks (after the response is sent) with a hard timeout, so a slow or
# unreachable gateway never blocks the admin panel. The response reports the current known state and the task id;
# the result is stored in the database (camera.state / last_check_error / last_seen_at, controller.connection_state /
# last_error / last_seen_at) and can be read with GET .../test-connection/status or the regular admin GETs."""
# Results of the last explicit test per entity (best-effort in-process cache; the authoritative state is in the DB).
_BACKGROUND_PROBE_RESULTS: dict[str, dict] = {}


def _audit_actor(actor: Principal) -> Principal:
    """Background tasks may run after the request session is closed: use only the actor's plain attributes."""
    return Principal(id=actor.id, login=actor.login, full_name=actor.full_name, role=actor.role, realm=actor.realm, sid=actor.sid, jti=actor.jti, house_ids=[])


async def _run_camera_test(camera_id: uuid.UUID, actor: Principal, info, ref: str) -> None:
    from app.db.session import get_sessionmaker
    from app.services.camera_health import test_camera_and_record

    try:
        async with get_sessionmaker()() as bg_db:
            cam = await bg_db.get(Camera, camera_id)
            if cam is None:
                return
            outcome = await test_camera_and_record(bg_db, cam, info=info, actor=_audit_actor(actor))
            _BACKGROUND_PROBE_RESULTS[ref] = {"id": str(camera_id), "kind": "camera", "state": outcome.state, "message": outcome.message, "checked_at": utcnow().isoformat(), "simulated": outcome.simulated, "done": True}
    except Exception as exc:  # noqa: BLE001 - the background task must always finish with a recorded result
        _BACKGROUND_PROBE_RESULTS[ref] = {"id": str(camera_id), "kind": "camera", "state": "unknown", "message": f"Ошибка проверки: {type(exc).__name__}", "checked_at": utcnow().isoformat(), "simulated": False, "done": True}


async def _run_controller_test(controller_id: uuid.UUID, actor: Principal, info, ref: str) -> None:
    from app.db.session import get_sessionmaker

    try:
        async with get_sessionmaker()() as bg_db:
            ctrl = await bg_db.get(AccessController, controller_id)
            if ctrl is None:
                return
            adapter = adapter_for_controller(ctrl.adapter_type)
            try:
                state, message = await _probe_controller(adapter, ctrl)
            except Exception as exc:  # noqa: BLE001 - the task must always leave a consistent state
                state, message = "unknown", f"Ошибка проверки: {type(exc).__name__}"
            before = {"connection_state": ctrl.connection_state, "last_error": ctrl.last_error}
            ctrl.connection_state = state
            ctrl.last_error = None if state == "online" else (message or "")[:255]
            if state == "online":
                ctrl.last_seen_at = utcnow()
            simulated = bool(getattr(adapter, "simulated", False))
            await write_audit(
                bg_db, action="access_controller.test_connection", entity_type="access_controller", entity_id=ctrl.id, house_id=ctrl.house_id,
                before=before, after={"connection_state": ctrl.connection_state, "last_error": ctrl.last_error, "message": (message or "")[:200], "simulated": simulated},
                actor=_audit_actor(actor), info=info,
            )
            await bg_db.commit()
            _BACKGROUND_PROBE_RESULTS[ref] = {"id": str(controller_id), "kind": "controller", "state": state, "message": message, "checked_at": utcnow().isoformat(), "simulated": simulated, "done": True}
    except Exception as exc:  # noqa: BLE001 - the background task must always finish with a recorded result
        _BACKGROUND_PROBE_RESULTS[ref] = {"id": str(controller_id), "kind": "controller", "state": "unknown", "message": f"Ошибка проверки: {type(exc).__name__}", "checked_at": utcnow().isoformat(), "simulated": False, "done": True}


async def _probe_controller(adapter, ctrl: AccessController) -> tuple[str, str]:
    """Health check of an access controller adapter with a hard timeout (SKUD_COMMAND_TIMEOUT_SECONDS)."""
    import asyncio

    s = get_settings()
    timeout = max(0.05, float(s.SKUD_COMMAND_TIMEOUT_SECONDS))
    try:
        return await asyncio.wait_for(adapter.health(await controller_conn(ctrl)), timeout=timeout)
    except (asyncio.TimeoutError, TimeoutError):
        return "unknown", f"Таймаут проверки контроллера ({timeout:g} с)"


@router.post("/cameras/{camera_id}/test-connection", response_model=TestConnectionResponse, status_code=202, summary="Проверить соединение с камерой (фоновая задача с таймаутом)")
async def test_camera(camera_id: uuid.UUID, background_tasks: BackgroundTasks, request: Request, admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    cam = await db.get(Camera, camera_id)
    if cam is None:
        raise NotFoundError("Камера не найдена")
    ref = uuid.uuid4().hex
    info = client_info(request)
    _BACKGROUND_PROBE_RESULTS[ref] = {"id": str(cam.id), "kind": "camera", "done": False}
    background_tasks.add_task(_run_camera_test, cam.id, admin, info, ref)
    return JSONResponse(status_code=202, content={"id": str(cam.id), "state": cam.state, "message": "Проверка запущена в фоне", "checked_at": utcnow().isoformat(), "simulated": bool(cam.is_simulated or cam.protocol == "simulator"), "task_id": ref, "pending": True}, headers={"X-Background-Task": ref})


@router.get("/cameras/{camera_id}/test-connection/status", response_model=TestConnectionResponse, summary="Статус последней фоновой проверки камеры")
async def test_camera_status(camera_id: uuid.UUID, task_id: str | None = None, admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    cam = await db.get(Camera, camera_id)
    if cam is None:
        raise NotFoundError("Камера не найдена")
    rec = _BACKGROUND_PROBE_RESULTS.get(task_id or "")
    if rec is not None and rec.get("id") == str(cam.id):
        if rec.get("done"):
            return {"id": cam.id, "state": rec["state"], "message": rec["message"], "checked_at": rec["checked_at"], "simulated": rec["simulated"], "task_id": task_id, "pending": False}
        return {"id": cam.id, "state": cam.state, "message": "Проверка выполняется…", "checked_at": utcnow(), "simulated": bool(cam.is_simulated or cam.protocol == "simulator"), "task_id": task_id, "pending": True}
    return {"id": cam.id, "state": cam.state, "message": cam.last_check_error or "online", "checked_at": cam.last_health_check_at or utcnow(), "simulated": bool(cam.is_simulated or cam.protocol == "simulator"), "task_id": task_id, "pending": False}


@router.post("/access-controllers/{controller_id}/test-connection", response_model=TestConnectionResponse, status_code=202, summary="Проверить соединение с контроллером СКУД (фоновая задача с таймаутом)")
async def test_controller(controller_id: uuid.UUID, background_tasks: BackgroundTasks, request: Request, admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    ctrl = await db.get(AccessController, controller_id)
    if ctrl is None:
        raise NotFoundError("Контроллер не найден")
    ref = uuid.uuid4().hex
    info = client_info(request)
    _BACKGROUND_PROBE_RESULTS[ref] = {"id": str(ctrl.id), "kind": "controller", "done": False}
    background_tasks.add_task(_run_controller_test, ctrl.id, admin, info, ref)
    return JSONResponse(status_code=202, content={"id": str(ctrl.id), "state": ctrl.connection_state, "message": "Проверка запущена в фоне", "checked_at": utcnow().isoformat(), "simulated": ctrl.adapter_type == "simulator", "task_id": ref, "pending": True}, headers={"X-Background-Task": ref})


@router.get("/access-controllers/{controller_id}/test-connection/status", response_model=TestConnectionResponse, summary="Статус последней проверки контроллера СКУД")
async def test_controller_status(controller_id: uuid.UUID, task_id: str | None = None, admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    ctrl = await db.get(AccessController, controller_id)
    if ctrl is None:
        raise NotFoundError("Контроллер не найден")
    rec = _BACKGROUND_PROBE_RESULTS.get(task_id or "")
    if rec is not None and rec.get("id") == str(ctrl.id):
        if rec.get("done"):
            return {"id": ctrl.id, "state": rec["state"], "message": rec["message"], "checked_at": rec["checked_at"], "simulated": rec["simulated"], "task_id": task_id, "pending": False}
        return {"id": ctrl.id, "state": ctrl.connection_state, "message": "Проверка выполняется…", "checked_at": utcnow(), "simulated": ctrl.adapter_type == "simulator", "task_id": task_id, "pending": True}
    return {"id": ctrl.id, "state": ctrl.connection_state, "message": ctrl.last_error or "online", "checked_at": utcnow(), "simulated": ctrl.adapter_type == "simulator", "task_id": task_id, "pending": False}


# ---------------- Shift records (acceptance / handover, read-only for the admin panel) ----------------
@router.get("/shifts", summary="Журнал смен: приёмы и передачи (админ-панель)")
async def admin_shifts(
    house_id: uuid.UUID | None = None, kind: str | None = None, date_from: datetime | None = None, date_to: datetime | None = None,
    page: int = Query(1, ge=1), page_size: int = Query(100, ge=1, le=300),
    admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db),
):
    from app.services import shifts as shift_svc

    items, total = await shift_svc.list_records(db, principal=admin, house_ids=[], house_id=house_id, kind=kind, date_from=date_from, date_to=date_to, page=page, page_size=page_size, admin_all=True)
    return {"items": items, "total": total, "page": page, "page_size": page_size}


@router.get("/shifts/{record_id}/report", summary="Отчёт о передаче смены (админ-панель)")
async def admin_shift_report(record_id: uuid.UUID, admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    from app.services import shifts as shift_svc

    rec = await shift_svc.get_record(db, record_id, principal=admin, house_ids=[], admin_all=True)
    return await shift_svc.handover_report(db, rec)


@router.get("/shifts/{record_id}/report/export", summary="Экспорт отчёта о передаче смены в CSV (админ-панель)")
async def admin_shift_report_export(record_id: uuid.UUID, admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    from fastapi.responses import Response

    from app.services import shifts as shift_svc

    rec = await shift_svc.get_record(db, record_id, principal=admin, house_ids=[], admin_all=True)
    payload = await shift_svc.handover_report(db, rec)
    return Response(content=shift_svc.handover_report_csv(payload), media_type="text/csv; charset=utf-8", headers={"Content-Disposition": 'attachment; filename="shift-handover.csv"'})


# ---------------- Alarms export (admin panel) ----------------
@router.get("/alarms/export", summary="Экспорт журнала аварий и квитирования в CSV (админ-панель)")
async def admin_alarms_export(
    house_id: uuid.UUID | None = None, level: str | None = None, state: str | None = None,
    date_from: datetime | None = None, date_to: datetime | None = None,
    request: Request = None, admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db),
):
    """CSV export of all alarms (admin realm) with the same filters as the user export."""
    from fastapi.responses import Response

    from app.models.alarms import Alarm
    from app.models.assets import BoilerHouse
    from app.models.notifications import AlarmCall
    from app.services.reports import csv_str

    stmt = select(Alarm)
    if house_id is not None:
        stmt = stmt.where(Alarm.house_id == house_id)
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
    calls: dict[uuid.UUID, AlarmCall] = {}
    ids = [a.id for a in rows]
    if ids:
        for ac in (await db.execute(select(AlarmCall).where(AlarmCall.alarm_id.in_(ids)))).scalars().all():
            calls[ac.alarm_id] = ac

    def _iso(v):
        return v.isoformat().replace("+00:00", "Z") if v else ""

    out: list[list] = [["ЖУРНАЛ АВАРИЙ, ПРЕДУПРЕЖДЕНИЙ И КВИТИРОВАНИЯ (АДМИН-ПАНЕЛЬ)"]]
    out.append(["ID", "Объект", "Параметр", "Уровень", "Значение", "Порог", "Сообщение", "Поднято (UTC)", "Квитировано (UTC)", "Кем", "Восстановлено (UTC)", "Причина восстановления", "Активна", "Повторов", "Следующий повтор (UTC)", "Остановка повторов", "Причина остановки", "Обзвон: состояние", "Обзвон: кругов/попыток", "Обзвон: ошибка/ответ", "Снимок"])
    for a in rows:
        if a.house_id not in names:
            h = await db.get(BoilerHouse, a.house_id)
            names[a.house_id] = h.name if h else str(a.house_id)
        ac = calls.get(a.id)
        out.append([
            str(a.id), names[a.house_id], a.parameter_code, a.level, "" if a.value is None else a.value, "" if a.threshold is None else a.threshold, a.message,
            _iso(a.raised_at), _iso(a.acked_at), a.acked_by_name or "", _iso(a.recovered_at), a.recovery_cause or "", "да" if a.is_active else "нет",
            int(a.repeat_count or 0), _iso(a.next_repeat_at), _iso(a.repeat_stopped_at), a.repeat_stop_reason or "",
            (ac.state if ac else ""), (f"{ac.escalation_level + 1}/{ac.attempts}" if ac else ""), (ac.answered_by or (ac.close_reason or "") if ac else ""),
            ("есть" if a.snapshot_id else ("нет: " + a.snapshot_error if a.snapshot_error else "нет")),
        ])
    if truncated:
        out.append(["Список усечён по лимиту MAX_EXPORT_ROWS — примените фильтры по дате/объекту"])
    await write_audit(
        db, action="alarm.export", entity_type="alarm", entity_id="csv", house_id=house_id,
        before=None, after={"filters": {"house_id": str(house_id) if house_id else None, "level": level, "state": state, "date_from": date_from.isoformat() if date_from else None, "date_to": date_to.isoformat() if date_to else None}, "rows": len(rows), "truncated": truncated, "admin": True},
        actor=admin, info=client_info(request) if request is not None else None,
    )
    await db.commit()
    return Response(content=csv_str(out), media_type="text/csv; charset=utf-8", headers={"Content-Disposition": 'attachment; filename="alarms.csv"', "Cache-Control": "no-store"})


# ---------------- Audit log (read-only, append-only) ----------------
def _audit_csv(rows, *, truncated: bool = False) -> str:
    """CSV of audit records: business fields only, snapshots serialized as JSON strings (already sanitized)."""
    import json as _json

    from app.services.context import normalize_dt
    from app.services.reports import csv_str

    def _iso(v):
        if v is None:
            return ""
        d = normalize_dt(v)
        return d.isoformat().replace("+00:00", "Z") if d else ""

    out: list[list] = [["ЖУРНАЛ АУДИТА ДИСПЕТЧЕРСКОЙ КОТЕЛЬНЫХ"]]
    out.append(["Пользователь", "Роль", "Действие", "Сущность", "Объект сущности", "Котельная", "Было", "Стало", "Время (UTC)"])
    for r in rows:
        out.append([
            r.actor_login or "", r.actor_role or "", r.action, r.entity_type, r.entity_id or "",
            str(r.house_id) if r.house_id else "",
            _json.dumps(r.before_data, ensure_ascii=False, default=str) if r.before_data is not None else "",
            _json.dumps(r.after_data, ensure_ascii=False, default=str) if r.after_data is not None else "",
            _iso(r.created_at),
        ])
    if truncated:
        out.append(["Список усечён по лимиту MAX_EXPORT_ROWS — примените фильтры по дате/действию"])
    return csv_str(out)


@router.get("/audit-log", response_model=Page[AuditRecordOut], summary="Журнал аудита (только чтение)")
async def get_audit_log(action: str | None = None, entity_type: str | None = None, entity_id: str | None = None, actor_id: uuid.UUID | None = None, house_id: uuid.UUID | None = None, date_from: datetime | None = None, date_to: datetime | None = None, q: str | None = None, page: int = Query(1, ge=1), page_size: int = Query(50, ge=1, le=200), admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    rows, total = await list_audit(db, action=action, entity_type=entity_type, entity_id=entity_id, actor_id=actor_id, house_id=house_id, date_from=date_from, date_to=date_to, page=page, page_size=page_size)
    if q:
        like = q.lower()
        rows = [r for r in rows if like in (r.action or "").lower() or like in (r.entity_type or "").lower() or like in (r.actor_login or "").lower()]
    return {"items": rows, "total": total, "page": page, "page_size": page_size}


@router.get("/audit-log/export", summary="Экспорт журнала аудита в CSV (с учётом фильтров)")
async def export_audit_log(action: str | None = None, entity_type: str | None = None, entity_id: str | None = None, actor_id: uuid.UUID | None = None, house_id: uuid.UUID | None = None, date_from: datetime | None = None, date_to: datetime | None = None, q: str | None = None, request: Request = None, admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    """CSV export of the append-only audit log with the same filters as GET /admin/audit-log.

    The export itself is audited (``audit_log.export``) with the filter set and row count — no records or secrets.
    """
    from fastapi.responses import Response

    from app.services.audit import list_audit_for_export

    rows, truncated = await list_audit_for_export(db, action=action, entity_type=entity_type, entity_id=entity_id, actor_id=actor_id, house_id=house_id, date_from=date_from, date_to=date_to, q=q, limit=get_settings().MAX_EXPORT_ROWS)
    await write_audit(
        db, action="audit_log.export", entity_type="audit_log", entity_id="csv",
        after={"filters": {"action": action, "entity_type": entity_type, "entity_id": entity_id, "actor_id": str(actor_id) if actor_id else None, "house_id": str(house_id) if house_id else None, "date_from": date_from.isoformat() if date_from else None, "date_to": date_to.isoformat() if date_to else None, "q": q[:100] if q else None}, "rows": len(rows), "truncated": truncated},
        actor=admin, info=client_info(request) if request is not None else None,
    )
    await db.commit()
    return Response(content=_audit_csv(rows, truncated=truncated), media_type="text/csv; charset=utf-8", headers={"Content-Disposition": 'attachment; filename="audit-log.csv"', "Cache-Control": "no-store"})
