"""Access control business logic: events, visits, presence, door commands."""
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import security as sec
from app.core.config import get_settings
from app.core.exceptions import AppError, ConflictError, ForbiddenError, NotFoundError, ValidationError
from app.core.logging import sanitize
from app.core.permissions import Permission
from app.integrations.skud.base import AccessControlAdapter, CommandResult, CommandState
from app.integrations.skud.factory import adapter_for_controller
from app.models.accounts import User
from app.models.assets import BoilerHouse
from app.models.skud import AccessCard, AccessController, AccessEvent, AccessPoint, DoorCommand, Person, Visit
from app.services.audit import add_activity, write_audit
from app.services.context import ClientInfo, Principal, normalize_dt, utcnow
from app.services.outbox import enqueue_event

SECRET_KEYS = ("password", "passwd", "secret", "token", "card_number", "card", "authorization", "cookie", "credentials")


def is_pg_session(db: AsyncSession) -> bool:
    try:
        return db.get_bind().dialect.name == "postgresql"
    except Exception:
        return False


def scrub_payload(payload: dict | None) -> dict | None:
    """Remove secrets (card numbers, passwords, tokens) from a raw controller payload."""
    if payload is None:
        return None
    if isinstance(payload, dict):
        out = {}
        for k, v in payload.items():
            lk = str(k).lower()
            if any(s in lk for s in SECRET_KEYS):
                continue
            out[k] = scrub_payload(v)
        return out
    if isinstance(payload, list):
        return [scrub_payload(v) for v in payload]
    if isinstance(payload, (datetime, uuid.UUID)):
        return str(payload)
    return payload


async def controller_conn(ctrl: AccessController) -> dict:
    if ctrl.connection_encrypted:
        try:
            import json
            return json.loads(sec.decrypt_secret(ctrl.connection_encrypted))
        except Exception:
            return {}
    return {}


async def _resolve_point(db: AsyncSession, house_id: uuid.UUID, *, point_code: str | None, point_id: uuid.UUID | None, controller_id: uuid.UUID | None = None) -> AccessPoint:
    if point_id is not None:
        point = await db.get(AccessPoint, point_id)
        if point is None or point.house_id != house_id:
            raise NotFoundError("Точка доступа не найдена")
        return point
    stmt = select(AccessPoint).where(AccessPoint.house_id == house_id, AccessPoint.code == point_code)
    if controller_id is not None:
        stmt = stmt.where(AccessPoint.controller_id == controller_id)
    point = (await db.execute(stmt.limit(1))).scalar_one_or_none()
    if point is None:
        raise NotFoundError(f"Точка доступа не найдена: {point_code}")
    return point


async def _find_person_by_card(db: AsyncSession, card_number: str | None) -> uuid.UUID | None:
    if not card_number:
        return None
    card = (await db.execute(select(AccessCard).where(AccessCard.card_hash == sec.hash_refresh_token(card_number), AccessCard.is_active.is_(True)).limit(1))).scalar_one_or_none()
    return card.person_id if card else None


