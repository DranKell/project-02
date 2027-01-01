"""Integration ingestion endpoints. Sources authenticate with per-source integration credentials, never with user tokens."""
import hashlib
import json
import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, Header, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.exceptions import AppError, PayloadTooLargeError, SourceAuthError
from app.core.logging import sanitize
from app.db.session import get_db
from app.models.accounts import IntegrationCredential
from app.models.assets import BoilerHouse
from app.models.cameras import Camera, CameraEvent
from app.models.integrations import IdempotencyRecord
from app.models.skud import AccessController
from app.schemas.skud import CameraStatesBatch, SkudEventsBatch, SkudStatesBatch, TelemetryBatchIn
from app.services.audit import write_audit
from app.services.context import client_info, normalize_dt, utcnow
from app.services.outbox import enqueue_event
from app.services.skud import apply_states, ingest_access_events
from app.services.source_monitoring import (
    mark_auth_failure,
    mark_error,
    mark_request,
    mark_success,
    record_heartbeat,
    record_telemetry,
    resolve_source_alert,
)
from app.services.telemetry import ingest_samples

router = APIRouter(prefix="/integrations", tags=["integrations"])

SCOPE_FOR = {
    "telemetry": "telemetry:write",
    "skud_events": "skud:events",
    "skud_states": "skud:states",
    "camera_states": "camera:states",
}


async def _auth_source(request: Request, db: AsyncSession, source_code: str, scope: str | None) -> IntegrationCredential:
    """Authenticate an integration source by token and count the request (no secrets are ever stored).

    scope=None is used by the heartbeat endpoint: a valid active key is enough, no special scope is required."""
    token = request.headers.get("x-integration-token") or ""
    auth = request.headers.get("authorization", "")
    if not token and auth.lower().startswith("bearer "):
        token = auth[7:].strip()
    cred = (await db.execute(select(IntegrationCredential).where(IntegrationCredential.code == source_code))).scalar_one_or_none()
    th = hashlib.sha256(token.encode("utf-8")).hexdigest() if token else ""
    ok = bool(cred and cred.is_active and token and th == cred.token_hash)
    if not ok:
        if cred is not None:
            mark_auth_failure(cred, code="INVALID_CREDENTIALS", message="Ошибка аутентификации источника")
        await write_audit(
            db, action="integration.auth_failed", entity_type="integration",
            entity_id=str(cred.id) if cred is not None else source_code,
            after={"source_code": source_code, "reason": "invalid_credentials", "ip": request.client.host if request.client else None},
        )
        await db.commit()
        raise SourceAuthError("Ошибка аутентификации источника")
    mark_request(cred)
    if scope is not None and scope not in (cred.scopes or []):
        mark_error(cred, code="SCOPE_FORBIDDEN", message=f"Нет scope {scope}")
        cred.last_used_at = utcnow()
        await write_audit(db, action="integration.auth_failed", entity_type="integration", entity_id=str(cred.id), after={"source_code": source_code, "reason": "missing_scope", "scope": scope})
        await db.commit()
        raise AppError("У интеграционного ключа нет нужного scope", status_code=403, code="SCOPE_FORBIDDEN")
    cred.last_used_at = utcnow()
    return cred


async def _fail_request(db: AsyncSession, cred: IntegrationCredential, *, code: str, message: str) -> None:
    """Account a failed request after successful authentication and persist the counters before raising."""
    mark_error(cred, code=code, message=message)
    await db.commit()


async def _bounded_json(request: Request, max_bytes: int) -> bytes:
    body = await request.body()
    if len(body) > max_bytes:
        raise PayloadTooLargeError(f"Тело запроса больше {max_bytes} байт")
    return body


async def _bound_house_ids(db: AsyncSession, cred: IntegrationCredential) -> set[uuid.UUID]:
    ids = {uuid.UUID(x) for x in (cred.house_ids or [])}
    if not ids:
        return set()
    active = set((await db.execute(select(BoilerHouse.id).where(BoilerHouse.id.in_(ids), BoilerHouse.is_deleted.is_(False)))).scalars().all())
    return active


async def _idem(db: AsyncSession, source_code: str, operation: str, key: str | None) -> dict | None:
    if not key:
        return None
    rec = (await db.execute(select(IdempotencyRecord).where(IdempotencyRecord.source_code == source_code, IdempotencyRecord.operation == operation, IdempotencyRecord.idem_key == key).limit(1))).scalar_one_or_none()
    return rec.result if rec else None


async def _store_idem(db: AsyncSession, source_code: str, operation: str, key: str | None, result: dict) -> None:
    if not key:
        return
    db.add(IdempotencyRecord(source_code=source_code, operation=operation, idem_key=key, result=result))


