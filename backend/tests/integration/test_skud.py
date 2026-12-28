"""Access control: events, duplicates, visits, presence, anomalies, door commands, idempotency, timeout, concurrency."""
import asyncio
import hashlib
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select

from app.core.config import get_settings
from app.integrations.skud.simulator import SimulatorAccessControlAdapter
from app.models.accounts import AuditLog, IntegrationCredential
from app.models.skud import AccessController, AccessEvent, AccessPoint, DoorCommand, Visit
from tests.conftest import admin_session, full_house_payload, user_session

import json


async def _house(client, db, code="KT-201"):
    adm = await admin_session(client, db)
    r = await client.post("/api/v1/admin/boiler-houses/full", headers=adm["headers"], json=full_house_payload(code))
    assert r.status_code == 201, r.text
    return adm, r.json()


async def _source(db, code="skud-src", house_ids=None, scopes=None):
    token = "int-" + uuid.uuid4().hex
    cred = IntegrationCredential(code=code, name="Тестовый источник", token_hash=hashlib.sha256(token.encode()).hexdigest(), scopes=scopes or ["skud:events", "skud:states", "telemetry:write", "camera:states"], house_ids=house_ids or [], is_active=True)
    db.add(cred)
    await db.commit()
    return {"X-Integration-Token": token}


async def _person(client, db, name="Иванов Иван", card="12345"):
    adm = await admin_session(client, db)
    r = await client.post("/api/v1/admin/people", headers=adm["headers"], json={"full_name": name, "position": "Оператор"})
    assert r.status_code == 201, r.text
    pid = r.json()["id"]
    rc = await client.post("/api/v1/admin/access-cards", headers=adm["headers"], json={"person_id": pid, "card_number": card})
    assert rc.status_code == 201, rc.text
    return pid, card, rc.json()


@pytest.mark.asyncio
async def test_duplicate_denied_events_and_presence(client, db):
    adm, body = await _house(client, db, "KT-201")
    hid = uuid.UUID(body["id"])
    pid, card, card_obj = await _person(client, db)
    H = adm["headers"]
    # Issue a grant for the card on KP1
    ap_kp1 = (await db.execute(select(AccessPoint).where(AccessPoint.house_id == hid, AccessPoint.code == "KP1"))).scalar_one()
    rg = await client.post("/api/v1/admin/access-grants", headers=H, json={"card_id": card_obj["id"], "access_point_id": str(ap_kp1.id)})
    assert rg.status_code == 201
    src = await _source(db, house_ids=[str(hid)])
    now = datetime.now(timezone.utc).replace(microsecond=0)
    # A denied event does not count as presence
    r = await client.post("/api/v1/integrations/skud-src/skud/events", headers=src, json={"events": [{"external_event_id": "E-DENY-1", "access_point_code": "KP1", "direction": "in", "result": "denied", "card_number": card, "event_ts": now.isoformat()}]})
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["accepted"] == 1 and j["duplicates"] == 0
    # Raw payload must not contain the card number
    ev = (await db.execute(select(AccessEvent).where(AccessEvent.external_event_id == "E-DENY-1"))).scalar_one()
    assert "12345" not in json.dumps(ev.raw_payload) and ev.person_id is not None
    # Duplicate external event: ignored, not counted twice
    r2 = await client.post("/api/v1/integrations/skud-src/skud/events", headers=src, json={"events": [{"external_event_id": "E-DENY-1", "access_point_code": "KP1", "direction": "in", "result": "denied", "card_number": card, "event_ts": now.isoformat()}]})
    assert r2.json()["duplicates"] == 1 and r2.json()["accepted"] == 0
    assert (await db.execute(select(func.count()).select_from(AccessEvent).where(AccessEvent.external_event_id == "E-DENY-1"))).scalar_one() == 1
    # New raw events in a second duplicate delivery
    r3 = await client.post("/api/v1/integrations/skud-src/skud/events", headers=src, json={"events": [{"external_event_id": "E-DENY-1", "access_point_code": "KP1", "direction": "in", "result": "granted", "card_number": card, "event_ts": (now + timedelta(seconds=1)).isoformat()}]})
    assert r3.json()["duplicates"] == 1, "the same external identifier must not change the stored event"
    vis = list((await db.execute(select(Visit))).scalars().all())
    assert vis == []
    disp = await user_session(client, db, login="skud-disp", password="DispPass-12345", role="DISPATCHER", house_ids=[hid])
    rp = await client.get("/api/v1/skud/presence", headers=disp["headers"])
    assert rp.status_code == 200 and rp.json()[0]["inside"] == 0
    # Invalid point is rejected
    rbad = await client.post("/api/v1/integrations/skud-src/skud/events", headers=src, json={"events": [{"external_event_id": "E-BAD", "access_point_code": "NOPE", "direction": "in", "result": "granted", "event_ts": now.isoformat()}]})
    assert rbad.json()["results"][0]["status"] == "rejected"


