"""Source monitoring (PLC): heartbeat, counters, "no data from PLC" alert, notifications and access."""
import hashlib
import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select

from app.core.config import get_settings
from app.models.accounts import AuditLog, IntegrationCredential
from app.models.alarms import OperationalEvent
from app.models.integrations import OutboxEvent
from app.models.notifications import NotificationDelivery, NotificationRule
from app.models.telemetry import HouseParameter
from app.services import notifications as notif
from app.services import quiet_hours as qh
from app.services.source_monitoring import check_sources
from app.workers.outbox_publisher import run_background_once
from tests.conftest import admin_session, full_house_payload, user_session


async def _house(client, adm, code):
    r = await client.post("/api/v1/admin/boiler-houses/full", headers=adm["headers"], json=full_house_payload(code))
    assert r.status_code == 201, r.text
    return r.json()


async def _source(db, code, *, house_ids, scopes=("telemetry:write",), is_active=True, monitor_enabled=True, timeout=None, created_at=None):
    token = "int-" + uuid.uuid4().hex
    cred = IntegrationCredential(
        code=code, name=f"ПЛК {code}", token_hash=hashlib.sha256(token.encode()).hexdigest(),
        scopes=list(scopes), house_ids=[str(h) for h in house_ids], is_active=is_active,
        monitor_enabled=monitor_enabled, no_data_timeout_seconds=timeout,
    )
    if created_at is not None:
        cred.created_at = created_at
    db.add(cred)
    await db.commit()
    return cred, {"X-Integration-Token": token}


async def _reload(db, cred):
    cid = cred.id
    db.expire(cred)
    return await db.get(IntegrationCredential, cid)


async def _tag(db, hid, code="gas_pressure"):
    return (await db.execute(select(HouseParameter.source_tag).where(HouseParameter.house_id == hid, HouseParameter.code == code))).scalar_one()


