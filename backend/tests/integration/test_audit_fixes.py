"""Audit fixes: SKUD/energy notifications, camera healthcheck with backoff, admin test-connection background tasks,
playback token + simulated stream, integration idempotency, PDF auth, integration state audit, security headers, demo env."""
import asyncio
import hashlib
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select

from app.core.config import get_settings
from app.models.accounts import AuditLog, IntegrationCredential
from app.models.cameras import Camera, CameraEvent
from app.models.notifications import NotificationDelivery, NotificationRule
from app.models.skud import AccessController, AccessEvent, AccessPoint
from app.models.telemetry import HouseParameter
from tests.conftest import admin_session, full_house_payload, user_session


async def _house(client, db, code="KT-601"):
    adm = await admin_session(client, db)
    r = await client.post("/api/v1/admin/boiler-houses/full", headers=adm["headers"], json=full_house_payload(code))
    assert r.status_code == 201, r.text
    return adm, r.json()


async def _source(db, code, house_ids, scopes):
    token = "int-" + uuid.uuid4().hex
    db.add(IntegrationCredential(code=code, name="Тестовый источник", token_hash=hashlib.sha256(token.encode()).hexdigest(), scopes=scopes, house_ids=house_ids, is_active=True))
    await db.commit()
    return {"X-Integration-Token": token}


@pytest.mark.asyncio
async def test_skud_denied_and_anomaly_create_throttled_notifications(client, db):
    from app.services.notifications import ensure_default_rules
    from app.workers.outbox_publisher import run_background_once

    adm, body = await _house(client, db, "KT-601")
    hid = uuid.UUID(body["id"])
    await ensure_default_rules(db)
    src = await _source(db, "skud-notify-src", [str(hid)], ["skud:events"])
    now = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    # Denied pass -> notification.requested(skud)
    r = await client.post("/api/v1/integrations/skud-notify-src/skud/events", headers=src, json={"events": [
        {"external_event_id": "N-DENY-1", "access_point_code": "KP1", "direction": "in", "result": "denied", "cause": "нет разрешения", "event_ts": now},
        {"external_event_id": "N-ANOM-1", "access_point_code": "KP2", "direction": "out", "result": "granted", "event_ts": now},
    ]})
    assert r.status_code == 200 and r.json()["accepted"] == 2, r.text
    await run_background_once(db, use_hub=False, heavy=False, healthchecks=False)
    rule = (await db.execute(select(NotificationRule).where(NotificationRule.code == "skud"))).scalar_one()

    def _skud_rows(rows):
        return [r for r in rows if r.rule_id == rule.id]

    rows = list((await db.execute(select(NotificationDelivery).where(NotificationDelivery.house_id == hid).order_by(NotificationDelivery.created_at))).scalars().all())
    srows = _skud_rows(rows)
    # Rule "skud" has a 30 s throttle: two events within the window produce one delivery only
    assert len(srows) == 1, [(r.subject, r.recipient, r.rule_id) for r in rows]
    d = srows[0]
    assert d.channel == "email" and d.recipient == "security@example.local"
    assert "СКУД" in (d.subject + d.body) and "Отказ в доступе" in d.body
    assert d.rule_id == rule.id
    # Anomaly (known person exits without an open visit) -> notification; throttle disabled by admin -> delivered now
    from tests.integration.test_skud import _person
    pid, card, _card_obj = await _person(client, db, "Ночной Сторож", "88877")
    rule.throttle_seconds = 0
    await db.commit()
    later_ts = (datetime.now(timezone.utc) + timedelta(seconds=61)).replace(microsecond=0).isoformat()
    r = await client.post("/api/v1/integrations/skud-notify-src/skud/events", headers=src, json={"events": [
        {"external_event_id": "N-ANOM-2", "access_point_code": "BOILER", "direction": "out", "result": "granted", "card_number": card, "person_id": pid, "event_ts": later_ts},
    ]})
    assert r.status_code == 200 and r.json()["accepted"] == 1 and r.json()["anomalies"] == 1, r.text
    await run_background_once(db, use_hub=False, heavy=False, healthchecks=False)
    rows2 = list((await db.execute(select(NotificationDelivery).where(NotificationDelivery.house_id == hid).order_by(NotificationDelivery.created_at))).scalars().all())
    s2 = _skud_rows(rows2)
    assert len(s2) == 2 and "Аномалия СКУД" in s2[1].body
    # Granted pass without anomaly does not create a notification
    r = await client.post("/api/v1/integrations/skud-notify-src/skud/events", headers=src, json={"events": [{"external_event_id": "N-OK-1", "access_point_code": "KP1", "direction": "in", "result": "granted", "event_ts": now}]})
    assert r.status_code == 200
    await run_background_once(db, use_hub=False, heavy=False, healthchecks=False)
    rows3 = list((await db.execute(select(NotificationDelivery).where(NotificationDelivery.house_id == hid))).scalars().all())
    assert len(_skud_rows(rows3)) == 2


