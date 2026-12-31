"""Restrictions for remote door opening (защита от несанкционированного/ошибочного открытия).

Three independent layers, all checked on the server before a door command is created:

1. **Shift schedule** (``DOOR_OPEN_REQUIRE_ON_DUTY``, default ``true``): an interactive user (DISPATCHER/SUPERVISOR)
   may open a door only while they are on duty/shift for this boiler house according to the schedule
   (``ScheduleEntry``, section 9.5). Administrators (admin realm) and callers whose shifts are not maintained are
   covered by ``DOOR_OPEN_REQUIRE_ON_DUTY=false``; a user listed in the schedule for another time is blocked with
   403 ``DOOR_NOT_ON_DUTY``.
2. **Quiet hours** (``DOOR_OPEN_QUIET_HOURS_ENABLED``, default ``true``, ``DOOR_OPEN_QUIET_START``/``END`` in
   ``SHIFT_TIMEZONE``, default 23:00-07:00): remote opening during the quiet window is allowed only with an
   explicit written justification of at least ``DOOR_OPEN_QUIET_MIN_REASON_LENGTH`` characters (default 15) and a
   separate confirmation flag ``confirm_quiet_hours=true``; otherwise 409 ``DOOR_OPEN_QUIET_HOURS``. The window
   may cross midnight. Access-denied/emergency events are not modelled here: the dispatcher decides.
3. **Rate limit** for a user (``DOOR_OPEN_RATE_LIMIT_COUNT`` remote openings per ``DOOR_OPEN_RATE_LIMIT_WINDOW_SECONDS``,
   default 5 per 10 minutes): exceeding it returns 429 ``DOOR_OPEN_RATE_LIMITED`` with ``retry_after_seconds``
   in error details; the count uses successful commands created in the database window (not an in-memory counter),
   so it survives restarts and works across API workers.

All decisions are audited: ``skud.door_open_blocked`` (no secrets, no card data).
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.exceptions import AppError, ForbiddenError, ValidationError
from app.models.schedule import ScheduleEntry
from app.models.skud import DoorCommand
from app.services.context import normalize_dt, utcnow


def _parse_hhmm(value: str, fallback: str) -> tuple[int, int]:
    try:
        hh, mm = str(value or fallback).strip().split(":")
        h, m = int(hh), int(mm)
        if 0 <= h <= 23 and 0 <= m <= 59:
            return h, m
    except Exception:
        pass
    hh, mm = fallback.split(":")
    return int(hh), int(mm)


def in_window(now: datetime, start: str, end: str, tz_name: str) -> bool:
    """True when the local time in ``tz_name`` is inside [start, end); the window may cross midnight; start==end -> never."""
    tz = ZoneInfo(tz_name or "Asia/Yekaterinburg")
    local = normalize_dt(now).astimezone(tz)
    sh, sm = _parse_hhmm(start, "23:00")
    eh, em = _parse_hhmm(end, "07:00")
    cur = local.hour * 60 + local.minute
    a = sh * 60 + sm
    b = eh * 60 + em
    if a == b:
        return False
    if a < b:
        return a <= cur < b
    return cur >= a or cur < b


def quiet_window(now: datetime, *, s=None) -> bool:
    s = s or get_settings()
    if not bool(s.DOOR_OPEN_QUIET_HOURS_ENABLED):
        return False
    return in_window(now, s.DOOR_OPEN_QUIET_START, s.DOOR_OPEN_QUIET_END, s.SHIFT_TIMEZONE)


async def on_duty(db: AsyncSession, user_id: uuid.UUID, house_id: uuid.UUID, now: datetime) -> ScheduleEntry | None:
    """The schedule entry (shift or duty) that makes the user on duty for the house at ``now``; concrete house wins."""
    now = normalize_dt(now)
    rows = list((await db.execute(
        select(ScheduleEntry).where(
            ScheduleEntry.user_id == user_id,
            ScheduleEntry.starts_at <= now,
            ScheduleEntry.ends_at > now,
            or_(ScheduleEntry.house_id == house_id, ScheduleEntry.house_id.is_(None)),
        ).order_by(ScheduleEntry.kind.desc())
    )).scalars().all())
    if not rows:
        return None
    concrete = [r for r in rows if r.house_id == house_id]
    return (concrete or rows)[0]


async def door_open_blocked(
    db: AsyncSession,
    *,
    principal,
    user_id: uuid.UUID,
    house_id: uuid.UUID,
    reason: str,
    quiet_confirmed: bool,
    now: datetime | None = None,
    user=None,
) -> None:
    """Raise an AppError when a remote opening must not be allowed now. Does not commit (audit is added by the caller)."""
    s = get_settings()
    now = normalize_dt(now or utcnow())
    if user is None and getattr(principal, "id", None):
        from app.models.accounts import User

        user = await db.get(User, principal.id)
    # 1) Shift schedule: only an on-duty employee may open doors remotely. The rule applies to employees who
    # have a schedule (has_schedule=true) or already have at least one schedule entry; employees without a
    # schedule at all are not restricted by time (DOOR_OPEN_REQUIRE_ON_DUTY=false disables the check entirely).
    if bool(s.DOOR_OPEN_REQUIRE_ON_DUTY):
        duty = await on_duty(db, user_id, house_id, now)
        if duty is None:
            has_schedule = bool(getattr(user, "has_schedule", False)) if user is not None else False
            if not has_schedule and user is not None:
                has_entries = (await db.execute(select(ScheduleEntry.id).where(ScheduleEntry.user_id == user_id).limit(1))).scalar_one_or_none()
                has_schedule = has_entries is not None
            if has_schedule:
                raise AppError(
                    "Удалённое открытие двери доступно только сотруднику на смене/дежурстве (график смен). Обратитесь к начальнику смены.",
                    status_code=403, code="DOOR_NOT_ON_DUTY",
                    details=[{"house_id": str(house_id), "user_id": str(user_id), "reason": "not_on_duty"}],
                )
    # 2) Quiet hours: requires the explicit confirmation flag and a detailed justification.
    if quiet_window(now, s=s):
        need = max(0, int(getattr(s, "DOOR_OPEN_QUIET_MIN_REASON_LENGTH", 15) or 0))
        if not quiet_confirmed:
            raise AppError(
                "Сейчас тихое окно: удалённое открытие двери требует отдельного подтверждения (confirm_quiet_hours=true) и подробной причины.",
                status_code=409, code="DOOR_OPEN_QUIET_HOURS",
                details=[{"window": f"{s.DOOR_OPEN_QUIET_START}-{s.DOOR_OPEN_QUIET_END}", "timezone": s.SHIFT_TIMEZONE, "min_reason_length": need}],
            )
        if len(reason.strip()) < need:
            raise AppError(
                f"В тихое окно укажите подробную причину открытия (не менее {need} символов)",
                status_code=422, code="DOOR_OPEN_QUIET_REASON_TOO_SHORT",
                details=[{"field": "reason", "min_length": need, "actual": len(reason.strip())}],
            )
    # 3) Rate limit per user over the sliding window (db-backed, survives restarts and works across workers).
    limit = int(getattr(s, "DOOR_OPEN_RATE_LIMIT_COUNT", 5) or 0)
    window = int(getattr(s, "DOOR_OPEN_RATE_LIMIT_WINDOW_SECONDS", 600) or 0)
    if limit > 0 and window > 0:
        since = now - timedelta(seconds=window)
        rows = list((await db.execute(
            select(DoorCommand.created_at).where(
                DoorCommand.requested_by == user_id, DoorCommand.command == "open",
                DoorCommand.created_at >= since,
            ).order_by(DoorCommand.created_at.desc()).limit(limit)
        )).scalars().all())
        if len(rows) >= limit:
            oldest = normalize_dt(rows[-1])
            retry_after = max(1, int((oldest + timedelta(seconds=window) - now).total_seconds()) + 1)
            raise AppError(
                f"Превышен лимит удалённых открытий дверей: не более {limit} за {window // 60} мин. Повторите через {retry_after} с.",
                status_code=429, code="DOOR_OPEN_RATE_LIMITED",
                details=[{"limit": limit, "window_seconds": window, "retry_after_seconds": retry_after}],
            )


def door_limits_public_status(now: datetime | None = None, s=None) -> dict:
    """Public (no secrets) description of the door limitations for the UI and API."""
    s = s or get_settings()
    now = normalize_dt(now or utcnow())
    quiet = quiet_window(now, s=s)
    tz = ZoneInfo(s.SHIFT_TIMEZONE or "Asia/Yekaterinburg")
    return {
        "require_on_duty": bool(s.DOOR_OPEN_REQUIRE_ON_DUTY),
        "quiet_hours": {
            "enabled": bool(s.DOOR_OPEN_QUIET_HOURS_ENABLED), "start": s.DOOR_OPEN_QUIET_START, "end": s.DOOR_OPEN_QUIET_END,
            "timezone": s.SHIFT_TIMEZONE, "active": quiet, "local_time": now.astimezone(tz).strftime("%H:%M"),
            "min_reason_length": int(getattr(s, "DOOR_OPEN_QUIET_MIN_REASON_LENGTH", 15) or 0),
        },
        "rate_limit": {"count": int(s.DOOR_OPEN_RATE_LIMIT_COUNT or 0), "window_seconds": int(s.DOOR_OPEN_RATE_LIMIT_WINDOW_SECONDS or 0)},
        "max_open_seconds": 30,
    }
