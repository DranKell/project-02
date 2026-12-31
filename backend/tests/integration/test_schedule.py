"""Shift and duty schedule: CRUD, validation, timezone handling, current duty and priority in alarm calling."""
import uuid
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from app.core.config import get_settings
from app.models.accounts import AuditLog
from app.models.notifications import NotificationRule
from tests.conftest import admin_session, full_house_payload, now_utc

TZ = ZoneInfo("Asia/Yekaterinburg")


def _utc(s) -> datetime:
    return datetime.fromisoformat(str(s).replace("Z", "+00:00")).astimezone(timezone.utc)


def _local_input(dt: datetime, tz: ZoneInfo = TZ) -> str:
    return dt.astimezone(tz).strftime("%Y-%m-%dT%H:%M")


async def _create_house(client, adm, code: str) -> str:
    r = await client.post("/api/v1/admin/boiler-houses/full", headers=adm["headers"], json=full_house_payload(code))
    assert r.status_code == 201, r.text
    return r.json()["id"]


async def _create_specialist(client, adm, login: str, phone: str, *, call_level: str = "main", enabled: bool = True, active: bool = True, full_name: str | None = None) -> dict:
    r = await client.post("/api/v1/admin/users", headers=adm["headers"], json={
        "login": login, "full_name": full_name or login, "role": "SPECIALIST", "is_active": active,
        "phone": phone, "alarm_call_enabled": enabled, "call_level": call_level,
    })
    assert r.status_code == 201, r.text
    return r.json()


