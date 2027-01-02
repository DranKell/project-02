"""Quiet (night) hours for non-critical notifications.

The window is configured by NOTIFY_QUIET_HOURS_ENABLED, NOTIFY_QUIET_START and NOTIFY_QUIET_END ("HH:MM") and is
evaluated in SHIFT_TIMEZONE (the same timezone as the shift schedule). Critical alarm notifications
(event_type=alarm), "no data from PLC" source alerts (event_type=source) and admin test sends (rule_id IS NULL)
are never suppressed; warn/skud/energy deliveries are deferred until the end of the window (status
``quiet_hours``, ``next_attempt_at`` = window end).
"""
from __future__ import annotations

from datetime import datetime, timedelta

from app.core.config import get_settings
from app.services.context import normalize_dt, utcnow

DEFERRED_EVENT_TYPES = ("warn", "skud", "energy")
ALWAYS_DELIVERED = ("alarm", "source", "health", "test")


def _tz():
    from app.services.schedule import schedule_tz

    return schedule_tz()[0], schedule_tz()[1]


def _parse_hhmm(raw: str | None, default_minutes: int) -> int:
    text = str(raw or "").strip()
    try:
        hh, mm = text.split(":", 1)
        h = int(hh)
        m = int(mm)
        if 0 <= h <= 23 and 0 <= m <= 59:
            return h * 60 + m
    except Exception:
        pass
    return default_minutes


def _fmt_hhmm(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def quiet_window(now: datetime | None = None, s=None) -> dict:
    """Return the quiet-window state at ``now`` (internal helper; includes local until)."""
    s = s or get_settings()
    tz, tz_name = _tz()
    now_utc = normalize_dt(now or utcnow())
    start_min = _parse_hhmm(getattr(s, "NOTIFY_QUIET_START", "23:00"), 23 * 60)
    end_min = _parse_hhmm(getattr(s, "NOTIFY_QUIET_END", "07:00"), 7 * 60)
    enabled = bool(getattr(s, "NOTIFY_QUIET_HOURS_ENABLED", False)) and start_min != end_min
    local = now_utc.astimezone(tz)
    cur = local.hour * 60 + local.minute
    active = False
    until_local: datetime | None = None
    if enabled:
        end_h, end_m = end_min // 60, end_min % 60
        if start_min < end_min:
            if start_min <= cur < end_min:
                active = True
                until_local = local.replace(hour=end_h, minute=end_m, second=0, microsecond=0)
        else:
            # Window crosses midnight, e.g. 23:00 -> 07:00
            if cur >= start_min:
                active = True
                tomorrow = local + timedelta(days=1)
                until_local = tomorrow.replace(hour=end_h, minute=end_m, second=0, microsecond=0)
            elif cur < end_min:
                active = True
                until_local = local.replace(hour=end_h, minute=end_m, second=0, microsecond=0)
    until = normalize_dt(until_local) if until_local is not None else None
    return {
        "enabled": enabled,
        "active": active,
        "start": _fmt_hhmm(start_min),
        "end": _fmt_hhmm(end_min),
        "timezone": tz_name,
        "until": until,
        "until_local": until_local,
    }


def quiet_hours_public_status(now: datetime | None = None, s=None) -> dict:
    """Safe public description of the quiet window (no secrets)."""
    w = quiet_window(now, s)
    return {
        "enabled": w["enabled"],
        "active": w["active"],
        "start": w["start"],
        "end": w["end"],
        "timezone": w["timezone"],
        "until": w["until"].isoformat() if w["until"] is not None else None,
        "deferred_event_types": list(DEFERRED_EVENT_TYPES),
        "always_delivered": list(ALWAYS_DELIVERED),
    }