@pytest.mark.asyncio
async def test_heartbeat_and_telemetry_counters_without_secrets(client, db):
    adm = await admin_session(client, db)
    H = adm["headers"]
    body = await _house(client, adm, "KT-951")
    hid = uuid.UUID(body["id"])
    tag = await _tag(db, hid)
    cred, src = await _source(db, "plc-951", house_ids=[hid], created_at=datetime.now(timezone.utc))
    secret_hash = cred.token_hash
    token = src["X-Integration-Token"]

    # Status of a fresh active telemetry source: monitored, no data yet, zero counters, no token hash in the response.
    r = await client.get("/api/v1/admin/integration-sources", headers=H)
    assert r.status_code == 200, r.text
    assert token not in r.text and secret_hash not in r.text
    item = next(x for x in r.json()["items"] if x["code"] == "plc-951")
    assert item["status"] == "ok" and item["monitored"] is True and item["timeout_seconds"] == 300
    assert item["counters"] == {"requests": 0, "success": 0, "errors": 0, "auth_failures": 0, "heartbeats": 0, "telemetry_batches": 0, "samples_accepted": 0, "samples_rejected": 0}
    assert item["last_telemetry_at"] is None and item["last_heartbeat_at"] is None

    # Heartbeat: valid active key is enough (no special scope), confirms liveness only, never sets telemetry freshness.
    hb = await client.post("/api/v1/integrations/plc-951/heartbeat", headers=src)
    assert hb.status_code == 200, hb.text
    assert hb.json()["ok"] is True and hb.json()["source_code"] == "plc-951" and hb.json()["alert_state"] == "ok"
    assert token not in hb.text and secret_hash not in hb.text and "token" not in hb.text.lower()
    c = await _reload(db, cred)
    assert c.heartbeat_count == 1 and c.request_count == 1 and c.success_count == 1
    assert c.last_heartbeat_at is not None and c.last_telemetry_at is None

    # Invalid token: 401, auth failure is counted and audited without the presented token.
    bad = "int-wrong-" + uuid.uuid4().hex
    rbad = await client.post("/api/v1/integrations/plc-951/heartbeat", headers={"X-Integration-Token": bad})
    assert rbad.status_code == 401 and bad not in rbad.text
    c = await _reload(db, cred)
    assert c.auth_failure_count == 1 and c.error_count == 1 and c.last_error_code == "INVALID_CREDENTIALS"
    assert c.last_used_at is not None
    au = list((await db.execute(select(AuditLog).where(AuditLog.action == "integration.auth_failed"))).scalars().all())
    assert au and all(bad not in str(a.after_data) and token not in str(a.after_data) and secret_hash not in str(a.after_data) for a in au)

    # Telemetry batch with one accepted and one rejected sample: counters and last telemetry time.
    now = datetime.now(timezone.utc).isoformat()
    payload = {"samples": [
        {"source_tag": tag, "value": 2.5, "quality": "good", "source_ts": now},
        {"source_tag": "NO.SUCH.TAG", "value": 1.0, "quality": "good", "source_ts": now},
    ]}
    tb = await client.post("/api/v1/integrations/plc-951/telemetry/batch", headers={**src, "Idempotency-Key": "plc-951-batch-1"}, json=payload)
    assert tb.status_code == 200, tb.text
    j = tb.json()
    assert j["accepted"] == 1 and j["rejected"] == 1
    c = await _reload(db, cred)
    assert c.request_count == 2 and c.success_count == 2 and c.telemetry_batches == 1
    assert c.samples_accepted == 1 and c.samples_rejected == 1
    assert c.last_telemetry_at is not None
    assert c.last_error_code == "SOURCE_TAG_NOT_FOUND" and "NO.SUCH.TAG" not in (c.last_error_message or "")
    last_tel = c.last_telemetry_at

    # Idempotent replay: no new samples/batches/success counted (the request itself is counted).
    rep = await client.post("/api/v1/integrations/plc-951/telemetry/batch", headers={**src, "Idempotency-Key": "plc-951-batch-1"}, json=payload)
    assert rep.status_code == 200 and rep.json().get("replayed") is True
    c = await _reload(db, cred)
    assert c.request_count == 3 and c.success_count == 2 and c.telemetry_batches == 1
    assert c.samples_accepted == 1 and c.samples_rejected == 1 and c.last_telemetry_at == last_tel

    # Validation error after authentication: 422, counted as an error with a safe message (no exception details with body).
    rv = await client.post("/api/v1/integrations/plc-951/telemetry/batch", headers=src, content=b"{not json")
    assert rv.status_code == 422
    c = await _reload(db, cred)
    assert c.error_count == 2 and c.last_error_code == "VALIDATION_ERROR"
    assert token not in (c.last_error_message or "") and secret_hash not in (c.last_error_message or "")

    # Batch size limit after authentication: 413 and an error counter.
    s = get_settings()
    old_max = s.MAX_TELEMETRY_BATCH
    s.MAX_TELEMETRY_BATCH = 1
    try:
        rt = await client.post("/api/v1/integrations/plc-951/telemetry/batch", headers=src, json={"samples": payload["samples"]})
        assert rt.status_code == 413
    finally:
        s.MAX_TELEMETRY_BATCH = old_max
    c = await _reload(db, cred)
    assert c.error_count == 3 and c.last_error_code == "PAYLOAD_TOO_LARGE"

    # Missing scope: 403, counted and audited with reason=missing_scope.
    cred2, src2 = await _source(db, "skud-only-951", house_ids=[hid], scopes=("skud:events",))
    rs = await client.post("/api/v1/integrations/skud-only-951/telemetry/batch", headers=src2, json={"samples": []})
    assert rs.status_code == 403 and rs.json()["error"]["code"] == "SCOPE_FORBIDDEN"
    c2 = await _reload(db, cred2)
    assert c2.request_count == 1 and c2.error_count == 1 and c2.auth_failure_count == 0 and c2.last_error_code == "SCOPE_FORBIDDEN"
    # Heartbeat of a non-telemetry source requires no extra scope and does not make it monitored as telemetry.
    hb2 = await client.post("/api/v1/integrations/skud-only-951/heartbeat", headers=src2)
    assert hb2.status_code == 200
    c2 = await _reload(db, cred2)
    assert c2.heartbeat_count == 1 and c2.request_count == 2 and c2.success_count == 1

    # Admin page exposes the sources tab and loader; the admin API requires an admin token.
    page = (await client.get("/admin")).text
    assert "tab-sources" in page and "src-table" in page
    js = (await client.get("/static/admin/admin.js")).text
    assert "loadSources" in js and "/admin/integration-sources" in js
    assert (await client.get("/api/v1/admin/integration-sources")).status_code == 401
    disp = await user_session(client, db, login="src-disp-951", password="DispPass-12345", role="DISPATCHER", house_ids=[hid])
    assert (await client.get("/api/v1/admin/integration-sources", headers=disp["headers"])).status_code == 403