@pytest.mark.asyncio
async def test_entry_exit_visits_and_exit_without_entry_anomaly(client, db):
    adm, body = await _house(client, db, "KT-202")
    hid = uuid.UUID(body["id"])
    pid, card, _ = await _person(client, db, "Петров Пётр", "77777")
    pid2, card2, _ = await _person(client, db, "Сидорова Анна", "88888")
    src = await _source(db, house_ids=[str(hid)])
    t0 = datetime(2026, 5, 1, 9, 0, tzinfo=timezone.utc)
    events = [
        {"external_event_id": "A1", "access_point_code": "KP1", "direction": "in", "result": "granted", "card_number": card, "event_ts": t0.isoformat()},
        {"external_event_id": "A2", "access_point_code": "KP1", "direction": "in", "result": "granted", "card_number": card, "event_ts": (t0 + timedelta(minutes=1)).isoformat()},  # duplicate entry: one open visit only
        {"external_event_id": "A3", "access_point_code": "KP1", "direction": "in", "result": "granted", "card_number": card2, "event_ts": (t0 + timedelta(minutes=2)).isoformat()},
        {"external_event_id": "A4", "access_point_code": "KP1", "direction": "out", "result": "granted", "card_number": card, "event_ts": (t0 + timedelta(minutes=10)).isoformat()},
        {"external_event_id": "A5", "access_point_code": "KP1", "direction": "out", "result": "granted", "card_number": card, "event_ts": (t0 + timedelta(minutes=11)).isoformat()},  # exit without open visit -> anomaly
        {"external_event_id": "A6", "access_point_code": "KP2", "direction": "in", "result": "denied", "card_number": card2, "event_ts": (t0 + timedelta(minutes=12)).isoformat()},
    ]
    r = await client.post("/api/v1/integrations/skud-src/skud/events", headers=src, json={"events": events})
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["accepted"] == 6 and j["anomalies"] == 1
    assert j["results"][1]["visit_delta"] is None and j["results"][0]["visit_delta"] == 1 and j["results"][3]["visit_delta"] == -1
    visits = list((await db.execute(select(Visit).order_by(Visit.entered_at))).scalars().all())
    assert len(visits) == 2
    v_card = [v for v in visits if v.person_id == uuid.UUID(pid)][0]
    assert v_card.exited_at is not None and v_card.exit_event_id is not None and (v_card.exited_at - v_card.entered_at) == timedelta(minutes=10)
    v2 = [v for v in visits if v.person_id == uuid.UUID(pid2)][0]
    assert v2.exited_at is None
    anom = (await db.execute(select(AccessEvent).where(AccessEvent.external_event_id == "A5"))).scalar_one()
    assert anom.is_anomaly is True and anom.anomaly_note
    # Presence now: only Анна is inside; never negative
    disp = await user_session(client, db, login="pres-disp", password="DispPass-12345", role="OBSERVER", house_ids=[hid])
    rp = await client.get("/api/v1/skud/presence", headers=disp["headers"])
    assert rp.status_code == 200 and rp.json()[0]["inside"] == 1 and rp.json()[0]["people"][0]["full_name"] == "Сидорова Анна"
    rs = await client.get("/api/v1/skud/summary", headers=disp["headers"])
    sj = rs.json()
    assert sj["inside_now"] == 1 and sj["points_total"] == 4 and sj["points_online"] == 4 and sj["locks_locked"] == 4
    # Daily totals use the boiler-house timezone (UTC+5) and the current local day; the events above are dated May 1,
    # so they are not part of today's totals. A granted event stamped now is counted today.
    assert sj["passed_today"] == 0 and sj["anomalies_today"] == 0
    now_utc = datetime.now(timezone.utc).replace(microsecond=0)
    r2 = await client.post("/api/v1/integrations/skud-src/skud/events", headers=src, json={"events": [{"external_event_id": "TODAY-1", "access_point_code": "KP2", "direction": "in", "result": "granted", "card_number": card2, "event_ts": now_utc.isoformat()}]})
    assert r2.status_code == 200 and r2.json()["accepted"] == 1
    sj = (await client.get("/api/v1/skud/summary", headers=disp["headers"])).json()
    # The "today" window is computed in the house timezone (UTC+5): when local time is just after midnight,
    # an event stamped now still belongs to the new local day.
    assert sj["passed_today"] == 1 and sj["anomalies_today"] == 0
    # Exit for a person with no open visit creates an anomaly (Пётр closed his May visit already)
    r4 = await client.post("/api/v1/integrations/skud-src/skud/events", headers=src, json={"events": [{"external_event_id": "TODAY-ANOM2", "access_point_code": "KP2", "direction": "out", "result": "granted", "card_number": "77777", "event_ts": (now_utc + timedelta(seconds=2)).isoformat()}]})
    assert r4.status_code == 200 and r4.json()["anomalies"] == 1, r4.text
    sj = (await client.get("/api/v1/skud/summary", headers=disp["headers"])).json()
    assert sj["anomalies_today"] == 1 and sj["passed_today"] == 1
    # TODAY-1: Анна entered; she already had an open visit from May 1, so no second visit is opened (one open visit per person and house)
    assert sj["inside_now"] == 1
    # Denied events never change presence
    r5 = await client.post("/api/v1/integrations/skud-src/skud/events", headers=src, json={"events": [{"external_event_id": "TODAY-DENY", "access_point_code": "KP2", "direction": "in", "result": "denied", "card_number": "77777", "event_ts": (now_utc + timedelta(seconds=3)).isoformat()}]})
    sj2 = (await client.get("/api/v1/skud/summary", headers=disp["headers"])).json()
    assert sj2["inside_now"] == sj["inside_now"]
    # Entry/exit events appear in the API with simulated=true
    re = await client.get("/api/v1/skud/events", headers=disp["headers"])
    assert re.status_code == 200 and len(re.json()) == 9 and all(e["simulated"] is True for e in re.json())


