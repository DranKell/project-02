"""Shift report data and CSV helpers."""
import csv
import io
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.alarms import ActivityLog, Alarm, ShiftNote
from app.models.assets import BoilerHouse
from app.models.cameras import CameraSnapshot
from app.models.skud import AccessEvent, AccessPoint, Visit
from app.services.context import Principal, normalize_dt, utcnow
from app.services.energy import energy_summary, shift_window
from app.services.skud import skud_summary


def _iso(dt: datetime | None) -> str | None:
    dt = normalize_dt(dt)
    return dt.isoformat().replace("+00:00", "Z") if dt else None


def csv_str(rows: list[list]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";", lineterminator="\r\n")
    for r in rows:
        w.writerow(["" if v is None else v for v in r])
    return "\ufeff" + buf.getvalue()


async def build_shift_report(db: AsyncSession, *, principal: Principal, house_ids: list[uuid.UUID], now: datetime | None = None, shift_tz: str = "Asia/Yekaterinburg") -> dict:
    now = normalize_dt(now or utcnow())
    sw = shift_window(now, shift_tz)
    houses = [h for h in [await db.get(BoilerHouse, hid) for hid in house_ids] if h is not None and not h.is_deleted]
    houses.sort(key=lambda h: h.code)
    nrg = await energy_summary(db, [h.id for h in houses], now=now)
    e_by = {e["house_id"]: e for e in nrg["houses"]}
    house_rows = []
    for h in houses:
        e = e_by[h.id]
        house_rows.append({"id": str(h.id), "code": h.code, "num": e["num"], "name": h.name, "short_name": h.short_name, "status": h.status, "address": h.address, "energy": e})
    alarms = list((await db.execute(select(Alarm).where(Alarm.house_id.in_(house_ids), (Alarm.raised_at >= sw["start"]) | (Alarm.recovered_at >= sw["start"])).order_by(Alarm.raised_at.desc()))).scalars().all()) if house_ids else []
    alarm_rows = [{"id": str(a.id), "house_id": str(a.house_id), "level": a.level, "parameter_code": a.parameter_code, "message": a.message, "raised_at": _iso(a.raised_at), "acked_at": _iso(a.acked_at), "acked_by": a.acked_by_name, "recovered_at": _iso(a.recovered_at), "is_active": a.is_active} for a in alarms]
    actions = list((await db.execute(select(ActivityLog).where(ActivityLog.created_at >= sw["start"], ActivityLog.created_at < sw["end"], (ActivityLog.house_id.is_(None)) | (ActivityLog.house_id.in_(house_ids))).order_by(ActivityLog.created_at.desc()).limit(500))).scalars().all()) if house_ids else []
    action_rows = [{"id": str(a.id), "created_at": _iso(a.created_at), "type": a.type, "house_id": str(a.house_id) if a.house_id else None, "actor": a.actor_name, "actor_role": a.actor_role, "text": a.text} for a in actions]
    sk = await skud_summary(db, house_ids, now=now)
    events_today = list((await db.execute(select(AccessEvent).where(AccessEvent.house_id.in_(house_ids), AccessEvent.event_ts >= sw["start"], AccessEvent.event_ts < sw["end"]).order_by(AccessEvent.event_ts.desc()).limit(200))).scalars().all()) if house_ids else []
    notes = list((await db.execute(select(ShiftNote).where(ShiftNote.created_at >= sw["start"], ShiftNote.created_at < sw["end"], (ShiftNote.house_id.is_(None)) | (ShiftNote.house_id.in_(house_ids))).order_by(ShiftNote.created_at.desc()).limit(200))).scalars().all()) if house_ids else []
    note_rows = [{"id": str(n.id), "house_id": str(n.house_id) if n.house_id else None, "author": n.author_name, "author_role": n.author_role, "text": n.text, "created_at": _iso(n.created_at)} for n in notes]
    active_alarms = sum(1 for a in alarms if a.is_active and a.level == "alarm")
    active_warn = sum(1 for a in alarms if a.is_active and a.level == "warn")
    unacked = sum(1 for a in alarms if a.acked_at is None and a.is_active)
    in_norm = sum(1 for h in houses if h.status == "normal")
    return {
        "generated_at": _iso(now), "role": principal.role, "user": principal.full_name or principal.login,
        "shift": {"shift": sw["shift"], "label": sw["label"], "start": _iso(sw["start"]), "end": _iso(sw["end"]), "progress": sw["progress"], "timezone": shift_tz, "local_date": sw["local_date"]},
        "kpis": {"houses_total": len(houses), "houses_normal": in_norm, "alarms_active": active_alarms, "warnings_active": active_warn, "unacked": unacked, "actions": len(action_rows), "notes": len(note_rows)},
        "houses": house_rows, "alarms": alarm_rows, "actions": action_rows,
        "skud": {"summary": sk, "events": [{"id": str(e.id), "house_id": str(e.house_id), "access_point_id": str(e.access_point_id), "result": e.result, "direction": e.direction, "event_ts": _iso(e.event_ts), "simulated": e.simulated} for e in events_today]},
        "energy": nrg, "weather": None, "notes": note_rows,
    }