@pytest.mark.asyncio
async def test_schedule_crud_timezone_filters_and_audit(client, db, monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "SHIFT_TIMEZONE", "Asia/Yekaterinburg")
    adm = await admin_session(client, db)
    H = adm["headers"]
    # Schedule management requires an administrator
    assert (await client.get("/api/v1/admin/schedule")).status_code == 401
    assert (await client.post("/api/v1/admin/schedule", json={})).status_code == 401
    hid = await _create_house(client, adm, "KT-801")
    u1 = await _create_specialist(client, adm, "sched.u1", "+79001110001")
    u2 = await _create_specialist(client, adm, "sched.u2", "+79001110002", call_level="backup")

    # Naive local time is interpreted in SHIFT_TIMEZONE (Asia/Yekaterinburg, UTC+5 in winter)
    r = await client.post("/api/v1/admin/schedule", headers=H, json={
        "user_id": u1["id"], "house_id": hid, "kind": "shift",
        "starts_at": "2031-01-15T08:00", "ends_at": "2031-01-15T10:00", "note": "дневная смена",
    })
    assert r.status_code == 201, r.text
    e1 = r.json()
    assert _utc(e1["starts_at"]) == datetime(2031, 1, 15, 3, 0, tzinfo=timezone.utc)
    assert _utc(e1["ends_at"]) == datetime(2031, 1, 15, 5, 0, tzinfo=timezone.utc)
    assert e1["starts_at_local"] == "2031-01-15T08:00+05:00"
    assert e1["starts_at_input"] == "2031-01-15T08:00"
    assert e1["kind"] == "shift" and e1["kind_label"] == "смена"
    assert e1["house_id"] == hid and e1["house_code"] == "KT-801"
    assert e1["user_login"] == "sched.u1" and e1["status"] == "upcoming" and e1["active_now"] is False

    # Aware input is converted to UTC; house_id omitted means all objects (NULL)
    r2 = await client.post("/api/v1/admin/schedule", headers=H, json={
        "user_id": u2["id"], "kind": "duty",
        "starts_at": "2031-01-15T07:00:00+00:00", "ends_at": "2031-01-15T12:00:00+00:00",
    })
    assert r2.status_code == 201, r2.text
    e2 = r2.json()
    assert e2["house_id"] is None and e2["kind"] == "duty" and e2["kind_label"] == "дежурство"
    assert e2["starts_at_local"] == "2031-01-15T12:00+05:00" and e2["ends_at_local"] == "2031-01-15T17:00+05:00"

    # GET by id and filters
    assert (await client.get(f"/api/v1/admin/schedule/{e1['id']}", headers=H)).status_code == 200
    assert (await client.get(f"/api/v1/admin/schedule/{uuid.uuid4()}", headers=H)).status_code == 404
    lst = (await client.get("/api/v1/admin/schedule", headers=H)).json()
    assert lst["total"] == 2
    duty_only = (await client.get("/api/v1/admin/schedule?kind=duty", headers=H)).json()
    assert duty_only["total"] == 1 and duty_only["items"][0]["id"] == e2["id"]
    # Local 11:00-13:00 overlaps only the duty (12:00-17:00 local), not the shift (08:00-10:00 local)
    by_date = (await client.get("/api/v1/admin/schedule?date_from=2031-01-15T11:00&date_to=2031-01-15T13:00", headers=H)).json()
    assert [x["id"] for x in by_date["items"]] == [e2["id"]]
    by_house = (await client.get(f"/api/v1/admin/schedule?house_id={hid}", headers=H)).json()
    assert {x["id"] for x in by_house["items"]} == {e1["id"], e2["id"]}
    by_user = (await client.get(f"/api/v1/admin/schedule?user_id={u1['id']}", headers=H)).json()
    assert [x["id"] for x in by_user["items"]] == [e1["id"]]
    assert (await client.get(f"/api/v1/admin/schedule?user_id={u1['id']}&active_now=true", headers=H)).json()["total"] == 0
    assert (await client.get("/api/v1/admin/schedule?kind=invalid", headers=H)).status_code == 422

    # PATCH local time and note
    rp = await client.patch(f"/api/v1/admin/schedule/{e1['id']}", headers=H, json={"ends_at": "2031-01-15T11:00", "note": "проверка"})
    assert rp.status_code == 200, rp.text
    e1u = rp.json()
    assert _utc(e1u["ends_at"]) == datetime(2031, 1, 15, 6, 0, tzinfo=timezone.utc)
    assert e1u["ends_at_input"] == "2031-01-15T11:00" and e1u["note"] == "проверка"
    assert (await client.patch(f"/api/v1/admin/schedule/{uuid.uuid4()}", headers=H, json={"note": "x"})).status_code == 404

    # DELETE
    rd = await client.delete(f"/api/v1/admin/schedule/{e2['id']}", headers=H)
    assert rd.status_code == 200 and rd.json() == {"ok": True}
    assert (await client.get(f"/api/v1/admin/schedule/{e2['id']}", headers=H)).status_code == 404
    assert (await client.delete(f"/api/v1/admin/schedule/{e2['id']}", headers=H)).status_code == 404

    # Audit: create/update/delete with before/after, actor and without phone numbers or secrets
    rows = list((await db.execute(select(AuditLog).where(AuditLog.entity_type == "schedule_entry").order_by(AuditLog.created_at))).scalars().all())
    assert [a.action for a in rows] == ["schedule.create", "schedule.create", "schedule.update", "schedule.delete"]
    assert all(a.actor_login == "admin" and a.actor_role == "ADMIN" for a in rows)
    upd = next(a for a in rows if a.action == "schedule.update")
    assert upd.before_data["note"] == "дневная смена" and upd.after_data["note"] == "проверка"
    dele = rows[-1]
    assert dele.before_data["user_id"] == u2["id"] and dele.after_data is None
    assert "7900111" not in str([a.before_data for a in rows] + [a.after_data for a in rows])
    # The admin page exposes the schedule tab and modal; table bodies stay empty until the API is called with a token
    page = (await client.get("/admin")).text
    assert "tab-schedule" in page and "schedule-modal" in page and "u-call-level" in page
    js = (await client.get("/static/admin/admin.js")).text
    assert "loadSchedule" in js and "/admin/schedule" in js and "call_state" in js and "alarm-calls" in js
    # Admin endpoints used by the "Журнал уведомлений" tab are available to an administrator
    al = await client.get("/api/v1/admin/alarm-calls", headers=H)
    assert al.status_code == 200 and "items" in al.json() and al.json()["levels"]
    dl = await client.get("/api/v1/admin/notification-deliveries", headers=H)
    assert dl.status_code == 200 and dl.json()["call_status"]["sequential"] is True


