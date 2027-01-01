"""Demo alarm scenarios (DEMO_MODE=true, simulated parameters) and the dashboard test notification."""
import uuid

import httpx
import pytest
from sqlalchemy import select

from app.core.config import get_settings
from app.models.accounts import AuditLog
from app.models.alarms import ActivityLog, Alarm, OperationalEvent
from app.models.integrations import OutboxEvent
from app.models.notifications import AlarmCall, NotificationDelivery
from app.models.telemetry import HouseParameter, TelemetryCurrent
from app.workers.outbox_publisher import run_background_once
from tests.conftest import full_house_payload, user_session


async def _house(client, adm, code):
    r = await client.post("/api/v1/admin/boiler-houses/full", headers=adm["headers"], json=full_house_payload(code))
    assert r.status_code == 201, r.text
    return r.json()


async def _ensure_rules(db):
    from app.services.notifications import ensure_default_rules

    await ensure_default_rules(db)


def _demo_on(monkeypatch):
    s = get_settings()
    old = s.DEMO_MODE
    monkeypatch.setattr(s, "DEMO_MODE", True)
    return old


@pytest.mark.asyncio
async def test_demo_scenario_full_chain_ack_recover_audit(client, db, monkeypatch):
    from app.core import security as sec
    from app.integrations.notifications import email_smtp as em
    from app.integrations.notifications.base import SendResult
    from app.integrations.notifications.dispatch import CHANNELS
    import app.integrations.notifications.mikopbx as mp
    from app.models.accounts import User
    from tests.conftest import admin_session

    s = get_settings()
    assert s.DEMO_MODE is False  # the library default: demo scenarios are off
    adm = await admin_session(client, db)
    house = await _house(client, adm, "KT-961")
    hid = uuid.UUID(house["id"])
    house2 = await _house(client, adm, "KT-962")
    hid2 = uuid.UUID(house2["id"])
    disp = await user_session(client, db, login="demo.dispatcher.961", password="DispPass-12345", role="DISPATCHER", house_ids=[hid])
    # A call-ready specialist
    spec = User(login="demo.spec.961", password_hash=sec.hash_password("SpecPass-12345"), full_name="Специалист", role="SPECIALIST", phone="+7 900 111-22-33", alarm_call_enabled=True, call_level="main", is_active=True)
    db.add(spec)
    await db.commit()
    await _ensure_rules(db)

    # 1) Default: demo mode is off -> explicit refusal, nothing changes.
    r = await client.get("/api/v1/demo/scenarios", headers=disp["headers"])
    assert r.status_code == 200 and r.json()["enabled"] is False and r.json()["scenarios"] == []
    r = await client.post("/api/v1/demo/scenarios/start", headers=disp["headers"], json={"scenario_id": "gas_pressure_low", "house_id": str(hid)})
    assert r.status_code == 403 and r.json()["error"]["code"] == "DEMO_MODE_DISABLED"
    assert (await client.post("/api/v1/demo/scenarios/start", json={"scenario_id": "gas_pressure_low", "house_id": str(hid)})).status_code == 401
    p = (await db.execute(select(HouseParameter).where(HouseParameter.house_id == hid, HouseParameter.code == "gas_pressure"))).scalar_one()
    assert p.simulator_mode == "real"  # admin-created houses are real by default
    cur = (await db.execute(select(TelemetryCurrent).where(TelemetryCurrent.parameter_id == p.id))).scalar_one()
    assert cur.state == "normal"

    # 2) DEMO_MODE=true: catalog, roles and house access.
    _demo_on(monkeypatch)
    obs = await user_session(client, db, login="demo.observer.961", password="ObsPass-12345", role="OBSERVER", house_ids=[hid])
    r = await client.post("/api/v1/demo/scenarios/start", headers=obs["headers"], json={"scenario_id": "gas_pressure_low", "house_id": str(hid)})
    assert r.status_code == 403
    rg = await client.get("/api/v1/demo/scenarios", headers=obs["headers"])
    assert rg.status_code == 200 and rg.json()["enabled"] is True and rg.json()["can_run"] is False and rg.json()["scenarios"]
    # Dispatcher has no access to house2
    r = await client.post("/api/v1/demo/scenarios/start", headers=disp["headers"], json={"scenario_id": "gas_pressure_low", "house_id": str(hid2)})
    assert r.status_code == 403
    ra = await client.get("/api/v1/demo/scenarios", headers=disp["headers"])
    assert ra.status_code == 200 and ra.json()["can_run"] is True
    assert [h["house_id"] for h in ra.json()["houses"]] == [str(hid)]
    assert any(x["id"] == "gas_pressure_low" for x in ra.json()["scenarios"])
    assert all("target_value" in x and "threshold" in x for x in ra.json()["houses"][0]["scenarios"])

    # Unknown scenario -> 404
    r = await client.post("/api/v1/demo/scenarios/start", headers=disp["headers"], json={"scenario_id": "nope", "house_id": str(hid)})
    assert r.status_code == 404 and r.json()["error"]["code"] == "SCENARIO_NOT_FOUND"

    # 3) Mock adapters: SMTP e-mail and MikoPBX call (TTS + Originate via AJAM mock transport).
    s.MIKO_PBX_ENABLED = True
    monkeypatch.setattr(s, "MIKO_PBX_TRANSPORT", "ajam")
    monkeypatch.setattr(s, "MIKO_PBX_SCHEME", "http")
    monkeypatch.setattr(s, "MIKO_PBX_HOST", "pbx.example")
    monkeypatch.setattr(s, "MIKO_PBX_PORT", 8088)
    monkeypatch.setattr(s, "MIKO_PBX_USERNAME", "ami")
    monkeypatch.setattr(s, "MIKO_PBX_PASSWORD", "ami-secret")
    monkeypatch.setattr(s, "MIKO_PBX_FROM_NUMBERS", "201")
    monkeypatch.setattr(s, "MIKO_PBX_TIMEOUT_SECONDS", 2.0)
    monkeypatch.setattr(s, "MIKO_PBX_RING_TIMEOUT_SECONDS", 20)
    monkeypatch.setattr(s, "MIKO_PBX_TTS_ENABLED", True)
    monkeypatch.setattr(s, "MIKO_PBX_TTS_API_URL", "http://pbx.example/pbxcore/api/v3/module-phrase-studio")
    monkeypatch.setattr(s, "MIKO_PBX_TTS_TOKEN", "tts-bearer")
    monkeypatch.setattr(s, "SMTP_HOST", "smtp.example")
    sent_emails = []
    seen = []

    async def fake_send(self, *, recipient, subject, body, phrase_text=None):
        sent_emails.append((recipient, subject, body))
        return SendResult(ok=True, message="251 OK")

    monkeypatch.setattr(em.SmtpEmailChannel, "send", fake_send)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/module-phrase-studio/phrases"):
            seen.append(("tts", request.content.decode()))
            return httpx.Response(200, json={"success": True, "data": {"phrase_id": 7, "cached": True}})
        if request.url.params.get("action") == "login":
            return httpx.Response(200, text="Response: Success\r\nMessage: Authentication accepted\r\n\r\n", headers={"Set-Cookie": "mansession_id=t; path=/"})
        if request.url.params.get("action") == "originate":
            seen.append(("originate", dict(request.url.params)))
            return httpx.Response(200, text="Response: Success\r\nMessage: Originate successfully queued\r\n\r\n")
        return httpx.Response(404)

    monkeypatch.setitem(CHANNELS, "miko_pbx", mp.MikoPbxCallChannel(http_transport=httpx.MockTransport(handler)))

    # 4) Start the scenario: value beyond the alarm threshold + immediate ingest -> Alarm, events, outbox.
    r = await client.post("/api/v1/demo/scenarios/start", headers=disp["headers"], json={"scenario_id": "gas_pressure_low", "house_id": str(hid)})
    assert r.status_code == 201, r.text
    j = r.json()
    assert j["demo"] is True and j["parameter_code"] == "gas_pressure" and j["state"] == "alarm"
    pid, alarm_low, base_value, p_alarm_low = p.id, p.alarm_low, p.base_value, p.alarm_low
    assert j["value"] < alarm_low and j["accepted"] == 1 and j["scenario"]["id"] == "gas_pressure_low"
    db.expire_all()
    cur = (await db.execute(select(TelemetryCurrent).where(TelemetryCurrent.parameter_id == pid))).scalar_one()
    assert cur.state == "alarm" and cur.value == j["value"]
    # The scenario switched the demo parameter to the simulator so that the simulator does not overwrite it,
    # and pinned the value for the simulator ticks (until the reset or the hold expiry).
    from app.integrations.telemetry.simulator import simulator
    from app.services.context import utcnow as _utcnow

    assert (await db.execute(select(HouseParameter.simulator_mode).where(HouseParameter.id == pid))).scalar_one() == "simulated"
    db.expire_all()
    hp = await db.get(HouseParameter, pid)
    sim_val, sim_scen = simulator.value_for(hp, _utcnow())
    assert sim_scen == "alarm_low" and sim_val < alarm_low and sim_val == j["value"]
    alarm = (await db.execute(select(Alarm).where(Alarm.house_id == hid, Alarm.is_active.is_(True)))).scalar_one()
    alarm_id = alarm.id
    assert alarm.level == "alarm" and alarm.parameter_code == "gas_pressure" and alarm.acked_at is None
    ev = list((await db.execute(select(OperationalEvent).where(OperationalEvent.house_id == hid, OperationalEvent.kind == "alarm"))).scalars().all())
    assert ev and ev[0].parameter_id == pid
    outbox = list((await db.execute(select(OutboxEvent).where(OutboxEvent.house_id == hid, OutboxEvent.event_type == "notification.requested"))).scalars().all())
    assert len(outbox) == 1 and outbox[0].published_at is None
    # Starting the same scenario again while the alarm is active does not create a second alarm.
    r2 = await client.post("/api/v1/demo/scenarios/start", headers=disp["headers"], json={"scenario_id": "gas_pressure_low", "house_id": str(hid)})
    assert r2.status_code == 201
    active_alarms = list((await db.execute(select(Alarm).where(Alarm.house_id == hid, Alarm.is_active.is_(True)))).scalars().all())
    assert len(active_alarms) == 1
    # Only the first outbox request is left to publish (the second start did not transition state)
    all_req = list((await db.execute(select(OutboxEvent).where(OutboxEvent.house_id == hid, OutboxEvent.event_type == "notification.requested"))).scalars().all())
    assert sum(1 for o in all_req if str((o.payload or {}).get("alarm_id")) == str(alarm_id)) == 1

    # 5) Background pass: outbox -> notification fan-out -> e-mail delivered, sequential call initiated (mock AMI).
    res = await run_background_once(db, use_hub=False, heavy=False, healthchecks=False)
    assert res["outbox_published"] >= 1
    db.expire_all()
    dels = list((await db.execute(select(NotificationDelivery).where(NotificationDelivery.house_id == hid, NotificationDelivery.alarm_id == alarm_id))).scalars().all())
    by_ch = {}
    for d in dels:
        by_ch.setdefault(d.channel, []).append(d)
    assert sent_emails, "the e-mail delivery must be attempted through the SMTP channel"
    assert by_ch["email"] and all(d.status == "sent" for d in by_ch["email"]), [(d.status, d.last_error) for d in by_ch["email"]]
    assert by_ch.get("miko_pbx"), "the call rule must create a call delivery for the SPECIALIST"
    call = next(d for d in by_ch["miko_pbx"] if d.recipient.endswith("1112233"))
    assert call.status == "queued" and call.call_state == "pending"
    assert "ответ абонента не подтверждён" in (call.last_message or "")
    assert any(k == "tts" for k, _ in seen) and any(k == "originate" for k, _ in seen)
    ac = (await db.execute(select(AlarmCall).where(AlarmCall.alarm_id == alarm_id))).scalar_one()
    assert ac.state in ("dialing", "waiting")

    # 6) Acknowledge: POST /alarms/{id}/ack -> acked, call escalation closed (no further calls).
    rack = await client.post(f"/api/v1/alarms/{alarm_id}/ack", headers=disp["headers"], json={})
    assert rack.status_code == 200, rack.text
    db.expire_all()
    alarm = await db.get(Alarm, alarm_id)
    assert alarm.acked_at is not None and alarm.acked_by_name and alarm.is_active is True
    ac = (await db.execute(select(AlarmCall).where(AlarmCall.alarm_id == alarm_id))).scalar_one()
    assert ac.state == "closed" and ac.close_reason == "acked"

    # 7) Reset: value returns to base -> alarm recovered (is_active=False, alarm.cleared, events in journal).
    r = await client.post("/api/v1/demo/scenarios/reset", headers=disp["headers"], json={"scenario_id": "gas_pressure_low", "house_id": str(hid)})
    assert r.status_code == 200, r.text
    jr = r.json()
    assert jr["value"] == base_value and jr["state"] == "normal" and jr["accepted"] == 1
    db.expire_all()
    alarm = await db.get(Alarm, alarm_id)
    assert alarm.is_active is False and alarm.recovered_at is not None and alarm.recovery_cause == "recovered"
    cur = (await db.execute(select(TelemetryCurrent).where(TelemetryCurrent.parameter_id == pid))).scalar_one()
    assert cur.state == "normal" and cur.value == base_value
    kinds2 = list((await db.execute(select(OperationalEvent.kind).where(OperationalEvent.house_id == hid))).scalars().all())
    assert "ok" in kinds2
    cleared = list((await db.execute(select(OutboxEvent).where(OutboxEvent.house_id == hid, OutboxEvent.event_type == "alarm.cleared"))).scalars().all())
    assert len(cleared) == 1
    # After recovery the scenario can be started again (new alarm record).
    r3 = await client.post("/api/v1/demo/scenarios/start", headers=disp["headers"], json={"scenario_id": "gas_pressure_low", "house_id": str(hid)})
    assert r3.status_code == 201
    a2 = list((await db.execute(select(Alarm).where(Alarm.house_id == hid, Alarm.is_active.is_(True)))).scalars().all())
    assert len(a2) == 1 and a2[0].id != alarm_id
    await client.post("/api/v1/demo/scenarios/reset", headers=disp["headers"], json={"scenario_id": "gas_pressure_low", "house_id": str(hid)})
    # After the reset the simulator keeps the base value (recover hold) instead of re-raising the alarm.
    db.expire_all()
    hp = await db.get(HouseParameter, pid)
    sim_val2, sim_scen2 = simulator.value_for(hp, _utcnow())
    assert sim_scen2 == "normal" and abs(sim_val2 - base_value) < 0.2 * abs(base_value)

    # 8) Activity journal + audit without secrets.
    acts = list((await db.execute(select(ActivityLog).where(ActivityLog.house_id == hid))).scalars().all())
    assert any("Демо-сценарий" in a.text and a.type == "control" for a in acts)
    au = list((await db.execute(select(AuditLog).where(AuditLog.action.in_(["demo_scenario.start", "demo_scenario.reset"])))).scalars().all())
    assert {a.action for a in au} == {"demo_scenario.start", "demo_scenario.reset"}
    assert all(a.actor_login == "demo.dispatcher.961" and a.actor_role == "DISPATCHER" for a in au)
    dump = " ".join(str(a.after_data) for a in au)
    for secret in ("ami-secret", "tts-bearer", "DemoPass", "DispPass"):
        assert secret not in dump


