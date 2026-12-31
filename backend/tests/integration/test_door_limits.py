"""Remote door opening restrictions: point block/window/group, on-duty schedule, quiet hours and rate limit."""
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.core.config import get_settings
from app.models.accounts import AuditLog, User
from app.models.alarms import ActivityLog
from app.models.skud import AccessPoint, DoorCommand
from tests.conftest import admin_session, full_house_payload, user_session


async def _house(client, adm, code):
    r = await client.post("/api/v1/admin/boiler-houses/full", headers=adm["headers"], json=full_house_payload(code))
    assert r.status_code == 201, r.text
    return r.json()


def _limits(monkeypatch, *, on_duty=True, quiet=False, quiet_start="22:00", quiet_end="06:00", min_reason=15, rate_count=0, rate_window=600):
    s = get_settings()
    monkeypatch.setattr(s, "DOOR_OPEN_REQUIRE_ON_DUTY", on_duty)
    monkeypatch.setattr(s, "DOOR_OPEN_QUIET_HOURS_ENABLED", quiet)
    monkeypatch.setattr(s, "DOOR_OPEN_QUIET_START", quiet_start)
    monkeypatch.setattr(s, "DOOR_OPEN_QUIET_END", quiet_end)
    monkeypatch.setattr(s, "DOOR_OPEN_QUIET_MIN_REASON_LENGTH", min_reason)
    monkeypatch.setattr(s, "DOOR_OPEN_RATE_LIMIT_COUNT", rate_count)
    monkeypatch.setattr(s, "DOOR_OPEN_RATE_LIMIT_WINDOW_SECONDS", rate_window)
    return s


def _akey(prefix="idem-doors"):
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


async def _open(client, disp, ap_id, *, body=None, key=None):
    return await client.post(
        f"/api/v1/skud/access-points/{ap_id}/remote-open",
        headers={**disp["headers"], "Idempotency-Key": key or _akey()},
        json={**(body or {}), "confirm": True, "reason": (body or {}).get("reason") or "Доставка запчастей", "password": (body or {}).get("password") or "DispPass-12345"},
    )


async def _point(db, hid, code="KP1"):
    return (await db.execute(select(AccessPoint).where(AccessPoint.house_id == hid, AccessPoint.code == code))).scalar_one()


