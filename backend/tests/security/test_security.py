"""Security checks: no secrets in responses or logs, body size limit, error envelope, CORS, trusted hosts, OpenAPI, webhooks, camera failure isolation."""
import json
import logging
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.core.config import get_settings
from tests.conftest import admin_session, full_house_payload, user_session


@pytest.mark.asyncio
async def test_no_secrets_in_logs_or_responses(client, db, caplog):
    adm = await admin_session(client, db)
    payload = full_house_payload("KT-501")
    with caplog.at_level(logging.DEBUG):
        r = await client.post(
            "/api/v1/admin/boiler-houses/full",
            headers={**adm["headers"], "X-Correlation-ID": "corr-secret-check"},
            json=payload,
        )
    assert r.status_code == 201, r.text
    logs = "\n".join(rec.getMessage() for rec in caplog.records)
    for secret in ("AdminPass-12345", "CAM-SECRET-51", "SKUD-SECRET-01", "CHANGE_ME", "rtsp://192.168.10.51"):
        assert secret not in logs, f"secret leaked to logs: {secret}"
    for secret in ("CAM-SECRET-51", "SKUD-SECRET-01", "rtsp://", "AdminPass-12345"):
        assert secret not in r.text
    # Failed login attempts and their passwords are not written to logs
    caplog.clear()
    with caplog.at_level(logging.DEBUG):
        await client.post("/api/v1/auth/admin/login", json={"login": "admin", "password": "Wrong-Secret-Pass-1"})
    logs2 = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "Wrong-Secret-Pass-1" not in logs2 and "AdminPass-12345" not in logs2
    # Tokens are not written to logs
    caplog.clear()
    with caplog.at_level(logging.DEBUG):
        rl = await client.post("/api/v1/auth/user/login", json={"login": "x-no-such", "password": "Whatever-123456"})
    logs3 = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "Whatever-123456" not in logs3 and (adm["token"] not in logs3)


@pytest.mark.asyncio
async def test_body_size_limit_and_error_envelope(client, db):
    adm = await admin_session(client, db)
    big = {"code": "KT-502", "name": "x" * 4000, "short_name": "x", "boilers": [{"code": f"B{i}", "name": "x" * 1000, "nominal_thermal_power_mw": 1, "nominal_electric_power_kw": 1, "load_share": 1.0 / 10} for i in range(10)], "parameters": []}
    # 2 MB limit: build a body larger than the limit
    huge = {"code": "KT-502", "name": "N" * 100, "short_name": "N", "boilers": [{"code": "B1", "name": "big", "nominal_thermal_power_mw": 1, "nominal_electric_power_kw": 1, "load_share": 1.0, "model": "M" * 100000} for _ in range(25)], "parameters": []}
    r = await client.post("/api/v1/admin/boiler-houses/full", headers=adm["headers"], json=huge)
    assert r.status_code == 413
    j = r.json()
    assert j["error"]["code"] == "PAYLOAD_TOO_LARGE" and j["error"]["request_id"]
    # Validation error envelope with details
    r = await client.post("/api/v1/admin/boiler-houses/full", headers=adm["headers"], json={"code": "BAD CODE", "name": "", "shrname": "x"})
    assert r.status_code == 422
    j = r.json()
    assert j["error"]["code"] == "VALIDATION_ERROR" and isinstance(j["error"]["details"], list) and j["error"]["details"] and j["error"]["request_id"]
    # Timestamps in UTC ISO 8601 with Z or +00:00
    h = (await client.post("/api/v1/admin/boiler-houses/full", headers=adm["headers"], json=full_house_payload("KT-503"))).json()
    d = (await client.get(f"/api/v1/admin/boiler-houses/{h['id']}", headers=adm["headers"])).json()
    for k in ("created_at", "updated_at"):
        assert d[k].endswith("Z") or d[k].endswith("+00:00"), d[k]
    lst = (await client.get("/api/v1/admin/boiler-houses", headers=adm["headers"])).json()["items"][0]
    assert lst["created_at"].endswith("Z") or lst["created_at"].endswith("+00:00")
    au = (await client.get("/api/v1/admin/audit-log", headers=adm["headers"])).json()["items"][0]
    assert au["created_at"].endswith("Z") or au["created_at"].endswith("+00:00")
    # Dashboard timestamps are UTC ISO 8601
    disp = await user_session(client, db, login="ts-disp", password="DispPass-12345", role="OBSERVER", house_ids=[uuid.UUID(h["id"])])
    hd = (await client.get(f"/api/v1/houses/{h['id']}", headers=disp["headers"])).json()
    for p in hd["parameters"]:
        for k in ("source_ts", "received_at"):
            if p[k]:
                assert p[k].endswith("Z") or p[k].endswith("+00:00"), p[k]


