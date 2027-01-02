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
from app.services.quiet_hours import quiet_window

DEFAULT_RULES = [
    {"code": "alarm", "name": "Аварии", "event_type": "alarm", "channels": ["email"], "recipients": "dispatcher@example.local; supervisor@example.local", "template": "{title}: {message} · {house}", "throttle_seconds": 0},
    {"code": "call", "name": "Обзвон специалистов при аварии", "event_type": "alarm", "channels": ["miko_pbx"], "recipients": "", "template": "{title}: {message} · {house}", "throttle_seconds": 120},
    {"code": "warn", "name": "Предупреждения", "event_type": "warn", "channels": ["email"], "recipients": "dispatcher@example.local", "template": "{title}: {message} · {house}", "throttle_seconds": 60},
    {"code": "skud", "name": "СКУД", "event_type": "skud", "channels": ["email"], "recipients": "security@example.local", "template": "{title}: {message}", "throttle_seconds": 30},
    {"code": "energy", "name": "Энергоэффективность", "event_type": "energy", "channels": ["email"], "recipients": "energy@example.local", "template": "{title}: {message}", "throttle_seconds": 300},
    {"code": "source", "name": "Источники телеметрии (нет данных с ПЛК)", "event_type": "source", "channels": ["email"], "recipients": "dispatcher@example.local", "template": "{title}: {message} · {house}", "throttle_seconds": 0},
    {"code": "health", "name": "Инфраструктура (недоступность PostgreSQL / Redis)", "event_type": "health", "channels": ["email"], "recipients": "admin@example.local; dispatcher@example.local", "template": "{title}: {message}", "throttle_seconds": 0},
]


async def ensure_default_rules(db: AsyncSession) -> None:
    existing = {r.code for r in (await db.execute(select(NotificationRule))).scalars().all()}
    for r in DEFAULT_RULES:
        if r["code"] not in existing:
            db.add(NotificationRule(code=r["code"], name=r["name"], event_type=r["event_type"], enabled=True, channels=list(r["channels"]), recipients=r["recipients"], template=r["template"], throttle_seconds=r["throttle_seconds"]))
    await db.commit()


async def create_delivery(db: AsyncSession, *, rule: NotificationRule | None, house_id: uuid.UUID | None, channel: str, recipient: str, subject: str, body: str, alarm_id: uuid.UUID | None = None, repeat_index: int = 0) -> NotificationDelivery:
    d = NotificationDelivery(
        rule_id=rule.id if rule else None, house_id=house_id, channel=channel, recipient=recipient, subject=subject[:255], body=body,
        status="pending", attempts=0, created_at=utcnow(), updated_at=utcnow(),
        alarm_id=alarm_id, repeat_index=int(repeat_index or 0),
    )
    d.tts_text = None
    db.add(d)
    return d


async def apply_quiet_hours(db: AsyncSession, delivery: NotificationDelivery, *, now: datetime | None = None, s=None, event_type: str | None = None) -> bool:
    """Defer a non-critical delivery during the quiet window. Return True when it was deferred.

    Alarm notifications (rule.event_type == "alarm"), "no data from PLC" source alerts (event_type="source")
    and test sends (rule_id IS NULL) are never deferred: a failure of a critical notification is worse than a
    late one. The audit record never contains the recipient or the message body.
    """
    s = s or get_settings()
    if not bool(getattr(s, "NOTIFY_QUIET_HOURS_ENABLED", False)):
        return False
    if getattr(delivery, "rule_id", None) is None:
        return False  # test sends are always delivered immediately
    now = normalize_dt(now or utcnow())
    w = quiet_window(now, s)
    if not w["active"] or w["until"] is None:
        return False
    if event_type is None:
        rule = await db.get(NotificationRule, delivery.rule_id)
        if rule is None:
            return False
        event_type = rule.event_type
    if event_type in ("alarm", "source", "health"):
        return False
    until = w["until"]
    already = delivery.status == "quiet_hours" and delivery.next_attempt_at is not None and normalize_dt(delivery.next_attempt_at) == until
    if not already:
        local_until = w["until_local"]
        until_txt = local_until.strftime("%d.%m.%Y %H:%M") if local_until is not None else until.isoformat()
        delivery.status = "quiet_hours"
        delivery.next_attempt_at = until
        delivery.updated_at = now
        delivery.last_error = None
        delivery.last_message = f"Тихое окно ({w['start']}–{w['end']}): отправка отложена до {until_txt} ({w['timezone']})"[:500]
        await write_audit(
            db,
            action="notification.quiet_deferred",
            entity_type="notification_delivery",
            entity_id=delivery.id,
            house_id=delivery.house_id,
            actor_login="system",
            actor_role="SYSTEM",
            after={
                "channel": delivery.channel,
                "rule_id": str(delivery.rule_id) if delivery.rule_id else None,
                "event_type": event_type,
                "deferred_until": until.isoformat(),
                "quiet_start": w["start"],
                "quiet_end": w["end"],
                "timezone": w["timezone"],
            },
            created_at=now,
        )
    return True