async def ingest_access_events(db: AsyncSession, *, source_code: str, house_id: uuid.UUID, controller: AccessController, events: list[dict], now: datetime | None = None, info: ClientInfo | None = None) -> dict:
    """Ingest access events. Duplicate external identifiers are ignored; visits and presence derive from valid events.

    Every accepted access event is written to the append-only audit log with a safe snapshot (no card numbers,
    raw payload or secrets)."""
    now = normalize_dt(now or utcnow())
    accepted = 0
    duplicates = 0
    anomalies = 0
    results: list[dict] = []
    adapter = adapter_for_controller(controller.adapter_type)
    sim_default = controller.adapter_type == "simulator"
    points_cache: dict[str, AccessPoint] = {}
    house = await db.get(BoilerHouse, house_id)
    house_full = (house.short_name or house.name) if house else ""
    for ev in events:
        ext_id = ev["external_event_id"]
        existing = (await db.execute(select(AccessEvent).where(AccessEvent.controller_id == controller.id, AccessEvent.external_event_id == ext_id).limit(1))).scalar_one_or_none()
        if existing is not None:
            duplicates += 1
            results.append({"external_event_id": ext_id, "status": "duplicate", "event_id": str(existing.id)})
            continue
        try:
            point = await _resolve_point(db, house_id, point_code=ev.get("access_point_code"), point_id=ev.get("access_point_id"), controller_id=controller.id)
        except NotFoundError:
            results.append({"external_event_id": ext_id, "status": "rejected", "error": "ACCESS_POINT_NOT_FOUND"})
            continue
        points_cache[point.code] = point
        person_id = ev.get("person_id") or await _find_person_by_card(db, ev.get("card_number"))
        event_ts = normalize_dt(ev.get("event_ts") or now)
        result = ev.get("result", "granted")
        direction = ev.get("direction", "none")
        raw = {k: v for k, v in ev.items() if k not in ("password", "card_number")}
        ae = AccessEvent(
            house_id=house_id, controller_id=controller.id, access_point_id=point.id, person_id=person_id,
            external_event_id=ext_id, direction=direction, result=result, method=ev.get("method") or "card",
            cause=ev.get("cause"), event_ts=event_ts, raw_payload=scrub_payload(raw),
            received_at=now, simulated=bool(ev.get("simulated", sim_default)),
        )
        db.add(ae)
        await db.flush()
        present_delta: int | None = None
        anomaly_note: str | None = None
        # Only granted events with a known person change visits. Denied events never count as presence.
        if result == "granted" and person_id is not None and direction in ("in", "out"):
            open_visit = (await db.execute(select(Visit).where(Visit.person_id == person_id, Visit.house_id == house_id, Visit.exited_at.is_(None)).limit(1).with_for_update())).scalar_one_or_none()
            if direction == "in":
                if open_visit is None:
                    db.add(Visit(house_id=house_id, person_id=person_id, entered_at=event_ts, entry_event_id=ae.id, opened_at=now))
                    present_delta = 1
            else:
                if open_visit is not None:
                    open_visit.exited_at = event_ts
                    open_visit.exit_event_id = ae.id
                    present_delta = -1
                else:
                    # exit without an open visit: record an anomaly, never create a negative count
                    ae.is_anomaly = True
                    ae.anomaly_note = "Выход без открытого визита"
                    anomaly_note = ae.anomaly_note
                    anomalies += 1
        enqueue_event(db, "skud.access_event", house_id, {
            "event_id": str(ae.id), "access_point_id": str(point.id), "access_point_code": point.code,
            "direction": direction, "result": result, "method": ae.method, "person_id": str(person_id) if person_id else None,
            "event_ts": event_ts.isoformat(), "simulated": ae.simulated, "is_anomaly": ae.is_anomaly,
        }, now)
        if present_delta is not None:
            inside = await count_inside(db, house_id)
            enqueue_event(db, "presence.changed", house_id, {"inside": inside, "delta": present_delta, "person_id": str(person_id)}, now)
        await write_audit(
            db, action="access_event.ingest", entity_type="access_event", entity_id=ae.id, house_id=house_id,
            after={
                "controller_id": str(controller.id), "access_point_id": str(point.id), "access_point_code": point.code,
                "external_event_id": ext_id, "direction": direction, "result": result, "method": ae.method,
                "person_id": str(person_id) if person_id else None, "event_ts": event_ts.isoformat(),
                "is_anomaly": ae.is_anomaly, "anomaly_note": ae.anomaly_note, "simulated": ae.simulated,
                "source": "simulator" if sim_default else "integration",
            },
            actor_login="system" if sim_default else f"integration:{source_code}", actor_role="SYSTEM",
            info=info, created_at=now,
        )
        # Access control notifications: denied pass or an anomaly (exit without an open visit)
        if result != "granted" or ae.is_anomaly:
            if result != "granted":
                title = "Отказ в доступе СКУД"
                message = f"Точка «{point.name}»: отказ в доступе ({ae.method})" + (f", причина: {ae.cause}" if ae.cause else "")
            else:
                title = "Аномалия СКУД"
                message = f"Точка «{point.name}»: {anomaly_note}"
            enqueue_event(db, "notification.requested", house_id, {
                "event_type": "skud", "house_id": str(house_id), "house_full": house_full,
                "title": title, "message": message,
            }, now)
        accepted += 1
        results.append({"external_event_id": ext_id, "status": "accepted", "event_id": str(ae.id), "visit_delta": present_delta, "anomaly": anomaly_note})
    await db.commit()
    return {"accepted": accepted, "duplicates": duplicates, "anomalies": anomalies, "results": results}