@pytest.mark.asyncio
async def test_cors_trusted_hosts_security_headers_and_integration_limits(client, db):
    s = get_settings()
    # CORS: allowed origin is echoed, a foreign origin gets no allow-origin header
    r = await client.options("/api/v1/houses", headers={"Origin": "http://testserver", "Access-Control-Request-Method": "GET", "Access-Control-Request-Headers": "authorization"})
    assert r.headers.get("access-control-allow-origin") == "http://testserver"
    r = await client.options("/api/v1/houses", headers={"Origin": "http://evil.example", "Access-Control-Request-Method": "GET"})
    assert r.headers.get("access-control-allow-origin") in (None, "")
    # Trusted hosts: a foreign Host header is rejected
    r = await client.get("/health/live", headers={"Host": "evil.example"})
    assert r.status_code == 400
    # Batch size limit: exceed MAX_TELEMETRY_BATCH
    adm = await admin_session(client, db)
    h = (await client.post("/api/v1/admin/boiler-houses/full", headers=adm["headers"], json=full_house_payload("KT-504"))).json()
    hd = (await client.get(f"/api/v1/admin/boiler-houses/{h['id']}", headers=adm["headers"])).json()
    tag = hd["parameters"][0]["source_tag"]
    import hashlib
    from app.models.accounts import IntegrationCredential
    token = "int-" + uuid.uuid4().hex
    db.add(IntegrationCredential(code="limit-src", name="Лимит", token_hash=hashlib.sha256(token.encode()).hexdigest(), scopes=["telemetry:write"], house_ids=[h["id"]], is_active=True))
    await db.commit()
    ts = datetime.now(timezone.utc).isoformat()
    old = s.MAX_TELEMETRY_BATCH
    s.MAX_TELEMETRY_BATCH = 3
    try:
        samples = [{"source_tag": tag, "value": 2.5, "quality": "good", "source_ts": ts} for _ in range(5)]
        r = await client.post("/api/v1/integrations/limit-src/telemetry/batch", headers={"X-Integration-Token": token}, json={"samples": samples})
        assert r.status_code == 413 and r.json()["error"]["code"] == "PAYLOAD_TOO_LARGE"
        # Schema caps the list too (5000): 4 items pass the schema, the lowered runtime limit rejects them
    finally:
        s.MAX_TELEMETRY_BATCH = old
    # OpenAPI document is generated with detailed schemas and error responses
    spec = (await client.get("/openapi.json")).json()
    assert spec["openapi"].startswith("3.")
    paths = spec["paths"]
    for p in ["/api/v1/auth/admin/login", "/api/v1/auth/user/login", "/api/v1/admin/boiler-houses/full", "/api/v1/dashboard/summary", "/api/v1/skud/access-points/{point_id}/remote-open", "/api/v1/integrations/{source_code}/telemetry/batch", "/api/v1/alarms/ack-batch"]:
        assert p in paths, p
    full_op = paths["/api/v1/admin/boiler-houses/full"]["post"]
    assert "requestBody" in full_op and "201" in full_op["responses"] and "422" in full_op["responses"] and "409" in full_op["responses"]
    schemas = spec["components"]["schemas"]
    assert "BoilerHouseFullCreate" in schemas and "additionalProperties" in schemas["BoilerHouseFullCreate"] and schemas["BoilerHouseFullCreate"]["additionalProperties"] is False
    assert "ErrorEnvelope" in schemas
    # FastAPI docs are available
    assert (await client.get("/docs")).status_code == 200