@pytest.mark.asyncio
async def test_schedule_validation_overlaps_and_duty_uniqueness(client, db, monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "SHIFT_TIMEZONE", "Asia/Yekaterinburg")
    adm = await admin_session(client, db)
    H = adm["headers"]
    h1 = await _create_house(client, adm, "KT-811")
    h2 = await _create_house(client, adm, "KT-812")
    u1 = await _create_specialist(client, adm, "sched.v1", "+79002220001")
    u2 = await _create_specialist(client, adm, "sched.v2", "+79002220002")
    u3 = await _create_specialist(client, adm, "sched.v3", "+79002220003")
    u_off = await _create_specialist(client, adm, "sched.off", "+79002220004", active=False)

    async def post(**body):
        return await client.post("/api/v1/admin/schedule", headers=H, json=body)

    base = {"user_id": u1["id"], "kind": "shift", "starts_at": "2031-02-01T08:00", "ends_at": "2031-02-01T20:00"}
    # Invalid period, duration, date format, user, house or kind
    assert (await post(**{**base, "ends_at": "2031-02-01T08:00"})).status_code == 422
    assert (await post(**{**base, "ends_at": "2031-02-01T07:00"})).status_code == 422
    assert (await post(**{**base, "ends_at": "2031-03-05T08:00"})).status_code == 422
    assert (await post(**{**base, "starts_at": "not-a-date"})).status_code == 422
    assert (await post(**{**base, "user_id": str(uuid.uuid4())})).status_code == 422
    assert (await post(**{**base, "user_id": u_off["id"]})).status_code == 422
    assert (await post(**{**base, "house_id": str(uuid.uuid4())})).status_code == 422
    assert (await post(**{**base, "kind": "vacation"})).status_code == 422
    r = await post(**base, house_id=h1)
    assert r.status_code == 201, r.text
    e1 = r.json()
    # Same user: overlapping shift -> 409; overlapping duty (even another kind) -> 409 with details
    ov = await post(**base, house_id=h2)
    assert ov.status_code == 409 and "пересекающаяся" in ov.json()["error"]["message"]
    assert ov.json()["error"]["details"][0]["entry_id"] == e1["id"]
    ov2 = await post(**{**base, "kind": "duty", "starts_at": "2031-02-01T19:00", "ends_at": "2031-02-01T23:00"}, house_id=h2)
    assert ov2.status_code == 409 and "пересекающаяся" in ov2.json()["error"]["message"]
    # Adjacent period is not an overlap; another user can overlap
    adj = await post(**{**base, "starts_at": "2031-02-01T20:00", "ends_at": "2031-02-01T23:00"}, house_id=h1)
    assert adj.status_code == 201, adj.text
    other = await post(**{**base, "user_id": u2["id"]}, house_id=h1)
    assert other.status_code == 201, other.text

    # Duty uniqueness per scope: one on-duty person per object (or all objects) at a time
    d1 = await post(user_id=u2["id"], house_id=h1, kind="duty", starts_at="2031-02-02T08:00", ends_at="2031-02-02T20:00")
    assert d1.status_code == 201, d1.text
    d1j = d1.json()
    conf = await post(user_id=u1["id"], house_id=h1, kind="duty", starts_at="2031-02-02T12:00", ends_at="2031-02-02T14:00")
    assert conf.status_code == 409 and "Дежурный" in conf.json()["error"]["message"]
    assert conf.json()["error"]["details"][0]["entry_id"] == d1j["id"]
    # Another object scope is independent
    d2 = await post(user_id=u1["id"], house_id=h2, kind="duty", starts_at="2031-02-02T12:00", ends_at="2031-02-02T14:00")
    assert d2.status_code == 201, d2.text
    # All-objects scope is unique too and independent of a specific object scope
    d_all = await post(user_id=u1["id"], kind="duty", starts_at="2031-02-03T08:00", ends_at="2031-02-03T20:00")
    assert d_all.status_code == 201, d_all.text
    conf_all = await post(user_id=u2["id"], kind="duty", starts_at="2031-02-03T10:00", ends_at="2031-02-03T12:00")
    assert conf_all.status_code == 409
    d3 = await post(user_id=u2["id"], house_id=h2, kind="duty", starts_at="2031-02-03T10:00", ends_at="2031-02-03T12:00")
    assert d3.status_code == 201, d3.text

    # PATCH keeps validation: own time is fine, moving onto the adjacent entry is a conflict
    assert (await client.patch(f"/api/v1/admin/schedule/{e1['id']}", headers=H, json={"note": "ok"})).status_code == 200
    badp = await client.patch(f"/api/v1/admin/schedule/{e1['id']}", headers=H, json={"starts_at": "2031-02-01T21:00", "ends_at": "2031-02-01T22:00"})
    assert badp.status_code == 409
    # Switching a shift to duty enforces duty uniqueness for the scope
    duty_u2 = await post(user_id=u2["id"], house_id=h1, kind="duty", starts_at="2031-02-04T09:00", ends_at="2031-02-04T11:00")
    assert duty_u2.status_code == 201, duty_u2.text
    shift_u3 = await post(user_id=u3["id"], house_id=h1, kind="shift", starts_at="2031-02-04T08:00", ends_at="2031-02-04T10:00")
    assert shift_u3.status_code == 201, shift_u3.text
    bad_kind = await client.patch(f"/api/v1/admin/schedule/{shift_u3.json()['id']}", headers=H, json={"kind": "duty"})
    assert bad_kind.status_code == 409 and "Дежурный" in bad_kind.json()["error"]["message"]