@router.post("/{source_code}/telemetry/batch", summary="Приём пакета телеметрии от источника (идемпотентно по Idempotency-Key)")
async def telemetry_batch(source_code: str, request: Request, idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"), db: AsyncSession = Depends(get_db)):
    s = get_settings()
    body = await _bounded_json(request, s.MAX_BODY_BYTES)
    cred = await _auth_source(request, db, source_code, SCOPE_FOR["telemetry"])
    cached = await _idem(db, source_code, "telemetry", idempotency_key)
    if cached is not None:
        return {**cached, "replayed": True}
    try:
        payload = TelemetryBatchIn.model_validate_json(body)
    except Exception as exc:
        await _fail_request(db, cred, code="VALIDATION_ERROR", message=f"Некорректный пакет телеметрии ({type(exc).__name__})")
        raise AppError(f"Некорректный пакет телеметрии: {exc}", status_code=422, code="VALIDATION_ERROR")
    if len(payload.samples) > s.MAX_TELEMETRY_BATCH:
        await _fail_request(db, cred, code="PAYLOAD_TOO_LARGE", message=f"Пакет больше {s.MAX_TELEMETRY_BATCH} отсчётов")
        raise PayloadTooLargeError(f"Пакет больше {s.MAX_TELEMETRY_BATCH} отсчётов")
    bound = await _bound_house_ids(db, cred)
    result = await ingest_samples(db, samples=[x.model_dump() for x in payload.samples], source_code=source_code, bound_house_ids=bound)
    now = utcnow()
    record_telemetry(cred, result, now=now)
    if int(result.get("accepted") or 0) > 0:
        # Accepted telemetry proves the PLC is delivering data again: resolve the "no data" alert.
        await resolve_source_alert(db, cred, reason="telemetry_resumed", now=now)
    await _store_idem(db, source_code, "telemetry", idempotency_key, result)
    await db.commit()
    return result


@router.post("/{source_code}/heartbeat", summary="Heartbeat источника (подтверждение связи; не заменяет телеметрию)")
async def source_heartbeat(source_code: str, request: Request, db: AsyncSession = Depends(get_db)):
    """Liveness check of an integration source: a valid active key is required, no extra scope is needed.

    A heartbeat updates last_heartbeat_at and the heartbeat counter only; it never counts as telemetry data and
    never resolves the "нет данных с ПЛК" alert."""
    cred = await _auth_source(request, db, source_code, None)
    now = utcnow()
    record_heartbeat(cred, now=now)
    await db.commit()
    return {
        "ok": True,
        "source_code": cred.code,
        "received_at": now.isoformat().replace("+00:00", "Z"),
        "alert_state": cred.alert_state or "ok",
    }


@router.post("/{source_code}/skud/events", summary="Приём событий доступа от контроллера СКУД")
async def skud_events(source_code: str, request: Request, idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"), db: AsyncSession = Depends(get_db)):
    s = get_settings()
    body = await _bounded_json(request, s.MAX_BODY_BYTES)
    cred = await _auth_source(request, db, source_code, SCOPE_FOR["skud_events"])
    cached = await _idem(db, source_code, "skud_events", idempotency_key)
    if cached is not None:
        return {**cached, "replayed": True}
    try:
        payload = SkudEventsBatch.model_validate_json(body)
    except Exception as exc:
        await _fail_request(db, cred, code="VALIDATION_ERROR", message=f"Некорректный пакет событий СКУД ({type(exc).__name__})")
        raise AppError(f"Некорректный пакет событий СКУД: {exc}", status_code=422, code="VALIDATION_ERROR")
    if len(payload.events) > s.MAX_SKUD_BATCH:
        await _fail_request(db, cred, code="PAYLOAD_TOO_LARGE", message=f"Пакет больше {s.MAX_SKUD_BATCH} событий")
        raise PayloadTooLargeError(f"Пакет больше {s.MAX_SKUD_BATCH} событий")
    bound = await _bound_house_ids(db, cred)
    # Group events by controller (by code or the single controller of a bound house)
    totals = {"accepted": 0, "duplicates": 0, "anomalies": 0, "results": [], "house_ids": []}
    by_ctrl: dict[uuid.UUID, list[dict]] = {}
    for ev in payload.events:
        d = ev.model_dump()
        ctrl_code = d.pop("controller_code", None)
        house_hint = d.pop("house_id", None)
        if house_hint:
            try:
                hid = uuid.UUID(str(house_hint))
            except Exception:
                hid = None
            if hid not in bound:
                totals["results"].append({"external_event_id": d["external_event_id"], "status": "rejected", "error": "HOUSE_NOT_BOUND"})
                continue
        stmt = select(AccessController)
        if ctrl_code:
            stmt = stmt.where(AccessController.code == ctrl_code)
        stmt = stmt.where(AccessController.house_id.in_(bound))
        ctrl = (await db.execute(stmt.order_by(AccessController.code).limit(1))).scalar_one_or_none()
        if ctrl is None:
            totals["results"].append({"external_event_id": d["external_event_id"], "status": "rejected", "error": "CONTROLLER_NOT_FOUND"})
            continue
        if ctrl.house_id not in bound:
            totals["results"].append({"external_event_id": d["external_event_id"], "status": "rejected", "error": "HOUSE_NOT_BOUND"})
            continue
        by_ctrl.setdefault(ctrl.id, []).append(d)
    info = client_info(request)
    for cid, evs in by_ctrl.items():
        ctrl = await db.get(AccessController, cid)
        res = await ingest_access_events(db, source_code=source_code, house_id=ctrl.house_id, controller=ctrl, events=evs, info=info)
        totals["accepted"] += res["accepted"]
        totals["duplicates"] += res["duplicates"]
        totals["anomalies"] += res["anomalies"]
        totals["results"].extend(res["results"])
        totals["house_ids"].append(str(ctrl.house_id))
    totals["house_ids"] = sorted(set(totals["house_ids"]))
    mark_success(cred)
    await _store_idem(db, source_code, "skud_events", idempotency_key, totals)
    await db.commit()
    return totals


@router.post("/{source_code}/skud/states", summary="Приём состояний точек доступа (connection/lock/door отдельно; идемпотентно по Idempotency-Key)")
async def skud_states(source_code: str, request: Request, idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"), db: AsyncSession = Depends(get_db)):
    s = get_settings()
    body = await _bounded_json(request, s.MAX_BODY_BYTES)
    cred = await _auth_source(request, db, source_code, SCOPE_FOR["skud_states"])
    cached = await _idem(db, source_code, "skud_states", idempotency_key)
    if cached is not None:
        return {**cached, "replayed": True}
    try:
        payload = SkudStatesBatch.model_validate_json(body)
    except Exception as exc:
        await _fail_request(db, cred, code="VALIDATION_ERROR", message=f"Некорректный пакет состояний ({type(exc).__name__})")
        raise AppError(f"Некорректный пакет состояний: {exc}", status_code=422, code="VALIDATION_ERROR")
    bound = await _bound_house_ids(db, cred)
    info = client_info(request)
    total = 0
    for hid in bound:
        ctrls = list((await db.execute(select(AccessController).where(AccessController.house_id == hid))).scalars().all())
        if not ctrls:
            continue
        states = [x.model_dump() for x in payload.states if not x.controller_code or any(c.code == x.controller_code for c in ctrls)]
        if states:
            res = await apply_states(db, house_id=hid, controller=ctrls[0], states=states, info=info)
            total += res["updated"]
    result = {"updated": total}
    mark_success(cred)
    await _store_idem(db, source_code, "skud_states", idempotency_key, result)
    await db.commit()
    return result


@router.post("/{source_code}/camera/states", summary="Приём состояний камер (идемпотентно по Idempotency-Key)")
async def camera_states(source_code: str, request: Request, idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"), db: AsyncSession = Depends(get_db)):
    s = get_settings()
    body = await _bounded_json(request, s.MAX_BODY_BYTES)
    cred = await _auth_source(request, db, source_code, SCOPE_FOR["camera_states"])
    cached = await _idem(db, source_code, "camera_states", idempotency_key)
    if cached is not None:
        return {**cached, "replayed": True}
    try:
        payload = CameraStatesBatch.model_validate_json(body)
    except Exception as exc:
        await _fail_request(db, cred, code="VALIDATION_ERROR", message=f"Некорректный пакет состояний камер ({type(exc).__name__})")
        raise AppError(f"Некорректный пакет состояний камер: {exc}", status_code=422, code="VALIDATION_ERROR")
    bound = await _bound_house_ids(db, cred)
    info = client_info(request)
    updated = 0
    now = utcnow()
    for st in payload.states:
        stmt = select(Camera).where(Camera.house_id.in_(bound))
        if st.camera_id:
            stmt = stmt.where(Camera.id == st.camera_id)
        elif st.camera_code:
            stmt = stmt.where(Camera.code == st.camera_code)
        cam = (await db.execute(stmt.order_by(Camera.code).limit(1))).scalar_one_or_none()
        if cam is None:
            continue
        before = {"state": cam.state, "last_check_error": cam.last_check_error, "last_seen_at": normalize_dt(cam.last_seen_at).isoformat() if cam.last_seen_at else None}
        old = cam.state
        cam.state = st.state
        cam.last_check_error = st.error[:255] if st.error else None
        if st.state == "online":
            cam.last_seen_at = normalize_dt(st.last_seen_at) or now
        db.add(CameraEvent(house_id=cam.house_id, camera_id=cam.id, state=st.state, occurred_at=st.last_seen_at or now, message=st.error or "", simulated=cam.is_simulated))
        updated += 1
        after = {"state": cam.state, "last_check_error": cam.last_check_error, "last_seen_at": normalize_dt(cam.last_seen_at).isoformat() if cam.last_seen_at else None}
        if before != after:
            await write_audit(
                db, action="camera.state_update", entity_type="camera", entity_id=cam.id, house_id=cam.house_id,
                before=before, after=after, actor_login="system", actor_role="SYSTEM", info=info, created_at=now,
            )
        if old != cam.state:
            enqueue_event(db, "camera.status_changed", cam.house_id, {"camera_id": str(cam.id), "code": cam.code, "state": cam.state, "simulated": cam.is_simulated}, now)
    result = {"updated": updated}
    mark_success(cred)
    await _store_idem(db, source_code, "camera_states", idempotency_key, result)
    await db.commit()
    return result