@pytest.mark.asyncio
async def test_demo_scenario_only_simulated_parameters(client, db, monkeypatch):
    from tests.conftest import admin_session

    _demo_on(monkeypatch)
    adm = await admin_session(client, db)
    house = await _house(client, adm, "KT-963")
    hid = uuid.UUID(house["id"])
    disp = await user_session(client, db, login="demo.dispatcher.963", password="DispPass-12345", role="DISPATCHER", house_ids=[hid])
    # A real PLC parameter (simulator_mode="real_plc") and a normal equipment run (DEMO_MODE=false, SIMULATOR_ENABLED=false):
    # no scenario is offered even if simulator_mode stays "real" — nothing would feed the simulator in such a run.
    p = (await db.execute(select(HouseParameter).where(HouseParameter.house_id == hid, HouseParameter.code == "gas_pressure"))).scalar_one()
    p.simulator_mode = "real_plc"
    await db.commit()
    s = get_settings()
    assert s.SIMULATOR_ENABLED is False
    cat = (await client.get("/api/v1/demo/scenarios", headers=disp["headers"])).json()
    ids = [x["id"] for x in cat["scenarios"]]
    assert "gas_pressure_low" not in ids and ids
    # Even if the flag were on, the real PLC parameter is never offered or touched.
    monkeypatch.setattr(s, "SIMULATOR_ENABLED", True)
    cat = (await client.get("/api/v1/demo/scenarios", headers=disp["headers"])).json()
    assert "gas_pressure_low" not in [x["id"] for x in cat["scenarios"]]
    r = await client.post("/api/v1/demo/scenarios/start", headers=disp["headers"], json={"scenario_id": "gas_pressure_low", "house_id": str(hid)})
    assert r.status_code == 409 and r.json()["error"]["code"] == "SCENARIO_REAL_PARAMETER"
    r = await client.post("/api/v1/demo/scenarios/reset", headers=disp["headers"], json={"scenario_id": "gas_pressure_low", "house_id": str(hid)})
    assert r.status_code == 409
    cur = (await db.execute(select(TelemetryCurrent).where(TelemetryCurrent.parameter_id == p.id))).scalar_one()
    assert cur.state == "normal"
    # With the simulator run on (SIMULATOR_ENABLED=true) the demo parameter marked "real" is available for training.
    cat = (await client.get("/api/v1/demo/scenarios", headers=disp["headers"])).json()
    assert "water_level_low" in [x["id"] for x in cat["scenarios"]]
    # A parameter without alarm thresholds is not offered
    p2 = (await db.execute(select(HouseParameter).where(HouseParameter.house_id == hid, HouseParameter.code == "water_level"))).scalar_one()
    p2.alarm_low = None
    await db.commit()
    cat = (await client.get("/api/v1/demo/scenarios", headers=disp["headers"])).json()
    assert "water_level_low" not in [x["id"] for x in cat["scenarios"]]


