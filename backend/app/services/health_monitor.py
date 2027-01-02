"""Readiness probe (/health/ready) and background health monitor with PostgreSQL / Redis outage alerts.

Design:
- ``check_readiness()`` is shared by ``GET /health/ready`` and the background monitor. It never returns DSNs,
  hosts, passwords or raw driver messages — only ``ok``/``error``, latency in ms and the exception class name.
- When **Redis** fails while PostgreSQL is reachable, the monitor persists ``SystemHealthState(component='redis')``
  under ``SELECT ... FOR UPDATE`` (deduplicated across workers), creates ``OperationalEvent(kind='health_degraded',
  severity='alarm')`` for active boiler houses, enqueues one ``notification.requested(event_type='health')`` (never
  deferred by quiet hours) and writes ``AuditLog(action='health.degraded')``. Recovery writes ``health.recovered``
  and a recovery notification.
- When **PostgreSQL** itself fails, database tables cannot be written during the outage: the monitor records the
  incident in process memory, logs a critical structured event, sends a direct fallback alert via the configured
  SMTP adapter (``HEALTH_ALERT_FALLBACK_EMAILS`` plus the last cached ``health`` rule recipients), and as soon as
  PostgreSQL recovers it backfills ``health.degraded`` + ``health.recovered`` into ``system_health_states``,
  ``audit_log``, ``operational_events`` and ``outbox_events``.
"""
from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models.alarms import OperationalEvent
from app.models.assets import BoilerHouse
from app.models.infrastructure import SystemHealthState
from app.models.notifications import NotificationRule
from app.services.audit import write_audit
from app.services.context import normalize_dt, utcnow
from app.services.outbox import enqueue_event

logger = logging.getLogger("boiler_house.health")

COMPONENTS = ("postgres", "redis")


def _fresh_mem_entry() -> dict:
    return {
        "state": "ok",
        "consecutive_failures": 0,
        "last_checked_at": None,
        "last_ok_at": None,
        "last_error_at": None,
        "last_error_code": None,
        "alert_active": False,
        "alert_raised_at": None,
        "alert_resolved_at": None,
        "pending_db_raised_at": None,
        "pending_db_error_code": None,
        "pending_db_fallback_notified": False,
    }


_MEM_STATE: dict[str, dict] = {c: _fresh_mem_entry() for c in COMPONENTS}
_LAST_CHECK_AT: datetime | None = None
_CACHED_HEALTH_RECIPIENTS: list[str] = []


def reset_health_monitor_memory() -> None:
    """Reset in-memory health state (used by test fixtures)."""
    global _LAST_CHECK_AT, _CACHED_HEALTH_RECIPIENTS
    for c in COMPONENTS:
        _MEM_STATE[c] = _fresh_mem_entry()
    _LAST_CHECK_AT = None
    _CACHED_HEALTH_RECIPIENTS = []


async def check_readiness(*, s=None, db_sessionmaker=None, redis_ping_fn=None) -> dict:
    """Probe PostgreSQL (SELECT 1) and Redis (PING). Safe for public /health/ready output."""
    s = s or get_settings()
    result: dict = {"status": "ok", "postgres": "ok", "redis": "ok"}

    t0 = time.perf_counter()
    try:
        maker = db_sessionmaker
        if maker is None:
            from app.db.session import get_sessionmaker

            maker = get_sessionmaker()
        async with maker() as db:
            await db.execute(text("SELECT 1"))
        result["postgres_latency_ms"] = round((time.perf_counter() - t0) * 1000, 2)
    except Exception as exc:
        result["postgres"] = "error"
        result["status"] = "degraded"
        result["postgres_error"] = type(exc).__name__
        result["postgres_latency_ms"] = None

    t1 = time.perf_counter()
    try:
        if redis_ping_fn is not None:
            await redis_ping_fn()
        else:
            import redis.asyncio as aioredis

            r = aioredis.from_url(s.REDIS_URL, socket_connect_timeout=0.5, socket_timeout=0.5)
            try:
                await r.ping()
            finally:
                await r.aclose()
        result["redis_latency_ms"] = round((time.perf_counter() - t1) * 1000, 2)
    except Exception as exc:
        result["redis"] = "error"
        result["status"] = "degraded"
        result["redis_error"] = type(exc).__name__
        result["redis_latency_ms"] = None

    return result


