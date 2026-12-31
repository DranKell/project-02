"""Transactional outbox helpers. Events are written in the same transaction as the business change."""
import uuid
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
# Notification requests carry the alert text for TTS and message templates: the generic sanitizer must not replace
# the words "secret"/"token"/"пароль" inside a human-readable alert message with "***".
_NOTIFY_TEXT_KEYS = {"title", "message", "house_full", "event_type", "alarm_id"}


def _clean(obj):
    if isinstance(obj, dict):
        return {k: ("***" if str(k).lower() in _REDACT_KEYS else _clean(v)) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_clean(v) for v in obj]
    if isinstance(obj, (datetime, uuid.UUID)):
        return str(obj)
    return obj


def _keep_notification_text(event_type: str, payload: dict, cleaned: dict) -> dict:
    """Restore exact title/message/house text for notification requests (they were already produced by the system,
    never contain credentials, and are rendered as-is into templates and TTS phrases)."""
    if event_type != "notification.requested" or not isinstance(payload, dict) or not isinstance(cleaned, dict):
        return cleaned
    out = dict(cleaned)
    for key in _NOTIFY_TEXT_KEYS:
        if key in payload and isinstance(payload[key], str):
            out[key] = payload[key][:1000]
    return out


def enqueue_event(db: AsyncSession, event_type: str, house_id: uuid.UUID | None, payload: dict, occurred_at: datetime | None = None) -> OutboxEvent:
    cleaned = _keep_notification_text(event_type, payload, sanitize(_clean(payload)))
    ev = OutboxEvent(
        event_type=event_type,
        house_id=house_id,
        payload=cleaned,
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