@pytest.mark.asyncio
async def test_dashboard_test_notification_email_and_call(client, db, monkeypatch):
    from app.integrations.notifications import email_smtp as em
    from app.integrations.notifications.base import SendResult
    from app.integrations.notifications.dispatch import CHANNELS
    import app.integrations.notifications.mikopbx as mp
    from app.models.accounts import User
    from tests.conftest import admin_session

    s = get_settings()
    adm = await admin_session(client, db)
    house = await _house(client, adm, "KT-964")
    hid = uuid.UUID(house["id"])
    disp = await user_session(client, db, login="demo.dispatcher.964", password="DispPass-12345", role="DISPATCHER", house_ids=[hid])
    sup = await user_session(client, db, login="demo.supervisor.964", password="SupPass-12345", role="SUPERVISOR", house_ids=[hid])
    obs = await user_session(client, db, login="demo.observer.964", password="ObsPass-12345", role="OBSERVER", house_ids=[hid])

    # 401 without a token; 403 for OBSERVER; validation errors
    assert (await client.post("/api/v1/notification-deliveries/test", json={"channel": "email"})).status_code == 401
    r = await client.post("/api/v1/notification-deliveries/test", headers=obs["headers"], json={"channel": "email", "recipient": "a@example.local"})
    assert r.status_code == 403
    r = await client.post("/api/v1/notification-deliveries/test", headers=disp["headers"], json={"channel": "email"})
    assert r.status_code == 422
    r = await client.post("/api/v1/notification-deliveries/test", headers=disp["headers"], json={"channel": "sms", "recipient": "a@example.local"})
    assert r.status_code == 422
    r = await client.post("/api/v1/notification-deliveries/test", headers=disp["headers"], json={"channel": "miko_pbx", "recipient": "abc"})
    assert r.status_code == 422
    # No SPECIALIST with a phone yet -> 422 for an empty miko_pbx recipient
    r = await client.post("/api/v1/notification-deliveries/test", headers=disp["headers"], json={"channel": "miko_pbx"})
    assert r.status_code == 422

    # Real SMTP channel is mocked; without SMTP_HOST the real adapter is off and the failure is recorded honestly.
    calls = []

    async def fake_send(self, *, recipient, subject, body, phrase_text=None):
        calls.append((recipient, subject, body))
        return SendResult(ok=True, message="250 OK")

    assert s.SMTP_HOST == "" and s.MIKO_PBX_ENABLED is False
    # Default configuration: the real SMTP adapter is off (no SMTP_HOST); the failure is recorded honestly.
    r = await client.post("/api/v1/notification-deliveries/test", headers=disp["headers"], json={"channel": "email", "recipient": "ops@example.local"})
    assert r.status_code == 202, r.text
    did = r.json()["delivery_ids"][0]
    db.expire_all()
    d = await db.get(NotificationDelivery, uuid.UUID(did))
    assert d.rule_id is None and d.status == "retrying" and d.attempts == 1 and "SMTP_HOST" in (d.last_error or "")
    assert (await client.get("/api/v1/notification-deliveries?limit=50", headers=disp["headers"])).status_code == 200
    # Configured SMTP (mock): sent and visible in the delivery log
    monkeypatch.setattr(s, "SMTP_HOST", "smtp.example")
    monkeypatch.setattr(em.SmtpEmailChannel, "send", fake_send)
    r = await client.post("/api/v1/notification-deliveries/test", headers=sup["headers"], json={"channel": "email", "recipient": "ops@example.local", "title": "Тест из панели", "message": "Проверка SMTP"})
    assert r.status_code == 202, r.text
    j = r.json()
    assert j["queued"] == 1 and j["channel"] == "email" and j["call_status"]["enabled"] is False
    assert calls == [("ops@example.local", "Тест из панели", "Проверка SMTP")]
    log = (await client.get("/api/v1/notification-deliveries?limit=50", headers=disp["headers"])).json()
    row = next(x for x in log["items"] if x["id"] == j["delivery_ids"][0])
    assert row["status"] == "sent" and row["attempts"] == 1 and row["channel"] == "email"

    # Call via MikoPBX (TTS + Originate, mock transport) to all active SPECIALIST phones when the recipient is empty
    spec = User(login="demo.spec.964", password_hash="x", full_name="Спец Тест", role="SPECIALIST", phone="+7 900 555-44-33", alarm_call_enabled=True, call_level="main", is_active=True)
    db.add(spec)
    await db.commit()
    monkeypatch.setattr(s, "MIKO_PBX_ENABLED", True)
    monkeypatch.setattr(s, "MIKO_PBX_TRANSPORT", "ajam")
    monkeypatch.setattr(s, "MIKO_PBX_SCHEME", "http")
    monkeypatch.setattr(s, "MIKO_PBX_HOST", "pbx.example")
    monkeypatch.setattr(s, "MIKO_PBX_PORT", 8088)
    monkeypatch.setattr(s, "MIKO_PBX_USERNAME", "ami")
    monkeypatch.setattr(s, "MIKO_PBX_PASSWORD", "ami-secret")
    monkeypatch.setattr(s, "MIKO_PBX_FROM_NUMBERS", "201")
    monkeypatch.setattr(s, "MIKO_PBX_TIMEOUT_SECONDS", 2.0)
    monkeypatch.setattr(s, "MIKO_PBX_RING_TIMEOUT_SECONDS", 20)
    monkeypatch.setattr(s, "MIKO_PBX_TTS_ENABLED", True)
    monkeypatch.setattr(s, "MIKO_PBX_TTS_API_URL", "http://pbx.example/pbxcore/api/v3/module-phrase-studio")
    monkeypatch.setattr(s, "MIKO_PBX_TTS_TOKEN", "tts-bearer")
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/module-phrase-studio/phrases"):
            seen.append(("tts", request.content.decode()))
            return httpx.Response(200, json={"success": True, "data": {"phrase_id": 9, "cached": True}})
        if request.url.params.get("action") == "login":
            return httpx.Response(200, text="Response: Success\r\nMessage: Authentication accepted\r\n\r\n", headers={"Set-Cookie": "mansession_id=t; path=/"})
        if request.url.params.get("action") == "originate":
            seen.append(("originate", dict(request.url.params)))
            return httpx.Response(200, text="Response: Success\r\nMessage: Originate successfully queued\r\n\r\n")
        return httpx.Response(404)

    monkeypatch.setitem(CHANNELS, "miko_pbx", mp.MikoPbxCallChannel(http_transport=httpx.MockTransport(handler)))
    r = await client.post("/api/v1/notification-deliveries/test", headers=disp["headers"], json={"channel": "miko_pbx", "title": "Проверка обзвона", "message": "Это тестовый звонок"})
    assert r.status_code == 202, r.text
    j = r.json()
    assert j["queued"] == 1 and j["call_status"]["tts_enabled"] is True
    assert seen[0][0] == "tts" and "Это тестовый звонок" in seen[0][1]
    assert seen[1][0] == "originate" and seen[1][1]["channel"] == "Local/79005554433@callback-originate/n"
    log = (await client.get("/api/v1/notification-deliveries?channel=miko_pbx", headers=disp["headers"])).json()
    row = next(x for x in log["items"] if x["id"] == j["delivery_ids"][0])
    assert row["status"] == "queued" and "ответ абонента не подтверждён" in (row["last_message"] or "")

    # Audit records without recipient / message body / secrets
    au = list((await db.execute(select(AuditLog).where(AuditLog.action == "notification.test_send"))).scalars().all())
    assert len(au) == 3  # default (honest failure), email ok, call queued
    assert {a.actor_login for a in au} >= {"demo.dispatcher.964", "demo.supervisor.964"}
    dump = " ".join(str(a.after_data) for a in au)
    for secret in ("ops@example.local", "Проверка SMTP", "ami-secret", "tts-bearer", "79005554433", "DispPass", "SupPass"):
        assert secret not in dump
