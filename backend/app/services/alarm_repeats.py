"""Repeats of notifications for active unacknowledged alarms.

An alarm of level ``alarm`` that stays active and is not acknowledged is re-notified (e-mail rules + sequential
alarm calling) every ``NOTIFY_ALARM_REPEAT_INTERVAL_SECONDS``, at most ``NOTIFY_ALARM_REPEAT_MAX`` times.
Repeats stop when the alarm is acknowledged, recovered, downgraded to ``warn`` or the repeat limit is reached;
an active call escalation (MIKO_PBX_ENABLED and pending/queued calls) postpones the next repeat reminder.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models.alarms import Alarm
from app.models.assets import BoilerHouse
from app.models.integrations import OutboxEvent
from app.models.notifications import AlarmCall, NotificationDelivery
from app.models.telemetry import HouseParameter
from app.services.audit import write_audit
from app.services.context import normalize_dt, utcnow
from app.services.outbox import enqueue_event


def repeat_settings(s=None) -> tuple[bool, int, int]:
    s = s or get_settings()
    return (
        bool(getattr(s, "NOTIFY_ALARM_REPEAT_ENABLED", True)),
        max(1, int(getattr(s, "NOTIFY_ALARM_REPEAT_INTERVAL_SECONDS", 600) or 600)),
        max(0, int(getattr(s, "NOTIFY_ALARM_REPEAT_MAX", 3) or 0)),
    )


def schedule_initial_repeat(alarm: Alarm, *, now: datetime | None = None, s=None) -> None:
    """Set the first repeat time for a freshly raised (or escalated) alarm-level alarm."""
    enabled, interval, max_repeats = repeat_settings(s)
    if not enabled or max_repeats <= 0 or alarm.level != "alarm" or alarm.acked_at is not None:
        return
    if getattr(alarm, "repeat_stopped_at", None) is not None:
        return
    if alarm.next_repeat_at is None:
        # Count the interval from the moment of raising/escalation (not from the old raise time of a warn alarm).
        base = normalize_dt(alarm.last_repeat_at or now or alarm.raised_at or utcnow())
        alarm.next_repeat_at = base + timedelta(seconds=interval)


async def stop_alarm_repeats(db: AsyncSession, alarm: Alarm, *, reason: str, now: datetime | None = None) -> bool:
    """Stop further repeats of an alarm (first stop reason wins). Return True when the state changed."""
    now = normalize_dt(now or utcnow())
    if alarm.repeat_stopped_at is not None:
        return False
    if alarm.level != "alarm" and int(alarm.repeat_count or 0) == 0 and alarm.next_repeat_at is None:
        return False
    alarm.repeat_stopped_at = now
    alarm.repeat_stop_reason = reason
    alarm.next_repeat_at = None
    await write_audit(
        db,
        action="alarm.repeat_stopped",
        entity_type="alarm",
        entity_id=alarm.id,
        house_id=alarm.house_id,
        after={
            "alarm_id": str(alarm.id),
            "reason": reason,
            "repeat_count": int(alarm.repeat_count or 0),
            "parameter_code": alarm.parameter_code,
        },
        actor_login="system",
        actor_role="SYSTEM",
        created_at=now,
    )
    return True


async def stop_alarm_notifications(db: AsyncSession, alarm: Alarm, *, reason: str, now: datetime | None = None) -> dict:
    """Stop repeats and the active call escalation of an alarm (acknowledged/recovered/downgraded)."""
    now = normalize_dt(now or utcnow())
    stopped = await stop_alarm_repeats(db, alarm, reason=reason, now=now)
    from app.services.call_tracking import stop_alarm_calls

    cancelled = await stop_alarm_calls(db, alarm, reason=reason, now=now)
    return {"repeat_stopped": stopped, "calls_cancelled": cancelled}


async def _request_pending(db: AsyncSession, alarm: Alarm) -> bool:
    """True when the notification request of the current cycle has not been published yet."""
    rows = list((await db.execute(
        select(OutboxEvent).where(
            OutboxEvent.event_type == "notification.requested",
            OutboxEvent.published_at.is_(None),
            OutboxEvent.house_id == alarm.house_id,
        )
    )).scalars().all())
    cycle = int(alarm.repeat_count or 0)
    for ev in rows:
        payload = ev.payload if isinstance(ev.payload, dict) else {}
        if str(payload.get("alarm_id") or "") == str(alarm.id) and int(payload.get("repeat_index") or 0) == cycle:
            return True
    return False


async def _call_in_progress(db: AsyncSession, alarm: Alarm, s) -> bool:
    """True while the sequential call escalation of the alarm is being dialed (only when MikoPBX is enabled)."""
    if not bool(getattr(s, "MIKO_PBX_ENABLED", False)):
        return False
    ac = (await db.execute(select(AlarmCall).where(AlarmCall.alarm_id == alarm.id).limit(1))).scalar_one_or_none()
    if ac is not None and ac.state == "waiting":
        # Ring escalation is in progress: the next ring is created after NOTIFY_CALL_STEP_SECONDS.
        return True
    rows = list((await db.execute(
        select(NotificationDelivery.id).where(
            NotificationDelivery.channel == "miko_pbx",
            NotificationDelivery.alarm_id == alarm.id,
            NotificationDelivery.repeat_index == int(alarm.repeat_count or 0),
            NotificationDelivery.rule_id.is_not(None),
            NotificationDelivery.status.in_(["pending", "queued"]),
        )
    )).scalars().all())
    return bool(rows)


async def _perform_repeat(db: AsyncSession, alarm: Alarm, *, now: datetime, interval: int, max_repeats: int) -> None:
    from app.services.call_tracking import cancel_pending_call_deliveries, reset_alarm_call

    idx = int(alarm.repeat_count or 0) + 1
    # Close leftover calls of the previous cycle and start a new escalation cycle from ring 0.
    cancelled = await cancel_pending_call_deliveries(db, alarm, reason="repeat", now=now)
    await reset_alarm_call(db, alarm.id, now=now)
    alarm.repeat_count = idx
    alarm.last_repeat_at = now
    if idx >= max_repeats:
        alarm.next_repeat_at = None
        await stop_alarm_repeats(db, alarm, reason="max_repeats", now=now)
    else:
        alarm.next_repeat_at = now + timedelta(seconds=interval)
    house = await db.get(BoilerHouse, alarm.house_id) if alarm.house_id else None
    house_full = (house.short_name or house.name) if house is not None else ""
    param = await db.get(HouseParameter, alarm.parameter_id) if alarm.parameter_id else None
    title = f"{(param.name if param is not None else alarm.parameter_code)}: {alarm.level}"
    payload = {
        "event_type": "alarm",
        "house_id": str(alarm.house_id),
        "house_full": house_full,
        "title": title,
        "message": alarm.message or "",
        "alarm_id": str(alarm.id),
        "repeat_index": idx,
        "is_repeat": True,
    }
    enqueue_event(db, "notification.requested", alarm.house_id, payload, now)
    await write_audit(
        db,
        action="alarm.repeat",
        entity_type="alarm",
        entity_id=alarm.id,
        house_id=alarm.house_id,
        after={
            "alarm_id": str(alarm.id),
            "parameter_code": alarm.parameter_code,
            "repeat_index": idx,
            "repeat_count": idx,
            "repeat_max": max_repeats,
            "next_repeat_at": alarm.next_repeat_at.isoformat() if alarm.next_repeat_at else None,
            "stop_reason": alarm.repeat_stop_reason,
            "cancelled_previous_calls": len(cancelled),
        },
        actor_login="system",
        actor_role="SYSTEM",
        created_at=now,
    )


async def process_alarm_repeats(db: AsyncSession, *, now: datetime | None = None) -> dict:
    """Schedule repeat notifications for due unacknowledged active alarms. Return counters."""
    s = get_settings()
    now = normalize_dt(now or utcnow())
    enabled, interval, max_repeats = repeat_settings(s)
    stmt = select(Alarm).where(Alarm.is_active.is_(True)).order_by(Alarm.raised_at, Alarm.id)
    try:
        if db.bind is not None and db.bind.dialect.name == "postgresql":
            stmt = stmt.with_for_update(skip_locked=True)
    except Exception:
        pass
    alarms = list((await db.execute(stmt)).scalars().all())
    repeated = stopped = 0
    dirty = False
    for alarm in alarms:
        if alarm.acked_at is not None or alarm.recovered_at is not None or not alarm.is_active or alarm.level != "alarm":
            reason = "acked" if alarm.acked_at is not None else ("recovered" if (alarm.recovered_at is not None or not alarm.is_active) else "downgraded")
            if alarm.repeat_stopped_at is None and (alarm.level == "alarm" or alarm.next_repeat_at is not None or int(alarm.repeat_count or 0) > 0):
                if await stop_alarm_repeats(db, alarm, reason=reason, now=now):
                    stopped += 1
            continue
        if alarm.repeat_stopped_at is not None:
            continue
        if not enabled:
            if alarm.next_repeat_at is not None and await stop_alarm_repeats(db, alarm, reason="disabled", now=now):
                stopped += 1
            continue
        if max_repeats <= 0:
            if alarm.next_repeat_at is not None and await stop_alarm_repeats(db, alarm, reason="max_repeats", now=now):
                stopped += 1
            continue
        if alarm.next_repeat_at is None:
            # Legacy/unscheduled active alarm: start counting from now to avoid an immediate repeat storm after upgrade.
            base = normalize_dt(alarm.last_repeat_at) if alarm.last_repeat_at is not None else None
            candidate = (base + timedelta(seconds=interval)) if base is not None else now
            if candidate <= now:
                candidate = now + timedelta(seconds=interval)
            alarm.next_repeat_at = candidate
            dirty = True
            if alarm.next_repeat_at > now:
                continue
        elif normalize_dt(alarm.next_repeat_at) > now:
            continue
        if int(alarm.repeat_count or 0) >= max_repeats:
            if await stop_alarm_repeats(db, alarm, reason="max_repeats", now=now):
                stopped += 1
            continue
        if await _request_pending(db, alarm):
            continue
        if await _call_in_progress(db, alarm, s):
            continue
        await _perform_repeat(db, alarm, now=now, interval=interval, max_repeats=max_repeats)
        repeated += 1
    if repeated or stopped or dirty:
        await db.commit()
    return {"repeated": repeated, "stopped": stopped}