@pytest.mark.asyncio
async def test_energy_below_efficiency_creates_notification(client, db):
    from app.services.notifications import ensure_default_rules
    from app.services.telemetry import ingest_samples
    from app.workers.outbox_publisher import run_background_once

    adm, body = await _house(client, db, "KT-602")
    hid = uuid.UUID(body["id"])
    await ensure_default_rules(db)
    # Make the house unambiguously inefficient: high flue temperature and very low draft
    params = list((await db.execute(select(HouseParameter).where(HouseParameter.house_id == hid))).scalars().all())
    tags = {p.code: p.source_tag for p in params}
    now = datetime.now(timezone.utc).replace(microsecond=0)
    # Ingested as the simulator source: the simulator never mixes into parameters created in "real" mode, so the
    # sample stays "текущим" value between the background passes regardless of external processes/schedulers.
    await ingest_samples(db, samples=[
        {"source_tag": tags["flue_temp"], "value": 212.0, "quality": "good", "source_ts": now, "source": "simulator"},
        {"source_tag": tags["draft"], "value": -2.0, "quality": "good", "source_ts": now, "source": "simulator"},
    ], source_code="t", bound_house_ids={hid}, now=now)
    await db.commit()
    from app.services.energy import build_energy_aggregates
    from app.services.energy import energy_data_for_house
    from app.models.assets import BoilerHouse

    house = await db.get(BoilerHouse, hid)
    data = await energy_data_for_house(db, house, now=now)
    assert data["efficiency_pct"] < 80.0 and data["thermal_power_gcalh"] > 0
    energy_rule = (await db.execute(select(NotificationRule).where(NotificationRule.code == "energy"))).scalar_one()
    energy_rule.throttle_seconds = 300
    await db.commit()

    def _energy_rows(rows):
        return [r for r in rows if r.rule_id == energy_rule.id]

    created = await build_energy_aggregates(db, now=now + timedelta(minutes=20))
    assert created >= 1
    await run_background_once(db, use_hub=False, heavy=False, healthchecks=False)
    rows = list((await db.execute(select(NotificationDelivery).where(NotificationDelivery.house_id == hid))).scalars().all())
    erows = _energy_rows(rows)
    assert len(erows) == 1, [(r.subject, r.recipient, r.rule_id, r.status, r.last_error) for r in rows]
    d = erows[0]
    assert d.recipient == "energy@example.local" and "Энергоэффективность" in d.subject and "КПД" in d.body
    # Second pass within the 300 s throttle window does not duplicate the delivery
    await build_energy_aggregates(db, now=now + timedelta(minutes=25))
    await run_background_once(db, use_hub=False, heavy=False, healthchecks=False)
    rows2 = list((await db.execute(select(NotificationDelivery).where(NotificationDelivery.house_id == hid))).scalars().all())
    assert len(_energy_rows(rows2)) == 1


