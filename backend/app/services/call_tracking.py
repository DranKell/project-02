"""Alarm call confirmation (answer via AMI events) and sequential escalation.

How it works:
- An alarm raises ``alarm.raised`` + ``notification.requested`` (event_type=alarm). The notification service creates
  deliveries for the ``call`` rule (one with a SPECIALIST phone each). An ``AlarmCall`` row tracks the alarm.
- ``MikoPbxCallChannel`` sends ``Originate`` with ``ActionID=alarmcall-<delivery_id>`` and AMI channel variables
  ``tts_*`` (delivery_id, alarm_id, phrase_id). ``CallEventWatcher`` listens to AMI ``OriginateResponse`` / ``Hangup``.
- ``apply_call_event`` marks the delivery ``answered`` (who picked up), creates/updates ``CallConfirmation`` and
  closes the escalation: the remaining queued numbers of the alarm are cancelled (not dialed).
- ``dispatch_sequential_calls`` dials numbers ONE BY ONE per alarm: the first ``pending`` delivery of the current
  ring (``escalation_level``), then the next one after the call ends (hangup/no answer) or after
  ``NOTIFY_CALL_STEP_SECONDS``; when the ring is exhausted the next ring from ``NOTIFY_CALL_ESCALATION`` is
  enqueued after ``NOTIFY_CALL_STEP_SECONDS``; nobody answered after the last ring -> ``exhausted``.
- ``finalize_unanswered`` turns stale unanswered calls into ``no_answer``/``busy``/``failed`` — never ``sent``.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.integrations.notifications.mikopbx import normalize_phone
from app.models.accounts import User
from app.models.alarms import Alarm
from app.models.notifications import AlarmCall, CallConfirmation, NotificationDelivery, NotificationRule
from app.services.audit import write_audit
from app.services.context import normalize_dt, utcnow

_BUSY_CAUSES = {"BUSY", "USER_BUSY"}
_FAIL_CAUSES = {"CALL_REJECTED", "INCOMPATIBLE_DESTINATION", "FAILURE", "SECURITY_REJECTED", "DESTINATION_OUT_OF_ORDER", "CHANUNAVAIL", "CONGESTION"}
NO_ANSWER_CAUSES = {"NOANSWER", "NO ANSWER", "NO_ANSWER", "TIMEOUT", "CANCEL", "CANCELLED", "UNALLOCATED", "NORMAL_TEMPORARY_FAILURE", "NORMAL_CLEARING", "NOANSWER_TIMEOUT", "UNKNOWN"}


def confirm_enabled(s=None) -> bool:
    """Answer confirmation is meaningful only when real calls (MikoPBX) are enabled."""
    s = s or get_settings()
    return bool(getattr(s, "MIKO_PBX_ENABLED", False) and getattr(s, "NOTIFY_CALL_CONFIRM_ENABLED", True))


def cause_to_state(cause: str | None) -> str:
    c = (cause or "").strip().upper().replace(" ", "_")
    if c in _BUSY_CAUSES:
        return "busy"
    if c in _FAIL_CAUSES:
        return "failed"
    return "no_answer"


def _parse_dt(v) -> datetime | None:
    if v is None:
        return None
    if isinstance(v, datetime):
        return normalize_dt(v)
    s = str(v).strip()
    if not s:
        return None
    try:
        return normalize_dt(datetime.fromisoformat(s.replace("Z", "+00:00")))
    except Exception:
        return None


async def specialist_user_by_phone(db: AsyncSession, phone: str | None) -> uuid.UUID | None:
    norm = normalize_phone(phone)
    if not norm:
        return None
    rows = list((await db.execute(select(User).where(User.role == "SPECIALIST", User.phone.is_not(None)))).scalars().all())
    for u in rows:
        if normalize_phone(u.phone) == norm:
            return u.id
    return None


# ---------------- delivery <-> alarm link ----------------

async def _delivery_meta(db: AsyncSession, d: NotificationDelivery) -> tuple[uuid.UUID | None, int]:
    """Return (alarm_id, escalation_level) for a call delivery.

    The direct ``alarm_id`` column is authoritative; legacy rows without it fall back to the stored phrase
    metadata (``tts_text``) and then to the nearest alarm of the house.
    """
    level = int(getattr(d, "escalation_level", 0) or 0)
    linked = getattr(d, "alarm_id", None)
    if linked is not None:
        return linked, level
    ts = getattr(d, "tts_text", None)
    if isinstance(ts, dict):
        raw = ts.get("alarm_id")
        if raw:
            try:
                return uuid.UUID(str(raw)), int(ts.get("escalation_level") or 0)
            except Exception:
                pass
    # Fallback: the nearest EXISTING alarm of the house raised not later than the delivery (a call is created at
    # the moment the alarm is raised; alarms may be deleted later, then the call is treated as unlinked).
    if d.house_id is not None:
        a = (await db.execute(
            select(Alarm).where(Alarm.house_id == d.house_id, Alarm.raised_at <= d.created_at + timedelta(seconds=60)).order_by(Alarm.raised_at.desc()).limit(1)
        )).scalar_one_or_none()
        if a is not None:
            return a.id, int(d.escalation_level or 0)
    return None, int(d.escalation_level or 0)


async def ensure_alarm_call(db: AsyncSession, alarm_id: uuid.UUID | None, house_id: uuid.UUID | None, *, now: datetime | None = None) -> AlarmCall | None:
    if alarm_id is None:
        return None
    now = normalize_dt(now or utcnow())
    # Alarms may be deleted during retention; the FK alarm_id then cannot be satisfied -> treat as unlinked.
    alarm = await db.get(Alarm, alarm_id)
    if alarm is None:
        return None
    row = (await db.execute(select(AlarmCall).where(AlarmCall.alarm_id == alarm_id).limit(1))).scalar_one_or_none()
    if row is not None:
        return row
    row = AlarmCall(alarm_id=alarm_id, house_id=house_id, escalation_level=0, state="dialing", attempts=0, started_at=now, next_attempt_at=now)
    db.add(row)
    try:
        async with db.begin_nested():
            await db.flush()
    except Exception:
        row = (await db.execute(select(AlarmCall).where(AlarmCall.alarm_id == alarm_id).limit(1))).scalar_one_or_none()
    return row


async def _bump_alarm_call(db: AsyncSession, alarm_id: uuid.UUID, house_id: uuid.UUID | None, *, level: int, now: datetime) -> None:
    ac = await ensure_alarm_call(db, alarm_id, house_id, now=now)
    if ac is None:
        return
    if ac.state in ("answered", "closed", "exhausted"):
        return
    ac.escalation_level = max(int(ac.escalation_level or 0), int(level))
    ac.attempts = int(ac.attempts or 0) + 1
    ac.last_attempt_at = now


async def reset_alarm_call(db: AsyncSession, alarm_id: uuid.UUID | None, *, now: datetime | None = None) -> AlarmCall | None:
    """Start a new escalation cycle for an alarm (repeat reminder or escalation warn -> alarm)."""
    if alarm_id is None:
        return None
    now = normalize_dt(now or utcnow())
    ac = (await db.execute(select(AlarmCall).where(AlarmCall.alarm_id == alarm_id).limit(1))).scalar_one_or_none()
    if ac is None:
        return None
    ac.state = "dialing"
    ac.escalation_level = 0
    ac.next_attempt_at = now
    ac.closed_at = None
    ac.close_reason = None
    ac.answered_by = None
    ac.answered_at = None
    ac.answered_delivery_id = None
    return ac


CLOSE_REASON_TEXTS = {
    "acked": "Авария подтверждена (квитирована) — звонок отменён",
    "recovered": "Авария восстановлена — звонок отменён",
    "downgraded": "Авария понижена до предупреждения — звонок отменён",
    "repeat": "Повторное уведомление — предыдущий цикл обзвона прерван",
    "alarm_deleted": "Авария удалена — звонок отменён",
}


def close_reason_text(reason: str | None, default: str = "Обзвон по аварии завершён") -> str:
    if not reason:
        return default
    return CLOSE_REASON_TEXTS.get(str(reason), default)


async def cancel_pending_call_deliveries(db: AsyncSession, alarm: Alarm, *, reason: str, now: datetime | None = None) -> list[uuid.UUID]:
    """Cancel pending/queued call deliveries of an alarm (hanging up ringing legs best-effort). Return their ids."""
    now = normalize_dt(now or utcnow())
    text = close_reason_text(reason)
    rows = list((await db.execute(
        select(NotificationDelivery).where(
            NotificationDelivery.channel == "miko_pbx",
            NotificationDelivery.house_id == alarm.house_id,
            NotificationDelivery.rule_id.is_not(None),
            NotificationDelivery.status.in_(["pending", "queued"]),
        )
    )).scalars().all())
    cancelled: list[uuid.UUID] = []
    for o in rows:
        aid, _lvl = await _delivery_meta(db, o)
        if aid != alarm.id:
            continue
        if o.status == "queued":
            try:
                await _hangup_remote_channel(o)  # best effort: ask the PBX to hang up the ringing leg
            except Exception:
                pass
        o.status = "failed"
        o.call_state = "skipped"
        o.last_error = text
        o.call_ended_at = now
        o.updated_at = now
        cancelled.append(o.id)
    return cancelled


async def stop_alarm_calls(db: AsyncSession, alarm: Alarm, *, reason: str, now: datetime | None = None) -> int:
    """Stop the active call escalation of an alarm (acknowledged/recovered/downgraded) and cancel pending dials."""
    now = normalize_dt(now or utcnow())
    cancelled = await cancel_pending_call_deliveries(db, alarm, reason=reason, now=now)
    ac = (await db.execute(select(AlarmCall).where(AlarmCall.alarm_id == alarm.id).limit(1))).scalar_one_or_none()
    changed_ac = False
    if ac is not None:
        ac.close_reason = reason
        ac.closed_at = ac.closed_at or now
        ac.next_attempt_at = None
        if ac.state not in ("answered", "closed"):
            ac.state = "closed"
        changed_ac = True
    if cancelled or changed_ac:
        await write_audit(
            db,
            action="notification.call_closed",
            entity_type="alarm",
            entity_id=alarm.id,
            house_id=alarm.house_id,
            after={
                "alarm_id": str(alarm.id),
                "reason": reason,
                "cancelled_deliveries": len(cancelled),
                "call_state": ac.state if ac is not None else None,
            },
            actor_login="system",
            actor_role="SYSTEM",
            created_at=now,
        )
    return len(cancelled)


# ---------------- recipients of a ring ----------------

async def ring_recipients(db: AsyncSession, ring_level: str, *, exclude_phones: set[str] | None = None, house_id: uuid.UUID | None = None, now: datetime | None = None, ring_index: int | None = None) -> list[dict]:
    """Call-ready SPECIALIST users of one escalation ring in deterministic call order.

    The first ring ("main") puts scheduled on-duty/on-shift specialists first (services.schedule), then users
    with call_level matching the ring. Later rings use call_level only (on-duty phones are already excluded
    as called in the first ring). ``ring_level="*all*"`` returns every active call-ready specialist (fallback
    when no main-level specialist exists).
    """
    from app.services.schedule import scheduled_specialists

    s = get_settings()
    levels = s.call_escalation_list
    want = (ring_level or "main").strip().lower()
    now_dt = normalize_dt(now or utcnow())
    rows = list((await db.execute(
        select(User).where(User.role == "SPECIALIST", User.is_active.is_(True), User.alarm_call_enabled.is_(True), User.phone.is_not(None)).order_by(User.full_name, User.login)
    )).scalars().all())
    excluded = {normalize_phone(p) for p in (exclude_phones or set()) if normalize_phone(p)}
    seen: set[str] = set()
    out: list[dict] = []

    def _add(phone_raw: str | None, user_id, full_name: str, lvl: str, source: str, schedule_kind: str | None = None, entry_id=None) -> None:
        norm = normalize_phone(phone_raw)
        if not norm or norm in seen or norm in excluded:
            return
        seen.add(norm)
        out.append({
            "phone": norm, "user_id": user_id, "full_name": full_name or "", "level": lvl,
            "call_order": len(out), "source": source, "scheduled": source == "schedule",
            "schedule_kind": schedule_kind, "schedule_entry_id": entry_id,
        })

    first_ring = (ring_index == 0) if ring_index is not None else (want == (levels[0] if levels else "main"))
    if want == "*all*" or first_ring:
        by_phone: dict[str, User] = {}
        for u in rows:
            norm = normalize_phone(u.phone)
            if norm:
                by_phone.setdefault(norm, u)
        for r in await scheduled_specialists(db, house_id=house_id, now=now_dt):
            u = by_phone.get(r["phone"])
            if u is None:
                continue
            lvl = (getattr(u, "call_level", None) or "main").strip().lower()
            _add(r["phone"], u.id, u.full_name, lvl, "schedule", r["kind"], r["entry_id"])
    for u in rows:
        lvl = (getattr(u, "call_level", None) or "main").strip().lower()
        if want == "*all*":
            pass
        elif want in ("main", "") and lvl in ("main", ""):
            pass
        elif lvl != want:
            continue
        _add(u.phone, u.id, u.full_name, lvl, "call_level")
    for i, item in enumerate(out):
        item["call_order"] = i
    return out


async def create_escalation_deliveries(db: AsyncSession, *, alarm_id: uuid.UUID, house_id: uuid.UUID | None, rule: NotificationRule, payload: dict, level: int, exclude_phones: set[str], now: datetime, repeat_index: int | None = None) -> list[NotificationDelivery]:
    """Create call deliveries for the next ring (NOTIFY_CALL_ESCALATION[level]) of an alarm."""
    from app.integrations.notifications.mikopbx import tts_phrase_text
    from app.services.notifications import create_delivery, render_template

    s = get_settings()
    levels = s.call_escalation_list
    if level >= len(levels):
        return []
    house_full = payload.get("house_full") or ""
    rec = await ring_recipients(db, levels[level], exclude_phones=exclude_phones, house_id=house_id, now=now, ring_index=level)
    if not rec:
        return []
    subject, body = render_template(rule, title=payload.get("title", ""), message=payload.get("message", ""), house=house_full)
    tts_text = tts_phrase_text(title=payload.get("title", ""), message=payload.get("message", ""), house=house_full)
    # Link to the alarm only when it really exists (a synthetic call plan may reference an arbitrary alarm id).
    linked_alarm = await db.get(Alarm, alarm_id)
    linked_id = linked_alarm.id if linked_alarm is not None else None
    ridx = int(payload.get("repeat_index") or 0) if repeat_index is None else int(repeat_index or 0)
    made: list[NotificationDelivery] = []
    for r in rec:
        d = await create_delivery(db, rule=rule, house_id=house_id, channel="miko_pbx", recipient=r["phone"], subject=subject, body=body, alarm_id=linked_id, repeat_index=ridx)
        d.escalation_level = level
        d.call_order = int(r.get("call_order") or 0)
        d.specialist_user_id = r["user_id"]
        d.tts_text = {"text": tts_text, "alarm_id": str(alarm_id) if linked_id else None, "escalation_level": level, "repeat_index": ridx}
        d.created_at = now
        await db.flush()
        made.append(d)
    return made


# ---------------- sequential dispatcher ----------------

async def _pending_calls(db: AsyncSession) -> list[NotificationDelivery]:
    return list((await db.execute(
        select(NotificationDelivery)
        .where(NotificationDelivery.channel == "miko_pbx", NotificationDelivery.status == "pending", NotificationDelivery.rule_id.is_not(None))
        .order_by(NotificationDelivery.created_at, NotificationDelivery.id)
    )).scalars().all())


async def dispatch_sequential_calls(db: AsyncSession, *, now: datetime | None = None) -> dict:
    """Dial ONE number at a time per alarm; escalate to the next ring when the current ring is exhausted."""
    from app.workers.outbox_publisher import attempt_immediately

    s = get_settings()
    now = normalize_dt(now or utcnow())
    # Sequential dialing works regardless of whether the real PBX adapter is enabled: when it is disabled the
    # per-delivery attempt records the honest "disabled" failure and the next number is dialed.
    if False and not s.MIKO_PBX_ENABLED:
        return {"dialed": 0, "escalated": 0}
    pending = await _pending_calls(db)
    if not pending:
        return {"dialed": 0, "escalated": 0}
    step = max(1, int(s.NOTIFY_CALL_STEP_SECONDS))
    groups: dict[tuple, list[NotificationDelivery]] = {}
    group_alarm: dict[tuple, uuid.UUID | None] = {}
    alarm_of: dict[uuid.UUID, uuid.UUID | None] = {}
    level_of: dict[uuid.UUID, int] = {}
    for d in pending:
        aid, lvl = await _delivery_meta(db, d)
        alarm_of[d.id] = aid
        level_of[d.id] = int(d.escalation_level if d.escalation_level is not None else lvl)
        key = (aid or d.house_id, d.house_id)
        groups.setdefault(key, []).append(d)
        group_alarm.setdefault(key, aid)
    # A queued (ringing) call is not in `pending`; load queued rows of the same groups (alarm or house) so that
    # no parallel dial happens while one number is still ringing.
    queued_rows = list((await db.execute(
        select(NotificationDelivery).where(NotificationDelivery.channel == "miko_pbx", NotificationDelivery.status == "queued")
    )).scalars().all())
    for q in queued_rows:
        qaid, _ql = await _delivery_meta(db, q)
        key = (qaid or q.house_id, q.house_id)
        if key in groups:
            groups[key].append(q)
    dialed = escalated = 0
    for key, dels in groups.items():
        aid, hid = group_alarm.get(key), key[1]
        ac = await ensure_alarm_call(db, aid, hid, now=now) if aid is not None else None
        alarm = await db.get(Alarm, aid) if aid is not None else None
        if aid is not None and alarm is None:
            # The alarm was deleted (retention) while its call deliveries were still queued.
            for x in dels:
                if x.status in ("pending", "queued"):
                    x.status = "failed"
                    x.call_state = "skipped"
                    x.last_error = close_reason_text("alarm_deleted")
                    x.call_ended_at = x.call_ended_at or now
            continue
        # The alarm may have been acknowledged/recovered/downgraded before the deliveries were processed.
        if alarm is not None and (alarm.acked_at is not None or not alarm.is_active or alarm.level != "alarm"):
            reason = "acked" if alarm.acked_at is not None else ("recovered" if not alarm.is_active else "downgraded")
            if ac is not None:
                ac.state = "closed"
                ac.close_reason = ac.close_reason or reason
                ac.closed_at = ac.closed_at or now
                ac.next_attempt_at = None
            for x in dels:
                if x.status in ("pending", "queued"):
                    x.status = "failed"
                    x.call_state = "skipped"
                    x.last_error = close_reason_text(reason)
                    x.call_ended_at = x.call_ended_at or now
            continue
        if ac is not None and ac.state in ("answered", "closed"):
            for x in dels:
                if x.status not in ("pending", "queued"):
                    continue
                x.status = "failed"
                x.call_state = "skipped"
                x.last_error = close_reason_text(ac.close_reason, "Авария уже подтверждена другим специалистом — звонок не выполнялся")
                x.call_ended_at = x.call_ended_at or now
            continue
        # Deliveries of an older repeat cycle must never be dialed: only the current cycle is active.
        if alarm is not None:
            cycle = int(alarm.repeat_count or 0)
            stale = [x for x in dels if int(getattr(x, "repeat_index", 0) or 0) != cycle and x.status in ("pending", "queued")]
            if stale:
                stale_ids = {x.id for x in stale}
                for x in stale:
                    x.status = "failed"
                    x.call_state = "skipped"
                    x.last_error = "Устаревшее уведомление — заменено повтором"
                    x.call_ended_at = x.call_ended_at or now
                dels = [x for x in dels if x.id not in stale_ids]
                if not dels:
                    continue
        # A call in progress? (queued and not yet answered/ended). Completed calls with the same state are ignored.
        in_flight = [x for x in dels if x.attempts > 0 and x.status == "queued" and x.call_state == "pending"]
        if not in_flight:
            # Compatibility with calls queued by an older dispatcher (call_state is empty): the newest queued row
            # is treated as in flight until it is finished (answered / no_answer / failed).
            legacy = [x for x in dels if x.attempts > 0 and x.status == "queued" and x.call_state in (None, "")]
            if legacy and all(x.call_answered_at is None and x.call_ended_at is None for x in legacy):
                in_flight = legacy[-1:]
        if in_flight:
            # Still ringing: no parallel dial. Escalation after NOTIFY_CALL_STEP_SECONDS without answer.
            oldest = min(in_flight, key=lambda x: normalize_dt(x.created_at) or now)
            q_raw = oldest.next_attempt_at or oldest.sent_at or oldest.updated_at or oldest.created_at
            queued_at = normalize_dt(q_raw) or now
            if (now - queued_at).total_seconds() >= step:
                await _finish_call(db, oldest, state="no_answer", cause="NOANSWER", timeout_cause="NOANSWER_TIMEOUT", now=now)
                dialed += 0
            else:
                continue
        # Re-evaluate pending after possible finalization
        pending_here = [x for x in dels if x.status == "pending"]
        if not pending_here:
            continue
        # The current ring is the smallest escalation_level among pending (if an earlier ring still has pending
        # numbers, they go first — sequential in order of the ring).
        pending_here.sort(key=lambda x: (int(x.escalation_level or 0), int(getattr(x, "call_order", 0) or 0), normalize_dt(x.created_at) or now, str(x.id)))
        cur = pending_here[0]
        cur_level = int(cur.escalation_level or 0)
        same_ring = [x for x in pending_here if int(x.escalation_level or 0) == cur_level]
        # Wait a pause between numbers of the same ring after a finished call (avoid calling 10 people in 10 seconds):
        last_try = max((normalize_dt(x.updated_at) or normalize_dt(x.created_at) or now for x in dels if int(x.escalation_level or 0) == cur_level and x.attempts > 0 and x.status not in ("pending", "queued")), default=None)
        if last_try is not None and same_ring[0] is cur and len(same_ring) > 1 and (now - last_try).total_seconds() < max(1, step // 3) and (normalize_dt(cur.created_at) or now) > last_try:
            pass  # dial the next number promptly after the previous one ended
        cur.next_attempt_at = now
        if ac is not None:
            ac.state = "waiting"
            await _bump_alarm_call(db, aid, hid, level=cur_level, now=now)
        await db.flush()
        await attempt_immediately(db, cur)
        dialed += 1
        # Next numbers of the same ring stay pending; they are dialed after this call ends or times out.

    # Escalation: rings without pending/queued deliveries that ended without an answer.
    escalated = await _escalate_exhausted_rings(db, now=now)
    await db.commit()
    return {"dialed": dialed, "escalated": escalated}


async def _escalate_exhausted_rings(db: AsyncSession, *, now: datetime) -> int:
    """When every number of the current ring is finished without an answer, create deliveries for the next ring."""
    from app.services.outbox import OutboxEvent

    s = get_settings()
    levels = s.call_escalation_list
    rule = (await db.execute(select(NotificationRule).where(NotificationRule.code == "call").limit(1))).scalar_one_or_none()
    if rule is None or not rule.enabled or "miko_pbx" not in (rule.channels or []):
        return 0
    step = max(1, int(s.NOTIFY_CALL_STEP_SECONDS))
    rows = list((await db.execute(select(AlarmCall).where(AlarmCall.state == "waiting"))).scalars().all())
    made = 0
    for ac in rows:
        alarm = await db.get(Alarm, ac.alarm_id)
        if alarm is None:
            ac.state = "closed"
            ac.close_reason = ac.close_reason or "alarm_deleted"
            ac.closed_at = ac.closed_at or now
            ac.next_attempt_at = None
            continue
        # Acknowledged / recovered / downgraded alarms are not escalated any more.
        if alarm.acked_at is not None or not alarm.is_active or alarm.level != "alarm":
            reason = "acked" if alarm.acked_at is not None else ("recovered" if not alarm.is_active else "downgraded")
            ac.state = "closed"
            ac.close_reason = ac.close_reason or reason
            ac.closed_at = ac.closed_at or now
            ac.next_attempt_at = None
            continue
        cycle = int(alarm.repeat_count or 0)
        dels = list((await db.execute(select(NotificationDelivery).where(
            NotificationDelivery.channel == "miko_pbx", NotificationDelivery.alarm_id == ac.alarm_id,
            NotificationDelivery.repeat_index == cycle, NotificationDelivery.rule_id == rule.id,
            NotificationDelivery.escalation_level == ac.escalation_level,
        ).order_by(NotificationDelivery.created_at))).scalars().all())
        from app.models.assets import BoilerHouse

        house = await db.get(BoilerHouse, alarm.house_id) if alarm.house_id else None
        house_full = (house.short_name or house.name) if house else ""
        if not dels:
            # no deliveries of this ring exist yet: create the plan lazily from the alarm payload
            payload = {"title": f"{alarm.parameter_code}: {alarm.level}", "message": alarm.message or "", "house_full": house_full, "repeat_index": cycle}
            await create_escalation_deliveries(db, alarm_id=alarm.id, house_id=alarm.house_id, rule=rule, payload=payload, level=int(ac.escalation_level or 0), exclude_phones=set(), now=now, repeat_index=cycle)
            ac.next_attempt_at = now
            continue
        if any(x.status in ("pending", "queued") for x in dels):
            continue
        last_end = max((normalize_dt(x.updated_at) or normalize_dt(x.created_at) or now for x in dels), default=now)
        if (now - last_end).total_seconds() < min(step, 10):
            continue
        if ac.next_attempt_at is not None and normalize_dt(ac.next_attempt_at) > now:
            continue
        nxt = int(ac.escalation_level or 0) + 1
        if nxt >= len(levels):
            ac.state = "exhausted"
            ac.next_attempt_at = None
            ac.closed_at = now
            continue
        payload = {"title": f"{alarm.parameter_code}: {alarm.level}", "message": alarm.message or "", "house_full": house_full, "repeat_index": cycle}
        exclude = {normalize_phone(x.recipient) for x in dels if normalize_phone(x.recipient)}
        created = await create_escalation_deliveries(db, alarm_id=ac.alarm_id, house_id=ac.house_id, rule=rule, payload=payload, level=nxt, exclude_phones={p for p in exclude if p}, now=now, repeat_index=cycle)
        if not created:
            # no specialists in the next ring: skip to the next level on the following pass
            ac.escalation_level = nxt
            ac.next_attempt_at = now + timedelta(seconds=min(step, 10))
            continue
        ac.escalation_level = nxt
        ac.next_attempt_at = now + timedelta(seconds=min(step, 10))
        made += len(created)
    return made


async def finalize_unanswered(db: AsyncSession, *, now: datetime | None = None) -> int:
    """Close calls that stayed queued longer than NOTIFY_CALL_MAX_WAIT_SECONDS without answer/end event."""
    s = get_settings()
    now = normalize_dt(now or utcnow())
    limit = max(5, int(s.NOTIFY_CALL_MAX_WAIT_SECONDS))
    rows = list((await db.execute(select(NotificationDelivery).where(NotificationDelivery.channel == "miko_pbx", NotificationDelivery.status == "queued"))).scalars().all())
    done = 0
    for d in rows:
        ref = normalize_dt(d.next_attempt_at or d.sent_at or d.updated_at or d.created_at) or now
        if (now - ref).total_seconds() < limit:
            continue
        await _finish_call(db, d, state="no_answer", cause="NOANSWER_TIMEOUT", now=now)
        done += 1
    if done:
        await db.commit()
    return done


async def _finish_call(db: AsyncSession, d: NotificationDelivery, *, state: str, cause: str | None, now: datetime, timeout_cause: str | None = None) -> None:
    """Finish a call delivery without an answer (state: no_answer | busy | failed | skipped)."""
    if d.call_state != "answered":
        d.call_state = state
        d.call_ended_at = now
        d.call_hangup_cause = (timeout_cause or cause or "")[:64] or None
        if d.status == "queued":
            d.status = "failed" if state == "failed" else "no_answer"
        d.last_error = _state_text(state, cause)
        row = (await db.execute(select(CallConfirmation).where(CallConfirmation.delivery_id == d.id).limit(1))).scalar_one_or_none()
        if row is None:
            row = CallConfirmation(delivery_id=d.id, house_id=d.house_id, recipient=d.recipient, specialist_user_id=d.specialist_user_id, call_state=state, ended_at=now, hangup_cause=d.call_hangup_cause, updated_at=now)
            db.add(row)
        else:
            row.call_state = state
            row.ended_at = now
            row.hangup_cause = d.call_hangup_cause
            row.updated_at = now
        await write_audit(
            db, action="notification.call_no_answer", entity_type="notification_delivery", entity_id=d.id, house_id=d.house_id,
            after={"state": state, "cause": d.call_hangup_cause, "delivery_id": str(d.id)},
            actor_login="system", actor_role="SYSTEM", created_at=now,
        )


def _state_text(state: str, cause: str | None) -> str:
    if state == "busy":
        return "Абонент занят"
    if state == "failed":
        return f"Ошибка вызова: {cause or 'без ответа'}"
    return f"Нет ответа: {cause or 'таймаут'}"


# ---------------- AMI events ----------------

async def apply_call_event(db: AsyncSession, *, action_id: str | None = None, delivery_id: uuid.UUID | None = None, event_type: str | None = None, channel: str | None = None, unique_id: str | None = None, cause: str | None = None, event_time: datetime | None = None, vars: dict | None = None) -> NotificationDelivery | None:
    """Apply an AMI event (OriginateResponse / Hangup) to a call delivery.

    event_type: 'originate_response' | 'hangup'. cause: AMI Cause text or the OriginateResponse 'Reason'
    ('4' = failure, empty = answered). Returns the updated delivery or None."""
    now = normalize_dt(event_time or utcnow())
    vars = vars or {}
    d: NotificationDelivery | None = None
    if delivery_id is not None:
        d = await db.get(NotificationDelivery, delivery_id)
    if d is None and vars.get("tts_delivery_id"):
        try:
            d = await db.get(NotificationDelivery, uuid.UUID(str(vars["tts_delivery_id"])))
        except Exception:
            d = None
    if d is None and action_id and action_id.startswith("alarmcall-"):
        try:
            d = await db.get(NotificationDelivery, uuid.UUID(action_id[len("alarmcall-"):]))
        except Exception:
            d = None
    if d is None:
        return None
    if d.channel != "miko_pbx":
        return d
    row = (await db.execute(select(CallConfirmation).where(CallConfirmation.delivery_id == d.id).limit(1))).scalar_one_or_none()
    if row is None:
        row = CallConfirmation(delivery_id=d.id, house_id=d.house_id, recipient=d.recipient, specialist_user_id=d.specialist_user_id or await specialist_user_by_phone(db, d.recipient), call_state="pending", updated_at=now)
        db.add(row)
    et = (event_type or "").strip().lower()
    if et == "answer":
        await mark_call_answered(db, d, now=now)
        return d
    if et == "originate_response":
        # OriginateResponse carries Response=Success/Error, Reason=<number> (4 = no answer/failure, 0 = answered)
        ok_resp = (cause or "").lower() in ("success", "queued", "", "0")
        if not ok_resp and d.call_state in (None, "pending"):
            await _finish_call(db, d, state="no_answer", cause="ORIGINATE_FAILED", now=now)
    elif et == "hangup":
        if d.call_state == "pending" or d.call_state is None:
            st = cause_to_state(cause)
            await _finish_call(db, d, state=st, cause=cause, now=now)
        elif d.call_state == "answered":
            d.call_ended_at = now
            d.call_hangup_cause = (cause or "")[:64] or None
            row.ended_at = now
            row.hangup_cause = d.call_hangup_cause
            row.updated_at = now
            if d.call_answered_at is not None:
                dur = int((now - normalize_dt(d.call_answered_at)).total_seconds())
                d.call_duration_seconds = max(0, dur)
                row.duration_seconds = d.call_duration_seconds
    await db.commit()
    return d


async def mark_call_answered(db: AsyncSession, d: NotificationDelivery, *, now: datetime | None = None, answered_by: str | None = None) -> None:
    """The callee picked up: confirm the delivery, record who answered, cancel the rest of the escalation."""
    now = normalize_dt(now or utcnow())
    if d.channel != "miko_pbx":
        return
    if d.call_state not in (None, "pending", "answered"):
        return  # late event for an already finished call
    d.call_state = "answered"
    d.call_answered_at = d.call_answered_at or now
    d.status = "answered"
    d.last_error = None
    row = (await db.execute(select(CallConfirmation).where(CallConfirmation.delivery_id == d.id).limit(1))).scalar_one_or_none()
    if row is None:
        row = CallConfirmation(delivery_id=d.id, house_id=d.house_id, recipient=d.recipient, specialist_user_id=d.specialist_user_id or await specialist_user_by_phone(db, d.recipient), call_state="answered", answered_at=d.call_answered_at, updated_at=now)
        db.add(row)
    else:
        row.call_state = "answered"
        row.answered_at = row.answered_at or d.call_answered_at
        row.updated_at = now
    aid, lvl = await _delivery_meta(db, d)
    if aid is not None and await db.get(Alarm, aid) is not None:
        ac = await ensure_alarm_call(db, aid, d.house_id, now=now)
        if ac is not None and ac.state not in ("closed",):
            ac.state = "answered"
            ac.answered_by = answered_by or (getattr(d, "specialist_name", None) or "") or ("***" + d.recipient[-4:] if len(d.recipient) >= 4 else d.recipient)
            ac.answered_delivery_id = d.id
            ac.answered_at = d.call_answered_at
            ac.next_attempt_at = None
        # Cancel the remaining queued/pending numbers of the same alarm: they are not dialed any more.
        others = list((await db.execute(
            select(NotificationDelivery).where(NotificationDelivery.channel == "miko_pbx", NotificationDelivery.house_id == d.house_id, NotificationDelivery.id != d.id, NotificationDelivery.status.in_(["pending", "queued"]))
        )).scalars().all())
        for o in others:
            o_aid, _l = await _delivery_meta(db, o)
            if o_aid != aid:
                continue
            if o.status == "queued":
                try:
                    await _hangup_remote_channel(o)  # best effort: ask the PBX to hang up the ringing legs
                except Exception:
                    pass
            o.status = "failed"
            o.call_state = "skipped"
            o.last_error = "Авария уже подтверждена другим специалистом — звонок не выполнялся"
            o.call_ended_at = now
    await write_audit(
        db, action="notification.call_answered", entity_type="notification_delivery", entity_id=d.id, house_id=d.house_id,
        after={"state": "answered", "delivery_id": str(d.id), "answered_by": (answered_by or "***" + d.recipient[-4:] if len(d.recipient) >= 4 else "***"), "alarm_id": str(aid) if aid else None},
        actor_login="system", actor_role="SYSTEM", created_at=now,
    )
    await db.commit()


async def _hangup_remote_channel(d: NotificationDelivery) -> None:
    """Ask MikoPBX to hang up a still-ringing call of another specialist (best effort, AMI Hangup by ActionID)."""
    from app.integrations.notifications.mikopbx import hangup_by_action_id

    await hangup_by_action_id(f"alarmcall-{d.id}")
