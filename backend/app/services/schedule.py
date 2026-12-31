"""Shift and duty schedule: validation, CRUD helpers and current on-duty resolution for alarm calling.

All timestamps are stored in UTC. Naive input (API requests, admin panel datetime-local) is interpreted in
``SHIFT_TIMEZONE`` (default ``Asia/Yekaterinburg``); aware datetimes are converted to UTC.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.exceptions import ConflictError, ValidationError
from app.integrations.notifications.mikopbx import normalize_phone
from app.models.accounts import User
from app.models.assets import BoilerHouse
from app.models.schedule import ScheduleEntry
from app.services.audit import write_audit
from app.services.context import ClientInfo, Principal, normalize_dt, utcnow

KINDS = ("shift", "duty")
KIND_LABELS = {"shift": "смена", "duty": "дежурство"}
MAX_DURATION = timedelta(days=31)
_KIND_ORDER = {"duty": 0, "shift": 1}


def schedule_tz() -> tuple[ZoneInfo, str]:
    """Return the configured schedule timezone (with a safe fallback) and its name."""
    name = (getattr(get_settings(), "SHIFT_TIMEZONE", "") or "Asia/Yekaterinburg").strip()
    try:
        return ZoneInfo(name), name
    except (ZoneInfoNotFoundError, ValueError):
        try:
            return ZoneInfo("Asia/Yekaterinburg"), "Asia/Yekaterinburg"
        except ZoneInfoNotFoundError:
            return ZoneInfo("UTC"), "UTC"


def parse_input_dt(value: datetime | str | None, tz: ZoneInfo | None = None) -> datetime | None:
    """Parse an API datetime: naive values are local (SHIFT_TIMEZONE), result is always UTC."""
    if value is None or value == "":
        return None
    tz = tz or schedule_tz()[0]
    if isinstance(value, datetime):
        dt = value
    else:
        raw = str(value).strip().replace("Z", "+00:00")
        try:
            dt = datetime.fromisoformat(raw)
        except ValueError as exc:
            raise ValidationError("Некорректная дата/время (ожидается ISO 8601)") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz)
    return normalize_dt(dt)


def _local(dt: datetime | None, tz: ZoneInfo) -> datetime | None:
    v = normalize_dt(dt)
    return v.astimezone(tz) if v is not None else None


def _fmt_local_input(dt: datetime | None, tz: ZoneInfo) -> str | None:
    v = _local(dt, tz)
    return v.strftime("%Y-%m-%dT%H:%M") if v is not None else None


def _fmt_local_iso(dt: datetime | None, tz: ZoneInfo) -> str | None:
    v = _local(dt, tz)
    return v.isoformat(timespec="minutes") if v is not None else None


async def _load_user_house(db: AsyncSession, user_id: uuid.UUID, house_id: uuid.UUID | None) -> tuple[User, BoilerHouse | None]:
    user = await db.get(User, user_id)
    if user is None:
        raise ValidationError("Пользователь не найден", [{"user_id": str(user_id)}])
    if not user.is_active:
        raise ValidationError("Нельзя назначить в график отключённого пользователя", [{"user_id": str(user_id)}])
    house = None
    if house_id is not None:
        house = await db.get(BoilerHouse, house_id)
        if house is None or house.is_deleted:
            raise ValidationError("Котельная не найдена", [{"house_id": str(house_id)}])
    return user, house


def _validate_period(starts_at: datetime | None, ends_at: datetime | None) -> tuple[datetime, datetime]:
    if starts_at is None or ends_at is None:
        raise ValidationError("Укажите начало и окончание смены/дежурства")
    starts = normalize_dt(starts_at)
    ends = normalize_dt(ends_at)
    if ends <= starts:
        raise ValidationError("Окончание должно быть позже начала")
    if ends - starts > MAX_DURATION:
        raise ValidationError("Длительность одной записи графика не может превышать 31 день")
    return starts, ends


async def _check_overlap(db: AsyncSession, *, user_id: uuid.UUID, starts_at: datetime, ends_at: datetime, exclude_id: uuid.UUID | None = None) -> None:
    """One user cannot have overlapping schedule entries (neither two shifts, nor a shift and a duty)."""
    stmt = select(ScheduleEntry).where(
        ScheduleEntry.user_id == user_id,
        ScheduleEntry.starts_at < ends_at,
        ScheduleEntry.ends_at > starts_at,
    )
    if exclude_id is not None:
        stmt = stmt.where(ScheduleEntry.id != exclude_id)
    row = (await db.execute(stmt.limit(1))).scalar_one_or_none()
    if row is not None:
        raise ConflictError(
            "У пользователя уже есть пересекающаяся запись графика (смена или дежурство)",
            [{
                "entry_id": str(row.id), "kind": row.kind,
                "starts_at": normalize_dt(row.starts_at).isoformat(), "ends_at": normalize_dt(row.ends_at).isoformat(),
            }],
        )


async def _check_duty_unique(db: AsyncSession, *, house_id: uuid.UUID | None, starts_at: datetime, ends_at: datetime, exclude_id: uuid.UUID | None = None) -> None:
    """At most one on-duty specialist per object (house_id NULL = all objects) at any moment."""
    stmt = select(ScheduleEntry).where(
        ScheduleEntry.kind == "duty",
        ScheduleEntry.starts_at < ends_at,
        ScheduleEntry.ends_at > starts_at,
    )
    stmt = stmt.where(ScheduleEntry.house_id.is_(None) if house_id is None else ScheduleEntry.house_id == house_id)
    if exclude_id is not None:
        stmt = stmt.where(ScheduleEntry.id != exclude_id)
    row = (await db.execute(stmt.limit(1))).scalar_one_or_none()
    if row is not None:
        scope = "на все объекты" if house_id is None else "на эту котельную"
        raise ConflictError(
            f"Дежурный {scope} на это время уже назначен",
            [{
                "entry_id": str(row.id), "user_id": str(row.user_id),
                "starts_at": normalize_dt(row.starts_at).isoformat(), "ends_at": normalize_dt(row.ends_at).isoformat(),
            }],
        )


def _audit_out(entry: ScheduleEntry) -> dict:
    return {
        "user_id": str(entry.user_id),
        "house_id": str(entry.house_id) if entry.house_id else None,
        "kind": entry.kind,
        "starts_at": normalize_dt(entry.starts_at).isoformat() if entry.starts_at else None,
        "ends_at": normalize_dt(entry.ends_at).isoformat() if entry.ends_at else None,
        "note": entry.note or "",
    }


def entry_out(entry: ScheduleEntry, *, user: User | None, house: BoilerHouse | None, now: datetime, tz: ZoneInfo) -> dict:
    now = normalize_dt(now)
    starts = normalize_dt(entry.starts_at)
    ends = normalize_dt(entry.ends_at)
    active = starts <= now < ends
    status = "active" if active else ("upcoming" if starts > now else "finished")
    return {
        "id": entry.id,
        "user_id": entry.user_id,
        "user_login": user.login if user else None,
        "user_full_name": user.full_name if user else None,
        "user_role": user.role if user else None,
        "user_phone": user.phone if user else None,
        "house_id": entry.house_id,
        "house_code": house.code if house else None,
        "house_name": house.name if house else None,
        "kind": entry.kind,
        "kind_label": KIND_LABELS.get(entry.kind, entry.kind),
        "starts_at": starts,
        "ends_at": ends,
        "starts_at_local": _fmt_local_iso(starts, tz),
        "ends_at_local": _fmt_local_iso(ends, tz),
        "starts_at_input": _fmt_local_input(starts, tz),
        "ends_at_input": _fmt_local_input(ends, tz),
        "note": entry.note or "",
        "active_now": active,
        "status": status,
        "created_at": entry.created_at,
        "updated_at": entry.updated_at,
    }


async def create_entry(db: AsyncSession, data: dict, *, actor: Principal, info: ClientInfo, now: datetime | None = None) -> ScheduleEntry:
    tz = schedule_tz()[0]
    starts, ends = _validate_period(parse_input_dt(data.get("starts_at"), tz), parse_input_dt(data.get("ends_at"), tz))
    user_id = data["user_id"]
    house_id = data.get("house_id")
    kind = str(data.get("kind") or "shift").strip().lower()
    if kind not in KINDS:
        raise ValidationError("Тип записи должен быть shift (смена) или duty (дежурство)")
    await _load_user_house(db, user_id, house_id)
    await _check_overlap(db, user_id=user_id, starts_at=starts, ends_at=ends)
    if kind == "duty":
        await _check_duty_unique(db, house_id=house_id, starts_at=starts, ends_at=ends)
    entry = ScheduleEntry(
        user_id=user_id, house_id=house_id, kind=kind, starts_at=starts, ends_at=ends,
        note=str(data.get("note") or "").strip()[:500], created_by=actor.id,
    )
    db.add(entry)
    await db.flush()
    await write_audit(
        db, action="schedule.create", entity_type="schedule_entry", entity_id=entry.id, house_id=house_id,
        after=_audit_out(entry), actor=actor, info=info, created_at=normalize_dt(now or utcnow()),
    )
    return entry


async def update_entry(db: AsyncSession, entry: ScheduleEntry, data: dict, *, actor: Principal, info: ClientInfo, now: datetime | None = None) -> ScheduleEntry:
    tz = schedule_tz()[0]
    data = dict(data)
    for required in ("user_id", "kind", "starts_at", "ends_at"):
        if required in data and data[required] is None:
            data.pop(required)
    before = _audit_out(entry)
    user_id = data.get("user_id", entry.user_id)
    house_id = data["house_id"] if "house_id" in data else entry.house_id
    kind = str(data.get("kind", entry.kind) or entry.kind).strip().lower()
    if kind not in KINDS:
        raise ValidationError("Тип записи должен быть shift (смена) или duty (дежурство)")
    starts_in = parse_input_dt(data["starts_at"], tz) if "starts_at" in data and data["starts_at"] is not None else normalize_dt(entry.starts_at)
    ends_in = parse_input_dt(data["ends_at"], tz) if "ends_at" in data and data["ends_at"] is not None else normalize_dt(entry.ends_at)
    starts, ends = _validate_period(starts_in, ends_in)
    await _load_user_house(db, user_id, house_id)
    await _check_overlap(db, user_id=user_id, starts_at=starts, ends_at=ends, exclude_id=entry.id)
    if kind == "duty":
        await _check_duty_unique(db, house_id=house_id, starts_at=starts, ends_at=ends, exclude_id=entry.id)
    entry.user_id = user_id
    entry.house_id = house_id
    entry.kind = kind
    entry.starts_at = starts
    entry.ends_at = ends
    if "note" in data:
        entry.note = str(data.get("note") or "").strip()[:500]
    entry.updated_at = normalize_dt(now or utcnow())
    await db.flush()
    await write_audit(
        db, action="schedule.update", entity_type="schedule_entry", entity_id=entry.id, house_id=entry.house_id,
        before=before, after=_audit_out(entry), actor=actor, info=info, created_at=normalize_dt(now or utcnow()),
    )
    return entry


async def delete_entry(db: AsyncSession, entry: ScheduleEntry, *, actor: Principal, info: ClientInfo, now: datetime | None = None) -> None:
    before = _audit_out(entry)
    entry_id = entry.id
    house_id = entry.house_id
    await db.delete(entry)
    await write_audit(
        db, action="schedule.delete", entity_type="schedule_entry", entity_id=entry_id, house_id=house_id,
        before=before, actor=actor, info=info, created_at=normalize_dt(now or utcnow()),
    )


async def _active_entries(db: AsyncSession, *, now: datetime, house_id: uuid.UUID | None = None, all_houses: bool = False) -> list[tuple[ScheduleEntry, User, BoilerHouse | None]]:
    now = normalize_dt(now)
    stmt = (
        select(ScheduleEntry, User)
        .join(User, User.id == ScheduleEntry.user_id)
        .where(ScheduleEntry.starts_at <= now, ScheduleEntry.ends_at > now)
    )
    if not all_houses:
        if house_id is None:
            stmt = stmt.where(ScheduleEntry.house_id.is_(None))
        else:
            stmt = stmt.where(or_(ScheduleEntry.house_id == house_id, ScheduleEntry.house_id.is_(None)))
    rows = list((await db.execute(stmt)).all())
    out: list[tuple[ScheduleEntry, User, BoilerHouse | None]] = []
    houses: dict[uuid.UUID, BoilerHouse | None] = {}
    for entry, user in rows:
        if entry.house_id is not None and entry.house_id not in houses:
            houses[entry.house_id] = await db.get(BoilerHouse, entry.house_id)
        house = houses.get(entry.house_id) if entry.house_id is not None else None
        if entry.house_id is not None and (house is None or house.is_deleted):
            continue
        out.append((entry, user, house))
    out.sort(key=lambda it: (
        _KIND_ORDER.get(it[0].kind, 9),
        0 if it[0].house_id is not None else 1,
        normalize_dt(it[0].starts_at),
        (it[1].full_name or "").lower(),
        it[1].login,
        str(it[0].id),
    ))
    return out


async def scheduled_specialists(db: AsyncSession, *, house_id: uuid.UUID | None, now: datetime | None = None, all_houses: bool | None = None) -> list[dict]:
    """Call-ready SPECIALIST users scheduled (duty/shift) at ``now``, in priority order (no phone duplicates).

    Only active users with role SPECIALIST, alarm_call_enabled=true and a phone are returned: the schedule
    prioritizes who is called first, it never calls monitoring users or disabled specialists.
    When ``house_id`` is None and ``all_houses`` is not explicitly False, entries of every house are considered.
    """
    now = normalize_dt(now or utcnow())
    if all_houses is None:
        all_houses = house_id is None
    tz, _tz_name = schedule_tz()
    rows = await _active_entries(db, now=now, house_id=house_id, all_houses=all_houses)
    out: list[dict] = []
    seen_phones: set[str] = set()
    seen_users: set[uuid.UUID] = set()
    for entry, user, _house in rows:
        if user.role != "SPECIALIST" or not user.is_active or not user.alarm_call_enabled or not user.phone:
            continue
        if user.id in seen_users:
            continue
        norm = normalize_phone(user.phone)
        if not norm or norm in seen_phones:
            continue
        seen_users.add(user.id)
        seen_phones.add(norm)
        out.append({
            "phone": norm, "user_id": user.id, "full_name": user.full_name, "login": user.login,
            "kind": entry.kind, "entry_id": entry.id, "house_id": entry.house_id,
            "starts_at": normalize_dt(entry.starts_at), "ends_at": normalize_dt(entry.ends_at),
            "starts_at_local": _fmt_local_iso(entry.starts_at, tz), "ends_at_local": _fmt_local_iso(entry.ends_at, tz),
        })
    return out


async def schedule_now(db: AsyncSession, *, now: datetime | None = None, house_id: uuid.UUID | None = None) -> dict:
    """Who is on duty / on shift right now (for the admin panel and alarm calling diagnostics)."""
    now = normalize_dt(now or utcnow())
    tz, tz_name = schedule_tz()
    rows = await _active_entries(db, now=now, house_id=house_id, all_houses=False if house_id is not None else True)
    items: list[dict] = []
    for entry, user, house in rows:
        data = entry_out(entry, user=user, house=house, now=now, tz=tz)
        data["user_is_active"] = bool(user.is_active)
        data["call_ready"] = bool(user.role == "SPECIALIST" and user.is_active and user.alarm_call_enabled and normalize_phone(user.phone))
        items.append(data)
    recipients = await scheduled_specialists(db, house_id=house_id, now=now, all_houses=house_id is None)
    return {
        "now": now,
        "timezone": tz_name,
        "local_time": _fmt_local_iso(now, tz),
        "house_id": house_id,
        "items": items,
        "duty": [x for x in items if x["kind"] == "duty"],
        "shift": [x for x in items if x["kind"] == "shift"],
        "call_recipients": [
            {
                "user_id": r["user_id"], "full_name": r["full_name"], "login": r["login"], "phone": r["phone"],
                "kind": r["kind"], "entry_id": r["entry_id"], "house_id": r["house_id"],
                "starts_at_local": r["starts_at_local"], "ends_at_local": r["ends_at_local"],
            }
            for r in recipients
        ],
    }