@pytest.mark.asyncio
async def test_point_block_window_and_group(client, db, monkeypatch):
    _limits(monkeypatch, on_duty=False)
    adm = await admin_session(client, db)
    body = await _house(client, adm, "KT-911")
    hid = uuid.UUID(body["id"])
    kp1 = await _point(db, hid, "KP1")
    kp2 = await _point(db, hid, "KP2")
    disp = await user_session(client, db, login="dl.disp", password="DispPass-12345", role="DISPATCHER", house_ids=[hid])
    H = adm["headers"]
    # Point-level explicit block: 409 DOOR_OPEN_BLOCKED (remote_open_enabled is still true)
    r = await client.patch(f"/api/v1/admin/boiler-houses/{hid}/access-points/{kp1.id}", headers=H, json={"remote_open_blocked": True})
    assert r.status_code == 200, r.text
    assert r.json()["remote_open_blocked"] is True and r.json()["remote_open_enabled"] is True
    ro = await _open(client, disp, kp1.id)
    assert ro.status_code == 409 and ro.json()["error"]["code"] == "DOOR_OPEN_BLOCKED"
    # The blocked attempt is audited (no password), no command row is created
    au = (await db.execute(select(AuditLog).where(AuditLog.action == "skud.door_open_blocked", AuditLog.entity_id == str(kp1.id)))).scalars().all()
    assert len(au) == 1 and au[0].after_data["code"] == "DOOR_OPEN_BLOCKED" and au[0].after_data["point"] == "KP1"
    dump = str(au[0].after_data)
    assert "DispPass" not in dump and "password" not in dump.lower()
    assert (await db.execute(select(DoorCommand).where(DoorCommand.idempotency_key.like("idem-doors%")))).scalars().all() == []
    # Unblock, set an allowed window that does not include the current time (in SHIFT_TIMEZONE, UTC+5)
    now_local = datetime.now(timezone(timedelta(hours=5)))
    other = (now_local.hour + 6) % 24
    ws, we = f"{other:02d}:00", f"{(other + 1) % 24:02d}:00"
    r = await client.patch(f"/api/v1/admin/boiler-houses/{hid}/access-points/{kp1.id}", headers=H, json={"remote_open_blocked": False, "remote_open_window_start": ws, "remote_open_window_end": we})
    assert r.status_code == 200, r.text
    ro = await _open(client, disp, kp1.id)
    assert ro.status_code == 409 and ro.json()["error"]["code"] == "DOOR_OPEN_OUTSIDE_WINDOW"
    # Only one boundary of the window is rejected by the admin API (when the other one is not stored);
    # clearing the stored window with nulls clears both; equal boundaries are rejected as well
    r = await client.patch(f"/api/v1/admin/boiler-houses/{hid}/access-points/{kp2.id}", headers=H, json={"remote_open_window_start": "08:00"})
    assert r.status_code == 422, r.text
    r = await client.patch(f"/api/v1/admin/boiler-houses/{hid}/access-points/{kp2.id}", headers=H, json={"remote_open_window_start": "08:00", "remote_open_window_end": "08:00"})
    assert r.status_code == 422
    r = await client.patch(f"/api/v1/admin/boiler-houses/{hid}/access-points/{kp1.id}", headers=H, json={"remote_open_window_start": None, "remote_open_window_end": None})
    assert r.status_code == 200 and r.json()["remote_open_window_start"] is None and r.json()["remote_open_window_end"] is None, r.text
    # Clearing the window with both nulls works; a window that includes the current time allows opening
    cur_ws, cur_we = f"{(now_local.hour - 1) % 24:02d}:00", f"{(now_local.hour + 2) % 24:02d}:00"
    r = await client.patch(f"/api/v1/admin/boiler-houses/{hid}/access-points/{kp1.id}", headers=H, json={"remote_open_window_start": cur_ws, "remote_open_window_end": cur_we})
    assert r.status_code == 200, r.text
    ro = await _open(client, disp, kp1.id)
    assert ro.status_code == 201, ro.text
    # Access group: the point and the user both have a group -> mismatch is 403, same group is allowed
    r = await client.patch(f"/api/v1/admin/boiler-houses/{hid}/access-points/{kp1.id}", headers=H, json={"remote_open_window_start": None, "remote_open_window_end": None, "access_group": "group-a"})
    assert r.status_code == 200 and r.json()["remote_open_window_start"] is None and r.json()["remote_open_window_end"] is None
    r = await client.post("/api/v1/admin/users", headers=H, json={"login": "dl.ga", "password": "DispPass-12345", "full_name": "Группа А", "role": "DISPATCHER", "access_group": "group-a"})
    assert r.status_code == 201 and r.json()["access_group"] == "group-a"
    uid_a = r.json()["id"]
    assert (await client.put(f"/api/v1/admin/users/{uid_a}/house-access", headers=H, json={"house_ids": [str(hid)]})).status_code == 200
    ga = await client.post("/api/v1/auth/user/login", json={"login": "dl.ga", "password": "DispPass-12345"})
    assert ga.status_code == 200, ga.text
    ga = {"headers": {"Authorization": "Bearer " + ga.json()["access_token"]}}
    r = await client.post("/api/v1/admin/users", headers=H, json={"login": "dl.gb", "password": "DispPass-12345", "full_name": "Группа Б", "role": "DISPATCHER", "access_group": "group-b"})
    assert r.status_code == 201
    uid_b = r.json()["id"]
    assert (await client.put(f"/api/v1/admin/users/{uid_b}/house-access", headers=H, json={"house_ids": [str(hid)]})).status_code == 200
    gb = await client.post("/api/v1/auth/user/login", json={"login": "dl.gb", "password": "DispPass-12345"})
    assert gb.status_code == 200, gb.text
    gb = {"headers": {"Authorization": "Bearer " + gb.json()["access_token"]}}
    ro = await _open(client, gb, kp1.id)
    assert ro.status_code == 403 and ro.json()["error"]["code"] == "DOOR_ACCESS_GROUP_FORBIDDEN"
    ro = await _open(client, ga, kp1.id)
    assert ro.status_code == 201, ro.text
    # The user group is exposed in the admin user API and audited on update
    r = await client.patch(f"/api/v1/admin/users/{uid_b}", headers=H, json={"access_group": "group-a"})
    assert r.status_code == 200 and r.json()["access_group"] == "group-a"
    au = (await db.execute(select(AuditLog).where(AuditLog.action == "user.update", AuditLog.entity_id == str(uid_b)))).scalars().all()
    assert au and au[0].before_data["access_group"] == "group-b" and au[0].after_data["access_group"] == "group-a"