@pytest.mark.asyncio
async def test_no_data_alert_lifecycle_notifications_and_recovery(client, db):
    adm = await admin_session(client, db)
    H = adm["headers"]
    h1 = await _house(client, adm, "KT-952")
    h2 = await _house(client, adm, "KT-953")
    hid1, hid2 = uuid.UUID(h1["id"]), uuid.UUID(h2["id"])
    await notif.ensure_default_rules(db)
    rule = (await db.execute(select(NotificationRule).where(NotificationRule.code == "source"))).scalar_one()
    assert rule.event_type == "source" and rule.enabled is True and rule.throttle_seconds == 0 and rule.channels == ["email"]

    old = datetime.now(timezone.utc) - timedelta(seconds=900)
    cred, src = await _source(db, "plc-952", house_ids=[hid1, hid2], created_at=old)
    token = src["X-Integration-Token"]
    secret_hash = cred.token_hash

    # Live status already reports overdue before the background pass raises the alert.
    r = await client.get("/api/v1/admin/integration-sources", headers=H)
    assert r.status_code == 200
    item = next(x for x in r.json()["items"] if x["code"] == "plc-952")
    assert item["status"] == "no_data" and item["alert_state"] == "ok" and r.json()["no_data_count"] == 1

    # Background pass raises the alert once: state, events per bound house, outbox notification, audit, delivery.
    res = await run_background_once(db, use_hub=False, heavy=False, healthchecks=False)
    assert res["source_monitoring"]["raised"] == 1
    c = await _reload(db, cred)
    assert c.alert_state == "no_data" and c.alert_raised_at is not None and c.alert_resolved_at is None
    evs = list((await db.execute(select(OperationalEvent).where(OperationalEvent.kind == "source_no_data"))).scalars().all())
    assert sorted(str(e.house_id) for e in evs) == sorted([str(hid1), str(hid2)])
    assert all("Нет данных с ПЛК" in e.title for e in evs)
    outbox = list((await db.execute(select(OutboxEvent).where(OutboxEvent.event_type == "notification.requested"))).scalars().all())
    assert len(outbox) == 1 and outbox[0].payload["event_type"] == "source" and outbox[0].payload["source_code"] == "plc-952"
    deliveries = list((await db.execute(select(NotificationDelivery).where(NotificationDelivery.rule_id == rule.id))).scalars().all())
    assert len(deliveries) == 1 and deliveries[0].channel == "email" and deliveries[0].recipient == "dispatcher@example.local"
    assert "Нет данных с ПЛК" in deliveries[0].subject
    audits = list((await db.execute(select(AuditLog).where(AuditLog.action == "source.no_data"))).scalars().all())
    assert len(audits) == 1 and audits[0].actor_login == "system" and audits[0].after_data["source_code"] == "plc-952"
    assert sorted(x["code"] for x in audits[0].after_data["houses"]) == ["KT-952", "KT-953"]
    # No secrets in events, outbox payloads, deliveries or audit records.
    dump = " ".join([str([e.message for e in evs]), str([o.payload for o in outbox]), str([(d.subject, d.body) for d in deliveries]), str([(a.before_data, a.after_data) for a in audits])])
    assert token not in dump and secret_hash not in dump and "int-" not in dump

    # Repeated background pass: deduplication (no second alert/event/notification/audit).
    res2 = await run_background_once(db, use_hub=False, heavy=False, healthchecks=False)
    assert res2["source_monitoring"]["raised"] == 0 and res2["source_monitoring"]["active"] == 1
    assert int((await db.execute(select(func.count()).select_from(OperationalEvent).where(OperationalEvent.kind == "source_no_data"))).scalar_one()) == 2
    assert int((await db.execute(select(func.count()).select_from(OutboxEvent).where(OutboxEvent.event_type == "notification.requested"))).scalar_one()) == 1
    assert int((await db.execute(select(func.count()).select_from(AuditLog).where(AuditLog.action == "source.no_data"))).scalar_one()) == 1
    assert int((await db.execute(select(func.count()).select_from(NotificationDelivery).where(NotificationDelivery.rule_id == rule.id))).scalar_one()) == 1

    # Heartbeat confirms liveness but never hides missing telemetry and never resolves the alert.
    hb = await client.post("/api/v1/integrations/plc-952/heartbeat", headers=src)
    assert hb.status_code == 200 and hb.json()["alert_state"] == "no_data"
    r2 = await check_sources(db)
    assert r2["raised"] == 0 and r2["resolved"] == 0 and r2["active"] == 1
    c = await _reload(db, cred)
    assert c.alert_state == "no_data" and c.heartbeat_count == 1 and c.last_telemetry_at is None

    # Accepted telemetry resolves the alert automatically in the ingest request itself.
    tag = await _tag(db, hid1)
    now = datetime.now(timezone.utc).isoformat()
    tb = await client.post("/api/v1/integrations/plc-952/telemetry/batch", headers=src, json={"samples": [{"source_tag": tag, "value": 2.5, "quality": "good", "source_ts": now}]})
    assert tb.status_code == 200 and tb.json()["accepted"] == 1
    c = await _reload(db, cred)
    assert c.alert_state == "ok" and c.alert_resolved_at is not None and c.last_telemetry_at is not None
    res_audit = list((await db.execute(select(AuditLog).where(AuditLog.action == "source.no_data_resolved"))).scalars().all())
    assert len(res_audit) == 1 and res_audit[0].after_data["reason"] == "telemetry_resumed"
    assert token not in str(res_audit[0].after_data) and secret_hash not in str(res_audit[0].after_data)
    r3 = await check_sources(db)
    assert r3["raised"] == 0 and r3["resolved"] == 0 and r3["active"] == 0

    # Admin API: monitor switch resolves the alert; invalid payloads are rejected; changes are audited.
    old2 = datetime.now(timezone.utc) - timedelta(seconds=900)
    cred_b, src_b = await _source(db, "plc-953", house_ids=[hid2], created_at=old2)
    rb = await run_background_once(db, use_hub=False, heavy=False, healthchecks=False)
    assert rb["source_monitoring"]["raised"] == 1
    pat = await client.patch(f"/api/v1/admin/integration-sources/{cred_b.id}", headers=H, json={"monitor_enabled": False})
    assert pat.status_code == 200, pat.text
    pj = pat.json()
    assert pj["monitor_enabled"] is False and pj["alert_state"] == "ok" and pj["status"] == "unmonitored"
    cb = await _reload(db, cred_b)
    assert cb.alert_state == "ok" and cb.alert_resolved_at is not None
    upd = list((await db.execute(select(AuditLog).where(AuditLog.action == "integration.update", AuditLog.entity_id == str(cred_b.id)))).scalars().all())
    assert len(upd) == 1 and upd[0].actor_login == "admin"
    assert src_b["X-Integration-Token"] not in str(upd[0].after_data) and cb.token_hash not in str(upd[0].after_data)
    # With monitoring off no alert is raised by the next pass; turning it on with a long timeout keeps status ok.
    rb2 = await run_background_once(db, use_hub=False, heavy=False, healthchecks=False)
    assert rb2["source_monitoring"]["raised"] == 0
    pat2 = await client.patch(f"/api/v1/admin/integration-sources/{cred_b.id}", headers=H, json={"monitor_enabled": True, "no_data_timeout_seconds": 3600})
    # 900 s without data is below the new 3600 s threshold, so the source is monitored and healthy again.
    assert pat2.status_code == 200 and pat2.json()["status"] == "ok" and pat2.json()["timeout_seconds"] == 3600
    pat3 = await client.patch(f"/api/v1/admin/integration-sources/{cred_b.id}", headers=H, json={"no_data_timeout_seconds": 999999})
    assert pat3.status_code == 422
    assert (await client.patch(f"/api/v1/admin/integration-sources/{cred_b.id}", headers=H, json={"unknown": 1})).status_code == 422
    assert (await client.patch(f"/api/v1/admin/integration-sources/{uuid.uuid4()}", headers=H, json={"monitor_enabled": False})).status_code == 404
    assert (await client.get(f"/api/v1/admin/integration-sources/{cred.id}", headers=H)).status_code == 200


