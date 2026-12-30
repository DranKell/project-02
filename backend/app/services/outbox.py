"""Transactional outbox helpers. Events are written in the same transaction as the business change."""
import uuid
from datetime import datetime

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import sanitize
from app.models.integrations import OutboxEvent
from app.services.context import utcnow

EVENT_TYPES = {
    "telemetry.updated",
    "house.status_changed",
    "alarm.raised",
    "alarm.acknowledged",
    "alarm.cleared",
    "camera.status_changed",
    "skud.access_event",
    "skud.door_state_changed",
    "skud.command_updated",
    "presence.changed",
    "activity.created",
    "event.created",
    "notification.requested",
}

_REDACT_KEYS = {"password", "token", "authorization", "cookie", "card_number", "card_hash", "connection", "connection_encrypted", "secret"}


def _clean(obj):
    if isinstance(obj, dict):
        return {k: ("***" if str(k).lower() in _REDACT_KEYS else _clean(v)) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_clean(v) for v in obj]
    if isinstance(obj, (datetime, uuid.UUID)):
        return str(obj)
    return obj


def enqueue_event(db: AsyncSession, event_type: str, house_id: uuid.UUID | None, payload: dict, occurred_at: datetime | None = None) -> OutboxEvent:
    ev = OutboxEvent(
        event_type=event_type,
        house_id=house_id,
        payload=sanitize(_clean(payload)),
        occurred_at=occurred_at or utcnow(),
    )
    db.add(ev)
    return ev


def envelope(ev: OutboxEvent) -> dict:
    return {
        "event_id": str(ev.id),
        "event_type": ev.event_type,
        "occurred_at": (ev.occurred_at.isoformat().replace("+00:00", "Z") if ev.occurred_at and ev.occurred_at.tzinfo else (ev.occurred_at.isoformat() + "Z" if ev.occurred_at else None)),
        "house_id": str(ev.house_id) if ev.house_id else None,
        "payload": ev.payload,
    }


async def fetch_unpublished(db: AsyncSession, limit: int = 200) -> list[OutboxEvent]:
    rows = (await db.execute(select(OutboxEvent).where(OutboxEvent.published_at.is_(None)).order_by(OutboxEvent.created_at, OutboxEvent.id).limit(limit).with_for_update(skip_locked=True))).scalars().all()
    return list(rows)