async def attempt_delivery(db: AsyncSession, delivery: NotificationDelivery, *, channel_override=None, now: datetime | None = None, call_meta: dict | None = None) -> NotificationDelivery:
    s = get_settings()
    now = normalize_dt(now or utcnow())
    # Quiet (night) window: non-critical deliveries are postponed until the window ends (attempts are not consumed).
    if await apply_quiet_hours(db, delivery, now=now, s=s):
        return delivery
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


TEST_SEND_ALLOWED_ROLES = ("DISPATCHER", "SUPERVISOR")


async def send_test_deliveries(
    db: AsyncSession,
    *,
    payload: dict,
    actor: Principal,
    info: ClientInfo | None,
    background_tasks=None,
    allow_roles: tuple[str, ...] | None = None,
) -> dict:
    """Create a test notification (e-mail or call) and send it in the background.

    Shared by the admin panel and the server-mode dashboard (POST /api/v1/notification-deliveries/test).
    The delivery is created synchronously (status pending), audited (notification.test_send, without the
    recipient or the message body) and committed; sending is registered as a FastAPI background task
    (``background_tasks``). Returns queued, channel, call_status, quiet_hours, delivery_ids.
    """
    from app.core.exceptions import ForbiddenError, ValidationError
    from app.integrations.notifications.mikopbx import tts_phrase_text
    from app.services.quiet_hours import quiet_hours_public_status

    if allow_roles is not None and actor.role not in allow_roles:
        raise ForbiddenError("Тестовое уведомление доступно диспетчеру и начальнику смены")
    if not isinstance(payload, dict):
        raise ValidationError("Ожидается JSON-объект")
    channel = str(payload.get("channel") or "email")
    if channel not in ("email", "miko_pbx"):
        raise ValidationError("Неверный канал: email или miko_pbx")
    recipient = str(payload.get("recipient") or "").strip()[:255]
    title = str(payload.get("title") or "Тестовое уведомление диспетчерской").strip()[:200] or "Тестовое уведомление диспетчерской"
    message = str(payload.get("message") or "Проверка канала уведомлений").strip()[:500] or "Проверка канала уведомлений"
    targets: list[str] = []
    if channel == "email":
        if not recipient or "@" not in recipient or recipient.startswith("@") or recipient.endswith("@"):
            raise ValidationError("Адрес e-mail указан неверно")
        targets = [recipient]
    else:
        norm = normalize_phone(recipient) if recipient else None
        if recipient and not norm:
            raise ValidationError("Неверный номер телефона для звонка")
        if norm:
            targets = [norm]
        else:
            targets = await alarm_call_phones(db)
            if not targets:
                raise ValidationError("Нет специалистов с телефоном и флагом обзвона; укажите номер вручную")
    created: list[uuid.UUID] = []
    for tgt in targets:
        d = await create_delivery(db, rule=None, house_id=None, channel=channel, recipient=tgt, subject=title, body=message)
        if channel == "miko_pbx":
            d.tts_text = tts_phrase_text(title=title, message=message)
        await db.flush()
        created.append(d.id)
    await write_audit(
        db,
        action="notification.test_send",
        entity_type="notification_delivery",
        entity_id=created[0] if created else None,
        after={"channel": channel, "count": len(created), "title": title},
        actor=actor,
        info=info,
    )
    await db.commit()

    async def _send(ids: list[uuid.UUID]) -> None:
        from app.db.session import get_sessionmaker

        async with get_sessionmaker()() as bg_db:
            for did in ids:
                d = await bg_db.get(NotificationDelivery, did)
                if d is None:
                    continue
                await attempt_delivery(bg_db, d)
            await bg_db.commit()

    if background_tasks is not None:
        background_tasks.add_task(_send, created)
    return {
        "queued": len(created),
        "channel": channel,
        "call_status": miko_pbx_public_status(),
        "quiet_hours": quiet_hours_public_status(),
        "delivery_ids": [str(x) for x in created],
    }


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