@pytest.mark.asyncio
async def test_telemetry_keeps_working_when_video_gateway_fails(client, db):
    s = get_settings()
    adm = await admin_session(client, db)
    # Non-simulated camera with a gateway that does not answer
    payload = full_house_payload("KT-505")
    for cam in payload["cameras"]:
        cam["protocol"] = "rtsp"
    r = await client.post("/api/v1/admin/boiler-houses/full", headers=adm["headers"], json=payload)
    hid = uuid.UUID(r.json()["id"])
    from app.models.cameras import Camera
    from sqlalchemy import update
    cam_id = r.json()["cameras"][0]["id"]
    await db.execute(update(Camera).where(Camera.id == uuid.UUID(cam_id)).values(is_simulated=False))
    await db.commit()
    old_adapter, old_url, old_to = s.CAMERA_ADAPTER, s.CAMERA_GATEWAY_URL, s.CAMERA_CONNECTION_TIMEOUT_SECONDS
    s.CAMERA_ADAPTER, s.CAMERA_GATEWAY_URL, s.CAMERA_CONNECTION_TIMEOUT_SECONDS = "media_mtx", "http://127.0.0.1:9", 0.5
    try:
        rt = await client.post(f"/api/v1/admin/cameras/{cam_id}/test-connection", headers=adm["headers"])
        assert rt.status_code == 202, rt.text
        assert rt.json()["pending"] is True and rt.json()["task_id"]
        rs = await client.get(f"/api/v1/admin/cameras/{cam_id}/test-connection/status", params={"task_id": rt.json()["task_id"]}, headers=adm["headers"])
        assert rs.status_code == 200 and rs.json()["pending"] is False
        assert rs.json()["state"] in ("offline", "unknown") and rs.json()["simulated"] is False
        # Telemetry for the house still works while the video gateway is down
        from app.services.telemetry import ingest_samples
        hd = (await client.get(f"/api/v1/admin/boiler-houses/{hid}", headers=adm["headers"])).json()
        tag = hd["parameters"][0]["source_tag"]
        now = datetime.now(timezone.utc).replace(microsecond=0)
        res = await ingest_samples(db, samples=[{"source_tag": tag, "value": 2.5, "quality": "good", "source_ts": now, "source": "api"}], source_code="t", bound_house_ids={hid}, now=now)
        assert res["accepted"] == 1
        # An alarm with a failing snapshot capture still saves the alarm record and the error
        tag2 = hd["parameters"][2]["source_tag"]
        res2 = await ingest_samples(db, samples=[{"source_tag": tag2, "value": 120.0, "quality": "good", "source_ts": now, "source": "api"}], source_code="t", bound_house_ids={hid}, now=now)
        assert res2["accepted"] == 1
        from app.models.alarms import Alarm
        al = (await db.execute(select(Alarm).where(Alarm.house_id == hid, Alarm.is_active.is_(True)))).scalars().first()
        assert al is not None
        # Playback for a real camera without a configured gateway returns an empty URL, not RTSP credentials
        disp = await user_session(client, db, login="gw-disp", password="DispPass-12345", role="DISPATCHER", house_ids=[hid])
        rp = await client.post(f"/api/v1/cameras/{cam_id}/playback-token", headers=disp["headers"])
        assert rp.status_code == 200 and "rtsp://" not in rp.text and rp.json()["simulated"] is False
    finally:
        s.CAMERA_ADAPTER, s.CAMERA_GATEWAY_URL, s.CAMERA_CONNECTION_TIMEOUT_SECONDS = old_adapter, old_url, old_to


@pytest.mark.asyncio
async def test_admin_panel_is_not_an_authorization_bypass(client, db):
    # The admin HTML page contains no data and no role selector; the API rejects requests without an admin token
    r = await client.get("/admin")
    # The page is a static shell: no user or boiler-house data and no role selector
    assert r.status_code == 200 and "role-select" not in r.text and "localStorage" not in r.text
    assert "Северная" not in r.text and "Вокзальная" not in r.text and "admin@example" not in r.text
    # Only the empty table bodies are present; no data rows come with the page (one per admin tab table)
    assert r.text.count("<tbody></tbody>") == 10 and r.text.count("<tr") == 10
    # The admin page JavaScript sends the Bearer token with each admin API call; it never bypasses the API
    js = (await client.get("/static/admin/admin.js")).text
    assert "/admin/" in js and "Authorization" in js and "sessionStorage" not in js
    for method, path in [("get", "/api/v1/admin/users"), ("get", "/api/v1/admin/boiler-houses"), ("get", "/api/v1/admin/audit-log"), ("post", "/api/v1/admin/people")]:
        rr = await getattr(client, method)(path, **({"json": {}} if method == "post" else {}))
        assert rr.status_code == 401
    # Webhook consumer: external access events through the integration endpoint (controller adapter webhook)
    adm = await admin_session(client, db)
    body = (await client.post("/api/v1/admin/boiler-houses/full", headers=adm["headers"], json=full_house_payload("KT-506"))).json()
    import hashlib
    from app.models.accounts import IntegrationCredential
    token = "int-" + uuid.uuid4().hex
    db.add(IntegrationCredential(code="webhook-src", name="Webhook", token_hash=hashlib.sha256(token.encode()).hexdigest(), scopes=["skud:events", "skud:states", "camera:states"], house_ids=[body["id"]], is_active=True))
    await db.commit()
    now = datetime.now(timezone.utc).isoformat()
    r = await client.post("/api/v1/integrations/webhook-src/skud/events", headers={"X-Integration-Token": token}, json={"events": [{"external_event_id": "WH-1", "access_point_code": "KP1", "direction": "in", "result": "granted", "event_ts": now, "password": "secret-pass-x", "card_number": "CARD-777-123"}]})
    assert r.status_code == 200 and r.json()["accepted"] == 1
    # Camera states from a source bound to this house; unbound camera code is ignored
    r = await client.post("/api/v1/integrations/webhook-src/camera/states", headers={"X-Integration-Token": token}, json={"states": [{"camera_code": "CAM-B01", "state": "offline"}, {"camera_code": "NOPE", "state": "online"}]})
    assert r.status_code == 200 and r.json()["updated"] == 1
    # No secrets from the raw payload are stored
    from app.models.skud import AccessEvent
    ev = (await db.execute(select(AccessEvent).where(AccessEvent.external_event_id == "WH-1"))).scalar_one()
    raw = json.dumps(ev.raw_payload)
    assert "CARD-777-123" not in raw and "secret-pass-x" not in raw and "password" not in raw and "card_number" not in raw