@pytest.mark.asyncio
async def test_camera_healthcheck_background_timeout_and_exponential_backoff(client, db, monkeypatch):
    from app.integrations.cameras.base import CameraAdapter, CameraProbeResult
    from app.services.camera_health import run_camera_healthchecks, probe_camera

    adm, body = await _house(client, db, "KT-603")
    hid = uuid.UUID(body["id"])
    s = get_settings()
    old_interval, old_timeout = s.CAMERA_HEALTHCHECK_INTERVAL_SECONDS, s.CAMERA_CONNECTION_TIMEOUT_SECONDS
    s.CAMERA_HEALTHCHECK_INTERVAL_SECONDS, s.CAMERA_CONNECTION_TIMEOUT_SECONDS = 30, 0.2
    try:
        cams = list((await db.execute(select(Camera).where(Camera.house_id == hid).order_by(Camera.code))).scalars().all())
        # 1. Hard timeout: an adapter that hangs forever is reported as unknown after the timeout
        class HangAdapter(CameraAdapter):
            name = "hang"

            async def probe(self, connection):
                await asyncio.sleep(10)
                return CameraProbeResult(state="online", message="never", simulated=False)

            async def playback(self, connection, *, ttl_seconds, token="", camera_id=""):
                raise RuntimeError

            async def snapshot(self, connection, *, timeout):
                return None

        import app.services.camera_health as ch
        monkeypatch.setattr(ch, "adapter_for_camera", lambda cam: HangAdapter())
        t0 = datetime.now(timezone.utc).replace(microsecond=0)
        cam0 = cams[0]
        cam0_id = cam0.id
        cam0.next_health_check_at = None
        await db.commit()
        started = asyncio.get_event_loop().time()
        out = await probe_camera(cam0, timeout=0.1)
        assert asyncio.get_event_loop().time() - started < 1.5
        assert out.state == "unknown" and out.timed_out is True and "Таймаут" in out.message
        # 2. Healthcheck loop with backoff: failing camera increases delay 30 -> 60 -> 120, success resets
        monkeypatch.setattr(ch, "adapter_for_camera", lambda cam: HangAdapter())

        class FailingAdapter(HangAdapter):
            async def probe(self, connection):
                return CameraProbeResult(state="offline", message="нет связи с видеошлюзом", simulated=False)

        monkeypatch.setattr(ch, "adapter_for_camera", lambda cam: FailingAdapter())
        for c in cams:
            c.next_health_check_at = None
            c.health_failures = 0
            c.state = "unknown"
        await db.commit()
        async def _reload(cam_id):
            return (await db.execute(select(Camera).where(Camera.id == cam_id).execution_options(populate_existing=True))).scalar_one()

        res = await run_camera_healthchecks(db, now=t0)
        assert res["cameras_checked"] == len(cams) and res["cameras_failed"] == len(cams)
        c0 = await _reload(cam0_id)
        assert c0.state == "offline" and c0.health_failures == 1
        nxt = c0.next_health_check_at.replace(tzinfo=timezone.utc)
        assert (nxt - t0).total_seconds() == 30, (nxt, t0)  # interval * 2^(1-1)
        assert c0.last_health_check_at is not None and c0.last_check_error
        # Not due yet: nothing checked
        res2 = await run_camera_healthchecks(db, now=t0 + timedelta(seconds=10))
        assert res2["cameras_checked"] == 0
        # Due: second failure -> 60 s backoff
        t1 = t0 + timedelta(seconds=30)
        res3 = await run_camera_healthchecks(db, now=t1)
        assert res3["cameras_checked"] == len(cams)
        c0 = await _reload(cam0_id)
        assert c0.health_failures == 2
        assert (c0.next_health_check_at.replace(tzinfo=timezone.utc) - t1).total_seconds() == 60, c0.next_health_check_at  # 30 * 2^1
        # Third failure -> 120 s
        t2 = t1 + timedelta(seconds=60)
        await run_camera_healthchecks(db, now=t2)
        c0 = await _reload(cam0_id)
        assert c0.health_failures == 3
        assert (c0.next_health_check_at.replace(tzinfo=timezone.utc) - t2).total_seconds() == 120  # 30 * 2^2
        # Healthcheck changes are audited (camera.healthcheck)
        au = list((await db.execute(select(AuditLog).where(AuditLog.action == "camera.healthcheck"))).scalars().all())
        assert len(au) >= 1 and all(a.actor_login == "system" and a.after_data["state"] == "offline" for a in au)
        # Recovery: simulator-like online probe resets failures and the next check is the base interval
        class OkAdapter(HangAdapter):
            async def probe(self, connection):
                return CameraProbeResult(state="online", message="ok", simulated=True)

        monkeypatch.setattr(ch, "adapter_for_camera", lambda cam: OkAdapter())
        t3 = t2 + timedelta(seconds=120)
        await run_camera_healthchecks(db, now=t3)
        c0 = await _reload(cam0_id)
        assert c0.state == "online" and c0.health_failures == 0 and c0.last_check_error is None
        assert (c0.next_health_check_at.replace(tzinfo=timezone.utc) - t3).total_seconds() == 30
        # run_background_once includes the healthcheck pass: after the interval the cameras are due again
        from app.workers.outbox_publisher import run_background_once
        later = t3 + timedelta(seconds=31)
        summary = await run_background_once(db, use_hub=False, heavy=False)
        # healthchecks use utcnow(); make all cameras due by moving their next check into the past
        for c in cams:
            row = await _reload(c.id)
            row.next_health_check_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        await db.commit()
        summary = await run_background_once(db, use_hub=False, heavy=False)
        assert "cameras_checked" in summary and "cameras_failed" in summary and summary["cameras_checked"] == len(cams)
    finally:
        s.CAMERA_HEALTHCHECK_INTERVAL_SECONDS, s.CAMERA_CONNECTION_TIMEOUT_SECONDS = old_interval, old_timeout