def _component_label(component: str) -> str:
    return "PostgreSQL" if component == "postgres" else ("Redis" if component == "redis" else component.upper())


async def _refresh_cached_health_recipients(db: AsyncSession) -> None:
    global _CACHED_HEALTH_RECIPIENTS
    rule = (
        await db.execute(
            select(NotificationRule).where(NotificationRule.code == "health", NotificationRule.enabled.is_(True)).limit(1)
        )
    ).scalar_one_or_none()
    if rule is None:
        return
    parsed: list[str] = []
    for raw in (rule.recipients or "").replace(",", ";").split(";"):
        addr = raw.strip()
        if addr and "@" in addr and addr not in parsed:
            parsed.append(addr)
    _CACHED_HEALTH_RECIPIENTS = parsed


async def _send_direct_fallback_emails(*, subject: str, body: str, s=None) -> int:
    """Send direct emergency e-mails without the DB when PostgreSQL itself is unreachable."""
    s = s or get_settings()
    targets: list[str] = []
    for addr in [*s.health_fallback_email_list, *_CACHED_HEALTH_RECIPIENTS]:
        if addr and addr not in targets:
            targets.append(addr)
    if not targets:
        return 0
    from app.integrations.notifications.dispatch import get_channel, send_with_phrase

    ch = get_channel("email")
    if ch is None:
        return 0
    sent = 0
    for rcpt in targets:
        try:
            r = await send_with_phrase(ch, recipient=rcpt, subject=subject[:255], body=body, phrase_text=None)
            if getattr(r, "ok", False):
                sent += 1
        except Exception:
            continue
    return sent


async def _active_houses(db: AsyncSession) -> list[BoilerHouse]:
    rows = list(
        (
            await db.execute(
                select(BoilerHouse).where(BoilerHouse.is_deleted.is_(False)).order_by(BoilerHouse.code)
            )
        ).scalars().all()
    )
    return rows


async def _emit_db_health_transition(
    db: AsyncSession,
    *,
    component: str,
    transition: str,  # degraded | recovered
    error_code: str | None,
    occurred_at: datetime,
    raised_at: datetime | None = None,
    notify: bool = True,
) -> None:
    label = _component_label(component)
    houses = await _active_houses(db)
    first_house = houses[0] if houses else None

    if transition == "degraded":
        err_txt = error_code or "Unavailable"
        title = f"Авария инфраструктуры: {label} недоступен"
        message = (
            f"Проверка готовности /health/ready зафиксировала отказ компонента {label} "
            f"(код: {err_txt}, время: {occurred_at.strftime('%d.%m.%Y %H:%M:%S')} UTC)."
        )
        for h in houses:
            db.add(
                OperationalEvent(
                    house_id=h.id,
                    parameter_id=None,
                    kind="health_degraded",
                    severity="alarm",
                    title=title[:255],
                    message=message[:1024],
                    created_at=occurred_at,
                )
            )
            enqueue_event(
                db,
                "event.created",
                h.id,
                {"kind": "health_degraded", "severity": "alarm", "component": component, "error_code": err_txt, "message": message},
                occurred_at,
            )
        if notify:
            enqueue_event(
                db,
                "notification.requested",
                first_house.id if first_house is not None else None,
                {
                    "event_type": "health",
                    "house_id": str(first_house.id) if first_house is not None else None,
                    "house_full": (first_house.short_name or first_house.name) if first_house is not None else "Инфраструктура",
                    "title": title,
                    "message": message,
                    "component": component,
                },
                occurred_at,
            )
        await write_audit(
            db,
            action="health.degraded",
            entity_type="infrastructure",
            entity_id=component,
            house_id=first_house.id if first_house is not None else None,
            after={
                "component": component,
                "state": "degraded",
                "error_code": err_txt,
                "probe": "/health/ready",
            },
            actor_login="system",
            actor_role="SYSTEM",
            created_at=occurred_at,
        )
        return

    dur = int(max(0, (occurred_at - normalize_dt(raised_at)).total_seconds())) if raised_at is not None else None
    dur_txt = f" Длительность отказа: {dur} с." if dur is not None else ""
    title = f"Восстановление инфраструктуры: {label} в работе"
    message = f"Проверка /health/ready подтвердила восстановление компонента {label} ({occurred_at.strftime('%d.%m.%Y %H:%M:%S')} UTC).{dur_txt}"
    for h in houses:
        db.add(
            OperationalEvent(
                house_id=h.id,
                parameter_id=None,
                kind="health_recovered",
                severity="ok",
                title=title[:255],
                message=message[:1024],
                created_at=occurred_at,
            )
        )
        enqueue_event(
            db,
            "event.created",
            h.id,
            {"kind": "health_recovered", "severity": "ok", "component": component, "duration_seconds": dur, "message": message},
            occurred_at,
        )
    if notify:
        enqueue_event(
            db,
            "notification.requested",
            first_house.id if first_house is not None else None,
            {
                "event_type": "health",
                "house_id": str(first_house.id) if first_house is not None else None,
                "house_full": (first_house.short_name or first_house.name) if first_house is not None else "Инфраструктура",
                "title": title,
                "message": message,
                "component": component,
            },
            occurred_at,
        )
    await write_audit(
        db,
        action="health.recovered",
        entity_type="infrastructure",
        entity_id=component,
        house_id=first_house.id if first_house is not None else None,
        after={
            "component": component,
            "state": "ok",
            "alert_raised_at": normalize_dt(raised_at).isoformat() if raised_at is not None else None,
            "duration_seconds": dur,
            "probe": "/health/ready",
        },
        actor_login="system",
        actor_role="SYSTEM",
        created_at=occurred_at,
    )