async def count_inside(db: AsyncSession, house_id: uuid.UUID) -> int:
    return int((await db.execute(select(func.count()).select_from(Visit).where(Visit.house_id == house_id, Visit.exited_at.is_(None)))).scalar_one())


async def presence(db: AsyncSession, house_id: uuid.UUID) -> dict:
    rows = (await db.execute(
        select(Visit, Person).join(Person, Person.id == Visit.person_id).where(Visit.house_id == house_id, Visit.exited_at.is_(None)).order_by(Visit.entered_at)
    )).all()
    return {"house_id": house_id, "inside": len(rows), "people": [{"person_id": str(v.person_id), "full_name": p.full_name, "position": p.position, "entered_at": normalize_dt(v.entered_at).isoformat(), "visit_id": str(v.id)} for v, p in rows]}


async def apply_states(db: AsyncSession, *, house_id: uuid.UUID, controller: AccessController | None, states: list[dict], now: datetime | None = None, info: ClientInfo | None = None, actor_login: str | None = None) -> dict:
    """Apply access point/controller states from an integration or the simulator.

    Audit: every state change of an access point or controller is written to the audit log (append-only) with
    safe before/after snapshots (no connection secrets or card numbers)."""
    now = normalize_dt(now or utcnow())
    updated = 0
    for st in states:
        point: AccessPoint | None = None
        try:
            point = await _resolve_point(db, house_id, point_code=st.get("access_point_code"), point_id=st.get("access_point_id"), controller_id=controller.id if controller else None)
        except NotFoundError:
            continue
        p_before = {
            "connection_state": point.connection_state, "lock_state": point.lock_state,
            "door_state": point.door_state, "lock_until": normalize_dt(point.lock_until).isoformat() if point.lock_until else None,
        }
        old = (point.connection_state, point.lock_state, point.door_state)
        if st.get("connection_state") is not None:
            point.connection_state = st["connection_state"]
        if st.get("lock_state") is not None:
            point.lock_state = st["lock_state"]
        if st.get("door_state") is not None:
            point.door_state = st["door_state"]
        if "lock_until" in st:
            point.lock_until = normalize_dt(st.get("lock_until"))
        ctrl = await db.get(AccessController, point.controller_id)
        c_before = None
        ctrl_changed = False
        if ctrl is not None:
            c_before = {"connection_state": ctrl.connection_state, "last_seen_at": normalize_dt(ctrl.last_seen_at).isoformat() if ctrl.last_seen_at else None}
            prev_ctrl_state = ctrl.connection_state
            if st.get("connection_state") is not None:
                ctrl.connection_state = st["connection_state"]
                ctrl.last_seen_at = now
            if point.connection_state == "online":
                ctrl.last_seen_at = now
            ctrl_changed = ctrl.connection_state != prev_ctrl_state
        updated += 1
        p_after = {
            "connection_state": point.connection_state, "lock_state": point.lock_state,
            "door_state": point.door_state, "lock_until": normalize_dt(point.lock_until).isoformat() if point.lock_until else None,
        }
        if p_before != p_after:
            await write_audit(
                db, action="access_point.state_update", entity_type="access_point", entity_id=point.id, house_id=house_id,
                before=p_before, after=p_after, actor_login="system", actor_role="SYSTEM", info=info, created_at=now,
            )
        if ctrl is not None and ctrl_changed:
            await write_audit(
                db, action="access_controller.state_update", entity_type="access_controller", entity_id=ctrl.id, house_id=house_id,
                before=c_before, after={"connection_state": ctrl.connection_state, "last_seen_at": normalize_dt(ctrl.last_seen_at).isoformat() if ctrl.last_seen_at else None},
                actor_login="system", actor_role="SYSTEM", info=info, created_at=now,
            )
        if old[1] != point.lock_state or old[2] != point.door_state or old[0] != point.connection_state:
            enqueue_event(db, "skud.door_state_changed", house_id, {
                "access_point_id": str(point.id), "connection_state": point.connection_state,
                "lock_state": point.lock_state, "door_state": point.door_state, "lock_until": (normalize_dt(point.lock_until).isoformat() if point.lock_until else None),
            }, now)
    await db.commit()
    return {"updated": updated}