@pytest.mark.asyncio
async def test_admin_connection_tests_are_background_with_timeout(client, db, monkeypatch):
    import app.services.camera_health as ch
    from app.integrations.cameras.base import CameraAdapter, CameraProbeResult
    from app.integrations.skud.factory import adapter_for_controller
    from app.integrations.skud.simulator import SimulatorAccessControlAdapter

    adm, body = await _house(client, db, "KT-604")
    hid = uuid.UUID(body["id"])
    cams = list((await db.execute(select(Camera).where(Camera.house_id == hid).order_by(Camera.code))).scalars().all())
    ctrl = (await db.execute(select(AccessController).where(AccessController.house_id == hid))).scalar_one()
    cam_id, ctrl_id = cams[0].id, ctrl.id

    class SlowAdapter(CameraAdapter):
        name = "slow"

        async def probe(self, connection):
            await asyncio.sleep(10)
            return CameraProbeResult(state="online", message="never", simulated=False)

        async def playback(self, connection, *, ttl_seconds, token="", camera_id=""):
            raise RuntimeError

        async def snapshot(self, connection, *, timeout):
            return None

    monkeypatch.setattr(ch, "adapter_for_camera", lambda cam: SlowAdapter())
    s = get_settings()
    old_to, old_skud_to = s.CAMERA_CONNECTION_TIMEOUT_SECONDS, s.SKUD_COMMAND_TIMEOUT_SECONDS
    s.CAMERA_CONNECTION_TIMEOUT_SECONDS, s.SKUD_COMMAND_TIMEOUT_SECONDS = 0.15, 0.15
    try:
        started = asyncio.get_event_loop().time()
        r = await client.post(f"/api/v1/admin/cameras/{cam_id}/test-connection", headers=adm["headers"])
        elapsed = asyncio.get_event_loop().time() - started
        assert r.status_code == 202 and r.json()["pending"] is True and r.json()["task_id"]
        assert r.headers.get("x-background-task") == r.json()["task_id"]
        # The handler returned without waiting for the slow probe (the probe runs as a background task with timeout)
        assert elapsed < 1.0
        st = await client.get(f"/api/v1/admin/cameras/{cam_id}/test-connection/status", params={"task_id": r.json()["task_id"]}, headers=adm["headers"])
        assert st.status_code == 200
        sj = st.json()
        assert sj["pending"] is False and sj["state"] == "unknown" and "Таймаут" in sj["message"] and sj["task_id"] == r.json()["task_id"]
        au = list((await db.execute(select(AuditLog).where(AuditLog.action == "camera.test_connection"))).scalars().all())
        assert len(au) == 1 and au[0].actor_login == "admin" and au[0].actor_role == "ADMIN" and au[0].entity_id == str(cam_id)
        assert au[0].after_data["state"] == "unknown" and au[0].after_data["timed_out"] is True
        # Status without task_id returns the stored camera state
        st2 = await client.get(f"/api/v1/admin/cameras/{cam_id}/test-connection/status", headers=adm["headers"])
        assert st2.status_code == 200 and st2.json()["state"] == "unknown"

        # Controller test: background task with timeout too
        class SlowSkud(SimulatorAccessControlAdapter):
            simulated = False

            async def health(self, controller):
                await asyncio.sleep(10)
                return "online", "never"

        import app.api.v1.admin.misc as misc
        monkeypatch.setattr(misc, "adapter_for_controller", lambda t: SlowSkud())
        started = asyncio.get_event_loop().time()
        rc = await client.post(f"/api/v1/admin/access-controllers/{ctrl_id}/test-connection", headers=adm["headers"])
        assert rc.status_code == 202 and rc.json()["pending"] is True
        assert asyncio.get_event_loop().time() - started < 1.0
        sc = await client.get(f"/api/v1/admin/access-controllers/{ctrl_id}/test-connection/status", params={"task_id": rc.json()["task_id"]}, headers=adm["headers"])
        assert sc.status_code == 200
        assert sc.json()["pending"] is False and sc.json()["state"] == "unknown" and "Таймаут" in sc.json()["message"]
        au2 = list((await db.execute(select(AuditLog).where(AuditLog.action == "access_controller.test_connection"))).scalars().all())
        assert len(au2) == 1 and au2[0].actor_login == "admin" and au2[0].after_data["connection_state"] == "unknown"
    finally:
        s.CAMERA_CONNECTION_TIMEOUT_SECONDS, s.SKUD_COMMAND_TIMEOUT_SECONDS = old_to, old_skud_to