async def process_notification_request(db: AsyncSession, payload: dict, *, now: datetime | None = None, is_repeat: bool = False, repeat_index: int = 0) -> list[NotificationDelivery]:
    """Fan-out a notification request to enabled rules of the matching event type. Return created deliveries.

    ``is_repeat=True`` (with ``repeat_index`` >= 1) is used by the alarm repeat scheduler: it bypasses the rule
    throttle so that a reminder is always sent for an unacknowledged active alarm.
    """
    from app.integrations.notifications.mikopbx import tts_phrase_text

    repeat_idx = int(repeat_index or 0)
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
    alarm_obj = None
    if alarm_id_raw:
        try:
            alarm_uuid = uuid.UUID(str(alarm_id_raw))
        except Exception:
            alarm_uuid = None
        if alarm_uuid is not None:
            from app.models.alarms import Alarm

            alarm_obj = await db.get(Alarm, alarm_uuid)
            if alarm_obj is None:
                # The alarm may have been deleted by retention: do not violate the FK, keep the request unlinked.
                alarm_uuid = None
    alarm_live = bool(alarm_obj is not None and alarm_obj.is_active and alarm_obj.acked_at is None and alarm_obj.level == "alarm")
    if is_repeat and not alarm_live:
        # The alarm was acknowledged/recovered/downgraded/deleted before the repeat request was published.
        return []
    for rule in rules:
        now_dt = normalize_dt(now or utcnow())
        if rule.throttle_seconds and not is_repeat:
            recent_q = select(NotificationDelivery).where(NotificationDelivery.rule_id == rule.id, NotificationDelivery.created_at > now_dt - timedelta(seconds=rule.throttle_seconds))
            if alarm_uuid is not None:
                # Per-alarm throttle: a different alarm of the same house must not silence its own notification.
                from sqlalchemy import or_ as _or

                recent_q = recent_q.where(_or(NotificationDelivery.alarm_id == alarm_uuid, NotificationDelivery.alarm_id.is_(None)))
            recent = (await db.execute(recent_q.limit(1))).scalar_one_or_none()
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
                    d = await create_delivery(db, rule=rule, house_id=house_id, channel=ch, recipient=rcpt, subject=subject, body=body, alarm_id=alarm_uuid, repeat_index=repeat_idx)
                    await db.flush()
                    created.append(d)
                continue
            # Alarm calling is only for an actual live alarm: never call for an alarm that was acknowledged,
            # recovered, downgraded to warn or deleted before the notification request was processed.
            if alarm_id_raw and not alarm_live:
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
                d = await create_delivery(db, rule=rule, house_id=house_id, channel="miko_pbx", recipient=t["phone"], subject=subject, body=body, alarm_id=alarm_uuid, repeat_index=repeat_idx)
                d.call_order = int(t["call_order"])
                if t.get("user_id") is not None:
                    d.specialist_user_id = t["user_id"]
                if event_type == "alarm" and rule.code == "call":
                    d.escalation_level = 0
                if tts_text:
                    d.tts_text = {"text": tts_text, "alarm_id": str(alarm_uuid) if alarm_uuid else None, "escalation_level": int(d.escalation_level or 0), "repeat_index": repeat_idx}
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
            # quiet_hours = deferred by the quiet window; due again when next_attempt_at (= window end) has passed
            NotificationDelivery.status.in_(["pending", "retrying", "quiet_hours"]),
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
        "call_order": int(getattr(d, "call_order", 0) or 0),
        # Alarm link and repeat cycle (0 = initial notification, 1..N = repeat of an unacknowledged alarm)
        "alarm_id": getattr(d, "alarm_id", None), "repeat_index": int(getattr(d, "repeat_index", 0) or 0),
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
        "repeat_enabled": bool(s.NOTIFY_ALARM_REPEAT_ENABLED),
        "repeat_interval_seconds": int(s.NOTIFY_ALARM_REPEAT_INTERVAL_SECONDS),
        "repeat_max": int(s.NOTIFY_ALARM_REPEAT_MAX),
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