async def auto_close_expired(db: AsyncSession, *, now: datetime | None = None) -> int:
    """Close remote-open locks after their timeout. Only the simulator confirms automatically."""
    now = normalize_dt(now or utcnow())
    rows = list((await db.execute(select(AccessPoint).where(AccessPoint.lock_until.is_not(None), AccessPoint.lock_until <= now, AccessPoint.lock_state == "unlocked"))).scalars().all())
    for point in rows:
        point.lock_until = None
        if point.is_simulated:
            point.lock_state = "locked"
            point.door_state = "closed"
            enqueue_event(db, "skud.door_state_changed", point.house_id, {"access_point_id": str(point.id), "connection_state": point.connection_state, "lock_state": point.lock_state, "door_state": point.door_state, "auto_closed": True}, now)
    if rows:
        await db.commit()
    return len(rows)


async def create_door_command(db: AsyncSession, *, principal: Principal, point_id: uuid.UUID, command: str, payload: dict, idempotency_key: str, info: ClientInfo, now: datetime | None = None) -> tuple[DoorCommand, bool]:
    """Create and execute a door command. Return (command, created). Repeated idempotency keys return the original command."""
    now = normalize_dt(now or utcnow())
    s = get_settings()
    if not hasattr(principal, "require"):
        raise ForbiddenError("Недостаточно прав")
    principal.require(Permission.OPERATE_ACCESS_POINTS)
    if not idempotency_key or len(idempotency_key) < 8 or len(idempotency_key) > 128:
        raise ValidationError("Заголовок Idempotency-Key обязателен (8–128 символов)")
    if payload.get("confirm") is not True:
        raise ValidationError("Требуется confirm=true")
    reason = (payload.get("reason") or "").strip()
    if len(reason) < 3:
        raise ValidationError("Укажите причину команды (не менее 3 символов)")
    # Step-up: confirm the current password
    user = await db.get(User, principal.id)
    if user is None or not sec.verify_password(payload.get("password") or "", user.password_hash):
        await write_audit(db, action="skud.command_stepup_failed", entity_type="access_point", entity_id=point_id, after={"reason": reason[:200], "command": command}, actor=principal, info=info)
        await db.commit()
        raise ForbiddenError("Неверное подтверждение пароля")

    # Repeated idempotency key: return the original command without a second send
    existing = (await db.execute(select(DoorCommand).where(DoorCommand.idempotency_key == idempotency_key).limit(1))).scalar_one_or_none()
    if existing is not None:
        if existing.house_id is not None and existing.house_id not in await _principal_house_set(db, principal):
            raise ForbiddenError("Нет доступа к котельной")
        return existing, False

    # Fetch the point only after the boiler-house access check
    point = await db.get(AccessPoint, point_id)
    if point is None:
        raise NotFoundError("Точка доступа не найдена")
    if point.house_id not in await _principal_house_set(db, principal):
        raise ForbiddenError("Нет доступа к котельной")
    if command == "open" and not point.remote_open_enabled:
        raise ForbiddenError("Удалённое открытие для этой точки доступа отключено")
    if command == "open":
        # Restrictions of remote door opening (section 11): point block/window/group, on-duty schedule, quiet hours, rate limit.
        await _check_open_restrictions(db, principal=principal, point=point, reason=reason, payload=payload, info=info, now=now, idempotency_key=idempotency_key)
    controller = await db.get(AccessController, point.controller_id)
    if controller is None:
        raise NotFoundError("Контроллер СКУД не найден")
    adapter = adapter_for_controller(controller.adapter_type)
    # A point is simulated only when it is flagged as simulated; a real point never uses the simulator adapter
    simulated = bool(adapter.simulated and point.is_simulated)
    if not point.is_simulated and adapter.simulated:
        # non-simulated point with a simulator controller type: treat as a real adapter that cannot confirm
        class _UnconfiguredRealAdapter(AccessControlAdapter):
            name = "unconfigured"
            simulated = False

            async def health(self, controller: dict):
                return "unknown", "Реальный адаптер не настроен"

            async def send_command(self, **kw):
                return CommandResult(state=CommandState.FAILED.value, message="Реальный адаптер не настроен: подтверждение невозможно", simulated=False, acked=False, confirmed=False)
        adapter = _UnconfiguredRealAdapter()
    # Row lock on the access point serializes concurrent commands. On PostgreSQL the statement and the
    # transaction-local advisory lock make the serialization hold until commit (also across API workers);
    # SQLite (tests only) serializes writers itself.
    await db.execute(select(AccessPoint).where(AccessPoint.id == point_id).with_for_update())
    if is_pg_session(db):
        await db.execute(select(func.pg_advisory_xact_lock(func.hashtext("door:" + str(point_id)))))
    # Re-check idempotency and the in-flight command under the lock. Commit before the adapter call so the
    # row lock and the in-flight command visibility are available to other workers while the adapter is busy.
    existing = (await db.execute(select(DoorCommand).where(DoorCommand.idempotency_key == idempotency_key).limit(1))).scalar_one_or_none()
    if existing is not None:
        return existing, False
    inflight0 = (await db.execute(select(DoorCommand).where(DoorCommand.access_point_id == point_id, DoorCommand.state.in_(["requested", "sent", "acknowledged"])).limit(1))).scalar_one_or_none()
    if inflight0 is not None:
        raise ConflictError("Предыдущая команда по точке доступа ещё выполняется")
    if not simulated:
        # Real commands: disabled by default and rejected when the controller is offline or unknown
        if not s.SKUD_REAL_COMMANDS_ENABLED:
            raise AppError("Реальные команды СКУД отключены (SKUD_REAL_COMMANDS_ENABLED=false)", status_code=409, code="REAL_COMMANDS_DISABLED")
        if controller.connection_state != "online" or point.connection_state != "online":
            raise AppError(f"Контроллер СКУД недоступен (состояние: {controller.connection_state}). Команда отклонена.", status_code=409, code="CONTROLLER_OFFLINE")
    # Guard: a previous command on the same point is still in flight
    inflight = (await db.execute(select(DoorCommand).where(DoorCommand.access_point_id == point_id, DoorCommand.state.in_(["requested", "sent", "acknowledged"])).limit(1))).scalar_one_or_none()
    if inflight is not None:
        raise ConflictError("Предыдущая команда по точке доступа ещё выполняется")
    open_seconds = payload.get("open_seconds") if payload.get("open_seconds") is not None else point.default_open_seconds
    open_seconds = max(1, min(30, int(open_seconds)))
    cmd = DoorCommand(
        house_id=point.house_id, access_point_id=point.id, controller_id=controller.id, command=command, state=CommandState.REQUESTED.value,
        requested_by=principal.id, requested_by_name=principal.full_name or principal.login, reason=reason[:500],
        open_seconds=open_seconds if command == "open" else None, idempotency_key=idempotency_key, simulated=simulated, created_at=now, updated_at=now,
    )
    db.add(cmd)
    await db.flush()
    cmd.state = CommandState.SENT.value
    cmd.sent_at = utcnow()
    # Commit the in-flight command before the adapter call: the row lock is released and other workers
    # see the in-flight command immediately (they reject a concurrent command with 409).
    await db.commit()
    conn = await controller_conn(controller)
    point_dict = {"id": str(point.id), "code": point.code, "kind": point.kind, "simulated": point.is_simulated}
    ctrl_dict = {"id": str(controller.id), "code": controller.code, "adapter_type": controller.adapter_type}
    timeout = s.SKUD_COMMAND_TIMEOUT_SECONDS
    try:
        import asyncio
        result: CommandResult = await asyncio.wait_for(
            adapter.send_command(controller=ctrl_dict, access_point=point_dict, command=command, open_seconds=open_seconds, command_id=str(cmd.id), reason=reason),
            timeout=timeout + 0.5,
        )
    except (TimeoutError, Exception) as exc:
        result = CommandResult(state=CommandState.TIMEOUT.value, message=f"Нет подтверждения от контроллера: {type(exc).__name__}", simulated=simulated, acked=False, confirmed=False)
    await finalize_command(db, cmd, point, controller, result, info=info, principal=principal)
    await db.commit()
    return cmd, True


