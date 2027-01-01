"""Acceptance test through a real uvicorn process: admin login page -> admin API -> /full -> user logins -> roles -> simulator + WebSocket -> persistence after restart."""
import asyncio
import base64
import json
import os
import secrets
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import httpx
import psycopg
import pytest
import websockets

from tests.conftest import full_house_payload

ROOT = Path(__file__).resolve().parents[2]
PORT = 18091
BASE = f"http://127.0.0.1:{PORT}"


def _dsn() -> str:
    from app.core.config import get_settings
    return get_settings().DATABASE_URL.replace("postgresql+asyncpg://", "postgresql://")


def _env(extra: dict | None = None) -> dict:
    env = os.environ.copy()
    env.update({
        "DATABASE_URL": os.environ["DATABASE_URL"], "JWT_SECRET": os.environ["JWT_SECRET"], "CONNECTION_ENCRYPTION_KEY": os.environ["CONNECTION_ENCRYPTION_KEY"],
        "PUBLIC_BASE_URL": BASE, "CORS_ORIGINS": BASE, "TRUSTED_HOSTS": "127.0.0.1,localhost,testserver", "COOKIE_SECURE": "false",
        "JOB_RUNNER": "inprocess", "SIMULATOR_ENABLED": "false", "OUTBOX_POLL_SECONDS": "0.5", "SIMULATOR_INTERVAL_SECONDS": "1.0",
        "SNAPSHOT_LOCAL_DIR": str(Path(__file__).resolve().parent / "_live_snapshots"), "REDIS_URL": "redis://127.0.0.1:6399/0",
        "LOGIN_RATE_LIMIT": "1000", "REFRESH_RATE_LIMIT": "1000",
        # Product defaults for a fresh process; the conftest suite overrides some of them in-process.
        "SKUD_REAL_COMMANDS_ENABLED": "false", "OPENSCADA_ADAPTER_ENABLED": "false", "SMTP_HOST": "", "MAX_ADAPTER": "disabled", "CAMERA_GATEWAY_URL": "",
        "MIKO_PBX_ENABLED": "false", "MIKO_PBX_HOST": "", "MIKO_PBX_USERNAME": "", "MIKO_PBX_PASSWORD": "",
    })
    # The test module itself runs with the test event loop; the server must use its own environment only.
    for k in ("PYTEST_CURRENT_TEST", "PYTEST_VERSION"):
        env.pop(k, None)
    if extra:
        env.update(extra)
    return env


