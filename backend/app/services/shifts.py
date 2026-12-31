"""Shift acceptance and handover (приём и передача смены) and the handover shift report.

A shift is a fixed window 08:00-20:00 (day) or 20:00-08:00 (night) in the house timezone (``SHIFT_TIMEZONE``
for all-objects records). Every record is stored in UTC in ``shift_handovers``:

* ``accept`` (state ``accepted``) — the dispatcher accepted the shift: checklist, comment and a copy of the
  open alarms / active shift notes at that moment;
* ``handover`` (state ``handed_over``) — the outgoing dispatcher handed the shift over to a named colleague:
  checklist, comment, notes left for the next shift, a snapshot summary and the generated shift report
  (``Report(kind="shift", state="handover")``), whose JSON is the source for the CSV/print export.

Content checks (``checklist`` + ``checks``) are fixed on the server so the UI can display them; the client sends
which items were ticked and an optional comment for each. Nothing from telemetry is taken on trust: the summary is
built from the database at the moment of the record.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.exceptions import ConflictError, ForbiddenError, NotFoundError, ValidationError
from app.models.accounts import User
from app.models.alarms import ActivityLog, Alarm, Report, ShiftHandover, ShiftNote
from app.models.assets import BoilerHouse
from app.models.telemetry import TelemetryCurrent
from app.services.audit import add_activity, write_audit
from app.services.context import ClientInfo, Principal, normalize_dt, utcnow
from app.services.energy import shift_window
from app.services.houses_view import _current_house_status

KINDS = ("accept", "handover")
KIND_LABELS = {"accept": "Приём смены", "handover": "Передача смены"}
STATE_LABELS = {"draft": "черновик", "accepted": "смена принята", "handed_over": "смена передана"}

# Checklist templates (id, title, hint). The client ticks the items; unknown ids are dropped; missing ids are false.
CHECKLISTS = {
    "accept": [
        {"id": "telemetry", "title": "Телеметрия объектов актуальна", "hint": "Все доступные объекты на связи, время последнего обновления проверено"},
        {"id": "alarms", "title": "Активные аварии и предупреждения просмотрены", "hint": "Проверен список непринятых событий по своим объектам"},
        {"id": "skud", "title": "СКУД и состояние дверей проверены", "hint": "Точки доступа на связи, замки закрыты или причина открытия известна"},
        {"id": "cameras", "title": "Камеры: доступность проверена", "hint": "Замечания по камерам записаны в комментарий"},
        {"id": "notify", "title": "Каналы уведомлений в работе", "hint": "Обзвон и сообщения настроены, журнал доставки без неожиданных ошибок"},
        {"id": "documents", "title": "Документация и ключи на месте", "hint": "Инструкции, ключи, журнал приняты по описи"},
    ],
    "handover": [
        {"id": "alarms", "title": "Активные аварии переданы следующему диспетчеру", "hint": "Непринятые события переданы с устным и письменным подтверждением"},
        {"id": "unfinished", "title": "Незавершённые работы переданы", "hint": "Наряды, переключения, ремонтные работы указаны в заметках"},
        {"id": "telemetry", "title": "Замечания по связи и телеметрии отмечены", "hint": "Объекты без связи, неисправные датчики, замечания по качеству данных"},
        {"id": "skud", "title": "Доступ и двери переданы", "hint": "Открытые замки, гостевые пропуска, незакрытые визиты"},
        {"id": "documents", "title": "Документация и оборудование сданы", "hint": "Ключи, телефон, рабочие места в порядке"},
    ],
}
CHECKLIST_IDS = {kind: [i["id"] for i in items] for kind, items in CHECKLISTS.items()}


def _iso(dt: datetime | None) -> str | None:
    dt = normalize_dt(dt)
    return dt.isoformat().replace("+00:00", "Z") if dt else None


def house_tz(house: BoilerHouse | None, requested: str | None = None) -> str:
    if requested:
        try:
            from zoneinfo import ZoneInfo

            ZoneInfo(requested)
        except Exception as exc:
            raise ValidationError("Неизвестный часовой пояс") from exc
        return requested
    if house is not None and getattr(house, "timezone", None):
        return house.timezone
    return get_settings().SHIFT_TIMEZONE


def shift_info(now: datetime, tz_name: str) -> dict:
    """Shift window (day 08:00-20:00 / night 20:00-08:00) in the given timezone."""
    sw = shift_window(now, tz_name)
    return {
        "shift": sw["shift"], "label": sw["label"], "start": sw["start"], "end": sw["end"], "progress": sw["progress"],
        "timezone": tz_name, "local_date": sw["local_date"], "start_local": sw["start_local"], "end_local": sw["end_local"],
    }


def normalize_checklist(kind: str, items: list[dict] | None) -> list[dict]:
    """Keep only known checklist ids, in server order, with checked/comment."""
    given: dict[str, dict] = {}
    for it in items or []:
        if isinstance(it, dict) and it.get("id") in CHECKLIST_IDS[kind]:
            given[str(it["id"])] = it
    out = []
    for tpl in CHECKLISTS[kind]:
        it = given.get(tpl["id"], {})
        comment = str(it.get("comment") or "").strip()[:500]
        out.append({"id": tpl["id"], "title": tpl["title"], "hint": tpl["hint"], "checked": bool(it.get("checked")), "comment": comment})
    return out


async def _shift_notes(db: AsyncSession, start: datetime, end: datetime, house_ids: list[uuid.UUID], house_id: uuid.UUID | None) -> list[dict]:
    stmt = select(ShiftNote).where(ShiftNote.created_at >= start, ShiftNote.created_at < end)
    if house_id is not None:
        stmt = stmt.where(or_(ShiftNote.house_id == house_id, ShiftNote.house_id.is_(None)))
    elif house_ids:
        stmt = stmt.where(or_(ShiftNote.house_id.is_(None), ShiftNote.house_id.in_(house_ids)))
    else:
        return []
    rows = list((await db.execute(stmt.order_by(ShiftNote.created_at.desc()).limit(200))).scalars().all())
    return [
        {"id": str(n.id), "house_id": str(n.house_id) if n.house_id else None, "author": n.author_name, "author_role": n.author_role, "text": n.text, "created_at": _iso(n.created_at)}
        for n in rows
    ]


async def _open_alarms(db: AsyncSession, house_ids: list[uuid.UUID], house_id: uuid.UUID | None) -> list[dict]:
    if house_id is not None:
        scope = [house_id]
    else:
        scope = house_ids
    if not scope:
        return []
    rows = list((await db.execute(select(Alarm).where(Alarm.is_active.is_(True), Alarm.house_id.in_(scope)).order_by(Alarm.raised_at.desc()).limit(300))).scalars().all())
    return [
        {"id": str(a.id), "house_id": str(a.house_id), "level": a.level, "parameter_code": a.parameter_code, "message": a.message,
         "raised_at": _iso(a.raised_at), "acked_at": _iso(a.acked_at), "acked_by": a.acked_by_name, "repeat_count": int(a.repeat_count or 0)}
        for a in rows
    ]


async def _notes_between(db: AsyncSession, start: datetime, end: datetime, house_ids: list[uuid.UUID]) -> int:
    if not house_ids:
        return 0
    from sqlalchemy import func as safunc

    return int((await db.execute(select(safunc.count()).select_from(ShiftNote).where(ShiftNote.created_at >= start, ShiftNote.created_at < end, (ShiftNote.house_id.is_(None)) | (ShiftNote.house_id.in_(house_ids))))).scalar_one())


async def build_summary(db: AsyncSession, *, house_id: uuid.UUID | None, house_ids: list[uuid.UUID], shift: dict, now: datetime) -> dict:
    """Period snapshot for the record: houses on/off line, open alarms, actions and notes during the shift."""
    from sqlalchemy import func as safunc

    houses = [h for h in [await db.get(BoilerHouse, hid) for hid in house_ids] if h is not None and not h.is_deleted] if house_ids else []
    if house_id is not None:
        houses = [h for h in houses if h.id == house_id]
    houses.sort(key=lambda h: h.code)
    on_line = 0
    house_rows = []
    for h in houses:
        cur = list((await db.execute(select(TelemetryCurrent.state, TelemetryCurrent.source_ts).where(TelemetryCurrent.house_id == h.id))).all())
        rows = [(st, ts) for st, ts in cur]
        status = _current_house_status(h, rows, now)
        latest = max((normalize_dt(ts) for _, ts in rows if ts is not None), default=None)
        if status != "offline":
            on_line += 1
        house_rows.append({"id": str(h.id), "code": h.code, "name": h.name, "status": status, "last_seen_at": _iso(latest)})
    scope = [house_id] if house_id is not None else house_ids
    alarms_open = await _open_alarms(db, house_ids, house_id)
    alarms_in_shift = []
    if scope:
        al = list((await db.execute(select(Alarm).where(Alarm.house_id.in_(scope), or_(Alarm.raised_at >= shift["start"], Alarm.recovered_at >= shift["start"])).order_by(Alarm.raised_at.desc()).limit(200))).scalars().all())
        alarms_in_shift = [{"id": str(a.id), "house_id": str(a.house_id), "level": a.level, "message": a.message, "raised_at": _iso(a.raised_at), "acked_at": _iso(a.acked_at), "recovered_at": _iso(a.recovered_at)} for a in al]
    actions_in_shift = 0
    if scope:
        actions_in_shift = int((await db.execute(select(safunc.count()).select_from(ActivityLog).where(ActivityLog.created_at >= shift["start"], ActivityLog.created_at < shift["end"], (ActivityLog.house_id.is_(None)) | (ActivityLog.house_id.in_(scope))))).scalar_one())
    notes_count = await _notes_between(db, shift["start"], shift["end"], scope)
    return {
        "houses_total": len(houses), "houses_on_line": on_line,
        "houses_offline": [x["code"] for x in house_rows if x["status"] == "offline"],
        "alarms_active": sum(1 for a in alarms_open if a["level"] == "alarm"),
        "warnings_active": sum(1 for a in alarms_open if a["level"] == "warn"),
        "unacked_active": sum(1 for a in alarms_open if a["acked_at"] is None),
        "alarms_in_shift": len(alarms_in_shift), "actions_in_shift": actions_in_shift, "notes_in_shift": notes_count,
        "houses": house_rows, "open_alarms": alarms_open, "shift_alarms": alarms_in_shift,
    }


def record_out(h: ShiftHandover, *, alarms: list[dict] | None = None) -> dict:
    """Public JSON of a shift record (no secrets; alarms are not embedded except in detailed views)."""
    tz = h.timezone or "Asia/Yekaterinburg"
    from zoneinfo import ZoneInfo

    z = ZoneInfo(tz)
    return {
        "id": h.id, "kind": h.kind, "kind_label": KIND_LABELS.get(h.kind, h.kind), "state": h.state, "state_label": STATE_LABELS.get(h.state, h.state),
        "house_id": h.house_id, "user_id": h.user_id, "user_name": h.user_name, "user_role": h.user_role,
        "shift_start": h.shift_start, "shift_end": h.shift_end, "shift": "day" if normalize_dt(h.shift_start).astimezone(z).hour == 8 else "night",
        "period_start": h.period_start, "period_end": h.period_end, "timezone": tz,
        "shift_start_local": normalize_dt(h.shift_start).astimezone(z).isoformat(), "shift_end_local": normalize_dt(h.shift_end).astimezone(z).isoformat(),
        "comment": h.comment or "", "checklists": list(h.checklists or []),
        "notes": list(h.notes or []), "notes_count": len(h.notes or []),
        "summary": dict(h.summary or {}), "report_id": h.report_id,
        "received_by_id": h.received_by_id, "received_by_name": h.received_by_name or "", "received_at": h.received_at,
        "created_at": h.created_at, "updated_at": h.updated_at,
    }


async def _scope_for(db: AsyncSession, principal: Principal, house_ids: list[uuid.UUID], house_id: uuid.UUID | None) -> list[uuid.UUID]:
    from app.services.houses import assert_house_access

    if house_id is not None:
        await assert_house_access(db, principal, house_id)
        return [house_id]
    return list(house_ids)


def _require_shift_role(principal: Principal) -> None:
    if principal.role not in ("DISPATCHER", "SUPERVISOR"):
        raise ForbiddenError("Приём и передача смены доступны диспетчеру и начальнику смены")


async def _house_tz_for(db: AsyncSession, house_id: uuid.UUID | None, house_ids: list[uuid.UUID], tz: str | None) -> str:
    house = await db.get(BoilerHouse, house_id) if house_id is not None else None
    if house is None and house_ids:
        house = await db.get(BoilerHouse, house_ids[0])
    return house_tz(house, tz)


async def current_shift(db: AsyncSession, *, house_id: uuid.UUID | None, house_ids: list[uuid.UUID], now: datetime | None = None, tz: str | None = None) -> dict:
    now = normalize_dt(now or utcnow())
    tz_name = await _house_tz_for(db, house_id, house_ids, tz)
    sw = shift_info(now, tz_name)
    stmt = select(ShiftHandover).where(ShiftHandover.shift_start == sw["start"], ShiftHandover.shift_end == sw["end"])
    if house_id is not None:
        stmt = stmt.where(ShiftHandover.house_id == house_id)
    else:
        stmt = stmt.where(ShiftHandover.house_id.is_(None))
    rows = list((await db.execute(stmt)).scalars().all())
    accept = next((r for r in rows if r.kind == "accept"), None)
    handover = next((r for r in rows if r.kind == "handover"), None)
    return {
        "shift": {
            "shift": sw["shift"], "label": sw["label"], "start": sw["start"], "end": sw["end"], "progress": sw["progress"],
            "timezone": tz_name, "local_date": sw["local_date"], "start_local": sw["start_local"], "end_local": sw["end_local"],
        },
        "house_id": house_id,
        "checks": {"accept": CHECKLISTS["accept"], "handover": CHECKLISTS["handover"]},
        "accept": record_out(accept) if accept else None,
        "handover": record_out(handover) if handover else None,
        "active_notes": await _shift_notes(db, sw["start"], sw["end"], house_ids, house_id),
        "open_alarms": await _open_alarms(db, house_ids, house_id),
    }


async def create_record(
    db: AsyncSession, *, principal: Principal, house_ids: list[uuid.UUID], payload: dict, info: ClientInfo | None = None,
    now: datetime | None = None, allow_force: bool = False,
) -> ShiftHandover:
    """Accept or hand over the current shift for ``house_id`` (None = all objects).

    One acceptance and one handover per shift (and per all-objects scope) — a second attempt returns 409 with the
    existing record id. The handover also creates the shift report snapshot (``Report`` with ``kind="shift"``).
    """
    _require_shift_role(principal)
    now = normalize_dt(now or utcnow())
    kind = str(payload.get("kind") or "").strip().lower()
    if kind not in KINDS:
        raise ValidationError("Тип записи должен быть accept или handover")
    house_id = payload.get("house_id")
    if house_id is not None and not isinstance(house_id, uuid.UUID):
        try:
            house_id = uuid.UUID(str(house_id))
        except Exception as exc:
            raise ValidationError("Некорректный идентификатор котельной") from exc
    scope = await _scope_for(db, principal, house_ids, house_id)
    comment = str(payload.get("comment") or "").strip()
    if len(comment) > 2000:
        raise ValidationError("Комментарий не длиннее 2000 символов")
    received_by = payload.get("received_by_name") or payload.get("to_user_name") or payload.get("to_login")
    received_by_name = str(received_by or "").strip()[:255]
    received_by_id = payload.get("received_by_id")
    if received_by_id is not None and not isinstance(received_by_id, uuid.UUID):
        try:
            received_by_id = uuid.UUID(str(received_by_id))
        except Exception as exc:
            raise ValidationError("Некорректный пользователь, принимающий смену") from exc
    if received_by_id is not None:
        target = await db.get(User, received_by_id)
        if target is None:
            raise ValidationError("Пользователь, принимающий смену, не найден")
        if not received_by_name:
            received_by_name = target.full_name or target.login
    if kind == "handover" and not received_by_name:
        raise ValidationError("Укажите, кому передаётся смена (received_by_name или received_by_id)")
    tz_name = await _house_tz_for(db, house_id, scope, str(payload.get("timezone") or "").strip() or None)
    sw = shift_info(now, tz_name)
    checklist = normalize_checklist(kind, payload.get("checklist"))
    force = bool(payload.get("force")) or bool(allow_force)
    if kind == "accept" and not any(it["checked"] for it in checklist) and not force:
        missing = [it["id"] for it in checklist]
        raise ValidationError("Отметьте выполненные пункты проверки при приёме смены", [{"field": "checklist", "items": missing}])
    if kind == "handover" and not any(it["checked"] for it in checklist) and not force:
        raise ValidationError("Отметьте выполненные пункты при передаче смены", [{"field": "checklist"}])

    existing_stmt = select(ShiftHandover).where(
        ShiftHandover.kind == kind, ShiftHandover.shift_start == sw["start"], ShiftHandover.shift_end == sw["end"],
    )
    existing_stmt = existing_stmt.where(ShiftHandover.house_id == house_id) if house_id is not None else existing_stmt.where(ShiftHandover.house_id.is_(None))
    existing = (await db.execute(existing_stmt.limit(1))).scalar_one_or_none()
    if existing is not None and not allow_force:
        raise ConflictError(
            f"{KIND_LABELS[kind]} за текущую смену уже зарегистрирована",
            [{"entry_id": str(existing.id), "kind": existing.kind, "state": existing.state, "created_at": _iso(existing.created_at)}],
        )

    summary = await build_summary(db, house_id=house_id, house_ids=scope, shift=sw, now=now)
    notes = await _shift_notes(db, sw["start"], sw["end"], scope, house_id)
    # Notes left for the next shift (explicit list from the form; notes of this shift are taken from shift_notes).
    submitted_notes = [str(x).strip()[:2000] for x in (payload.get("notes") or []) if str(x).strip()]
    state = "accepted" if kind == "accept" else "handed_over"
    rec = ShiftHandover(
        kind=kind, state=state, house_id=house_id, user_id=principal.id, user_name=principal.full_name or principal.login, user_role=principal.role,
        shift_start=sw["start"], shift_end=sw["end"], period_start=sw["start"], period_end=now, timezone=tz_name,
        comment=comment, notes=submitted_notes, checklists=checklist, summary=summary,
        received_by_id=received_by_id, received_by_name=received_by_name, received_at=now if kind == "handover" else None,
        created_at=now, updated_at=now,
    )
    db.add(rec)
    await db.flush()

    if kind == "handover":
        report_payload = {
            "kind": "handover", "record_id": str(rec.id), "generated_at": _iso(now), "timezone": tz_name,
            "user": rec.user_name, "role": rec.user_role, "house_id": str(house_id) if house_id else None,
            "shift": {"shift": sw["shift"], "label": sw["label"], "start": _iso(sw["start"]), "end": _iso(sw["end"]), "local_date": sw["local_date"], "progress": sw["progress"]},
            "received_by": received_by_name, "received_at": _iso(now), "comment": comment, "checklist": checklist,
            "summary": summary, "notes": notes, "handover_notes": submitted_notes,
        }
        rep = Report(kind="shift", period_start=sw["start"], period_end=now, timezone=tz_name, created_by=principal.id, created_at=now, payload=report_payload)
        db.add(rep)
        await db.flush()
        rec.report_id = rep.id
        report_payload["report_id"] = str(rep.id)

    text = f"{KIND_LABELS[kind]}: {rec.user_name} · {sw['label'].lower()}"
    if kind == "handover":
        text += f" → {received_by_name}"
    if comment:
        text += f" · {comment[:300]}"
    add_activity(db, text=text, type="system", house_id=house_id, actor=principal, created_at=now)
    from app.services.outbox import enqueue_event

    enqueue_event(db, "activity.created", house_id, {"type": "system", "text": text, "actor": rec.user_name, "created_at": now.isoformat()}, now)
    await write_audit(
        db, action="shift." + kind, entity_type="shift_handover", entity_id=rec.id, house_id=house_id,
        after={"kind": kind, "state": state, "shift_start": _iso(sw["start"]), "shift_end": _iso(sw["end"]), "timezone": tz_name,
               "received_by": received_by_name or None, "comment": comment[:300], "report_id": str(rec.report_id) if rec.report_id else None,
               "checklist_checked": [it["id"] for it in checklist if it["checked"]]},
        actor=principal, info=info, created_at=now,
    )
    return rec


async def list_records(
    db: AsyncSession, *, principal: Principal, house_ids: list[uuid.UUID], house_id: uuid.UUID | None = None,
    kind: str | None = None, date_from: datetime | None = None, date_to: datetime | None = None, page: int = 1, page_size: int = 50,
    admin_all: bool = False,
) -> tuple[list[dict], int]:
    from sqlalchemy import func as safunc

    scope = [house_id] if house_id is not None else list(house_ids)
    if not admin_all and house_id is not None:
        await _scope_for(db, principal, house_ids, house_id)
    stmt = select(ShiftHandover)
    if not admin_all:
        if scope:
            stmt = stmt.where(or_(ShiftHandover.house_id.in_(scope), ShiftHandover.house_id.is_(None)))
        else:
            stmt = stmt.where(ShiftHandover.house_id.is_(None))
    elif scope:
        stmt = stmt.where(ShiftHandover.house_id.in_(scope))
    if kind:
        stmt = stmt.where(ShiftHandover.kind == kind)
    if date_from is not None:
        stmt = stmt.where(ShiftHandover.shift_end >= normalize_dt(date_from))
    if date_to is not None:
        stmt = stmt.where(ShiftHandover.shift_start <= normalize_dt(date_to))
    total = int((await db.execute(select(safunc.count()).select_from(stmt.subquery()))).scalar_one())
    rows = list((await db.execute(stmt.order_by(ShiftHandover.created_at.desc(), ShiftHandover.id).offset((page - 1) * page_size).limit(page_size))).scalars().all())
    return [record_out(r) for r in rows], total


async def get_record(db: AsyncSession, rec_id: uuid.UUID, *, principal: Principal, house_ids: list[uuid.UUID], admin_all: bool = False) -> ShiftHandover:
    rec = await db.get(ShiftHandover, rec_id)
    if rec is None:
        raise NotFoundError("Запись смены не найдена")
    if not admin_all:
        if rec.house_id is not None:
            await _scope_for(db, principal, house_ids, rec.house_id)
        elif not house_ids:
            raise ForbiddenError("Нет доступа к котельным")
    return rec


async def handover_report(db: AsyncSession, rec: ShiftHandover) -> dict:
    """The stored handover report payload plus the current access context."""
    if rec.kind != "handover":
        raise ValidationError("Отчёт формируется только для передачи смены")
    rep = await db.get(Report, rec.report_id) if rec.report_id else None
    if rep is not None and isinstance(rep.payload, dict):
        return dict(rep.payload)
    # Fallback: rebuild from the record if the report row is missing.
    return {
        "kind": "handover", "record_id": str(rec.id), "generated_at": _iso(rec.created_at), "timezone": rec.timezone,
        "user": rec.user_name, "role": rec.user_role, "house_id": str(rec.house_id) if rec.house_id else None,
        "received_by": rec.received_by_name, "received_at": _iso(rec.received_at), "comment": rec.comment,
        "checklist": list(rec.checklists or []), "summary": dict(rec.summary or {}), "notes": [], "handover_notes": list(rec.notes or []),
    }


def handover_report_csv(payload: dict) -> str:
    from app.services.reports import csv_str

    s = payload.get("summary") or {}
    rows: list[list] = [["ОТЧЁТ О ПЕРЕДАЧЕ СМЕНЫ ДИСПЕТЧЕРСКОЙ КОТЕЛЬНЫХ"]]
    rows.append(["Сформирован", payload.get("generated_at"), "Пользователь", payload.get("user"), "Роль", payload.get("role")])
    rows.append(["Смена", (payload.get("shift") or {}).get("label"), (payload.get("shift") or {}).get("start"), (payload.get("shift") or {}).get("end")])
    rows.append(["Передана", payload.get("received_by"), "Время", payload.get("received_at"), "Часовой пояс", payload.get("timezone")])
    rows.append([])
    rows.append(["1. ИТОГИ СМЕНЫ"])
    rows.append(["Объектов", s.get("houses_total", 0), "На связи", s.get("houses_on_line", 0), "Без связи", ", ".join(s.get("houses_offline") or []) or "—"])
    rows.append(["Активных аварий", s.get("alarms_active", 0), "Предупреждений", s.get("warnings_active", 0), "Не принято", s.get("unacked_active", 0)])
    rows.append(["Аварий за смену", s.get("alarms_in_shift", 0), "Действий за смену", s.get("actions_in_shift", 0), "Заметок", s.get("notes_in_shift", 0)])
    rows.append([])
    rows.append(["2. ОБЪЕКТЫ"])
    rows.append(["Код", "Название", "Статус связи", "Последнее обновление (UTC)"])
    for h in s.get("houses") or []:
        rows.append([h.get("code"), h.get("name"), h.get("status"), h.get("last_seen_at")])
    rows.append([])
    rows.append(["3. АКТИВНЫЕ АВАРИИ И ПРЕДУПРЕЖДЕНИЯ"])
    rows.append(["Поднято", "Уровень", "Параметр", "Событие", "Принято", "Повторов"])
    for a in s.get("open_alarms") or []:
        rows.append([a.get("raised_at"), a.get("level"), a.get("parameter_code"), a.get("message"), a.get("acked_at") or "не принято", a.get("repeat_count", 0)])
    rows.append([])
    rows.append(["4. ЧЕК-ЛИСТ ПЕРЕДАЧИ"])
    for it in payload.get("checklist") or []:
        rows.append(["да" if it.get("checked") else "нет", it.get("title"), it.get("comment") or ""])
    rows.append([])
    rows.append(["5. ЗАМЕТКИ СМЕНЫ"])
    rows.append(["Время (UTC)", "Автор", "Текст"])
    for n in payload.get("notes") or []:
        rows.append([n.get("created_at"), n.get("author"), n.get("text")])
    if payload.get("handover_notes"):
        rows.append([])
        rows.append(["6. ЗАМЕТКИ СЛЕДУЮЩЕЙ СМЕНЕ"])
        for t in payload.get("handover_notes") or []:
            rows.append(["", "", t])
    rows.append([])
    if payload.get("comment"):
        rows.append(["Комментарий", payload.get("comment")])
    return csv_str(rows)