def shift_report_csv(report: dict) -> str:
    rows: list[list] = [["Сменный отчёт диспетчерской котельных"], ["Сформирован", report["generated_at"], "Роль", report["role"], "Пользователь", report["user"]], []]
    rows.append(["1. СОСТОЯНИЕ ОБЪЕКТОВ"])
    rows.append(["Объект", "Статус", "Эл-потр., кВт", "За смену, кВт·ч", "Питание", "Q, Гкал/ч", "Уд. расход, м³/Гкал", "КПД, %"])
    for h in report["houses"]:
        e = h["energy"]
        rows.append([h["name"], h["status"], e["electric_power_kw"], e["electric_kwh_shift"], e["power_source"], e["thermal_power_gcalh"], e["specific_gas"], e["efficiency_pct"]])
    rows.append([])
    rows.append(["2. АВАРИИ, ПРЕДУПРЕЖДЕНИЯ И КВИТИРОВАНИЕ"])
    rows.append(["Поднято", "Уровень", "Параметр", "Событие", "Квитирование / статус"])
    for a in report["alarms"]:
        rows.append([a["raised_at"], a["level"], a["parameter_code"], a["message"], (("принято " + (a["acked_at"] or "")) if a["acked_at"] else "не принято")])
    rows.append([])
    rows.append(["3. ДЕЙСТВИЯ ДИСПЕТЧЕРА"])
    rows.append(["Время", "Тип", "Пользователь", "Действие"])
    for a in report["actions"]:
        rows.append([a["created_at"], a["type"], a["actor"], a["text"]])
    rows.append([])
    rows.append(["4. СКУД И ДОСТУП"])
    s = report["skud"]["summary"]
    rows.append(["Внутри сейчас", s["inside_now"], "Проходов за сутки", s["passed_today"], "Точек доступа", s["points_total"], "Онлайн", s["points_online"], "Неизвестно", s["points_unknown"]])
    rows.append([])
    rows.append(["5. ЭНЕРГОЭФФЕКТИВНОСТЬ И ЭЛЕКТРОПОТРЕБЛЕНИЕ"])
    rows.append(["Объект", "Агрегаты (кВт)", "Итого, кВт", "За смену, кВт·ч", "Электроснабжение", "ГТУ, кВт", "Статус ГТУ", "Выработка, кВт", "В сеть, кВт"])
    nrg = report["energy"]
    for h in report["houses"]:
        e = h["energy"]
        unit_txt = ", ".join(f"{u['name']} — {u['power_kw']} кВт" for u in e["units"])
        t = e["turbine"]
        rows.append([h["name"], unit_txt, e["electric_power_kw"], e["electric_kwh_shift"], e["power_source"], (t["power_kw"] if t else ""), (("работа" if t["state"] == "on" else "резерв") if t else ""), (t["generation_kw"] if t else 0), (t["surplus_kw"] if t else 0)])
    rows.append(["Итого", "", nrg["total_electric_kw"], nrg["total_electric_kwh"], "", "", "", "", ""])
    rows.append([])
    rows.append(["7. ЗАМЕТКИ СМЕНЫ"])
    for n in report["notes"]:
        rows.append([n["created_at"], n["author"], n["text"]])
    return csv_str(rows)
