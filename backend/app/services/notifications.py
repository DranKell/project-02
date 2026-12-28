"""Notification rules and deliveries with exponential retry backoff."""
import uuid
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.integrations.notifications.dispatch import get_channel
from app.models.notifications import NotificationDelivery, NotificationRule
from app.services.audit import write_audit
from app.services.context import ClientInfo, Principal, normalize_dt, utcnow
from app.services.outbox import enqueue_event

DEFAULT_RULES = [
    {"code": "alarm", "name": "Аварии", "event_type": "alarm", "channels": ["email"], "recipients": "dispatcher@example.local; supervisor@example.local", "template": "{title}: {message} · {house}", "throttle_seconds": 0},
    {"code": "warn", "name": "Предупреждения", "event_type": "warn", "channels": ["email"], "recipients": "dispatcher@example.local", "template": "{title}: {message} · {house}", "throttle_seconds": 60},
    {"code": "skud", "name": "СКУД", "event_type": "skud", "channels": ["email"], "recipients": "security@example.local", "template": "{title}: {message}", "throttle_seconds": 30},
    {"code": "energy", "name": "Энергоэффективность", "event_type": "energy", "channels": ["email"], "recipients": "energy@example.local", "template": "{title}: {message}", "throttle_seconds": 300},
]


async def ensure_default_rules(db: AsyncSession) -> None:
    existing = {r.code for r in (await db.execute(select(NotificationRule))).scalars().all()}
    for r in DEFAULT_RULES:
        if r["code"] not in existing:
            db.add(NotificationRule(code=r["code"], name=r["name"], event_type=r["event_type"], enabled=True, channels=list(r["channels"]), recipients=r["recipients"], template=r["template"], throttle_seconds=r["throttle_seconds"]))
    await db.commit()


async def create_delivery(db: AsyncSession, *, rule: NotificationRule | None, house_id: uuid.UUID | None, channel: str, recipient: str, subject: str, body: str) -> NotificationDelivery:
    d = NotificationDelivery(rule_id=rule.id if rule else None, house_id=house_id, channel=channel, recipient=recipient, subject=subject[:255], body=body, status="pending", attempts=0, created_at=utcnow(), updated_at=utcnow())
    db.add(d)
    return d


async def attempt_delivery(db: AsyncSession, delivery: NotificationDelivery, *, channel_override=None, now: datetime | None = None) -> NotificationDelivery:
    s = get_settings()
    now = normalize_dt(now or utcnow())
    channel = channel_override or get_channel(delivery.channel)
    delivery.attempts += 1
    delivery.updated_at = now
    if channel is None:
        res_ok, message = False, f"Канал {delivery.channel} не настроен"
    else:
        try:
            r = await channel.send(recipient=delivery.recipient, subject=delivery.subject, body=delivery.body)
            res_ok, message = r.ok, r.message
        except Exception as exc:
            res_ok, message = False, f"Ошибка канала: {type(exc).__name__}"
    if res_ok:
        delivery.status = "sent"
        delivery.sent_at = now
        delivery.last_error = None
        delivery.next_attempt_at = None
    else:
        delivery.last_error = (message or "Ошибка доставки")[:500]
        if delivery.attempts >= s.NOTIFY_MAX_ATTEMPTS:
            delivery.status = "failed"
            delivery.next_attempt_at = None
        else:
            delivery.status = "retrying"
            delay = s.NOTIFY_RETRY_BASE_SECONDS * (2 ** (delivery.attempts - 1))
            delivery.next_attempt_at = now + timedelta(seconds=delay)
    return delivery


def render_template(rule: NotificationRule, *, title: str, message: str, house: str = "") -> tuple[str, str]:
    tpl = rule.template or "{title}: {message}"
    body = tpl.replace("{title}", title).replace("{message}", message).replace("{house}", house)
    return f"[{rule.name}] {title}", body


async def process_notification_request(db: AsyncSession, payload: dict, *, now: datetime | None = None) -> list[NotificationDelivery]:
    """Fan-out a notification request to enabled rules of the matching event type. Return created deliveries."""
    event_type = payload.get("event_type")
    house_id = uuid.UUID(payload["house_id"]) if payload.get("house_id") else None
    rules = list((await db.execute(select(NotificationRule).where(NotificationRule.event_type == event_type, NotificationRule.enabled.is_(True)))).scalars().all())
    created: list[NotificationDelivery] = []
    house_full = payload.get("house_full", "")
    for rule in rules:
        now_dt = normalize_dt(now or utcnow())
        if rule.throttle_seconds:
            recent = (await db.execute(select(NotificationDelivery).where(NotificationDelivery.rule_id == rule.id, NotificationDelivery.created_at > now_dt - timedelta(seconds=rule.throttle_seconds)).limit(1))).scalar_one_or_none()
            if recent is not None:
                continue
        subject, body = render_template(rule, title=payload.get("title", ""), message=payload.get("message", ""), house=house_full)
        recipients = [x.strip() for x in rule.recipients.replace(",", ";").split(";") if x.strip()]
        for ch in rule.channels or ["email"]:
            for rcpt in recipients or [""]:
                d = await create_delivery(db, rule=rule, house_id=house_id, channel=ch, recipient=rcpt, subject=subject, body=body)
                await db.flush()
                created.append(d)
    return created


async def process_due_deliveries(db: AsyncSession, *, now: datetime | None = None) -> int:
    s = get_settings()
    now = normalize_dt(now or utcnow())
    rows = list((await db.execute(select(NotificationDelivery).where(NotificationDelivery.status.in_(["pending", "retrying"]), (NotificationDelivery.next_attempt_at.is_(None)) | (NotificationDelivery.next_attempt_at <= now)).limit(100))).scalars().all())
    for d in rows:
        await attempt_delivery(db, d, now=now)
    if rows:
        await db.commit()
    return len(rows)


async def update_rule(db: AsyncSession, rule: NotificationRule, data: dict, *, actor: Principal, info: ClientInfo) -> dict:
    before = {"name": rule.name, "enabled": rule.enabled, "channels": list(rule.channels or []), "recipients": rule.recipients, "template": rule.template, "throttle_seconds": rule.throttle_seconds}
    for k in ("name", "enabled", "channels", "recipients", "template", "throttle_seconds"):
        if k in data and data[k] is not None:
            setattr(rule, k, data[k])
    rule.updated_by = actor.id
    await db.flush()
    after = {"name": rule.name, "enabled": rule.enabled, "channels": list(rule.channels or []), "recipients": rule.recipients, "template": rule.template, "throttle_seconds": rule.throttle_seconds}
    await write_audit(db, action="notification_rule.update", entity_type="notification_rule", entity_id=rule.id, before=before, after=after, actor=actor, info=info)
    return after