@pytest.mark.asyncio
async def test_simulated_playback_token_stream_and_gateway_code(client, db):
    from app.integrations.cameras.base import CameraAdapter
    from app.integrations.cameras.gateway import GatewayCameraAdapter, SimulatedCameraAdapter

    adm, body = await _house(client, db, "KT-605")
    hid = uuid.UUID(body["id"])
    cams = list((await db.execute(select(Camera).where(Camera.house_id == hid).order_by(Camera.code))).scalars().all())
    sim_cam = cams[0]
    sim_cam.is_simulated = True
    sim_cam.protocol = "simulator"
    await db.commit()
    disp = await user_session(client, db, login="cam-disp", password="DispPass-12345", role="DISPATCHER", house_ids=[hid])
    # Simulated camera: playback URL points to the simulated-stream endpoint and contains a signed token
    r = await client.post(f"/api/v1/cameras/{sim_cam.id}/playback-token", headers=disp["headers"])
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["simulated"] is True and j["protocol"] == "hls" and j["expires_in"] > 0 and j["token"]
    assert j["url"].startswith("/api/v1/cameras/simulated-stream?")
    assert f"token={j['token']}" in j["url"] and "camera_id=" in j["url"] and "expires=" in j["url"] and "rtsp://" not in j["url"]
    # The stream is served only with the valid playback token
    stream = await client.get(j["url"])
    assert stream.status_code == 200 and stream.headers["content-type"].startswith("image/svg+xml")
    assert stream.headers.get("x-simulated") == "true" and "cache-control" in stream.headers
    # Forged / missing / other-camera token is rejected
    assert (await client.get("/api/v1/cameras/simulated-stream")).status_code == 401
    assert (await client.get("/api/v1/cameras/simulated-stream", params={"token": j["token"][:-3] + "abc"})).status_code == 401
    assert (await client.get("/api/v1/cameras/simulated-stream", params={"token": j["token"], "camera_id": str(cams[1].id)})).status_code == 403
    assert (await client.get("/api/v1/cameras/simulated-stream", params={"token": j["token"], "expires": 1})).status_code == 401
    # Expired token is rejected
    from app.services.houses_view import _sign_playback_token
    expired = _sign_playback_token(str(sim_cam.id), -5)
    assert (await client.get("/api/v1/cameras/simulated-stream", params={"token": expired})).status_code == 401
    # With an explicit user bearer token the house scope is checked: another house's dispatcher is forbidden
    other_adm, other_body = await _house(client, db, "KT-606")
    other = await user_session(client, db, login="cam-other", password="DispPass-12345", role="DISPATCHER", house_ids=[uuid.UUID(other_body["id"])])
    assert (await client.get(j["url"], headers=other["headers"])).status_code == 403
    assert (await client.get(j["url"], headers=disp["headers"])).status_code == 200
    # Non-simulated camera cannot be served by the simulator stream endpoint (if a token is issued at all)
    real_cam = cams[1]
    real_cam.is_simulated = False
    real_cam.protocol = "rtsp"
    await db.commit()
    rt = await client.post(f"/api/v1/cameras/{real_cam.id}/playback-token", headers=disp["headers"])
    assert rt.status_code == 200 and rt.json()["simulated"] is False and "rtsp://" not in rt.text
    real_token = _sign_playback_token(str(real_cam.id), 60)
    assert (await client.get("/api/v1/cameras/simulated-stream", params={"token": real_token})).status_code == 404
    # Gateway adapter uses the stream name (camera code by default), never another path or RTSP URL
    gw = GatewayCameraAdapter(kind="media_mtx", base_url="http://gw.example:8889")
    info = await gw.playback({"code": "CAM-B01", "url": "rtsp://secret@cam/1"}, ttl_seconds=60)
    assert info.url == "http://gw.example:8889/webrtc/CAM-B01" and "rtsp://" not in info.url and info.simulated is False
    go = GatewayCameraAdapter(kind="go2rtc", base_url="http://gw.example:1984")
    info2 = await go.playback({"code": "CAM-B01"}, ttl_seconds=60)
    assert info2.url == "http://gw.example:1984/api/webrtc?src=CAM-B01"
    sim_adapter = SimulatedCameraAdapter()
    info3 = await sim_adapter.playback({"code": "CAM-B01"}, ttl_seconds=60, token="tok", camera_id="cid")
    assert info3.simulated is True and "/api/v1/cameras/simulated-stream?" in info3.url and "token=tok" in info3.url and "camera_id=cid" in info3.url