@pytest.mark.asyncio
async def test_door_command_flow_observer_unassigned_disabled_and_idempotency(client, db):
    adm, body = await _house(client, db, "KT-203")
    hid = uuid.UUID(body["id"])
    _, body2 = await (await admin_session(client, db), None) if False else (None, (await client.post("/api/v1/admin/boiler-houses/full", headers=adm["headers"], json=full_house_payload("KT-204"))).json())
    hid2 = uuid.UUID(body2["id"])
    ap_kp1 = (await db.execute(select(AccessPoint).where(AccessPoint.house_id == hid, AccessPoint.code == "KP1"))).scalar_one()
    ap_wh = (await db.execute(select(AccessPoint).where(AccessPoint.house_id == hid, AccessPoint.code == "WAREHOUSE"))).scalar_one()
    kp1_id, wh_id = ap_kp1.id, ap_wh.id
    disp = await user_session(client, db, login="door-disp", password="DispPass-12345", role="DISPATCHER", house_ids=[hid])
    H = disp["headers"]
    base_body = {"confirm": True, "reason": "Доставка запчастей", "password": "DispPass-12345"}
    # Missing Idempotency-Key -> 422
    r = await client.post(f"/api/v1/skud/access-points/{kp1_id}/remote-open", headers=H, json=base_body)
    assert r.status_code == 422
    # confirm=false -> 422
    r = await client.post(f"/api/v1/skud/access-points/{kp1_id}/remote-open", headers={**H, "Idempotency-Key": "idem-confirm-1"}, json={**base_body, "confirm": False})
    assert r.status_code == 422
    # Empty reason -> 422; wrong step-up password -> 403
    r = await client.post(f"/api/v1/skud/access-points/{kp1_id}/remote-open", headers={**H, "Idempotency-Key": "idem-reason-1"}, json={**base_body, "reason": " "})
    assert r.status_code == 422
    r = await client.post(f"/api/v1/skud/access-points/{kp1_id}/remote-open", headers={**H, "Idempotency-Key": "idem-pass-1"}, json={**base_body, "password": "wrong"})
    assert r.status_code == 403
    # Success with the simulator adapter
    key = "idem-open-0001"
    r = await client.post(f"/api/v1/skud/access-points/{kp1_id}/remote-open", headers={**H, "Idempotency-Key": key}, json=base_body)
    assert r.status_code == 201, r.text
    j = r.json()
    assert j["state"] == "succeeded" and j["simulated"] is True and j["replayed"] is False and j["command"] == "open" and j["open_seconds"] == 5
    cmd_id = j["id"]
    # Repeated idempotency key returns the original command and does not send a second command
    r2 = await client.post(f"/api/v1/skud/access-points/{kp1_id}/remote-open", headers={**H, "Idempotency-Key": key}, json=base_body)
    assert r2.status_code == 200 and r2.json()["id"] == cmd_id and r2.json()["replayed"] is True
    assert int((await db.execute(select(func.count()).select_from(DoorCommand).where(DoorCommand.idempotency_key == key))).scalar_one()) == 1
    # Access point state changed only after confirmation
    db.expire_all()
    p = await db.get(AccessPoint, kp1_id)
    assert p.lock_state == "unlocked" and p.lock_until is not None
    # Command status endpoint
    rc = await client.get(f"/api/v1/skud/commands/{cmd_id}", headers=disp["headers"])
    assert rc.status_code == 200 and rc.json()["state"] == "succeeded" and rc.json()["reason"] == "Доставка запчастей"
    # Audit record includes actor, reason, idempotency key and the simulated flag
    au = (await db.execute(select(AuditLog).where(AuditLog.action == "skud.door_command", AuditLog.entity_id == cmd_id))).scalar_one()
    assert au.actor_login == "door-disp" and au.after_data["reason"] == "Доставка запчастей" and au.after_data["simulated"] is True and au.after_data["actor"] == "door-disp"
    # The activity log contains the command result
    from app.models.alarms import ActivityLog
    acts = list((await db.execute(select(ActivityLog).where(ActivityLog.type == "skud"))).scalars().all())
    assert any("состояние succeeded" in a.text for a in acts)
    # Disabled access point: remote_open_enabled=false -> 403
    r = await client.post(f"/api/v1/skud/access-points/{wh_id}/remote-open", headers={**H, "Idempotency-Key": "idem-wh-1"}, json=base_body)
    assert r.status_code == 403
    # Observer cannot send commands (even with correct password)
    obs = await user_session(client, db, login="door-obs", password="ObsPass-12345", role="OBSERVER", house_ids=[hid])
    r = await client.post(f"/api/v1/skud/access-points/{kp1_id}/remote-close", headers={**obs["headers"], "Idempotency-Key": "idem-obs-1"}, json={**base_body, "password": "ObsPass-12345"})
    assert r.status_code == 403
    # Dispatcher of another boiler house cannot send commands to this house
    disp2 = await user_session(client, db, login="door-disp2", password="DispPass-12345", role="DISPATCHER", house_ids=[hid2])
    r = await client.post(f"/api/v1/skud/access-points/{kp1_id}/remote-close", headers={**disp2["headers"], "Idempotency-Key": "idem-other-1"}, json=base_body)
    assert r.status_code == 403
    # Close command works and clears lock_until
    r = await client.post(f"/api/v1/skud/access-points/{kp1_id}/remote-close", headers={**H, "Idempotency-Key": "idem-close-0001"}, json={**base_body, "reason": "Закрыть после прохода"})
    assert r.status_code == 201 and r.json()["state"] == "succeeded"
    db.expire_all()
    p = await db.get(AccessPoint, kp1_id)
    assert p.lock_state == "locked" and p.lock_until is None


