"""Notification rules and deliveries with exponential retry backoff."""
import uuid
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.integrations.notifications.dispatch import get_channel
from app.integrations.notifications.mikopbx import normalize_phone
from app.models.accounts import User
from app.models.notifications import NotificationDelivery, NotificationRule
from app.services.audit import write_audit
from app.services.context import ClientInfo, Principal, normalize_dt, utcnow
from app.services.outbox import enqueue_event

DEFAULT_RULES = [
    {"code": "alarm", "name": "Аварии", "event_type": "alarm", "channels": ["email"], "recipients": "dispatcher@example.local; supervisor@example.local", "template": "{title}: {message} · {house}", "throttle_seconds": 0},
    {"code": "call", "name": "Обзвон специалистов при аварии", "event_type": "alarm", "channels": ["miko_pbx"], "recipients": "", "template": "{title}: {message} · {house}", "throttle_seconds": 120},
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
    d.tts_text = None
    db.add(d)
    return d


async def attempt_delivery(db: AsyncSession, delivery: NotificationDelivery, *, channel_override=None, now: datetime | None = None, call_meta: dict | None = None) -> NotificationDelivery:
    s = get_settings()
    now = normalize_dt(now or utcnow())
    channel = channel_override or get_channel(delivery.channel)
    delivery.attempts += 1
    delivery.updated_at = now
    if channel is None:
        res_ok, message, res_status = False, f"Канал {delivery.channel} не настроен", ""
    else:
        try:
            if delivery.channel == "miko_pbx":
                from app.integrations.notifications.mikopbx import tts_phrase_text

                # The spoken phrase is built from the alert payload; fall back to the rendered subject/body.
                # call_meta is a per-dial dict prepared by the sequential dispatcher (_call_meta).
                stored = getattr(delivery, "tts_text", None)
                meta = call_meta if isinstance(call_meta, dict) else (stored if isinstance(stored, dict) else {})
                phrase = meta.get("text") or tts_phrase_text(title=delivery.subject, message=delivery.body)
                r = await channel.send(
                    recipient=delivery.recipient, subject=delivery.subject, body=delivery.body, phrase_text=phrase,
                    delivery_id=str(delivery.id), alarm_id=str(meta.get("alarm_id") or ""), escalation_level=delivery.escalation_level,
                )
            else:
                from app.integrations.notifications.dispatch import send_with_phrase

                r = await send_with_phrase(channel, recipient=delivery.recipient, subject=delivery.subject, body=delivery.body, phrase_text=None)
            res_ok, message, res_status = r.ok, r.message, getattr(r, "status", "")
        except Exception as exc:
            res_ok, message, res_status = False, f"Ошибка отправки: {type(exc).__name__}", ""
    delivery.last_message = (message or "")[:500] or None
    if res_ok:
        delivery.status = res_status or "sent"
        delivery.sent_at = now
        delivery.last_error = None
        delivery.next_attempt_at = None
        if delivery.channel == "miko_pbx":
            # Queued for ringing: remember when dialing started (next_attempt_at is reused as the ring start time
            # by the sequential dispatcher / escalator).
            delivery.next_attempt_at = now
            if delivery.call_state in (None, "pending", "skipped"):
                delivery.call_state = "pending"
    else:
        delivery.last_error = (message or "Ошибка доставки")[:500]
        if delivery.attempts >= s.NOTIFY_MAX_ATTEMPTS:
            delivery.status = "failed"
            delivery.next_attempt_at = None
        else:
            delivery.status = "retrying"
            delay = s.NOTIFY_RETRY_BASE_SECONDS * (2 ** (delivery.attempts - 1))
            delivery.next_attempt_at = now + timedelta(seconds=delay)
    # Audit alarm calls without secrets, plain phone numbers or the full alert body:
    # masked recipient, status, attempt and the adapter response (all long digit runs masked).
    if delivery.channel == "miko_pbx":
        import re as _re

        def _mask_digits(v: str) -> str:
            return _re.sub(r"\d{7,}", lambda m: "***" + m.group(0)[-4:], str(v or ""))

        def _mask_phone(v: str) -> str:
            digits = _re.sub(r"\D", "", str(v or ""))
            return ("***" + digits[-4:]) if len(digits) >= 4 else "***"

        audit_msg = _mask_digits(_mask_phone(delivery.recipient or "") + " " + (message or delivery.last_error or ""))
        await write_audit(
            db,
            action="notification.call",
            entity_type="notification_delivery",
            entity_id=delivery.id,
            house_id=delivery.house_id,
            actor_login="system",
            actor_role="SYSTEM",
            after={
                "channel": "miko_pbx",
                "recipient": _mask_phone(delivery.recipient or ""),
                "rule_id": str(delivery.rule_id) if delivery.rule_id else None,
                "status": delivery.status,
                "attempt": delivery.attempts,
                "message": audit_msg[:250],
            },
            created_at=now,
        )
    return delivery


def render_template(rule: NotificationRule, *, title: str, message: str, house: str = "") -> tuple[str, str]:
    tpl = rule.template or "{title}: {message}"
    body = tpl.replace("{title}", title).replace("{message}", message).replace("{house}", house)
    return f"[{rule.name}] {title}", body


async def alarm_call_phones(db: AsyncSession) -> list[str]:
    """Phone numbers of active SPECIALIST users enabled for alarm calling (unique, normalized, in stable order)."""
    rows = list((await db.execute(
        select(User.phone)
        .where(User.role == "SPECIALIST", User.is_active.is_(True), User.alarm_call_enabled.is_(True), User.phone.is_not(None))
        .order_by(User.full_name, User.login)
    )).scalars().all())
    seen: set[str] = set()
    phones: list[str] = []
    for raw in rows:
        norm = normalize_phone(raw)
        if norm and norm not in seen:
            seen.add(norm)
            phones.append(norm)
    return phones


async def process_notification_request(db: AsyncSession, payload: dict, *, now: datetime | None = None) -> list[NotificationDelivery]:
    """Fan-out a notification request to enabled rules of the matching event type. Return created deliveries."""
    from app.integrations.notifications.mikopbx import tts_phrase_text

    event_type = payload.get("event_type")
    house_id = uuid.UUID(payload["house_id"]) if payload.get("house_id") else None
    rules = list((await db.execute(select(NotificationRule).where(NotificationRule.event_type == event_type, NotificationRule.enabled.is_(True)))).scalars().all())
    created: list[NotificationDelivery] = []
    house_full = payload.get("house_full", "")
    if not house_full and house_id is not None:
        from app.models.assets import BoilerHouse

        h = await db.get(BoilerHouse, house_id)
        if h is not None:
            house_full = h.short_name or h.name
    specialist_plan: list[dict] | None = None
    alarm_id_raw = payload.get("alarm_id")
    alarm_uuid: uuid.UUID | None = None
    if alarm_id_raw:
        try:
            alarm_uuid = uuid.UUID(str(alarm_id_raw))
        except Exception:
            alarm_uuid = None
    for rule in rules:
        now_dt = normalize_dt(now or utcnow())
        if rule.throttle_seconds:
            recent = (await db.execute(select(NotificationDelivery).where(NotificationDelivery.rule_id == rule.id, NotificationDelivery.created_at > now_dt - timedelta(seconds=rule.throttle_seconds)).limit(1))).scalar_one_or_none()
            if recent is not None:
                continue
        subject, body = render_template(rule, title=payload.get("title", ""), message=payload.get("message", ""), house=house_full)
        # The spoken phrase for the TTS call is built from the alert itself (same words, no rule subject prefix).
        tts_text: str | None = None
        if "miko_pbx" in (rule.channels or []):
            tts_text = tts_phrase_text(title=payload.get("title", ""), message=payload.get("message", ""), house=house_full)
        recipients = [x.strip() for x in rule.recipients.replace(",", ";").split(";") if x.strip()]
        for ch in rule.channels or ["email"]:
            if ch != "miko_pbx":
                targets: list[str] = []
                seen_keys: set[str] = set()
                for rcpt in recipients:
                    if rcpt in seen_keys:
                        continue
                    seen_keys.add(rcpt)
                    targets.append(rcpt)
                if not targets:
                    targets = [""]
                for rcpt in targets:
                    d = await create_delivery(db, rule=rule, house_id=house_id, channel=ch, recipient=rcpt, subject=subject, body=body)
                    await db.flush()
                    created.append(d)
                continue
            # miko_pbx: alarm calling reaches SPECIALIST users from the users list (alarm_call_enabled=true, phone set).
            # Sequential escalation: the first ring puts scheduled on-duty/on-shift specialists first, then the "main"
            # call_level (fallback: every active call-ready specialist); backup rings are created later by
            # call_tracking.dispatch_sequential_calls when the previous ring is exhausted.
            call_targets: list[dict] = []
            seen_keys = set()
            if event_type == "alarm":
                from app.services.call_tracking import ring_recipients

                if specialist_plan is None:
                    plan = await ring_recipients(db, "main", house_id=house_id, now=now_dt, ring_index=0)
                    if not plan:
                        # no scheduled/main-level specialists: fall back to all active call-ready specialists
                        plan = await ring_recipients(db, "*all*", house_id=house_id, now=now_dt, ring_index=0)
                    specialist_plan = plan
                for item in specialist_plan:
                    phone = item["phone"]
                    if phone in seen_keys:
                        continue
                    seen_keys.add(phone)
                    call_targets.append({"phone": phone, "user_id": item.get("user_id"), "call_order": len(call_targets)})
            for rcpt in recipients:
                norm = normalize_phone(rcpt)
                if not norm or norm in seen_keys:
                    continue
                seen_keys.add(norm)
                call_targets.append({"phone": norm, "user_id": None, "call_order": len(call_targets)})
            if not call_targets:
                # No specialist phones and no explicit numbers: do not create an empty call "recipient".
                continue
            for t in call_targets:
                d = await create_delivery(db, rule=rule, house_id=house_id, channel="miko_pbx", recipient=t["phone"], subject=subject, body=body)
                d.call_order = int(t["call_order"])
                if t.get("user_id") is not None:
                    d.specialist_user_id = t["user_id"]
                if event_type == "alarm" and rule.code == "call":
                    d.escalation_level = 0
                if tts_text:
                    d.tts_text = {"text": tts_text, "alarm_id": str(alarm_uuid) if alarm_uuid else None, "escalation_level": int(d.escalation_level or 0)}
                await db.flush()
                created.append(d)
    if alarm_uuid is not None and any(d.channel == "miko_pbx" for d in created):
        from app.services.call_tracking import ensure_alarm_call

        await ensure_alarm_call(db, alarm_uuid, house_id, now=normalize_dt(now or utcnow()))
    return created


async def process_due_deliveries(db: AsyncSession, *, now: datetime | None = None) -> int:
    s = get_settings()
    now = normalize_dt(now or utcnow())
    # Alarm call deliveries (miko_pbx, rule != NULL) are dispatched strictly one by one by
    # call_tracking.dispatch_sequential_calls — never in parallel here. Test sends (rule_id IS NULL) go to process_due.
    stmt = (
        select(NotificationDelivery)
        .where(
            NotificationDelivery.status.in_(["pending", "retrying"]),
            (NotificationDelivery.next_attempt_at.is_(None)) | (NotificationDelivery.next_attempt_at <= now),
        )
        .order_by(NotificationDelivery.created_at)
        .limit(200)
    )
    if db.bind is not None and db.bind.dialect.name == "postgresql":
        stmt = stmt.with_for_update(skip_locked=True)
    all_rows = list((await db.execute(stmt)).scalars().all())
    # Alarm calls (channel miko_pbx) are dialed strictly one by one by call_tracking.dispatch_sequential_calls,
    # never in parallel here. Everything else (e-mail, MAX) is delivered by this loop as before.
    rows = []
    for d in all_rows:
        ch = getattr(d, "channel", None)
        if ch is not None and str(ch).strip().lower() == "miko_pbx":
            continue
        rows.append(d)
    rows = rows[:100]
    for d in rows:
        await attempt_delivery(db, d, now=now)
    if rows:
        await db.commit()
    return len(rows)


def _delivery_out(d: NotificationDelivery) -> dict:
    return {
        "id": d.id, "rule_id": d.rule_id, "house_id": d.house_id, "channel": d.channel, "recipient": d.recipient,
        "subject": d.subject, "body": d.body, "status": d.status, "attempts": d.attempts,
        "last_error": d.last_error, "last_message": d.last_message,
        "next_attempt_at": d.next_attempt_at, "created_at": d.created_at, "sent_at": d.sent_at, "updated_at": d.updated_at,
        # Call confirmation / sequential escalation (None for non-call channels)
        "call_state": getattr(d, "call_state", None), "call_answered_at": getattr(d, "call_answered_at", None),
        "call_ended_at": getattr(d, "call_ended_at", None), "call_duration_seconds": getattr(d, "call_duration_seconds", None),
        "call_hangup_cause": getattr(d, "call_hangup_cause", None), "escalation_level": getattr(d, "escalation_level", None),
    }


async def list_deliveries(db: AsyncSession, *, house_ids: list[uuid.UUID], limit: int = 100, channel: str | None = None, all_houses: bool = False) -> list[dict]:
    """Recent notification deliveries for the delivery log UI, scoped to accessible houses.

    all_houses=True is used by the admin panel (every delivery, including system-wide test sends)."""
    stmt = select(NotificationDelivery).order_by(NotificationDelivery.created_at.desc(), NotificationDelivery.id.desc()).limit(max(1, min(int(limit), 300)))
    if not all_houses:
        if house_ids:
            stmt = stmt.where((NotificationDelivery.house_id.is_(None)) | (NotificationDelivery.house_id.in_(house_ids)))
        else:
            stmt = stmt.where(NotificationDelivery.house_id.is_(None))
    if channel:
        stmt = stmt.where(NotificationDelivery.channel == channel)
    rows = list((await db.execute(stmt)).scalars().all())
    return [_delivery_out(d) for d in rows]


def miko_pbx_public_status() -> dict:
    """Safe public flags for the UI: whether real alarm calling is switched on (no credentials, no host)."""
    s = get_settings()
    from app.integrations.notifications.mikopbx import tts_enabled, validate_config
    problem = validate_config(s)
    from app.services.call_tracking import confirm_enabled

    return {
        "enabled": bool(s.MIKO_PBX_ENABLED),
        "configured": problem is None,
        "transport": (s.MIKO_PBX_TRANSPORT or "").lower() if s.MIKO_PBX_ENABLED else "",
        "tts_enabled": tts_enabled(s),
        "tts_voice": (s.MIKO_PBX_TTS_VOICE_ID or "") if s.MIKO_PBX_ENABLED and s.MIKO_PBX_TTS_ENABLED else "",
        "tts_context": (s.MIKO_PBX_TTS_CONTEXT or "") if s.MIKO_PBX_ENABLED and s.MIKO_PBX_TTS_ENABLED else "",
        "confirm_enabled": confirm_enabled(s) and (s.MIKO_PBX_TRANSPORT or "").strip().lower() == "ami",
        "sequential": True,
        "escalation": s.call_escalation_list if s.MIKO_PBX_ENABLED else [],
        "step_seconds": int(s.NOTIFY_CALL_STEP_SECONDS),
        "max_wait_seconds": int(s.NOTIFY_CALL_MAX_WAIT_SECONDS),
    }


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