@pytest.mark.asyncio
async def test_integration_skud_and_camera_states_idempotency_and_audit(client, db):
    adm, body = await _house(client, db, "KT-607")
    hid = uuid.UUID(body["id"])
    src = await _source(db, "idem-states-src", [str(hid)], ["skud:states", "camera:states"])
    kp = (await db.execute(select(AccessPoint).where(AccessPoint.house_id == hid, AccessPoint.code == "KP1"))).scalar_one()
    kp_id = kp.id
    ctrl = (await db.execute(select(AccessController).where(AccessController.house_id == hid))).scalar_one()
    ctrl_id = ctrl.id
    cam = (await db.execute(select(Camera).where(Camera.house_id == hid).order_by(Camera.code))).scalars().first()
    cam_id = cam.id
    # SKUD states: optional Idempotency-Key still works without it; with a key a repeat is replayed and not re-applied
    h = {**src, "Idempotency-Key": "skud-states-0001"}
    payload = {"states": [{"access_point_code": "KP1", "connection_state": "offline", "lock_state": "locked", "door_state": "open"}]}
    r1 = await client.post("/api/v1/integrations/idem-states-src/skud/states", headers={**h, "X-Correlation-ID": "corr-skud-state"}, json=payload)
    assert r1.status_code == 200 and r1.json() == {"updated": 1}
    # Second call with the same key (even with different content) returns the stored result
    r2 = await client.post("/api/v1/integrations/idem-states-src/skud/states", headers=h, json={"states": [{"access_point_code": "KP1", "door_state": "closed"}]})
    assert r2.status_code == 200 and r2.json() == {"updated": 1, "replayed": True}
    db.expire_all()
    p = await db.get(AccessPoint, kp_id)
    assert p.door_state == "open" and p.connection_state == "offline"
    # Integration state changes are audited with safe before/after and request context
    au = list((await db.execute(select(AuditLog).where(AuditLog.action == "access_point.state_update", AuditLog.entity_id == str(kp_id)))).scalars().all())
    assert len(au) == 1
    a = au[0]
    assert a.actor_role == "SYSTEM" and a.before_data["door_state"] == "closed" and a.after_data["door_state"] == "open"
    assert a.correlation_id == "corr-skud-state" and a.house_id == hid
    au_c = list((await db.execute(select(AuditLog).where(AuditLog.action == "access_controller.state_update", AuditLog.entity_id == str(ctrl_id)))).scalars().all())
    assert len(au_c) == 1 and au_c[0].after_data["connection_state"] == "offline"
    # Without Idempotency-Key the endpoint keeps working (backward compatible)
    r3 = await client.post("/api/v1/integrations/idem-states-src/skud/states", headers=src, json={"states": [{"access_point_code": "KP1", "door_state": "closed"}]})
    assert r3.status_code == 200 and r3.json() == {"updated": 1}
    # Camera states: a repeated Idempotency-Key does not create a second CameraEvent
    n_ev0 = int((await db.execute(select(func.count()).select_from(CameraEvent).where(CameraEvent.camera_id == cam_id))).scalar_one())
    ch = {**src, "Idempotency-Key": "cam-states-0001"}
    cp = {"states": [{"camera_code": "CAM-B01", "state": "offline", "error": "нет сигнала"}]}
    c1 = await client.post("/api/v1/integrations/idem-states-src/camera/states", headers=ch, json=cp)
    assert c1.status_code == 200 and c1.json() == {"updated": 1}
    c2 = await client.post("/api/v1/integrations/idem-states-src/camera/states", headers=ch, json=cp)
    assert c2.status_code == 200 and c2.json() == {"updated": 1, "replayed": True}
    db.expire_all()
    n_ev1 = int((await db.execute(select(func.count()).select_from(CameraEvent).where(CameraEvent.camera_id == cam_id))).scalar_one())
    assert n_ev1 == n_ev0 + 1
    assert (await db.get(Camera, cam_id)).state == "offline"
    # Camera state change is audited too
    au_cam = list((await db.execute(select(AuditLog).where(AuditLog.action == "camera.state_update", AuditLog.entity_id == str(cam_id)))).scalars().all())
    assert len(au_cam) == 1 and au_cam[0].actor_role == "SYSTEM" and au_cam[0].after_data["state"] == "offline"
    # Raw access event ingestion is audited (without card numbers / secrets)
    rs = await client.post("/api/v1/integrations/idem-states-src/skud/events", headers=src, json={"events": [{"external_event_id": "AUD-1", "access_point_code": "KP1", "direction": "in", "result": "granted", "card_number": "CARD-SECRET-9", "event_ts": datetime.now(timezone.utc).isoformat()}]})
    assert rs.status_code == 403  # this source has no skud:events scope
    src2 = await _source(db, "audit-events-src", [str(hid)], ["skud:events", "skud:states"])
    rs = await client.post("/api/v1/integrations/audit-events-src/skud/events", headers=src2, json={"events": [{"external_event_id": "AUD-1", "access_point_code": "KP1", "direction": "in", "result": "granted", "card_number": "CARD-SECRET-9", "event_ts": datetime.now(timezone.utc).isoformat()}]})
    assert rs.status_code == 200 and rs.json()["accepted"] == 1
    au_ev = list((await db.execute(select(AuditLog).where(AuditLog.action == "access_event.ingest"))).scalars().all())
    assert len(au_ev) == 1 and "CARD-SECRET-9" not in str(au_ev[0].after_data) and "CARD-SECRET-9" not in str(au_ev[0].before_data)
    assert au_ev[0].after_data["external_event_id"] == "AUD-1" and au_ev[0].actor_role == "SYSTEM"