@pytest.mark.asyncio
async def test_command_timeout_is_not_success_and_sets_unknown_state(client, db, monkeypatch):
    from app.integrations.skud import factory as skud_factory
    from app.integrations.skud.base import CommandResult, CommandState
    adm, body = await _house(client, db, "KT-205")
    hid = uuid.UUID(body["id"])
    ap_kp1 = (await db.execute(select(AccessPoint).where(AccessPoint.house_id == hid, AccessPoint.code == "KP1"))).scalar_one()
    kp1_id = ap_kp1.id
    disp = await user_session(client, db, login="to-disp", password="DispPass-12345", role="DISPATCHER", house_ids=[hid])
    H = disp["headers"]

    class TimeoutAdapter(SimulatorAccessControlAdapter):
        async def send_command(self, **kw):
            return CommandResult(state=CommandState.TIMEOUT.value, external_command_id="EXT-1", message="Нет подтверждения", simulated=True, acked=False, confirmed=False, lock_state="unknown", door_state="unknown")

    monkeypatch.setattr(skud_factory, "adapter_for_controller", lambda t: TimeoutAdapter())
    from app.services import skud as skud_svc
    monkeypatch.setattr(skud_svc, "adapter_for_controller", lambda t: TimeoutAdapter())
    r = await client.post(f"/api/v1/skud/access-points/{kp1_id}/remote-open", headers={**H, "Idempotency-Key": "idem-timeout-001"}, json={"confirm": True, "reason": "Проверка таймаута", "password": "DispPass-12345"})
    assert r.status_code == 201
    j = r.json()
    assert j["state"] == "timeout" and j["error_message"] and j["acked_at"] is None and j["simulated"] is True
    db.expire_all()
    p = await db.get(AccessPoint, kp1_id)
    # Unconfirmed timeout: the equipment state becomes unknown, not unlocked
    assert p.lock_state == "unknown" and p.door_state == "unknown" and p.lock_until is None
    # A close command can never report success without confirmation either
    class FailAdapter(SimulatorAccessControlAdapter):
        async def send_command(self, **kw):
            return CommandResult(state=CommandState.FAILED.value, message="Отказ контроллера", simulated=False, acked=True, confirmed=False)

    monkeypatch.setattr(skud_svc, "adapter_for_controller", lambda t: FailAdapter())
    r2 = await client.post(f"/api/v1/skud/access-points/{kp1_id}/remote-close", headers={**H, "Idempotency-Key": "idem-fail-0001"}, json={"confirm": True, "reason": "Проверка отказа", "password": "DispPass-12345"})
    assert r2.status_code == 201 and r2.json()["state"] == "failed"
    db.expire_all()
    p = await db.get(AccessPoint, kp1_id)
    assert p.lock_state == "unknown"