@pytest.mark.asyncio
async def test_schedule_now_priority_and_alarm_call_order(client, db, monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "SHIFT_TIMEZONE", "Asia/Yekaterinburg")
    adm = await admin_session(client, db)
    H = adm["headers"]
    h1 = await _create_house(client, adm, "KT-821")
    h2 = await _create_house(client, adm, "KT-822")
    now = now_utc()
    start = _local_input(now - timedelta(hours=1))
    end = _local_input(now + timedelta(hours=2))

    duty_house = await _create_specialist(client, adm, "sched.duty.house", "+79003330011", call_level="backup", full_name="А Дежурный объекта")
    duty_all = await _create_specialist(client, adm, "sched.duty.all", "+79003330012", call_level="backup", full_name="Б Дежурный все объекты")
    on_shift = await _create_specialist(client, adm, "sched.shift", "+79003330013", call_level="main", full_name="В Сменный")
    main_free = await _create_specialist(client, adm, "sched.main", "+79003330014", call_level="main", full_name="Г Основной")
    backup_free = await _create_specialist(client, adm, "sched.backup", "+79003330015", call_level="backup", full_name="Д Резервный")
    duty_other = await _create_specialist(client, adm, "sched.other", "+79003330016", call_level="main", full_name="Е Дежурный другого объекта")
    disabled_duty = await _create_specialist(client, adm, "sched.disabled", "+79003330017", call_level="main", enabled=False, full_name="Ж Без обзвона")

    async def post(user, **body):
        r = await client.post("/api/v1/admin/schedule", headers=H, json={"user_id": user["id"], "starts_at": start, "ends_at": end, **body})
        assert r.status_code == 201, r.text
        return r.json()

    await post(duty_house, kind="duty", house_id=h1)
    await post(duty_all, kind="duty", house_id=None)
    await post(on_shift, kind="shift", house_id=h1)
    await post(disabled_duty, kind="shift", house_id=h1)
    await post(duty_other, kind="duty", house_id=h2)

    now_resp = await client.get(f"/api/v1/admin/schedule/now?house_id={h1}", headers=H)
    assert now_resp.status_code == 200, now_resp.text
    n = now_resp.json()
    assert n["timezone"] == "Asia/Yekaterinburg" and n["house_id"] == h1
    assert [x["login"] for x in n["call_recipients"]] == ["sched.duty.house", "sched.duty.all", "sched.shift"]
    assert [x["kind"] for x in n["call_recipients"]] == ["duty", "duty", "shift"]
    assert {x["user_login"] for x in n["duty"]} == {"sched.duty.house", "sched.duty.all"}
    assert [x["user_login"] for x in n["shift"]] == ["sched.shift", "sched.disabled"]
    by_login = {x["user_login"]: x for x in n["items"]}
    assert by_login["sched.disabled"]["call_ready"] is False and by_login["sched.shift"]["call_ready"] is True
    assert all(x["active_now"] for x in n["items"])
    # Unfiltered view sees duties of every object
    all_view = (await client.get("/api/v1/admin/schedule/now", headers=H)).json()
    assert {"sched.duty.house", "sched.duty.all", "sched.other"}.issubset({x["login"] for x in all_view["call_recipients"]})

    # Alarm fan-out: ring 0 = scheduled duty (specific object, then all objects), scheduled shift, then main call_level
    from app.services import notifications as notif

    await notif.ensure_default_rules(db)
    created = await notif.process_notification_request(db, {"event_type": "alarm", "house_id": h1, "title": "Авария", "message": "Проверка приоритета"})
    await db.commit()
    calls = sorted([d for d in created if d.channel == "miko_pbx"], key=lambda d: d.call_order)
    # duty.all (backup) and on_shift (main) are scheduled, so they go right after duty.house; then the remaining
    # main-level specialists by name (main_free, then another object's duty specialist, also call_level=main)
    assert [d.recipient for d in calls] == ["+79003330011", "+79003330012", "+79003330013", "+79003330014", "+79003330016"]
    assert [d.call_order for d in calls] == [0, 1, 2, 3, 4]
    assert all(d.escalation_level == 0 for d in calls)
    assert [str(d.specialist_user_id) for d in calls] == [duty_house["id"], duty_all["id"], on_shift["id"], main_free["id"], duty_other["id"]]
    # Backup-level specialists not on duty are not called in ring 0
    assert "+79003330015" not in [d.recipient for d in calls]
    # Ring 1 (backup) excludes already called phones and includes the free backup specialist
    from app.services.call_tracking import create_escalation_deliveries

    rule = (await db.execute(select(NotificationRule).where(NotificationRule.code == "call"))).scalar_one()
    payload = {"title": "Авария", "message": "Проверка приоритета", "house_full": "KT-822"}
    ring1 = await create_escalation_deliveries(db, alarm_id=uuid.uuid4(), house_id=h1, rule=rule, payload=payload, level=1, exclude_phones={d.recipient for d in calls}, now=now)
    await db.flush()
    assert [(d.recipient, d.escalation_level, d.call_order) for d in ring1] == [("+79003330015", 1, 0)]