async def _get_or_create_db_states(db: AsyncSession) -> dict[str, SystemHealthState]:
    stmt = select(SystemHealthState).where(SystemHealthState.component.in_(COMPONENTS))
    try:
        bind = db.get_bind()
        if bind is not None and bind.dialect.name == "postgresql":
            stmt = stmt.with_for_update()
    except Exception:
        pass
    rows = {r.component: r for r in (await db.execute(stmt)).scalars().all()}
    for comp in COMPONENTS:
        if comp not in rows:
            row = SystemHealthState(component=comp, state="ok", consecutive_failures=0, alert_active=False)
            db.add(row)
            rows[comp] = row
    await db.flush()
    return rows


def _monitored_components(s) -> set[str]:
    out: set[str] = set()
    if bool(getattr(s, "HEALTH_MONITOR_POSTGRES", True)):
        out.add("postgres")
    if bool(getattr(s, "HEALTH_MONITOR_REDIS", True)):
        out.add("redis")
    return out


async def monitor_health_once(
    db: AsyncSession | None = None,
    *,
    now: datetime | None = None,
    probe_result: dict | None = None,
    force: bool = False,
) -> dict:
    """Run one monitored /health/ready pass and emit deduplicated outage / recovery alerts."""
    global _LAST_CHECK_AT
    s = get_settings()
    now_utc = normalize_dt(now or utcnow())
    if not force and not bool(getattr(s, "HEALTH_MONITOR_ENABLED", False)):
        return {"checked": False, "reason": "disabled", "raised": 0, "resolved": 0}

    interval = max(1, int(getattr(s, "HEALTH_MONITOR_INTERVAL_SECONDS", 30) or 30))
    if not force and _LAST_CHECK_AT is not None and (now_utc - _LAST_CHECK_AT) < timedelta(seconds=interval):
        return {"checked": False, "reason": "not_due", "raised": 0, "resolved": 0}

    probe = dict(probe_result) if probe_result is not None else await check_readiness(s=s)
    _LAST_CHECK_AT = now_utc
    monitored = _monitored_components(s)
    threshold = max(1, int(getattr(s, "HEALTH_MONITOR_FAIL_THRESHOLD", 1) or 1))
    raised = 0
    resolved = 0
    fallback_emails_sent = 0

    # Branch 1: PostgreSQL itself is down -> track in memory & send direct fallback alert without touching the DB.
    if probe.get("postgres") != "ok":
        for comp in COMPONENTS:
            mem = _MEM_STATE[comp]
            mem["last_checked_at"] = now_utc
            if comp not in monitored:
                continue
            ok = probe.get(comp) == "ok"
            if ok:
                mem["consecutive_failures"] = 0
                mem["last_ok_at"] = now_utc
                if mem["alert_active"]:
                    mem["state"] = "ok"
                    mem["alert_active"] = False
                    mem["alert_resolved_at"] = now_utc
                    resolved += 1
            else:
                err_code = str(probe.get(f"{comp}_error") or "Unavailable")[:64]
                mem["consecutive_failures"] = int(mem["consecutive_failures"] or 0) + 1
                mem["last_error_at"] = now_utc
                mem["last_error_code"] = err_code
                if mem["consecutive_failures"] >= threshold and not mem["alert_active"]:
                    mem["state"] = "degraded"
                    mem["alert_active"] = True
                    mem["alert_raised_at"] = now_utc
                    mem["alert_resolved_at"] = None
                    mem["pending_db_raised_at"] = now_utc
                    mem["pending_db_error_code"] = err_code
                    raised += 1
                    label = _component_label(comp)
                    logger.critical("health.degraded", extra={"component": comp, "error_code": err_code})
                    subj = f"[Инфраструктура] Авария: {label} недоступен"
                    body = (
                        f"Проверка /health/ready зафиксировала недоступность {label} "
                        f"(код: {err_code}, время: {now_utc.strftime('%d.%m.%Y %H:%M:%S')} UTC)."
                    )
                    sent_now = await _send_direct_fallback_emails(subject=subj, body=body, s=s)
                    fallback_emails_sent += sent_now
                    mem["pending_db_fallback_notified"] = sent_now > 0
        return {
            "checked": True,
            "probe": probe,
            "raised": raised,
            "resolved": resolved,
            "fallback_emails_sent": fallback_emails_sent,
            "db_persisted": False,
        }

    # Branch 2: PostgreSQL is healthy -> persist state transitions, events, notifications and audit in DB.
    own_session = False
    session = db
    if session is None:
        from app.db.session import get_sessionmaker

        session = get_sessionmaker()()
        own_session = True

    try:
        await _refresh_cached_health_recipients(session)
        rows = await _get_or_create_db_states(session)
        for comp in COMPONENTS:
            row = rows[comp]
            mem = _MEM_STATE[comp]
            row.last_checked_at = now_utc
            mem["last_checked_at"] = now_utc

            # Backfill an incident that happened while PostgreSQL was down.
            pending_at = mem.get("pending_db_raised_at")
            pending_err = mem.get("pending_db_error_code")
            pending_notified = bool(mem.get("pending_db_fallback_notified"))
            if pending_at is not None:
                mem["pending_db_raised_at"] = None
                mem["pending_db_error_code"] = None
                mem["pending_db_fallback_notified"] = False
                if not row.alert_active:
                    row.state = "degraded"
                    row.alert_active = True
                    row.alert_raised_at = pending_at
                    row.last_error_at = pending_at
                    row.last_error_code = pending_err
                    # If direct fallback emails were already sent while PostgreSQL was down, backfill audit + event without a duplicate outage email.
                    await _emit_db_health_transition(
                        session,
                        component=comp,
                        transition="degraded",
                        error_code=pending_err,
                        occurred_at=pending_at,
                        notify=not pending_notified,
                    )

            if comp not in monitored:
                if row.alert_active:
                    prev_raised = row.alert_raised_at
                    row.state = "ok"
                    row.consecutive_failures = 0
                    row.alert_active = False
                    row.alert_resolved_at = now_utc
                    mem["state"] = "ok"
                    mem["alert_active"] = False
                    mem["alert_resolved_at"] = now_utc
                    await _emit_db_health_transition(
                        session,
                        component=comp,
                        transition="recovered",
                        error_code=None,
                        occurred_at=now_utc,
                        raised_at=prev_raised,
                    )
                    resolved += 1
                continue

            if probe.get(comp) == "ok":
                row.consecutive_failures = 0
                row.last_ok_at = now_utc
                mem["consecutive_failures"] = 0
                mem["last_ok_at"] = now_utc
                if row.alert_active:
                    prev_raised = row.alert_raised_at
                    row.state = "ok"
                    row.alert_active = False
                    row.alert_resolved_at = now_utc
                    mem["state"] = "ok"
                    mem["alert_active"] = False
                    mem["alert_resolved_at"] = now_utc
                    await _emit_db_health_transition(
                        session,
                        component=comp,
                        transition="recovered",
                        error_code=None,
                        occurred_at=now_utc,
                        raised_at=prev_raised,
                    )
                    resolved += 1
                else:
                    row.state = "ok"
                    mem["state"] = "ok"
            else:
                err_code = str(probe.get(f"{comp}_error") or "Unavailable")[:64]
                row.consecutive_failures = int(row.consecutive_failures or 0) + 1
                row.last_error_at = now_utc
                row.last_error_code = err_code
                mem["consecutive_failures"] = row.consecutive_failures
                mem["last_error_at"] = now_utc
                mem["last_error_code"] = err_code
                if row.consecutive_failures >= threshold and not row.alert_active:
                    row.state = "degraded"
                    row.alert_active = True
                    row.alert_raised_at = now_utc
                    row.alert_resolved_at = None
                    mem["state"] = "degraded"
                    mem["alert_active"] = True
                    mem["alert_raised_at"] = now_utc
                    mem["alert_resolved_at"] = None
                    logger.error("health.degraded", extra={"component": comp, "error_code": err_code})
                    await _emit_db_health_transition(
                        session,
                        component=comp,
                        transition="degraded",
                        error_code=err_code,
                        occurred_at=now_utc,
                    )
                    raised += 1

        await session.commit()
        return {
            "checked": True,
            "probe": probe,
            "raised": raised,
            "resolved": resolved,
            "fallback_emails_sent": fallback_emails_sent,
            "db_persisted": True,
        }
    finally:
        if own_session:
            await session.close()