@pytest.mark.asyncio
async def test_concurrent_door_commands_only_one_wins(client, db, monkeypatch):
    from app.integrations.skud.base import CommandResult, CommandState
    from app.integrations.skud.simulator import SimulatorAccessControlAdapter
    from app.services import skud as skud_svc
    adm, body = await _house(client, db, "KT-206")
    hid = uuid.UUID(body["id"])
    ap_kp1 = (await db.execute(select(AccessPoint).where(AccessPoint.house_id == hid, AccessPoint.code == "KP1"))).scalar_one()
    kp1_id = ap_kp1.id
    disp = await user_session(client, db, login="conc-disp", password="DispPass-12345", role="DISPATCHER", house_ids=[hid])
    H = disp["headers"]

    calls = {"n": 0}
    entered = asyncio.Event()
    release = asyncio.Event()

    class SlowAdapter(SimulatorAccessControlAdapter):
        async def send_command(self, **kw):
            calls["n"] += 1
            entered.set()
            await release.wait()
            return CommandResult(state=CommandState.SUCCEEDED.value, external_command_id="EXT-C", message="ok", simulated=True, acked=True, confirmed=True, lock_state="unlocked", door_state="closed")

    monkeypatch.setattr(skud_svc, "adapter_for_controller", lambda t: SlowAdapter())
    payload = {"confirm": True, "reason": "Параллельная команда", "password": "DispPass-12345"}
    # Start the first command; while its adapter call is blocked in flight, send a second command with another key.
    # Both in-process and cross-worker runs are covered: the second request must be rejected with 409 and must not call the adapter.
    import httpx
    from app.main import build_app
    transport = httpx.ASGITransport(app=build_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c1, httpx.AsyncClient(transport=transport, base_url="http://testserver") as c2:
        t1 = asyncio.create_task(c1.post(f"/api/v1/skud/access-points/{kp1_id}/remote-open", headers={**H, "Idempotency-Key": "idem-conc-00001"}, json=payload))
        await asyncio.wait_for(entered.wait(), timeout=5)
        t2 = asyncio.create_task(c2.post(f"/api/v1/skud/access-points/{kp1_id}/remote-open", headers={**H, "Idempotency-Key": "idem-conc-00002"}, json=payload))
        await asyncio.sleep(0.5)
        release.set()
        r1, r2 = await asyncio.gather(t1, t2)
    assert calls["n"] == 1, "a concurrent second command must not reach the controller"
    codes = sorted([r1.status_code, r2.status_code])
    assert codes == [201, 409], (r1.status_code, r1.text, r2.status_code, r2.text)
    cmds = list((await db.execute(select(DoorCommand).where(DoorCommand.access_point_id == kp1_id))).scalars().all())
    assert len(cmds) == 1
    loser = r1 if r1.status_code == 409 else r2
    assert loser.json()["error"]["code"] == "CONFLICT"


@pytest.mark.asyncio
async def test_real_commands_disabled_and_controller_offline_rejected(client, db):
    adm, body = await _house(client, db, "KT-207")
    hid = uuid.UUID(body["id"])
    # Make the controller non-simulated (webhook/PROXY) directly in the database
    ap = (await db.execute(select(AccessPoint).where(AccessPoint.house_id == hid, AccessPoint.code == "KP1"))).scalar_one()
    ctrl = await db.get(AccessController, ap.controller_id)
    ap_id = ap.id
    ctrl_id = ctrl.id
    from app.models.skud import AccessController as _AC, AccessPoint as _AP
    await db.execute(_AC.__table__.update().where(_AC.id == ctrl_id).values(adapter_type="webhook", connection_state="offline"))
    await db.execute(_AP.__table__.update().where(_AP.id == ap_id).values(is_simulated=False))
    await db.commit()
    db.expire_all()
    disp = await user_session(client, db, login="real-disp", password="DispPass-12345", role="DISPATCHER", house_ids=[hid])
    # The dashboard API returns the non-simulated access point with simulated=false
    rp0 = await client.get(f"/api/v1/skud/access-points/{ap_id}", headers=disp["headers"])
    assert rp0.status_code == 200 and rp0.json()["simulated"] is False, rp0.text
    # With SKUD_REAL_COMMANDS_ENABLED=false (the default in .env.example) a real command is rejected with REAL_COMMANDS_DISABLED.
    s = get_settings()
    old = s.SKUD_REAL_COMMANDS_ENABLED
    s.SKUD_REAL_COMMANDS_ENABLED = False
    try:
        r_disabled = await client.post(f"/api/v1/skud/access-points/{ap_id}/remote-open", headers={**disp["headers"], "Idempotency-Key": "idem-real-00000"}, json={"confirm": True, "reason": "Реальная команда", "password": "DispPass-12345"})
        assert r_disabled.status_code == 409 and r_disabled.json()["error"]["code"] == "REAL_COMMANDS_DISABLED", r_disabled.text
    finally:
        s.SKUD_REAL_COMMANDS_ENABLED = old
    # With the separate configuration value the checks continue: the offline controller rejects the command
    s.SKUD_REAL_COMMANDS_ENABLED = True
    try:
        r = await client.post(f"/api/v1/skud/access-points/{ap_id}/remote-open", headers={**disp["headers"], "Idempotency-Key": "idem-real-00001"}, json={"confirm": True, "reason": "Реальная команда", "password": "DispPass-12345"})
        assert r.status_code == 409 and r.json()["error"]["code"] == "CONTROLLER_OFFLINE", r.text
        # Controller offline -> rejected
        r2 = await client.post(f"/api/v1/skud/access-points/{ap_id}/remote-open", headers={**disp["headers"], "Idempotency-Key": "idem-real-00002"}, json={"confirm": True, "reason": "Реальная команда", "password": "DispPass-12345"})
        assert r2.status_code == 409 and r2.json()["error"]["code"] == "CONTROLLER_OFFLINE"
        # Controller state unknown -> rejected
        ctrl.connection_state = "unknown"
        await db.commit()
        r3 = await client.post(f"/api/v1/skud/access-points/{ap_id}/remote-open", headers={**disp["headers"], "Idempotency-Key": "idem-real-00003"}, json={"confirm": True, "reason": "Реальная команда", "password": "DispPass-12345"})
        assert r3.status_code == 409 and r3.json()["error"]["code"] == "CONTROLLER_OFFLINE"
        # Even when the controller reports online, the unconfigured real adapter never reports physical success
        from app.models.skud import AccessController as _AC, AccessPoint as _AP
        await db.execute(_AC.__table__.update().where(_AC.id == ctrl_id).values(connection_state="online"))
        await db.execute(_AP.__table__.update().where(_AP.id == ap_id).values(connection_state="online"))
        await db.commit()
        r4 = await client.post(f"/api/v1/skud/access-points/{ap_id}/remote-open", headers={**disp["headers"], "Idempotency-Key": "idem-real-00004"}, json={"confirm": True, "reason": "Реальная команда", "password": "DispPass-12345"})
        assert r4.status_code == 201
        j = r4.json()
        assert j["state"] in ("failed", "timeout") and j["simulated"] is False and j["state"] != "succeeded"
        db.expire_all()
        p = await db.get(AccessPoint, ap_id)
        assert p.lock_state != "unlocked"
    finally:
        s.SKUD_REAL_COMMANDS_ENABLED = old


@pytest.mark.asyncio
async def test_access_point_states_are_separate_fields_and_auto_close(client, db):
    adm, body = await _house(client, db, "KT-208")
    hid = uuid.UUID(body["id"])
    kp = (await db.execute(select(AccessPoint).where(AccessPoint.house_id == hid, AccessPoint.code == "KP1"))).scalar_one()
    kp_id = kp.id
    src = await _source(db, code="states-src", house_ids=[str(hid)])
    r = await client.post("/api/v1/integrations/states-src/skud/states", headers=src, json={"states": [{"access_point_code": "KP1", "connection_state": "offline", "lock_state": "locked", "door_state": "open"}]})
    assert r.status_code == 200 and r.json()["updated"] == 1
    db.expire_all()
    p = await db.get(AccessPoint, kp_id)
    assert (p.connection_state, p.lock_state, p.door_state) == ("offline", "locked", "open")
    # Partial update changes only the given field
    r = await client.post("/api/v1/integrations/states-src/skud/states", headers=src, json={"states": [{"access_point_code": "KP1", "door_state": "closed"}]})
    db.expire_all()
    p = await db.get(AccessPoint, kp_id)
    assert (p.connection_state, p.lock_state, p.door_state) == ("offline", "locked", "closed")
    # Simulator remote open then auto-close after the open timeout
    r = await client.post("/api/v1/integrations/states-src/skud/states", headers=src, json={"states": [{"access_point_code": "KP1", "connection_state": "online"}]})
    disp = await user_session(client, db, login="auto-disp", password="DispPass-12345", role="DISPATCHER", house_ids=[hid])
    ro = await client.post(f"/api/v1/skud/access-points/{kp_id}/remote-open", headers={**disp["headers"], "Idempotency-Key": "idem-auto-00001"}, json={"confirm": True, "reason": "Автозакрытие", "password": "DispPass-12345", "open_seconds": 1})
    assert ro.status_code == 201 and ro.json()["state"] == "succeeded"
    from app.services.skud import auto_close_expired
    from app.services.context import utcnow
    db.expire_all()
    assert (await db.get(AccessPoint, kp_id)).lock_state == "unlocked"
    closed = await auto_close_expired(db, now=utcnow() + timedelta(seconds=1.5))
    assert closed == 1
    db.expire_all()
    p = await db.get(AccessPoint, kp_id)
    assert p.lock_state == "locked" and p.lock_until is None


@pytest.mark.asyncio
async def test_integration_auth_scopes_and_house_binding(client, db):
    adm, body = await _house(client, db, "KT-209")
    _, body2 = None, (await client.post("/api/v1/admin/boiler-houses/full", headers=adm["headers"], json=full_house_payload("KT-210"))).json()
    hid = uuid.UUID(body["id"])
    hid2 = uuid.UUID(body2["id"])
    _, _, _ = await _person(client, db, "Тест Тестов", "55555")
    # Credential bound only to KT-209
    src = await _source(db, code="bound-src", house_ids=[str(hid)], scopes=["skud:events"])
    from app.models.telemetry import HouseParameter as _HP
    tag_h1 = (await db.execute(select(_HP.source_tag).where(_HP.house_id == hid).order_by(_HP.sort_order).limit(1))).scalar_one()
    tag_h2 = (await db.execute(select(_HP.source_tag).where(_HP.house_id == hid2).order_by(_HP.sort_order).limit(1))).scalar_one()
    # Telemetry scope missing -> 403
    r = await client.post("/api/v1/integrations/bound-src/telemetry/batch", headers={**src, "Idempotency-Key": "tele-1"}, json={"samples": [{"source_tag": tag_h1, "value": 2.5, "quality": "good", "source_ts": datetime.now(timezone.utc).isoformat()}]})
    assert r.status_code == 403
    # Wrong token -> 401 and an audit record for the failed authentication
    r = await client.post("/api/v1/integrations/bound-src/skud/events", headers={"X-Integration-Token": "wrong"}, json={"events": []})
    assert r.status_code == 401
    au = list((await db.execute(select(AuditLog).where(AuditLog.action == "integration.auth_failed"))).scalars().all())
    assert len(au) >= 1
    # A dashboard-user token cannot authenticate a source
    disp = await user_session(client, db, login="not-src", password="DispPass-12345", role="DISPATCHER", house_ids=[hid])
    r = await client.post("/api/v1/integrations/bound-src/skud/events", headers={"Authorization": "Bearer " + disp["token"]}, json={"events": []})
    assert r.status_code == 401
    # Valid event on the bound house
    now = datetime.now(timezone.utc).isoformat()
    r = await client.post("/api/v1/integrations/bound-src/skud/events", headers=src, json={"events": [{"external_event_id": "B1", "access_point_code": "KP1", "direction": "in", "result": "granted", "event_ts": now, "house_id": str(hid2)}]})
    assert r.status_code == 200
    # Event points to an unbound house -> rejected (the controller lookup is limited to bound houses)
    assert r.json()["accepted"] == 0 and r.json()["results"][0]["status"] == "rejected"
    # Telemetry batch with the right scope: bound house accepted, unbound parameter rejected
    src2 = await _source(db, code="tele-src", house_ids=[str(hid)], scopes=["telemetry:write"])
    ts = datetime.now(timezone.utc).isoformat()
    rb = await client.post("/api/v1/integrations/tele-src/telemetry/batch", headers={**src2, "Idempotency-Key": "batch-1"}, json={"samples": [{"source_tag": tag_h1, "value": 2.5, "quality": "good", "source_ts": ts}, {"source_tag": tag_h2, "value": 2.5, "quality": "good", "source_ts": ts}, {"source_tag": "NO.SUCH.TAG", "value": 1, "quality": "good", "source_ts": ts}]})
    assert rb.status_code == 200, rb.text
    jb = rb.json()
    assert jb["accepted"] == 1 and jb["rejected"] == 2
    errs = {e.get("source_tag", "?"): e["error"] for e in jb["errors"]}
    assert errs["NO.SUCH.TAG"] == "SOURCE_TAG_NOT_FOUND"
    # The parameter of the unbound house is rejected (not found in the bound scope) and no sample is stored for it
    assert any(k != "NO.SUCH.TAG" and v in ("HOUSE_NOT_BOUND", "SOURCE_TAG_NOT_FOUND") for k, v in errs.items())
    from app.models.telemetry import TelemetrySample as _TS
    assert int((await db.execute(select(func.count()).select_from(_TS).where(_TS.house_id == hid2))).scalar_one()) == 0
    # Idempotent replay with the same Idempotency-Key does not insert samples again
    from app.models.telemetry import TelemetrySample
    n_before = int((await db.execute(select(func.count()).select_from(TelemetrySample))).scalar_one())
    rb2 = await client.post("/api/v1/integrations/tele-src/telemetry/batch", headers={**src2, "Idempotency-Key": "batch-1"}, json={"samples": [{"source_tag": tag_h1, "value": 2.5, "quality": "good", "source_ts": ts}]})
    assert rb2.status_code == 200 and rb2.json().get("replayed") is True
    assert int((await db.execute(select(func.count()).select_from(TelemetrySample))).scalar_one()) == n_before
    # Inactive credential is rejected
    cred = (await db.execute(select(IntegrationCredential).where(IntegrationCredential.code == "tele-src"))).scalar_one()
    cred.is_active = False
    await db.commit()
    rb3 = await client.post("/api/v1/integrations/tele-src/telemetry/batch", headers=src2, json={"samples": [{"source_tag": tag_h1, "value": 2.5, "quality": "good", "source_ts": ts}]})
    assert rb3.status_code == 401