@pytest.mark.asyncio
async def test_schedule_timezone_setting_is_applied(client, db, monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "SHIFT_TIMEZONE", "Europe/Moscow")
    adm = await admin_session(client, db)
    H = adm["headers"]
    u = await _create_specialist(client, adm, "sched.msk", "+79004440001")
    r = await client.post("/api/v1/admin/schedule", headers=H, json={
        "user_id": u["id"], "kind": "shift", "starts_at": "2031-03-10T09:00", "ends_at": "2031-03-10T18:00",
    })
    assert r.status_code == 201, r.text
    e = r.json()
    assert _utc(e["starts_at"]) == datetime(2031, 3, 10, 6, 0, tzinfo=timezone.utc)
    assert e["starts_at_local"] == "2031-03-10T09:00+03:00"
    now_view = (await client.get("/api/v1/admin/schedule/now", headers=H)).json()
    assert now_view["timezone"] == "Europe/Moscow"


@pytest.mark.asyncio
async def test_alarm_call_fallback_without_main_level_specialists(client, db, monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "SHIFT_TIMEZONE", "Asia/Yekaterinburg")
    adm = await admin_session(client, db)
    H = adm["headers"]
    h1 = await _create_house(client, adm, "KT-831")
    # Only a backup-level specialist exists: ring 0 falls back to all active call-ready specialists
    await _create_specialist(client, adm, "sched.only.backup", "+79005550001", call_level="backup")
    from app.services import notifications as notif

    await notif.ensure_default_rules(db)
    created = await notif.process_notification_request(db, {"event_type": "alarm", "house_id": h1, "title": "Авария", "message": "Фолбэк"})
    await db.commit()
    calls = [d for d in created if d.channel == "miko_pbx"]
    assert [(d.recipient, d.call_order, d.escalation_level) for d in calls] == [("+79005550001", 0, 0)]