@pytest.mark.asyncio
async def test_schedule_on_duty_quiet_hours_and_rate_limit(client, db, monkeypatch):
    _limits(monkeypatch, on_duty=True, quiet=False, rate_count=0)
    adm = await admin_session(client, db)
    body = await _house(client, adm, "KT-912")
    hid = uuid.UUID(body["id"])
    kp1 = await _point(db, hid, "KP1")
    H = adm["headers"]
    # Employee with a maintained schedule: has_schedule=true
    r = await client.post("/api/v1/admin/users", headers=H, json={"login": "dl.on", "password": "DispPass-12345", "full_name": "Сменный диспетчер", "role": "DISPATCHER", "has_schedule": True})
    assert r.status_code == 201 and r.json()["has_schedule"] is True
    uid = r.json()["id"]
    assert (await client.put(f"/api/v1/admin/users/{uid}/house-access", headers=H, json={"house_ids": [str(hid)]})).status_code == 200
    lg0 = await client.post("/api/v1/auth/user/login", json={"login": "dl.on", "password": "DispPass-12345"})
    assert lg0.status_code == 200, lg0.text
    disp = {"headers": {"Authorization": "Bearer " + lg0.json()["access_token"]}, "id": uid}
    # Not on duty (no schedule entry now) -> 403 DOOR_NOT_ON_DUTY
    ro = await _open(client, disp, kp1.id)
    assert ro.status_code == 403 and ro.json()["error"]["code"] == "DOOR_NOT_ON_DUTY", ro.text
    au = (await db.execute(select(AuditLog).where(AuditLog.action == "skud.door_open_blocked"))).scalars().all()
    assert any(a.after_data.get("code") == "DOOR_NOT_ON_DUTY" for a in au)
    # Add a schedule entry covering now (day shift) -> opening allowed
    now = datetime.now(timezone.utc).replace(microsecond=0)
    r = await client.post("/api/v1/admin/schedule", headers=H, json={"user_id": uid, "house_id": str(hid), "kind": "shift", "starts_at": (now - timedelta(hours=1)).isoformat(), "ends_at": (now + timedelta(hours=2)).isoformat()})
    assert r.status_code == 201, r.text
    ro = await _open(client, disp, kp1.id)
    assert ro.status_code == 201, ro.text
    # Entry for another house only does not make the user on duty for this house
    body2 = await _house(client, adm, "KT-913")
    hid2 = uuid.UUID(body2["id"])
    assert (await client.put(f"/api/v1/admin/users/{uid}/house-access", headers=H, json={"house_ids": [str(hid), str(hid2)]})).status_code == 200
    kp1_2 = await _point(db, hid2, "KP1")
    disp2 = await client.post("/api/v1/auth/user/login", json={"login": "dl.on", "password": "DispPass-12345"})
    assert disp2.status_code == 200, disp2.text
    disp = {"headers": {"Authorization": "Bearer " + disp2.json()["access_token"]}}
    ro = await _open(client, disp, kp1_2.id)
    assert ro.status_code == 403 and ro.json()["error"]["code"] == "DOOR_NOT_ON_DUTY"
    # An employee without a schedule (has_schedule=false, no entries) is not restricted by time
    r = await client.post("/api/v1/admin/users", headers=H, json={"login": "dl.free", "password": "DispPass-12345", "full_name": "Без графика", "role": "DISPATCHER"})
    assert r.status_code == 201 and r.json()["has_schedule"] is False
    uid_free = r.json()["id"]
    assert (await client.put(f"/api/v1/admin/users/{uid_free}/house-access", headers=H, json={"house_ids": [str(hid)]})).status_code == 200
    lg = await client.post("/api/v1/auth/user/login", json={"login": "dl.free", "password": "DispPass-12345"})
    assert lg.status_code == 200, lg.text
    disp_free = {"headers": {"Authorization": "Bearer " + lg.json()["access_token"]}, "id": uid_free}
    ro = await _open(client, disp_free, kp1.id)
    assert ro.status_code == 201, ro.text
    # door-limits endpoint reports the restrictions and the on-duty state
    lim = (await client.get("/api/v1/skud/door-limits", headers=disp["headers"])).json()
    assert lim["require_on_duty"] is True and lim["user"]["schedule_enforced"] is True and str(hid) in lim["user"]["on_duty_house_ids"] and str(hid2) not in lim["user"]["on_duty_house_ids"]
    lim_free = (await client.get("/api/v1/skud/door-limits", headers=disp_free["headers"])).json()
    assert lim_free["user"]["schedule_enforced"] is False and lim_free["user"]["on_duty_house_ids"] is None

    # Quiet hours: enabled with a window that includes "now" -> explicit flag and detailed reason are required
    _limits(monkeypatch, on_duty=False, quiet=True, quiet_start="00:00", quiet_end="23:59", min_reason=15, rate_count=0)
    ro = await _open(client, disp_free, kp1.id, body={"reason": "Нужно открыть дверь"})
    assert ro.status_code == 409 and ro.json()["error"]["code"] == "DOOR_OPEN_QUIET_HOURS"
    ro = await _open(client, disp_free, kp1.id, body={"reason": "Коротко", "confirm_quiet_hours": True})
    assert ro.status_code == 422 and ro.json()["error"]["code"] == "DOOR_OPEN_QUIET_REASON_TOO_SHORT"
    ro = await _open(client, disp_free, kp1.id, body={"reason": "Прибыла аварийная бригада на объект", "confirm_quiet_hours": True})
    assert ro.status_code == 201, ro.text
    au = (await db.execute(select(AuditLog).where(AuditLog.action == "skud.door_open_blocked"))).scalars().all()
    assert any(a.after_data.get("code") == "DOOR_OPEN_QUIET_HOURS" for a in au)
    lim = (await client.get("/api/v1/skud/door-limits", headers=disp_free["headers"])).json()
    assert lim["quiet_hours"]["enabled"] is True and lim["quiet_hours"]["active"] is True and lim["quiet_hours"]["min_reason_length"] == 15

    # Rate limit: 1 opening per 10 minutes for this user -> the 2nd opening in the window is 429 with retry_after
    _limits(monkeypatch, on_duty=False, quiet=False, rate_count=1, rate_window=600)
    # disp already has openings today (made above) -> the next opening is limited immediately
    ro = await _open(client, disp, kp1.id)
    assert ro.status_code == 429 and ro.json()["error"]["code"] == "DOOR_OPEN_RATE_LIMITED"
    det = ro.json()["error"]["details"][0]
    assert det["limit"] == 1 and 0 < det["retry_after_seconds"] <= 601
    # Another user has a separate limit: with a fresh user the first opening is allowed, the second is limited,
    # and a close command does not count against the open limit (nor is blocked by it)
    r = await client.post("/api/v1/admin/users", headers=H, json={"login": "dl.rate", "password": "DispPass-12345", "full_name": "Лимит", "role": "DISPATCHER"})
    assert r.status_code == 201
    uid_rate = r.json()["id"]
    assert (await client.put(f"/api/v1/admin/users/{uid_rate}/house-access", headers=H, json={"house_ids": [str(hid)]})).status_code == 200
    lg_rate = await client.post("/api/v1/auth/user/login", json={"login": "dl.rate", "password": "DispPass-12345"})
    assert lg_rate.status_code == 200
    disp_rate = {"headers": {"Authorization": "Bearer " + lg_rate.json()["access_token"]}}
    ro2 = await _open(client, disp_rate, kp1.id)
    assert ro2.status_code == 201, ro2.text
    ro3 = await _open(client, disp_rate, kp1.id)
    assert ro3.status_code == 429 and ro3.json()["error"]["code"] == "DOOR_OPEN_RATE_LIMITED"
    ro_again = await _open(client, disp_rate, kp1.id)
    assert ro_again.status_code == 429
    rc = await client.post(f"/api/v1/skud/access-points/{kp1.id}/remote-close", headers={**disp_rate["headers"], "Idempotency-Key": _akey("idem-close")}, json={"confirm": True, "reason": "Закрыть после прохода", "password": "DispPass-12345"})
    assert rc.status_code == 201, rc.text
    # Audit of the rate-limit rejection exists
    au = (await db.execute(select(AuditLog).where(AuditLog.action == "skud.door_open_blocked"))).scalars().all()
    assert any(a.after_data.get("code") == "DOOR_OPEN_RATE_LIMITED" for a in au)
    # Activity log has no blocked entries with passwords
    acts = (await db.execute(select(ActivityLog).where(ActivityLog.type == "skud"))).scalars().all()
    assert all("DispPass" not in a.text for a in acts)
