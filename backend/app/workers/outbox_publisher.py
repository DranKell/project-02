"""Outbox publisher: reads unpublished outbox events, publishes them to WebSocket subscribers and runs notification fan-out."""
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.assets import BoilerHouse
from app.models.integrations import OutboxEvent
from app.services.context import utcnow
from app.services.notifications import process_due_deliveries, process_notification_request
from app.services.outbox import envelope, fetch_unpublished
from app.websocket.hub import hub


async def publish_outbox(db: AsyncSession, *, limit: int = 200, use_hub: bool = True) -> int:
    """Publish unpublished outbox events and mark them. Return the number of published events."""
    events = await fetch_unpublished(db, limit=limit)
    published = 0
    for ev in events:
        if ev.event_type == "notification.requested":
            try:
                payload = ev.payload if isinstance(ev.payload, dict) else {}
                created = await process_notification_request(
                    db, payload, now=utcnow(),
                    is_repeat=bool(payload.get("is_repeat")),
                    repeat_index=int(payload.get("repeat_index") or 0),
                )
                await db.flush()
                for d in created:
                    if d.channel == "miko_pbx" and d.rule_id is not None:
                        # Alarm calls are dialed strictly one by one by dispatch_sequential_calls (below):
                        # exactly one delivery of the alarm is the "first number in line".
                        if await _is_first_in_line(db, d):
                            await attempt_immediately(db, d)
                        continue
                    # Deliver in-process for pending records; workers also pick them up
                    await attempt_immediately(db, d)
            except Exception as exc:
                ev.last_error = type(exc).__name__
        env = envelope(ev)
        if use_hub:
            await hub.publish(env)
        ev.published_at = utcnow()
        ev.attempts += 1
        published += 1
    await db.commit()
    return published


async def attempt_immediately(db: AsyncSession, delivery) -> None:
    from app.integrations.notifications.dispatch import get_channel
    ch = get_channel(delivery.channel)
    if ch is None:
        return
    # Non-blocking quick attempt only for adapters that are not configured: keep the pending state for the retry loop
    from app.core.config import get_settings
    s = get_settings()
    if delivery.channel == "email" and not s.SMTP_HOST:
        return
    if delivery.channel == "max":
        return
    if delivery.channel == "miko_pbx" and not s.MIKO_PBX_ENABLED:
        return
    from app.services.notifications import attempt_delivery
    if delivery.channel == "miko_pbx":
        # Sequential dialing: exactly one call in flight per alarm. Refuse to dial when another delivery of the
        # same alarm is already queued (being dialed) or was answered.
        if not await _can_dial_now(db, delivery, s):
            return
        await attempt_delivery(db, delivery, channel_override=ch, call_meta=_call_meta(delivery))
        # The PBX rejected the Originate (error before ringing): mark the call failed right away so the
        # sequential dispatcher moves to the next number without waiting NOTIFY_CALL_STEP_SECONDS.
        if delivery.status == "retrying" and delivery.call_state in (None, "pending"):
            delivery.call_state = "failed"
            delivery.call_ended_at = delivery.updated_at or utcnow()
    else:
        await attempt_delivery(db, delivery, channel_override=ch)


async def _is_first_in_line(db: AsyncSession, delivery) -> bool:
    """True when this pending call delivery is the first (by time, id) among pending calls of the same alarm."""
    from sqlalchemy import select

    from app.models.notifications import NotificationDelivery
    from app.services.call_tracking import _delivery_meta

    alarm_id, _ = await _delivery_meta(db, delivery)
    if alarm_id is None:
        return True
    rows = list((await db.execute(
        select(NotificationDelivery).where(NotificationDelivery.channel == "miko_pbx", NotificationDelivery.house_id == delivery.house_id, NotificationDelivery.rule_id.is_not(None), NotificationDelivery.status == "pending")
    )).scalars().all())
    # Only the deliveries of the same repeat cycle compete: a new repeat cycle starts from ring 0 again.
    cycle = int(getattr(delivery, "repeat_index", 0) or 0)
    # Scheduled on-duty specialists have a smaller call_order and are dialed first; created_at/id break ties.
    mine = (int(delivery.escalation_level or 0), int(getattr(delivery, "call_order", 0) or 0), delivery.created_at, str(delivery.id))
    for o in rows:
        if o.id == delivery.id:
            continue
        if int(getattr(o, "repeat_index", 0) or 0) != cycle:
            continue
        o_alarm, _ = await _delivery_meta(db, o)
        if o_alarm != alarm_id:
            continue
        if (int(o.escalation_level or 0), int(getattr(o, "call_order", 0) or 0), o.created_at, str(o.id)) < mine:
            return False
    return True


def _call_meta(delivery) -> dict:
    meta = getattr(delivery, "tts_text", None)
    return dict(meta) if isinstance(meta, dict) else {}