def _state_item_out(component: str, row: SystemHealthState | None) -> dict:
    mem = _MEM_STATE.get(component) or _fresh_mem_entry()
    if row is not None:
        return {
            "component": component,
            "label": _component_label(component),
            "state": row.state or "ok",
            "consecutive_failures": int(row.consecutive_failures or 0),
            "alert_active": bool(row.alert_active),
            "last_checked_at": normalize_dt(row.last_checked_at) if row.last_checked_at else None,
            "last_ok_at": normalize_dt(row.last_ok_at) if row.last_ok_at else None,
            "last_error_at": normalize_dt(row.last_error_at) if row.last_error_at else None,
            "last_error_code": row.last_error_code,
            "alert_raised_at": normalize_dt(row.alert_raised_at) if row.alert_raised_at else None,
            "alert_resolved_at": normalize_dt(row.alert_resolved_at) if row.alert_resolved_at else None,
        }
    return {
        "component": component,
        "label": _component_label(component),
        "state": mem["state"],
        "consecutive_failures": int(mem["consecutive_failures"] or 0),
        "alert_active": bool(mem["alert_active"]),
        "last_checked_at": mem["last_checked_at"],
        "last_ok_at": mem["last_ok_at"],
        "last_error_at": mem["last_error_at"],
        "last_error_code": mem["last_error_code"],
        "alert_raised_at": mem["alert_raised_at"],
        "alert_resolved_at": mem["alert_resolved_at"],
    }


async def health_monitor_status(db: AsyncSession) -> dict:
    """Safe /health/ready + monitor state snapshot for the admin Infrastructure page."""
    s = get_settings()
    probe = await check_readiness(s=s)
    rows = {r.component: r for r in (await db.execute(select(SystemHealthState))).scalars().all()}
    return {
        "enabled": bool(s.HEALTH_MONITOR_ENABLED),
        "interval_seconds": int(s.HEALTH_MONITOR_INTERVAL_SECONDS),
        "fail_threshold": int(s.HEALTH_MONITOR_FAIL_THRESHOLD),
        "monitor_postgres": bool(s.HEALTH_MONITOR_POSTGRES),
        "monitor_redis": bool(s.HEALTH_MONITOR_REDIS),
        "fallback_emails_configured": len(s.health_fallback_email_list),
        "ready": probe,
        "components": [_state_item_out(c, rows.get(c)) for c in COMPONENTS],
    }
