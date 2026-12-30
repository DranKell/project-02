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
                created = await process_notification_request(db, ev.payload, now=utcnow())
                await db.flush()
                for d in created:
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
    await attempt_delivery(db, delivery, channel_override=ch)


async def run_background_once(db: AsyncSession, *, use_hub: bool = True, heavy: bool = True, healthchecks: bool = True) -> dict:
    """One background pass: publish the outbox, process deliveries, close expired locks, check cameras, build aggregates."""
    from app.services.camera_health import run_camera_healthchecks
    from app.services.energy import build_energy_aggregates
    from app.services.skud import auto_close_expired
    from app.services.telemetry import build_aggregates
    published = await publish_outbox(db, use_hub=use_hub)
    deliveries = await process_due_deliveries(db)
    closed = await auto_close_expired(db)
    cameras = {"cameras_checked": 0, "cameras_failed": 0}
    if healthchecks:
        try:
            cameras = await run_camera_healthchecks(db)
        except Exception:
            # A failing camera must never block notifications, locks or aggregates.
            await db.rollback()
    aggs = eaggs = 0
    if heavy:
        aggs = await build_aggregates(db)
        eaggs = await build_energy_aggregates(db)
    return {"outbox_published": published, "deliveries": deliveries, "locks_closed": closed, "aggregates": aggs, "energy_aggregates": eaggs, **cameras}