@pytest.mark.asyncio
async def test_source_status_access_scope_and_quiet_hours(client, db, monkeypatch):
    adm = await admin_session(client, db)
    H = adm["headers"]
    h1 = await _house(client, adm, "KT-954")
    h2 = await _house(client, adm, "KT-955")
    hid1, hid2 = uuid.UUID(h1["id"]), uuid.UUID(h2["id"])
    await notif.ensure_default_rules(db)
    old = datetime.now(timezone.utc) - timedelta(seconds=900)
    cred1, src1 = await _source(db, "plc-954", house_ids=[hid1], created_at=old)
    cred2, src2 = await _source(db, "plc-955", house_ids=[hid2], created_at=old)
    cred_off, _ = await _source(db, "plc-954-off", house_ids=[hid1], created_at=old, is_active=False)
    # Both active overdue sources raise their own alert even inside the 60 s warn throttle window.
    first = await check_sources(db)
    assert first["raised"] == 2 and first["active"] == 2
    from app.workers.outbox_publisher import publish_outbox

    await publish_outbox(db, use_hub=False)
    deliveries = list((await db.execute(select(NotificationDelivery).where(NotificationDelivery.channel == "email"))).scalars().all())
    source_rule = (await db.execute(select(NotificationRule).where(NotificationRule.code == "source"))).scalar_one()
    source_deliveries = [d for d in deliveries if d.rule_id == source_rule.id]
    assert len(source_deliveries) == 2 and {d.house_id for d in source_deliveries} == {hid1, hid2}

    # Quiet hours: source alerts are delivered immediately (not deferred), warn stays deferred.
    s = get_settings()
    monkeypatch.setattr(s, "NOTIFY_QUIET_HOURS_ENABLED", True)
    monkeypatch.setattr(s, "NOTIFY_QUIET_START", "23:00")
    monkeypatch.setattr(s, "NOTIFY_QUIET_END", "07:00")
    monkeypatch.setattr(s, "SHIFT_TIMEZONE", "Asia/Yekaterinburg")
    night = datetime(2026, 3, 1, 18, 30, tzinfo=timezone.utc)  # 23:30 local
    pub = qh.quiet_hours_public_status(night, s)
    assert pub["deferred_event_types"] == ["warn", "skud", "energy"]
    assert "source" in pub["always_delivered"] and "alarm" in pub["always_delivered"]
    warn_rule = (await db.execute(select(NotificationRule).where(NotificationRule.code == "warn"))).scalar_one()
    d_src = await notif.create_delivery(db, rule=source_rule, house_id=hid1, channel="email", recipient="dispatcher@example.local", subject="Нет данных с ПЛК", body="Проверка")
    d_warn = await notif.create_delivery(db, rule=warn_rule, house_id=hid1, channel="email", recipient="dispatcher@example.local", subject="Предупреждение", body="Проверка")
    await db.commit()
    assert await notif.apply_quiet_hours(db, d_src, now=night) is False
    assert await notif.apply_quiet_hours(db, d_warn, now=night) is True
    assert d_src.status == "pending" and d_warn.status == "quiet_hours"
    await db.commit()

    # User endpoint: only active sources of accessible houses, no internal diagnostics/counters/secrets.
    disp = await user_session(client, db, login="src-disp-954", password="DispPass-12345", role="DISPATCHER", house_ids=[hid1])
    ru = await client.get("/api/v1/integration-sources", headers=disp["headers"])
    assert ru.status_code == 200, ru.text
    uj = ru.json()
    assert [x["code"] for x in uj["items"]] == ["plc-954"]
    it = uj["items"][0]
    assert it["status"] == "no_data" and it["alert_state"] == "no_data" and [h["id"] for h in it["bound_houses"]] == [str(hid1)]
    for forbidden in ("counters", "last_error_message", "last_error_code", "scopes", "house_ids", "token_hash", "is_active"):
        assert forbidden not in it
    assert src1["X-Integration-Token"] not in ru.text and cred1.token_hash not in ru.text and cred2.token_hash not in ru.text
    assert "plc-955" not in ru.text and "plc-954-off" not in ru.text and "KT-955" not in ru.text and "KT-954" in ru.text
    assert (await client.get("/api/v1/integration-sources")).status_code == 401
    assert (await client.get("/api/v1/integration-sources", headers=H)).status_code == 403
    assert (await client.get("/api/v1/admin/integration-sources", headers=disp["headers"])).status_code == 403
    # Admin sees all sources including the disabled one; disabled sources are not monitored and have no alert.
    ra = await client.get("/api/v1/admin/integration-sources", headers=H)
    assert ra.status_code == 200
    codes = {x["code"]: x for x in ra.json()["items"]}
    assert {"plc-954", "plc-955", "plc-954-off"} <= set(codes)
    assert codes["plc-954-off"]["status"] == "disabled" and codes["plc-954-off"]["monitored"] is False
    assert codes["plc-955"]["status"] == "no_data" and codes["plc-955"]["alert_state"] == "no_data"
    assert src2["X-Integration-Token"] not in ra.text and cred2.token_hash not in ra.text
    # Alert state survives admin list/get without secrets.
    j1 = json.dumps(codes, ensure_ascii=False)
    assert cred_off.token_hash not in j1