async def _principal_house_set(db: AsyncSession, principal: Principal) -> set[uuid.UUID]:
    from app.services.auth import user_house_ids
    if principal.realm != "user":
        return set()
    return set(await user_house_ids(db, principal.id))


async def _audit_door_blocked(db: AsyncSession, *, principal, db_idempotency: str, point: AccessPoint, payload: dict, reason: str, code: str, message: str, info: ClientInfo | None, now) -> None:
    """Audit a blocked remote opening attempt (no secrets) and commit it before the caller raises."""
    try:
        await write_audit(
            db, action="skud.door_open_blocked", entity_type="access_point", entity_id=point.id, house_id=point.house_id,
            after={"command": "open", "code": code, "message": message[:200], "reason": reason[:200], "actor": principal.full_name or principal.login,
                   "point": point.code, "access_group": point.access_group or None, "idempotency_key": db_idempotency[:64],
                   "confirm_quiet_hours": bool(payload.get("confirm_quiet_hours"))},
            actor=principal, info=info, created_at=now,
        )
        await db.commit()
    except Exception:
        try:
            await db.rollback()
        except Exception:
            pass


async def _check_open_restrictions(db: AsyncSession, *, principal: Principal, point: AccessPoint, reason: str, payload: dict, info: ClientInfo | None, now, idempotency_key: str = "") -> None:
    """Server-side restrictions before creating a remote-open command (section 11)."""
    from app.services import door_limits as dl

    async def blocked(code: str, message: str, exc: AppError) -> None:
        await _audit_door_blocked(db, principal=principal, db_idempotency=str(idempotency_key or ""), point=point, payload=payload, reason=reason, code=code, message=message, info=info, now=now)
        raise exc

    s = get_settings()
    if bool(point.remote_open_blocked):
        await blocked("DOOR_OPEN_BLOCKED", "Удалённое открытие этой точки доступа запрещено настройками точки", AppError("Удалённое открытие этой точки доступа запрещено настройками точки", status_code=409, code="DOOR_OPEN_BLOCKED", details=[{"access_point_id": str(point.id), "point": point.code}]))
    if point.remote_open_window_start and point.remote_open_window_end:
        if not dl.in_window(now, point.remote_open_window_start, point.remote_open_window_end, s.SHIFT_TIMEZONE):
            msg = f"Удалённое открытие точки разрешено только с {point.remote_open_window_start} до {point.remote_open_window_end} ({s.SHIFT_TIMEZONE})"
            await blocked("DOOR_OPEN_OUTSIDE_WINDOW", msg, AppError(msg, status_code=409, code="DOOR_OPEN_OUTSIDE_WINDOW", details=[{"access_point_id": str(point.id), "window": f"{point.remote_open_window_start}-{point.remote_open_window_end}", "timezone": s.SHIFT_TIMEZONE}]))
    # The user must be allowed to work with this access group (if both the user and the point have a group set).
    user = await db.get(User, principal.id) if principal.id else None
    user_group = ((getattr(user, "access_group", "") or "") if user is not None else "").strip()
    if point.access_group and user_group and user_group != point.access_group:
        msg = "Нет доступа к группе точек доступа этой двери"
        await blocked("DOOR_ACCESS_GROUP_FORBIDDEN", msg, AppError(msg, status_code=403, code="DOOR_ACCESS_GROUP_FORBIDDEN", details=[{"access_point_id": str(point.id)}]))
    # Restrictions by schedule (on duty), quiet hours and rate limit.
    try:
        await dl.door_open_blocked(
            db, principal=principal, user_id=principal.id, house_id=point.house_id, reason=reason,
            quiet_confirmed=bool(payload.get("confirm_quiet_hours")), now=now, user=user,
        )
    except AppError as exc:
        await blocked(exc.code, exc.message, exc)


