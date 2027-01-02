"""Monitoring of integration data sources (PLC): heartbeat, counters, telemetry freshness and the
"нет данных с ПЛК" alert.

Rules:
- An active telemetry source (scope ``telemetry:write``, monitor_enabled=true) with at least one bound
  boiler house is monitored. Freshness is measured by the last accepted telemetry sample
  (``last_telemetry_at``), or ``created_at`` when no data has arrived yet.
- Heartbeats (``POST /api/v1/integrations/{code}/heartbeat``) confirm liveness only: they never hide missing
  telemetry data.
- When the threshold is exceeded an alert is raised once (alert_state=no_data), an OperationalEvent is
  created for every bound house, one ``notification.requested`` (event_type=source) and one audit record
  ``source.no_data`` are written. Repeated background passes do not duplicate the alert.
- When accepted telemetry arrives again (or the source is disabled / monitoring is switched off / it has no
  bound houses) the alert is resolved automatically (alert_state=ok, audit ``source.no_data_resolved``).
- No secrets (tokens, hashes) are stored in counters, audit records, events or notifications.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models.accounts import IntegrationCredential
from app.models.alarms import OperationalEvent
from app.models.assets import BoilerHouse
from app.services.audit import write_audit
from app.services.context import normalize_dt, utcnow
from app.services.outbox import enqueue_event

STATUS_OK = "ok"
STATUS_NO_DATA = "no_data"
STATUS_DISABLED = "disabled"
STATUS_UNMONITORED = "unmonitored"

TELEMETRY_SCOPE = "telemetry:write"


def _iso(dt: datetime | None) -> str | None:
    return normalize_dt(dt).isoformat() if dt is not None else None


def source_timeout_seconds(cred: IntegrationCredential, s=None) -> int:
    s = s or get_settings()
    custom = getattr(cred, "no_data_timeout_seconds", None)
    if custom is not None and int(custom) > 0:
        return int(custom)
    return max(1, int(getattr(s, "SOURCE_NO_DATA_TIMEOUT_SECONDS", 300) or 300))


async def bound_houses(db: AsyncSession, cred: IntegrationCredential) -> list[BoilerHouse]:
    """Active (not deleted) boiler houses bound to the credential, sorted by code."""
    ids: list[uuid.UUID] = []
    for raw in cred.house_ids or []:
        try:
            ids.append(uuid.UUID(str(raw)))
        except Exception:
            continue
    if not ids:
        return []
    rows = list((await db.execute(select(BoilerHouse).where(BoilerHouse.id.in_(ids), BoilerHouse.is_deleted.is_(False)))).scalars().all())
    return sorted(rows, key=lambda h: (h.code, str(h.id)))


async def bound_house_ids(db: AsyncSession, cred: IntegrationCredential) -> set[uuid.UUID]:
    return {h.id for h in await bound_houses(db, cred)}


def _is_telemetry_source(cred: IntegrationCredential) -> bool:
    return TELEMETRY_SCOPE in (cred.scopes or [])


def _is_monitored(cred: IntegrationCredential, houses: list[BoilerHouse], s=None) -> bool:
    s = s or get_settings()
    return bool(
        getattr(s, "SOURCE_MONITORING_ENABLED", True)
        and cred.is_active
        and getattr(cred, "monitor_enabled", True)
        and _is_telemetry_source(cred)
        and houses
    )


def _reference_time(cred: IntegrationCredential) -> datetime | None:
    raw = cred.last_telemetry_at or cred.created_at
    return normalize_dt(raw) if raw is not None else None


def _is_overdue(cred: IntegrationCredential, *, now: datetime, timeout: int) -> bool:
    ref = _reference_time(cred)
    if ref is None:
        return False
    return (normalize_dt(now) - ref) > timedelta(seconds=timeout)


# ---------------- Counters (called by the integration endpoints) ----------------

def mark_request(cred: IntegrationCredential) -> None:
    cred.request_count = int(cred.request_count or 0) + 1


def mark_error(cred: IntegrationCredential, *, code: str, message: str, now: datetime | None = None) -> None:
    now = normalize_dt(now or utcnow())
    cred.error_count = int(cred.error_count or 0) + 1
    cred.last_error_at = now
    cred.last_error_code = str(code or "ERROR")[:64]
    cred.last_error_message = str(message or "")[:500] or None


def mark_auth_failure(cred: IntegrationCredential, *, code: str, message: str, now: datetime | None = None) -> None:
    now = normalize_dt(now or utcnow())
    cred.auth_failure_count = int(cred.auth_failure_count or 0) + 1
    mark_error(cred, code=code, message=message, now=now)


def mark_success(cred: IntegrationCredential) -> None:
    cred.success_count = int(cred.success_count or 0) + 1


def record_heartbeat(cred: IntegrationCredential, *, now: datetime | None = None) -> None:
    now = normalize_dt(now or utcnow())
    cred.heartbeat_count = int(cred.heartbeat_count or 0) + 1
    cred.last_heartbeat_at = now
    mark_success(cred)


def record_telemetry(cred: IntegrationCredential, result: dict, *, now: datetime | None = None) -> None:
    """Account a processed telemetry batch (counters and freshness of accepted data)."""
    now = normalize_dt(now or utcnow())
    accepted = int(result.get("accepted") or 0)
    rejected = int(result.get("rejected") or 0)
    mark_success(cred)
    cred.telemetry_batches = int(cred.telemetry_batches or 0) + 1
    cred.samples_accepted = int(cred.samples_accepted or 0) + accepted
    cred.samples_rejected = int(cred.samples_rejected or 0) + rejected
    if accepted > 0:
        cred.last_telemetry_at = now
    if rejected > 0:
        # Rejected samples are not request errors (error_count is for failed requests), but the source operator
        # must see why its data was rejected. Only the error code from the ingest result is stored, never values.
        errs = result.get("errors") if isinstance(result, dict) else None
        first_err = errs[0] if isinstance(errs, list) and errs and isinstance(errs[0], dict) else {}
        code = str(first_err.get("error") or "SAMPLES_REJECTED")[:64]
        cred.last_error_at = now
        cred.last_error_code = code
        cred.last_error_message = f"Отклонено отсчётов: {rejected} из {accepted + rejected} ({code})"[:500]


# ---------------- Alert lifecycle ----------------

async def resolve_source_alert(db: AsyncSession, cred: IntegrationCredential, *, reason: str = "telemetry_resumed", now: datetime | None = None) -> bool:
    """Resolve the "no data" alert of a source. The caller commits the transaction."""
    if (cred.alert_state or "ok") != STATUS_NO_DATA:
        return False
    now = normalize_dt(now or utcnow())
    raised_at = normalize_dt(cred.alert_raised_at) if cred.alert_raised_at is not None else None
    cred.alert_state = STATUS_OK
    cred.alert_resolved_at = now
    await write_audit(
        db,
        action="source.no_data_resolved",
        entity_type="integration",
        entity_id=cred.id,
        after={
            "source_code": cred.code,
            "source_name": cred.name,
            "reason": reason,
            "alert_raised_at": _iso(raised_at),
            "duration_seconds": int((now - raised_at).total_seconds()) if raised_at is not None else None,
            "last_telemetry_at": _iso(cred.last_telemetry_at),
        },
        actor_login="system",
        actor_role="SYSTEM",
        created_at=now,
    )
    return True


async def raise_source_alert(db: AsyncSession, cred: IntegrationCredential, houses: list[BoilerHouse], *, now: datetime, timeout: int) -> None:
    """Raise the "no data" alert once: operational events, notification request, audit. The caller commits."""
    now = normalize_dt(now)
    houses = sorted(houses, key=lambda h: (h.code, str(h.id)))
    if not houses:
        return
    last_dt = normalize_dt(cred.last_telemetry_at) if cred.last_telemetry_at is not None else None
    if last_dt is not None:
        age_txt = f"{int(max(0, (now - last_dt).total_seconds()))} с назад"
        last_txt = f"последние данные {last_dt.strftime('%d.%m.%Y %H:%M:%S')} UTC ({age_txt})"
    else:
        last_txt = "данные ещё не поступали"
    names = ", ".join(f"{h.code} ({h.short_name or h.name})" for h in houses)
    message = f"Источник «{cred.name}» ({cred.code}) не передаёт телеметрию: {last_txt}. Порог: {timeout} с. Объекты: {names}."[:900]
    title = f"Нет данных с ПЛК: {cred.name}"[:200]

    cred.alert_state = STATUS_NO_DATA
    cred.alert_raised_at = now
    cred.alert_resolved_at = None

    for h in houses:
        db.add(OperationalEvent(
            house_id=h.id,
            parameter_id=None,
            kind="source_no_data",
            severity="warn",
            title="Нет данных с ПЛК"[:255],
            message=message[:1024],
            created_at=now,
        ))
        enqueue_event(db, "event.created", h.id, {"kind": "source_no_data", "severity": "warn", "source_code": cred.code, "source_name": cred.name, "message": message}, now)

    first = houses[0]
    enqueue_event(
        db,
        "notification.requested",
        first.id,
        {
            "event_type": "source",
            "house_id": str(first.id),
            "house_full": first.short_name or first.name,
            "title": title,
            "message": message,
            "source_code": cred.code,
        },
        now,
    )
    await write_audit(
        db,
        action="source.no_data",
        entity_type="integration",
        entity_id=cred.id,
        house_id=first.id,
        after={
            "source_code": cred.code,
            "source_name": cred.name,
            "last_telemetry_at": _iso(last_dt),
            "timeout_seconds": timeout,
            "houses": [{"id": str(h.id), "code": h.code, "name": h.name} for h in houses],
        },
        actor_login="system",
        actor_role="SYSTEM",
        created_at=now,
    )


def _resolve_reason(cred: IntegrationCredential, *, monitored: bool, houses: list[BoilerHouse]) -> str:
    if not cred.is_active:
        return "source_disabled"
    if not getattr(cred, "monitor_enabled", True):
        return "monitoring_disabled"
    if not _is_telemetry_source(cred):
        return "not_telemetry_source"
    if not houses:
        return "no_houses"
    if not bool(getattr(get_settings(), "SOURCE_MONITORING_ENABLED", True)):
        return "monitoring_disabled"
    return "timeout_not_exceeded"


async def reconcile_source_alert(db: AsyncSession, cred: IntegrationCredential, *, now: datetime | None = None, s=None) -> bool:
    """Resolve the active alert of one source when it is no longer monitored or no longer overdue.

    The caller commits the transaction."""
    s = s or get_settings()
    now = normalize_dt(now or utcnow())
    if (cred.alert_state or "ok") != STATUS_NO_DATA:
        return False
    houses = await bound_houses(db, cred)
    monitored = _is_monitored(cred, houses, s)
    timeout = source_timeout_seconds(cred, s)
    if monitored and _is_overdue(cred, now=now, timeout=timeout):
        return False
    ref = _reference_time(cred)
    raised_at = normalize_dt(cred.alert_raised_at) if cred.alert_raised_at is not None else None
    if not monitored:
        reason = _resolve_reason(cred, monitored=monitored, houses=houses)
    elif ref is not None and raised_at is not None and ref > raised_at:
        reason = "telemetry_resumed"
    else:
        reason = "timeout_not_exceeded"
    return await resolve_source_alert(db, cred, reason=reason, now=now)


async def check_sources(db: AsyncSession, *, now: datetime | None = None) -> dict:
    """Background pass: raise/resolve "no data from PLC" alerts. Returns counters."""
    s = get_settings()
    now = normalize_dt(now or utcnow())
    stmt = select(IntegrationCredential).order_by(IntegrationCredential.code)
    try:
        bind = db.get_bind()
        if bind is not None and bind.dialect.name == "postgresql":
            stmt = stmt.with_for_update(skip_locked=True)
    except Exception:
        pass
    creds = list((await db.execute(stmt)).scalars().all())
    # Preload the bound houses for every referenced house_id in one query.
    all_ids: set[uuid.UUID] = set()
    for cred in creds:
        for raw in cred.house_ids or []:
            try:
                all_ids.add(uuid.UUID(str(raw)))
            except Exception:
                continue
    houses_by_id: dict[uuid.UUID, BoilerHouse] = {}
    if all_ids:
        rows = list((await db.execute(select(BoilerHouse).where(BoilerHouse.id.in_(all_ids), BoilerHouse.is_deleted.is_(False)))).scalars().all())
        houses_by_id = {h.id: h for h in rows}

    checked = raised = resolved = 0
    for cred in creds:
        houses: list[BoilerHouse] = []
        for raw in cred.house_ids or []:
            try:
                h = houses_by_id.get(uuid.UUID(str(raw)))
            except Exception:
                h = None
            if h is not None:
                houses.append(h)
        houses.sort(key=lambda h: (h.code, str(h.id)))
        monitored = _is_monitored(cred, houses, s)
        timeout = source_timeout_seconds(cred, s)
        overdue = monitored and _is_overdue(cred, now=now, timeout=timeout)
        active_alert = (cred.alert_state or "ok") == STATUS_NO_DATA
        if active_alert:
            if not monitored:
                if await resolve_source_alert(db, cred, reason=_resolve_reason(cred, monitored=monitored, houses=houses), now=now):
                    resolved += 1
                continue
            if not overdue:
                ref = _reference_time(cred)
                raised_at = normalize_dt(cred.alert_raised_at) if cred.alert_raised_at is not None else None
                reason = "telemetry_resumed" if (ref is not None and raised_at is not None and ref > raised_at) else "timeout_not_exceeded"
                if await resolve_source_alert(db, cred, reason=reason, now=now):
                    resolved += 1
                continue
        if not monitored:
            continue
        checked += 1
        if overdue and not active_alert:
            await raise_source_alert(db, cred, houses, now=now, timeout=timeout)
            raised += 1
    # Always finish the transaction: the SELECT ... FOR UPDATE row locks must not be kept until the caller
    # commits something else (and read-only passes have nothing to persist anyway).
    await db.commit()
    active = sum(1 for c in creds if (c.alert_state or "ok") == STATUS_NO_DATA)
    return {"checked": checked, "raised": raised, "resolved": resolved, "active": active, "now": now}


def source_status_item(cred: IntegrationCredential, houses: list[BoilerHouse], *, now: datetime | None = None, s=None) -> dict:
    """Safe description of a source for the admin API (never exposes the token hash or token)."""
    s = s or get_settings()
    now = normalize_dt(now or utcnow())
    houses = sorted(houses, key=lambda h: (h.code, str(h.id)))
    timeout = source_timeout_seconds(cred, s)
    monitored = _is_monitored(cred, houses, s)
    overdue = monitored and _is_overdue(cred, now=now, timeout=timeout)
    alert_active = (cred.alert_state or "ok") == STATUS_NO_DATA
    if not cred.is_active:
        status = STATUS_DISABLED
    elif monitored and (alert_active or overdue):
        status = STATUS_NO_DATA
    elif not monitored:
        status = STATUS_UNMONITORED
    else:
        status = STATUS_OK
    last_tel = normalize_dt(cred.last_telemetry_at) if cred.last_telemetry_at is not None else None
    last_hb = normalize_dt(cred.last_heartbeat_at) if cred.last_heartbeat_at is not None else None
    last_used = normalize_dt(cred.last_used_at) if cred.last_used_at is not None else None
    last_err_at = normalize_dt(cred.last_error_at) if cred.last_error_at is not None else None
    raised_at = normalize_dt(cred.alert_raised_at) if cred.alert_raised_at is not None else None
    resolved_at = normalize_dt(cred.alert_resolved_at) if cred.alert_resolved_at is not None else None
    age = int(max(0, (now - last_tel).total_seconds())) if last_tel is not None else None
    return {
        "id": str(cred.id),
        "code": cred.code,
        "name": cred.name,
        "description": cred.description,
        "is_active": bool(cred.is_active),
        "monitor_enabled": bool(getattr(cred, "monitor_enabled", True)),
        "scopes": list(cred.scopes or []),
        "house_ids": list(cred.house_ids or []),
        "bound_houses": [{"id": str(h.id), "code": h.code, "name": h.name, "short_name": h.short_name} for h in houses],
        "monitored": monitored,
        "status": status,
        "timeout_seconds": timeout,
        "last_used_at": last_used,
        "last_heartbeat_at": last_hb,
        "last_telemetry_at": last_tel,
        "last_telemetry_age_seconds": age,
        "last_error_at": last_err_at,
        "last_error_code": cred.last_error_code,
        "last_error_message": cred.last_error_message,
        "alert_state": cred.alert_state or STATUS_OK,
        "alert_raised_at": raised_at,
        "alert_resolved_at": resolved_at,
        "counters": {
            "requests": int(cred.request_count or 0),
            "success": int(cred.success_count or 0),
            "errors": int(cred.error_count or 0),
            "auth_failures": int(cred.auth_failure_count or 0),
            "heartbeats": int(cred.heartbeat_count or 0),
            "telemetry_batches": int(cred.telemetry_batches or 0),
            "samples_accepted": int(cred.samples_accepted or 0),
            "samples_rejected": int(cred.samples_rejected or 0),
        },
        "telemetry_batches": int(cred.telemetry_batches or 0),
        "samples_accepted": int(cred.samples_accepted or 0),
        "samples_rejected": int(cred.samples_rejected or 0),
        "heartbeat_count": int(cred.heartbeat_count or 0),
    }


def status_counts(items: list[dict]) -> dict[str, int]:
    """Summary counters for the source-status page: number of sources in each state."""
    counts = {STATUS_OK: 0, STATUS_NO_DATA: 0, STATUS_DISABLED: 0, STATUS_UNMONITORED: 0}
    for item in items:
        st = item.get("status")
        if st in counts:
            counts[st] += 1
    return counts


def user_source_item(cred: IntegrationCredential, houses: list[BoilerHouse], *, now: datetime | None = None, s=None) -> dict:
    """Safe description for the dashboard user API: status and freshness only, for accessible houses.

    Internal diagnostics (error messages, counters, scopes, credential flags) are not exposed to regular users."""
    full = source_status_item(cred, houses, now=now, s=s)
    keys = (
        "id", "code", "name", "status", "monitored", "timeout_seconds",
        "last_heartbeat_at", "last_telemetry_at", "last_telemetry_age_seconds",
        "alert_state", "alert_raised_at", "alert_resolved_at", "bound_houses",
    )
    return {k: full[k] for k in keys}