@pytest.mark.asyncio
async def test_pdf_endpoint_requires_auth_and_house_scope(client, db):
    adm, body = await _house(client, db, "KT-608")
    _, body2 = await _house(client, db, "KT-609")
    disp = await user_session(client, db, login="pdf-disp", password="DispPass-12345", role="DISPATCHER", house_ids=[uuid.UUID(body["id"])])
    # No token -> 401
    r = await client.get("/api/v1/reports/shift/pdf")
    assert r.status_code == 401
    # Admin token is a different realm -> 403
    assert (await client.get("/api/v1/reports/shift/pdf", headers=adm["headers"])).status_code == 403
    # Own house works; foreign house is forbidden
    r = await client.get("/api/v1/reports/shift/pdf", headers=disp["headers"])
    assert r.status_code == 200 and ("печать" in r.text.lower() or "print" in r.text.lower())
    assert r.json()["houses"] == [body["id"]]
    assert (await client.get(f"/api/v1/reports/shift/pdf?house_id={body['id']}", headers=disp["headers"])).status_code == 200
    assert (await client.get(f"/api/v1/reports/shift/pdf?house_id={body2['id']}", headers=disp["headers"])).status_code == 403


@pytest.mark.asyncio
async def test_security_headers_and_hsts(client):
    for path in ("/health/live", "/admin", "/docs"):
        r = await client.get(path)
        assert r.status_code == 200, path
        assert r.headers.get("x-content-type-options") == "nosniff"
        assert r.headers.get("x-frame-options") == "DENY"
        assert r.headers.get("referrer-policy") == "strict-origin-when-cross-origin"
        assert "frame-ancestors 'none'" in r.headers.get("content-security-policy", "")
        # HSTS only for HTTPS (direct or behind a TLS reverse proxy)
        assert "strict-transport-security" not in r.headers, path
    r = await client.get("/health/live", headers={"X-Forwarded-Proto": "https"})
    assert "strict-transport-security" in r.headers and "max-age=31536000" in r.headers["strict-transport-security"]
    assert r.headers.get("x-content-type-options") == "nosniff"
    # Error responses carry the headers too
    r = await client.get("/api/v1/no-such-endpoint")
    assert r.status_code == 404 and r.headers.get("x-content-type-options") == "nosniff" and r.headers.get("x-frame-options") == "DENY"