async def finalize_command(db: AsyncSession, cmd: DoorCommand, point: AccessPoint, controller: AccessController, result: CommandResult, *, info: ClientInfo | None = None, principal: Principal | None = None) -> None:
    """Apply a controller result. Update equipment state only after controller confirmation."""
    from app.core.exceptions import AppError  # noqa: F401
    now = utcnow()
    state = result.state if result.state in {c.value for c in CommandState} else CommandState.FAILED.value
    cmd.state = state
    cmd.external_command_id = result.external_command_id
    cmd.error_message = None if state == CommandState.SUCCEEDED.value else (result.message or None)
    cmd.acked_at = now if result.acked else None
    cmd.finished_at = now
    cmd.updated_at = now
    cmd.simulated = bool(cmd.simulated or result.simulated)
    old_lock, old_door = point.lock_state, point.door_state
    if state == CommandState.SUCCEEDED.value and result.confirmed:
        if result.lock_state is not None:
            point.lock_state = result.lock_state
        if result.door_state is not None:
            point.door_state = result.door_state
        if cmd.command == "open" and point.lock_state == "unlocked":
            point.lock_until = now + timedelta(seconds=(cmd.open_seconds or point.default_open_seconds))
        elif cmd.command == "close":
            point.lock_until = None
    elif state in (CommandState.TIMEOUT.value, CommandState.FAILED.value, CommandState.CANCELLED.value):
        # Unconfirmed timeout: the equipment state is unknown until the controller reports again.
        # A failed/cancelled command that never reached the controller leaves the last known equipment state untouched.
        if not result.confirmed and state == CommandState.TIMEOUT.value:
            point.lock_state = "unknown"
            point.door_state = "unknown"
            point.lock_until = None
    await db.flush()
    payload = {"command_id": str(cmd.id), "access_point_id": str(point.id), "state": cmd.state, "command": cmd.command, "simulated": cmd.simulated, "external_command_id": cmd.external_command_id, "message": result.message}
    enqueue_event(db, "skud.command_updated", cmd.house_id, payload, now)
    if old_lock != point.lock_state or old_door != point.door_state:
        enqueue_event(db, "skud.door_state_changed", cmd.house_id, {"access_point_id": str(point.id), "connection_state": point.connection_state, "lock_state": point.lock_state, "door_state": point.door_state, "lock_until": (normalize_dt(point.lock_until).isoformat() if point.lock_until else None)}, now)
    action_text = f"Команда СКУД «{cmd.command}» на точке «{point.name}»: состояние {cmd.state}" + (" (симулятор)" if cmd.simulated else "")
    add_activity(db, text=action_text, type="skud", house_id=cmd.house_id, actor_name=cmd.requested_by_name, actor_role=principal.role if principal else None, created_at=now)
    enqueue_event(db, "activity.created", cmd.house_id, {"type": "skud", "text": action_text, "actor": cmd.requested_by_name, "created_at": now.isoformat()}, now)
    await write_audit(
        db, action="skud.door_command", entity_type="door_command", entity_id=cmd.id, house_id=cmd.house_id,
        after={"command": cmd.command, "state": cmd.state, "access_point": point.code, "reason": cmd.reason, "actor": cmd.requested_by_name,
               "simulated": cmd.simulated, "open_seconds": cmd.open_seconds, "error": cmd.error_message, "external_command_id": cmd.external_command_id,
               "lock_state": point.lock_state, "door_state": point.door_state, "early_close": cmd.command == "close"},
        actor=principal, info=info, created_at=now,
    )