async def _can_dial_now(db: AsyncSession, delivery, s) -> bool:
    """One number at a time per alarm: no other call of the same alarm is queued or answered."""
    from sqlalchemy import select

    from app.models.notifications import AlarmCall, NotificationDelivery
    from app.services.call_tracking import _delivery_meta

    alarm_id, level = await _delivery_meta(db, delivery)
    if alarm_id is None:
        # Not linked to an alarm (manual test call): allow it.
        return True
    ac = (await db.execute(select(AlarmCall).where(AlarmCall.alarm_id == alarm_id).limit(1))).scalar_one_or_none()
    if ac is not None and ac.state in ("answered", "closed", "exhausted"):
        from app.services.call_tracking import close_reason_text

        delivery.status = "failed"
        delivery.call_state = "skipped"
        if ac.state == "answered":
            delivery.last_error = close_reason_text(ac.close_reason, "Авария уже подтверждена другим специалистом — звонок не выполнялся")
        elif ac.state == "closed":
            delivery.last_error = close_reason_text(ac.close_reason, "Обзвон по аварии закрыт")
        else:
            delivery.last_error = "Обзвон по аварии завершён"
        return False
    cycle = int(getattr(delivery, "repeat_index", 0) or 0)
    siblings = list((await db.execute(
        select(NotificationDelivery).where(
            NotificationDelivery.channel == "miko_pbx", NotificationDelivery.house_id == delivery.house_id,
            NotificationDelivery.rule_id.is_not(None), NotificationDelivery.id != delivery.id,
            NotificationDelivery.repeat_index == cycle, NotificationDelivery.status.in_(["queued", "answered"]),
        )
    )).scalars().all())
    for o in siblings:
        o_alarm, _ = await _delivery_meta(db, o)
        if o_alarm == alarm_id:
            delivery.next_attempt_at = utcnow()
            return False
    return True


async def run_background_once(db: AsyncSession, *, use_hub: bool = True, heavy: bool = True, healthchecks: bool = True) -> dict:
    """One background pass: publish the outbox, process deliveries, dial alarm calls one by one (escalation),
    close expired locks, check cameras, monitor /health/ready, run scheduled backups, build aggregates."""
    from app.services.alarm_repeats import process_alarm_repeats
    from app.services.backup import run_scheduled_backup_if_due
    from app.services.camera_health import run_camera_healthchecks
    from app.services.energy import build_energy_aggregates
    from app.services.health_monitor import monitor_health_once
    from app.services.skud import auto_close_expired
    from app.services.source_monitoring import check_sources
    from app.services.telemetry import build_aggregates
    repeats = {"repeated": 0, "stopped": 0}
    try:
        # Repeat reminders for active unacknowledged alarms are enqueued before the outbox pass so that the first
        # repeat call is dialed in the same background iteration.
        repeats = await process_alarm_repeats(db)
    except Exception:
        await db.rollback()
    sources = {"checked": 0, "raised": 0, "resolved": 0, "active": 0}
    try:
        # "No data from PLC" alerts are raised/resolved before the outbox pass so the notification request is
        # delivered in the same background iteration.
        sources = await check_sources(db)
    except Exception:
        await db.rollback()
    health_mon = {"checked": False, "raised": 0, "resolved": 0}
    try:
        # Monitored /health/ready check runs before publish_outbox so health outage/recovery alerts are sent right away.
        health_mon = await monitor_health_once(db)
    except Exception:
        try:
            await db.rollback()
        except Exception:
            pass
    published = await publish_outbox(db, use_hub=use_hub)
    deliveries = await process_due_deliveries(db)
    call_result = {"dialed": 0, "escalated": 0, "unanswered_closed": 0}
    try:
        from app.services.call_tracking import dispatch_sequential_calls, finalize_unanswered

        call_result["unanswered_closed"] = await finalize_unanswered(db)
        r = await dispatch_sequential_calls(db)
        call_result["dialed"] = r.get("dialed", 0)
        call_result["escalated"] = r.get("escalated", 0)
    except Exception:
        await db.rollback()
    closed = await auto_close_expired(db)
    cameras = {"cameras_checked": 0, "cameras_failed": 0}
    if healthchecks:
        try:
            cameras = await run_camera_healthchecks(db)
        except Exception:
            # A failing camera must never block notifications, locks or aggregates.
            await db.rollback()
    aggs = eaggs = 0
    backup_res = {"ran": False, "reason": "skipped_light_pass"}
    if heavy:
        aggs = await build_aggregates(db)
        eaggs = await build_energy_aggregates(db)
        try:
            backup_res = await run_scheduled_backup_if_due(db)
        except Exception:
            await db.rollback()
    return {
        "outbox_published": published, "deliveries": deliveries, "locks_closed": closed,
        "aggregates": aggs, "energy_aggregates": eaggs, "alarm_repeats": repeats,
        "source_monitoring": sources, "health_monitoring": health_mon, "scheduled_backup": backup_res,
        "_call_result": call_result, **cameras,
    }