def test_bootstrap_demo_enables_simulator_and_keeps_env(tmp_path):
    from scripts.bootstrap_local import prepare, read_env_file

    example = tmp_path / ".env.example"
    example.write_text("DEMO_MODE=false\nSIMULATOR_ENABLED=false\nDATABASE_URL=postgresql+asyncpg://postgres:CHANGE_ME@localhost:5432/boiler\nJOB_RUNNER=inprocess\n", encoding="utf-8")
    env_file = tmp_path / ".env"
    out_bat = tmp_path / "run_env.bat"
    assert prepare(env_file, example, demo=True, out_bat=out_bat) == 0
    env = read_env_file(env_file)
    assert env["DEMO_MODE"] == "true" and env["SIMULATOR_ENABLED"] == "true"
    bat = out_bat.read_text(encoding="utf-8")
    assert 'set "DEMO_MODE=true"' in bat and 'set "SIMULATOR_ENABLED=true"' in bat
    # Without --demo the simulator stays off
    example2 = tmp_path / "ex2.env"
    example2.write_text(example.read_text(encoding="utf-8"), encoding="utf-8")
    env2 = tmp_path / "env2"
    assert prepare(env2, example2, demo=False, out_bat=None) == 0
    e2 = read_env_file(env2)
    assert e2["DEMO_MODE"] == "false" and e2["SIMULATOR_ENABLED"] == "false"