async def skud_summary(db: AsyncSession, house_ids: list[uuid.UUID], *, now: datetime | None = None) -> dict:
    now = normalize_dt(now or utcnow())
    if not house_ids:
        return {"inside_now": 0, "passed_today": 0, "entered_today": 0, "exited_today": 0, "points_total": 0, "points_online": 0, "points_unknown": 0, "locks_locked": 0, "locks_unlocked": 0, "locks_unknown": 0, "doors_open": 0, "doors_closed": 0, "doors_unknown": 0, "last_entry": None, "last_exit": None, "anomalies_today": 0, "houses": []}
    points = list((await db.execute(select(AccessPoint).where(AccessPoint.house_id.in_(house_ids)))).scalars().all())
    inside = int((await db.execute(select(func.count()).select_from(Visit).where(Visit.house_id.in_(house_ids), Visit.exited_at.is_(None)))).scalar_one())
    per_house = []
    passed_today = 0
    entered_today = 0
    exited_today = 0
    anomalies_today = 0
    for hid in house_ids:
        house = await db.get(BoilerHouse, hid)
        if house is None:
            continue
        from zoneinfo import ZoneInfo
        tz = ZoneInfo(house.timezone)
        local = now.astimezone(tz)
        day_start = local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
        day_end = (local.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)).astimezone(timezone.utc)
        day_filter = (AccessEvent.house_id == hid, AccessEvent.result == "granted", AccessEvent.event_ts >= day_start, AccessEvent.event_ts < day_end, AccessEvent.is_anomaly.is_(False))
        cnt = int((await db.execute(select(func.count(AccessEvent.id)).where(*day_filter))).scalar_one())
        entered = int((await db.execute(select(func.count(AccessEvent.id)).where(*day_filter, AccessEvent.direction == "in"))).scalar_one())
        exited = int((await db.execute(select(func.count(AccessEvent.id)).where(*day_filter, AccessEvent.direction == "out"))).scalar_one())
        anom = int((await db.execute(select(func.count(AccessEvent.id)).where(AccessEvent.house_id == hid, AccessEvent.is_anomaly.is_(True), AccessEvent.event_ts >= day_start, AccessEvent.event_ts < day_end))).scalar_one())
        passed_today += cnt
        entered_today += entered
        exited_today += exited
        anomalies_today += anom
        hp = [p for p in points if p.house_id == hid]
        per_house.append({"house_id": str(hid), "inside": await count_inside(db, hid), "passed_today": cnt, "entered_today": entered, "exited_today": exited, "points": len(hp), "online": sum(1 for p in hp if p.connection_state == "online"), "unlocked": sum(1 for p in hp if p.lock_state == "unlocked")})
    last_in = (await db.execute(select(AccessEvent).where(AccessEvent.house_id.in_(house_ids), AccessEvent.direction == "in", AccessEvent.result == "granted").order_by(AccessEvent.event_ts.desc()).limit(1))).scalar_one_or_none()
    last_out = (await db.execute(select(AccessEvent).where(AccessEvent.house_id.in_(house_ids), AccessEvent.direction == "out", AccessEvent.result == "granted").order_by(AccessEvent.event_ts.desc()).limit(1))).scalar_one_or_none()

    async def _ev(e):
        if e is None:
            return None
        p = await db.get(Person, e.person_id) if e.person_id else None
        ap = await db.get(AccessPoint, e.access_point_id)
        h = await db.get(BoilerHouse, e.house_id)
        return {"person_name": p.full_name if p else "—", "access_point": ap.name if ap else "", "house": h.short_name if h else "", "house_id": str(e.house_id), "event_ts": normalize_dt(e.event_ts).isoformat(), "simulated": e.simulated}
    return {
        "inside_now": inside, "passed_today": passed_today, "entered_today": entered_today, "exited_today": exited_today,
        "points_total": len(points), "points_online": sum(1 for p in points if p.connection_state == "online"),
        "points_unknown": sum(1 for p in points if p.connection_state == "unknown"),
        "locks_locked": sum(1 for p in points if p.lock_state == "locked"), "locks_unlocked": sum(1 for p in points if p.lock_state == "unlocked"),
        "locks_unknown": sum(1 for p in points if p.lock_state == "unknown"),
        "doors_open": sum(1 for p in points if p.door_state == "open"), "doors_closed": sum(1 for p in points if p.door_state == "closed"),
        "doors_unknown": sum(1 for p in points if p.door_state == "unknown"),
        "last_entry": await _ev(last_in), "last_exit": await _ev(last_out), "anomalies_today": anomalies_today, "houses": per_house,
    }