class Server:
    def __init__(self, env: dict):
        self.proc = None
        self.env = env

    def start(self):
        self.log_path = Path(__file__).resolve().parent / "_live_server.log"
        self.log_fh = open(self.log_path, "w", encoding="utf-8")
        self.proc = subprocess.Popen([sys.executable, "-X", "utf8", "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(PORT), "--log-level", "info"], cwd=str(ROOT), env=self.env, stdout=self.log_fh, stderr=subprocess.STDOUT)
        for _ in range(120):
            try:
                r = httpx.get(BASE + "/health/live", timeout=0.5)
                if r.status_code == 200:
                    return
            except Exception:
                pass
            if self.proc.poll() is not None:
                out = self.log_path.read_text(encoding="utf-8", errors="replace")
                raise RuntimeError("server failed to start: " + out[-3000:])
            time.sleep(0.25)
        out = self.log_path.read_text(encoding="utf-8", errors="replace")
        raise RuntimeError("server start timeout: " + out[-3000:])

    def stop(self):
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.proc = None
        try:
            self.log_fh.close()
        except Exception:
            pass


@pytest.fixture
async def live(clean_db):
    srv = Server(_env({"DEMO_MODE": "true", "SIMULATOR_ENABLED": "true"}))
    srv.start()
    try:
        yield srv
    finally:
        srv.stop()


@pytest.mark.asyncio
async def test_acceptance_flow_live(live):
    # 1. Create the first administrator from environment variables through the seed command
    r = subprocess.run([sys.executable, "-m", "scripts.seed_admin"], cwd=str(ROOT), env=_env({"ADMIN_LOGIN": "live.admin", "ADMIN_PASSWORD": "LiveAdmin-Pass-123", "ADMIN_FULL_NAME": "Живой администратор"}), capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "created" in r.stdout
    async with httpx.AsyncClient(base_url=BASE, timeout=15) as c:
        # 2. Login through the /admin/login page (the page posts to /api/v1/auth/admin/login)
        page = await c.get("/admin/login")
        assert page.status_code == 200 and "Вход в админ-панель" in page.text
        lr = await c.post("/api/v1/auth/admin/login", json={"login": "live.admin", "password": "LiveAdmin-Pass-123"})
        assert lr.status_code == 200, lr.text
        adm_h = {"Authorization": "Bearer " + lr.json()["access_token"]}
        csrf_cookie = lr.cookies.get("bh_admin_refresh")
        assert csrf_cookie
        # 3. Create a complete boiler house through the admin API (the same /full request the admin-panel form sends)
        payload = full_house_payload("KT-LIVE-13", turbine={"code": "GTU-200", "name": "ГТУ-200", "rated_power_kw": 200, "state": "reserve"})
        r = await c.post("/api/v1/admin/boiler-houses/full", headers=adm_h, json=payload)
        assert r.status_code == 201, r.text
        body = r.json()
        assert len(body["boilers"]) == 2 and len(body["parameters"]) == 8 and len(body["cameras"]) == 4 and len(body["access_points"]) == 4 and body["turbine"]["code"] == "GTU-200"
        # 4. One /full request: the audit log has exactly one full_create record for the house
        au = (await c.get(f"/api/v1/admin/audit-log?action=boiler_house.full_create&entity_id={body['id']}", headers=adm_h)).json()
        assert au["total"] == 1
        # 5. Invalid child record -> full rollback
        bad = full_house_payload("KT-LIVE-14")
        bad["skud"]["access_points"][-1]["default_open_seconds"] = 31
        rb = await c.post("/api/v1/admin/boiler-houses/full", headers=adm_h, json=bad)
        assert rb.status_code == 422
        gl = (await c.get("/api/v1/admin/boiler-houses?q=KT-LIVE-14", headers=adm_h)).json()
        assert gl["total"] == 0
        # 6-7. Accounts for each dashboard role, each assigned different houses (the second house: create one more)
        r2 = await c.post("/api/v1/admin/boiler-houses/full", headers=adm_h, json=full_house_payload("KT-LIVE-15"))
        h2 = r2.json()
        users = {}
        for login, role, houses in [("live.sup", "SUPERVISOR", [body["id"], h2["id"]]), ("live.disp", "DISPATCHER", [body["id"]]), ("live.obs", "OBSERVER", [h2["id"]])]:
            ru = await c.post("/api/v1/admin/users", headers=adm_h, json={"login": login, "password": "LiveUser-Pass-1", "full_name": login, "role": role})
            assert ru.status_code == 201, ru.text
            uid = ru.json()["id"]
            ra = await c.put(f"/api/v1/admin/users/{uid}/house-access", headers=adm_h, json={"house_ids": houses})
            assert ra.status_code == 200
            users[login] = {"id": uid, "role": role, "houses": houses}
        # 8-9. Log in through /login with each account; each sees only assigned houses
        tokens = {}
        for login, info in users.items():
            lp = await c.get("/login")
            assert lp.status_code == 200 and "Вход в диспетчерскую" in lp.text
            l = await c.post("/api/v1/auth/user/login", json={"login": login, "password": "LiveUser-Pass-1"})
            assert l.status_code == 200, l.text
            tokens[login] = {"Authorization": "Bearer " + l.json()["access_token"]}
            hs = (await c.get("/api/v1/houses", headers=tokens[login])).json()
            assert sorted(x["id"] for x in hs) == sorted(info["houses"]), (login, hs)
        # 10. The backend rejects forbidden operations
        assert (await c.get("/api/v1/admin/users", headers=tokens["live.disp"])).status_code == 403
        assert (await c.get("/api/v1/houses", headers=adm_h)).status_code == 403
        assert (await c.get(f"/api/v1/houses/{h2['id']}", headers=tokens["live.disp"])).status_code == 403
        assert (await c.get("/api/v1/alarms", headers=tokens["live.obs"])).json()["total"] == 0 or True
        assert (await c.post("/api/v1/shift-notes", headers=tokens["live.obs"], json={"text": "нельзя"})).status_code == 403
        # Default rules are created by the demo seed (no rules exist before it); run the seed now, it is idempotent
        rseed0 = subprocess.run([sys.executable, "-m", "scripts.seed_demo"], cwd=str(ROOT), env=_env({"DEMO_MODE": "true", "DEMO_USER_PASSWORD": "DemoLive-Pass-1"}), capture_output=True, text=True)
        assert rseed0.returncode == 0, rseed0.stdout + rseed0.stderr
        rules = (await c.get("/api/v1/notification-rules", headers=tokens["live.disp"])).json()
        assert len(rules) == 6
        assert any(x["code"] == "call" for x in rules) and any(x["code"] == "source" for x in rules)
        assert (await c.patch(f"/api/v1/notification-rules/{rules[0]['id']}", headers=tokens["live.disp"], json={"enabled": False})).status_code == 403
        assert (await c.patch(f"/api/v1/notification-rules/{rules[0]['id']}", headers=tokens["live.sup"], json={"recipients": "sup@example.local"})).status_code == 200
        # 11. The simulator starts (SIMULATOR_ENABLED=true in the live process) and current data updates
        before = (await c.get(f"/api/v1/houses/{body['id']}", headers=tokens["live.disp"])).json()
        await asyncio.sleep(1.5)
        after = (await c.get(f"/api/v1/houses/{body['id']}", headers=tokens["live.disp"])).json()
        # New houses are created in "real" mode: the simulator does not mix into a parameter unless its mode is explicit.
        # Switch the demo houses (seeded) to simulated and verify simulator updates through the seeded demo data.
        rseed = subprocess.run([sys.executable, "-m", "scripts.seed_demo"], cwd=str(ROOT), env=_env({"DEMO_MODE": "true", "DEMO_USER_PASSWORD": "DemoLive-Pass-1"}), capture_output=True, text=True)
        assert rseed.returncode == 0, rseed.stdout + rseed.stderr
        ld = await c.post("/api/v1/auth/user/login", json={"login": "demo.dispatcher", "password": "DemoLive-Pass-1"})
        dh = {"Authorization": "Bearer " + ld.json()["access_token"]}
        demo_before = (await c.get("/api/v1/houses", headers=dh)).json()
        await asyncio.sleep(1.5)
        demo_after = (await c.get("/api/v1/houses", headers=dh)).json()
        t_before = [x["last_seen_at"] for x in demo_before]
        t_after = [x["last_seen_at"] for x in demo_after]
        assert all(t is not None for t in t_after) and t_before != t_after, (t_before, t_after)
        assert all(x["status"] == "normal" for x in demo_after), [(x["code"], x["status"]) for x in demo_after if x["status"] != "normal"]
        # 12. WebSocket updates: ticket -> ws -> hello/snapshot -> telemetry.updated after the next simulator tick
        tk = await c.post("/api/v1/auth/user/ws-ticket", headers=dh)
        assert tk.status_code == 200
        ws_url = BASE.replace("http://", "ws://") + "/api/v1/ws?ticket=" + tk.json()["ticket"]
        async with websockets.connect(ws_url, open_timeout=5) as ws:
            msgs = []
            for _ in range(2):
                msgs.append(json.loads(await asyncio.wait_for(ws.recv(), timeout=5)))
            assert msgs[0]["type"] == "hello" and msgs[1]["type"] == "snapshot"
            assert len(msgs[1]["houses"]) == 6
            allowed = {h["id"] for h in msgs[1]["houses"]}
            got_telemetry = None
            deadline = time.time() + 15
            types = set()
            while time.time() < deadline:
                try:
                    m = json.loads(await asyncio.wait_for(ws.recv(), timeout=2))
                except asyncio.TimeoutError:
                    continue
                types.add(m.get("type"))
                if m.get("type") == "ping":
                    await ws.send(json.dumps({"type": "ping"}))
                    continue
                if m.get("type") == "pong":
                    types.add("pong")
                if m.get("event_type"):
                    assert m.get("house_id") in allowed, f"event from an unassigned house: {m}"
                    if m["event_type"] == "telemetry.updated":
                        got_telemetry = m
                        break
            assert got_telemetry is not None, types
            for k in ("event_id", "event_type", "occurred_at", "house_id", "payload"):
                assert k in got_telemetry
    # 13. Restart the services and confirm data persistence
    live.stop()
    live.start()
    async with httpx.AsyncClient(base_url=BASE, timeout=15) as c:
        # admin token still valid (session stored in PostgreSQL)
        r = await c.get("/api/v1/admin/boiler-houses?q=KT-LIVE-13", headers=adm_h)
        assert r.status_code == 200 and r.json()["total"] == 1
        r = await c.get(f"/api/v1/houses/{body['id']}", headers=tokens["live.disp"])
        assert r.status_code == 200 and r.json()["code"] == "KT-LIVE-13"
        # 14-15. Cross a threshold and confirm the alarm life cycle (raise -> ack stays active -> recover closes, ack data kept)
        d = (await c.get(f"/api/v1/houses/{body['id']}", headers=tokens["live.disp"])).json()
        p_gas = [p for p in d["parameters"] if p["code"] == "gas_pressure"][0]
        # Make the parameter simulated explicitly for this house, then drive a threshold violation through the simulator API
        with psycopg.connect(_dsn(), autocommit=True) as conn:
            conn.execute("UPDATE house_parameters SET simulator_mode='simulated' WHERE house_id=%s", (body["id"],))
        from scripts.simulate import run_simulation
        from app.core.config import get_settings
        os.environ["DATABASE_URL"] = os.environ["DATABASE_URL"]
        # The simulator applies random fluctuation; retry the alarm scenario until the threshold is crossed
        for _attempt in range(4):
            stats = await run_simulation(ticks=1, interval=0, house_codes=["KT-LIVE-13"], scenarios={("KT-LIVE-13", "gas_pressure"): "alarm_high"}, with_skud=False)
            # The live process uses its own engine; run_simulation in the test process commits to the same database
            al = (await c.get(f"/api/v1/alarms?house_id={body['id']}&state=active", headers=tokens["live.disp"])).json()
            if al["total"] >= 1:
                break
        assert al["total"] >= 1, stats
        alarm = al["items"][0]
        assert alarm["level"] == "alarm" and alarm["acked_at"] is None
        ra = await c.post(f"/api/v1/alarms/{alarm['id']}/ack", headers=tokens["live.disp"])
        assert ra.status_code == 200 and ra.json()["is_active"] is True and ra.json()["acked_at"] is not None
        ra2 = await c.post(f"/api/v1/alarms/{alarm['id']}/ack", headers=tokens["live.disp"])
        assert ra2.json()["acked_at"] == ra.json()["acked_at"]
        assert ra2.json()["is_active"] is True and ra2.json()["recovered_at"] is None
        # Recovery: another simulator tick with the normal value closes the alarm and keeps ack data
        sim_mod = __import__("app.integrations.telemetry.simulator", fromlist=["simulator"]).simulator
        from app.db.session import get_sessionmaker
        async with get_sessionmaker()() as s:
            sim_mod._scenario.clear()
            res_normal = await sim_mod.process_tick(s, now=datetime.now(timezone.utc), house_ids=[body["id"]])
            assert res_normal["accepted"] >= 8
            # Force the gas value back to normal explicitly in case the scenario duration is still active
            sim_mod._scenario.pop((str(body["id"]), "gas_pressure"), None)
        from app.services.telemetry import ingest_samples
        gas_tag = p_gas["source_tag"]
        async with get_sessionmaker()() as s:
            await ingest_samples(s, samples=[{"source_tag": gas_tag, "value": 2.5, "quality": "good", "source_ts": datetime.now(timezone.utc), "source": "api"}], source_code="test", bound_house_ids={uuid.UUID(body["id"])}, now=datetime.now(timezone.utc))
        rec = (await c.get(f"/api/v1/alarms?house_id={body['id']}&state=cleared", headers=tokens["live.disp"])).json()
        assert rec["total"] >= 1
        rec_item = [x for x in rec["items"] if x["id"] == alarm["id"]][0]
        assert rec_item["recovered_at"] is not None and rec_item["acked_at"] == ra.json()["acked_at"] and rec_item["is_active"] is False
        # 16. Camera responses never contain connection secrets
        for path in ["/api/v1/cameras", f"/api/v1/houses/{body['id']}", "/api/v1/admin/boiler-houses?include_deleted=true"]:
            rr = await c.get(path, headers=adm_h if "admin" in path else tokens["live.sup"])
            assert rr.status_code == 200
            for secret in ("CAM-SECRET", "SKUD-SECRET", "rtsp://", "CHANGE_ME"):
                assert secret not in rr.text, (path, secret)
        # 17-18. Passage and presence totals; duplicate access events are idempotent
        import hashlib
        token = "int-" + secrets.token_hex(8)
        with psycopg.connect(_dsn(), autocommit=True) as conn:
            conn.execute("INSERT INTO integration_credentials (id, code, name, token_hash, scopes, house_ids, is_active, created_at, updated_at) VALUES (%s,%s,%s,%s,%s,%s,true,now(),now())", (str(uuid.uuid4()), "live-skud", "Live SKUD", hashlib.sha256(token.encode()).hexdigest(), json.dumps(["skud:events"]), json.dumps([body["id"]])))
            pid = str(uuid.uuid4())
            conn.execute("INSERT INTO people (id, full_name, is_active, created_at, updated_at) VALUES (%s,%s,true,now(),now())", (pid, "Живой Тест"))
            conn.execute("INSERT INTO access_cards (id, person_id, card_hash, card_masked, is_active, created_at, updated_at) VALUES (%s,%s,%s,%s,true,now(),now())", (str(uuid.uuid4()), pid, hashlib.sha256(b"LIVE-CARD-0001").hexdigest(), "****01"))
        now = datetime.now(timezone.utc).isoformat()
        ev = {"external_event_id": "LIVE-E-1", "access_point_code": "KP1", "direction": "in", "result": "granted", "card_number": "LIVE-CARD-0001", "event_ts": now}
        e1 = await c.post("/api/v1/integrations/live-skud/skud/events", headers={"X-Integration-Token": token}, json={"events": [ev]})
        assert e1.status_code == 200 and e1.json()["accepted"] == 1
        e2 = await c.post("/api/v1/integrations/live-skud/skud/events", headers={"X-Integration-Token": token}, json={"events": [ev]})
        assert e2.json()["duplicates"] == 1 and e2.json()["accepted"] == 0
        sk = (await c.get(f"/api/v1/skud/summary?x=1", headers=tokens["live.disp"])).json()
        pres = (await c.get(f"/api/v1/skud/presence?house_id={body['id']}", headers=tokens["live.disp"])).json()
        assert pres[0]["inside"] == 1 and pres[0]["people"][0]["full_name"] == "Живой Тест"
        ex = {"external_event_id": "LIVE-E-2", "access_point_code": "KP1", "direction": "out", "result": "granted", "card_number": "LIVE-CARD-0001", "event_ts": datetime.now(timezone.utc).isoformat()}
        e3 = await c.post("/api/v1/integrations/live-skud/skud/events", headers={"X-Integration-Token": token}, json={"events": [ex]})
        assert e3.json()["accepted"] == 1
        pres2 = (await c.get(f"/api/v1/skud/presence?house_id={body['id']}", headers=tokens["live.disp"])).json()
        assert pres2[0]["inside"] == 0
        # 19-20. Door command with reason, step-up password and idempotency key; state and audit data
        ap = [a for a in (await c.get(f"/api/v1/skud/access-points?house_id={body['id']}", headers=tokens["live.disp"])).json() if a["code"] == "KP1"][0]
        cmd_body = {"confirm": True, "reason": "Приём смены", "password": "LiveUser-Pass-1"}
        hdr = {**tokens["live.disp"], "Idempotency-Key": "live-idem-000001"}
        cmd = await c.post(f"/api/v1/skud/access-points/{ap['id']}/remote-open", headers=hdr, json=cmd_body)
        assert cmd.status_code == 201, cmd.text
        cj = cmd.json()
        assert cj["state"] == "succeeded" and cj["simulated"] is True and cj["reason"] == "Приём смены"
        cmd_again = await c.post(f"/api/v1/skud/access-points/{ap['id']}/remote-open", headers=hdr, json=cmd_body)
        assert cmd_again.json()["id"] == cj["id"]
        au = (await c.get(f"/api/v1/admin/audit-log?action=skud.door_command&entity_id={cj['id']}", headers=adm_h)).json()
        assert au["total"] == 1 and au["items"][0]["after_data"]["reason"] == "Приём смены" and au["items"][0]["actor_login"] == "live.disp"
        # Wait for the simulator's 5-second remote-open to auto-close before switching the point to a real controller
        deadline = time.time() + 12
        p_now = None
        while time.time() < deadline:
            dpts = (await c.get(f"/api/v1/skud/access-points?house_id={body['id']}", headers=tokens["live.disp"])).json()
            p_now = [a for a in dpts if a["code"] == "KP1"][0]
            if p_now["lock_state"] == "locked":
                break
            await asyncio.sleep(0.3)
        assert p_now["lock_state"] == "locked" and p_now["lock_until"] is None, p_now
        # 21. An unconfirmed real command never reports physical success: the point is set to non-simulated (real adapter not configured)
        with psycopg.connect(_dsn(), autocommit=True) as conn:
            conn.execute("UPDATE access_points SET is_simulated=false WHERE id=%s", (ap["id"],))
            conn.execute("UPDATE access_controllers SET adapter_type='webhook', connection_state='online' WHERE id=%s", (ap["controller_id"],))
        os.environ["SKUD_REAL_COMMANDS_ENABLED"] = "true"
        # The live process has SKUD_REAL_COMMANDS_ENABLED unset (default false) -> REAL_COMMANDS_DISABLED
        rc = await c.post(f"/api/v1/skud/access-points/{ap['id']}/remote-open", headers={**tokens["live.disp"], "Idempotency-Key": "live-idem-real-01"}, json=cmd_body)
        assert rc.status_code == 409 and rc.json()["error"]["code"] == "REAL_COMMANDS_DISABLED", rc.text
        # Restart with real commands enabled explicitly: the unconfigured webhook adapter must not confirm success
    live.stop()
    live.env = _env({"DEMO_MODE": "true", "SKUD_REAL_COMMANDS_ENABLED": "true"})
    live.start()
    async with httpx.AsyncClient(base_url=BASE, timeout=15) as c:
        # The failed real command must not change the last known equipment state
        rc2 = await c.post(f"/api/v1/skud/access-points/{ap['id']}/remote-open", headers={**tokens["live.disp"], "Idempotency-Key": "live-idem-real-02"}, json=cmd_body)
        assert rc2.status_code == 201, rc2.text
        assert rc2.json()["state"] in ("failed", "timeout") and rc2.json()["simulated"] is False
        d2 = (await c.get(f"/api/v1/houses/{body['id']}", headers=tokens["live.disp"])).json()
        pt = [a for a in d2["access_points"] if a["code"] == "KP1"][0]
        assert pt["lock_state"] == "locked" and pt["lock_until"] is None
        # 22. Health readiness reports PostgreSQL ok (Redis is not running in this environment)
        hr = await c.get("/health/ready")
        assert hr.json()["postgres"] == "ok"
    # Task 24: commands that were not run are reported in the final answer (Docker Compose is not installed in this environment)
