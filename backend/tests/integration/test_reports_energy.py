"""Energy summary with source labels, turbine data, shift report JSON/CSV, timezone handling, notifications, web entry points, health, persistence across restarts."""
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.models.assets import Boiler, BoilerHouse
from app.models.cameras import Camera
from app.models.skud import AccessController, AccessPoint
from tests.conftest import admin_session, full_house_payload, user_session


async def _house(client, db, code="KT-401", turbine=None):
    adm = await admin_session(client, db)
    payload = full_house_payload(code)
    if turbine:
        payload["turbine"] = turbine
    r = await client.post("/api/v1/admin/boiler-houses/full", headers=adm["headers"], json=payload)
    assert r.status_code == 201, r.text
    return adm, r.json()


@pytest.mark.asyncio
async def test_energy_summary_sources_turbine_deficit_surplus_kwh(client, db):
    adm, body = await _house(client, db, "KT-401", turbine={"code": "GTU-200", "name": "ГТУ-200", "rated_power_kw": 200, "state": "reserve"})
    hid = uuid.UUID(body["id"])
    disp = await user_session(client, db, login="en-disp", password="DispPass-12345", role="DISPATCHER", house_ids=[hid])
    H = disp["headers"]
    r = await client.get("/api/v1/energy/summary", headers=H)
    assert r.status_code == 200, r.text
    j = r.json()
    h = j["houses"][0]
    # Values are reported with an explicit source; estimates are never presented as measured
    assert h["source"] == "calculated" and j["source"] == "calculated"
    assert set(h.keys()) >= {"thermal_power_gcalh", "gas_m3h", "specific_gas", "efficiency_pct", "makeup_pct", "plan_gcal", "fact_gcal", "plan_pct", "electric_power_kw", "electric_kwh_shift", "units", "power_mode", "power_source", "turbine"}
    assert len(h["units"]) == 2 and abs(sum(u["power_kw"] for u in h["units"]) - h["electric_power_kw"]) < 0.05
    assert abs(sum(u["share"] for u in h["units"]) - 1.0) < 1e-3
    assert h["turbine"]["rated_power_kw"] == 200 and h["turbine"]["state"] == "reserve" and h["turbine"]["generation_kw"] == 0
    assert h["power_mode"] == "reserve" and "резерв" in h["power_source"]
    assert all(u["source"] == "calculated" for u in h["units"])
    # Turbine on: generation, coverage, surplus in mode "turbine" with a 200 kW unit
    from app.models.assets import Turbine
    t = (await db.execute(select(Turbine).where(Turbine.house_id == hid))).scalar_one()
    t.state = "on"
    await db.commit()
    h2 = (await client.get("/api/v1/energy/summary", headers=H)).json()["houses"][0]
    assert h2["turbine"]["generation_kw"] == 200 and h2["power_mode"] in ("turbine", "mixed")
    if h2["power_mode"] == "turbine":
        assert h2["turbine"]["surplus_kw"] == round(200 - h2["electric_power_kw"], 1) or abs(h2["turbine"]["surplus_kw"] - (200 - h2["electric_power_kw"])) <= 0.11
        assert "в сеть" in h2["power_source"]
    else:
        assert h2["power_mode"] == "mixed" and "дефицит" in h2["power_source"]
    # A smaller turbine (e.g. 5 kW) produces a deficit covered by the grid
    t.rated_power_kw = 5
    await db.commit()
    h3 = (await client.get("/api/v1/energy/summary", headers=H)).json()["houses"][0]
    assert h3["power_mode"] == "mixed" and h3["turbine"]["deficit_kw"] > 0 and "дефицит" in h3["power_source"]
    assert h3["turbine"]["coverage_pct"] < 100
    # No turbine: power from the grid
    await client.patch(f"/api/v1/admin/boiler-houses/{hid}/turbines/GTU-200", headers=adm["headers"], json={"state": "reserve"})
    rd = await client.delete(f"/api/v1/admin/boiler-houses/{hid}/turbines/GTU-200", headers=adm["headers"])
    assert rd.status_code == 200
    h4 = (await client.get("/api/v1/energy/summary", headers=H)).json()["houses"][0]
    assert h4["turbine"] is None and h4["power_mode"] == "grid" and h4["power_source"] == "сеть"
    # CSV export includes the source column
    rc = await client.get("/api/v1/energy/export", headers=H)
    assert rc.status_code == 200 and "Источник" in rc.text and "calculated" in rc.text
    # Gas accounting (global gas_flow parameter, m³/h): per-day accumulation from the meter reading and day/forecast.
    assert h4["gas_metered"] is True and h4["gas_flow_m3h"] == 1500.0 and abs(h4["gas_flow_m3_min"] - 25.0) < 0.01
    assert h4["gas_flow_m3_day_forecast"] == 36000.0 and h4["gas_flow_m3_day"] > 0
    # 00:00 local of the house timezone: the metered day total is 0 right after midnight, then grows with time × reading.
    from zoneinfo import ZoneInfo
    from app.services.context import utcnow
    from app.services.energy import energy_data_for_house
    tz = ZoneInfo("Asia/Yekaterinburg")
    now_local = utcnow().astimezone(tz)
    midnight = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
    house_obj = await db.get(BoilerHouse, hid)
    at_midnight = await energy_data_for_house(db, house_obj, now=midnight.astimezone(timezone.utc))
    assert at_midnight["gas_flow_m3_day"] == 0.0
    at_two = await energy_data_for_house(db, house_obj, now=(midnight + timedelta(hours=2)).astimezone(timezone.utc))
    assert abs(at_two["gas_flow_m3_day"] - 3000.0) < 2.0  # 1500 м³/ч × 2 ч
    js = (await client.get("/api/v1/energy/summary", headers=H)).json()
    assert js["total_gas_flow_m3h"] == 1500.0 and js["total_gas_flow_m3_min"] == 25.0 and js["gas_metered_houses"] == 1
    assert js["total_gas_flow_m3_day_forecast"] == 36000.0 and js["total_gas_m3_day"] > 0
    rc2 = await client.get("/api/v1/energy/export", headers=H)
    assert "Расход газа по счётчику, м³/ч" in rc2.text and "Газ накоплено за сутки, м³" in rc2.text
    # A house without the gas_flow parameter (e.g. created before the parameter existed) is not metered.
    from app.models.telemetry import HouseParameter
    p_flow = (await db.execute(select(HouseParameter).where(HouseParameter.house_id == hid, HouseParameter.code == "gas_flow"))).scalar_one()
    # A cast value is set on the current row so the estimate is not zero (the flow parameter stays for the boiler calc).
    r_no = await client.delete(f"/api/v1/admin/boiler-houses/{hid}/parameters/{p_flow.id}", headers=adm["headers"])
    assert r_no.status_code == 200, r_no.text
    h5 = (await client.get("/api/v1/energy/summary", headers=H)).json()
    assert h5["gas_metered_houses"] == 0 and h5["total_gas_flow_m3h"] == 0.0
    assert h5["houses"][0]["gas_metered"] is False and h5["houses"][0]["gas_flow_m3_day"] == 0.0
    assert h5["houses"][0]["gas_m3_day_estimated"] > 0


@pytest.mark.asyncio
async def test_shift_report_json_csv_and_timezone(client, db):
    adm, body = await _house(client, db, "KT-402")
    hid = uuid.UUID(body["id"])
    disp = await user_session(client, db, login="rep-disp", password="DispPass-12345", role="DISPATCHER", house_ids=[hid])
    # Note and acknowledgment appear in the report
    assert (await client.post("/api/v1/shift-notes", headers=disp["headers"], json={"text": "Смена принята без замечаний"})).status_code == 201
    r = await client.get("/api/v1/reports/shift", headers=disp["headers"])
    assert r.status_code == 200, r.text
    rep = r.json()
    assert rep["role"] == "DISPATCHER" and rep["user"] == "rep-disp"
    for k in ("generated_at", "shift", "houses", "alarms", "actions", "skud", "energy", "notes", "kpis"):
        assert k in rep
    assert rep["shift"]["shift"] in ("day", "night") and rep["shift"]["timezone"] == "Asia/Yekaterinburg"
    assert rep["generated_at"].endswith("Z")
    assert rep["kpis"]["houses_total"] == 1 and rep["kpis"]["notes"] == 1
    assert any("Смена принята" in n["text"] for n in rep["notes"])
    assert len(rep["houses"]) == 1 and rep["houses"][0]["energy"]["source"] == "calculated"
    # Shift boundaries: 08:00–20:00 day and 20:00–08:00 night in the configured timezone
    from app.services.energy import shift_window
    d = shift_window(datetime(2026, 6, 1, 3, 0, tzinfo=timezone.utc), "Asia/Yekaterinburg")
    assert d["shift"] == "day" and (d["end"] - d["start"]) == timedelta(hours=12)
    n = shift_window(datetime(2026, 6, 1, 16, 0, tzinfo=timezone.utc), "Asia/Yekaterinburg")
    assert n["shift"] == "night" and n["start"] == datetime(2026, 6, 1, 15, 0, tzinfo=timezone.utc) and n["end"] == datetime(2026, 6, 2, 3, 0, tzinfo=timezone.utc)
    # Midnight crossing in another timezone (UTC): night shift 20:00 -> 08:00 next day
    n_utc = shift_window(datetime(2026, 6, 1, 23, 30, tzinfo=timezone.utc), "UTC")
    assert n_utc["shift"] == "night" and n_utc["start"] == datetime(2026, 6, 1, 20, 0, tzinfo=timezone.utc) and n_utc["end"] == datetime(2026, 6, 2, 8, 0, tzinfo=timezone.utc)
    # CSV structure: sections are numbered and include energy and notes
    rc = await client.get("/api/v1/reports/shift/export", headers=disp["headers"])
    assert rc.status_code == 200 and rc.headers["content-type"].startswith("text/csv")
    text = rc.text
    for marker in ("1. СОСТОЯНИЕ ОБЪЕКТОВ", "2. АВАРИИ", "3. ДЕЙСТВИЯ ДИСПЕТЧЕРА", "4. СКУД", "5. ЭНЕРГОЭФФЕКТИВНОСТЬ", "7. ЗАМЕТКИ СМЕНЫ", "KT-402", "Смена принята"):
        assert marker in text, marker
    # PDF is formed by the frontend; the backend endpoint points to that
    rp = await client.get("/api/v1/reports/shift/pdf", headers=disp["headers"])
    assert rp.status_code == 200 and "печать" in rp.text.lower() or "print" in rp.text.lower()
    # Dashboard summary and detail views work and return map coordinates
    rs = await client.get("/api/v1/dashboard/summary", headers=disp["headers"])
    assert rs.status_code == 200 and rs.json()["houses"][0]["map_x"] == 640 and rs.json()["houses"][0]["map_y"] == 280
    rd = await client.get(f"/api/v1/houses/{hid}", headers=disp["headers"])
    assert rd.status_code == 200
    dj = rd.json()
    assert dj["map_x"] == 640 and len(dj["boilers"]) == 2 and len(dj["parameters"]) == 9 and len(dj["cameras"]) == 4 and len(dj["access_points"]) == 4
    assert dj["parameters"][0]["source"] == "simulator" and tz_ok(dj["parameters"][0]["source_ts"])
    # Camera state never exposes secrets
    for secret in ("CAM-SECRET", "rtsp://", "SKUD-SECRET"):
        assert secret not in rd.text
    # Archive CSV export for events
    re = await client.get("/api/v1/events/export", headers=disp["headers"])
    assert re.status_code == 200 and re.headers["content-type"].startswith("text/csv")
    rk = await client.get("/api/v1/skud/export", headers=disp["headers"])
    assert rk.status_code == 200 and rk.headers["content-type"].startswith("text/csv")


def tz_ok(v) -> bool:
    return v is None or (isinstance(v, str) and (v.endswith("Z") or "+00:00" in v))


@pytest.mark.asyncio
async def test_notifications_retry_backoff_and_adapters(client, db, monkeypatch):
    from app.integrations.notifications.base import NotificationChannel, SendResult
    from app.integrations.notifications.dispatch import get_channel
    from app.services import notifications as notif
    from app.services.context import utcnow

    calls = {"n": 0}

    class FlakyChannel(NotificationChannel):
        channel = "email"

        async def send(self, *, recipient, subject, body):
            calls["n"] += 1
            # The first two attempts of each delivery fail, the third succeeds (per recipient)
            if calls["by_rcpt"].get(recipient, 0) < 2:
                calls["by_rcpt"][recipient] = calls["by_rcpt"].get(recipient, 0) + 1
                return SendResult(ok=False, message="временная ошибка SMTP")
            return SendResult(ok=True, message="sent")
    calls["by_rcpt"] = {}

    monkeypatch.setattr(notif, "get_channel", lambda name: FlakyChannel() if name == "email" else None)
    rule = notif.NotificationRule(code="t-rule", name="Тест", event_type="alarm", enabled=True, channels=["email"], recipients="a@example.local;b@example.local", template="{title}: {message} · {house}", throttle_seconds=0)
    db.add(rule)
    await db.commit()
    created = await notif.process_notification_request(db, {"event_type": "alarm", "house_id": None, "title": "Авария", "message": "Текст"})
    await db.commit()
    assert len(created) == 2 and all(d.status == "pending" for d in created)
    # Default SMTP adapter without SMTP_HOST reports a real failure (not success)
    r_no = await get_channel("email").send(recipient="x@example.local", subject="s", body="b")
    assert r_no.ok is False and "SMTP_HOST" in r_no.message
    # MAX adapter is disabled and never reports success
    r_max = await get_channel("max").send(recipient="x", subject="s", body="b")
    assert r_max.ok is False and "документац" in r_max.message.lower()
    # First attempt fails on both -> retrying with exponential backoff (base * 2^(n-1))
    from datetime import timedelta as td
    t0 = utcnow() + td(seconds=1)
    ids = [d.id for d in created]
    n1 = await notif.process_due_deliveries(db, now=t0)
    assert n1 == 2
    db.expire_all()
    d0 = await db.get(type(created[0]), ids[0])
    assert d0.status == "retrying" and d0.attempts == 1 and d0.last_error and d0.next_attempt_at is not None
    first_delay = (d0.next_attempt_at.replace(tzinfo=timezone.utc) - t0).total_seconds() if d0.next_attempt_at.tzinfo is None else (d0.next_attempt_at - t0).total_seconds()
    from app.core.config import get_settings
    assert round(first_delay) == get_settings().NOTIFY_RETRY_BASE_SECONDS
    # Before the next attempt time nothing is sent
    assert await notif.process_due_deliveries(db, now=t0 + td(seconds=1)) == 0
    # Second attempt fails again (calls total 3 after first attempt of both = 2) -> backoff doubles
    t1 = t0 + td(seconds=get_settings().NOTIFY_RETRY_BASE_SECONDS + 1)
    await notif.process_due_deliveries(db, now=t1)
    db.expire_all()
    from app.models.notifications import NotificationDelivery as _ND
    d0 = await db.get(_ND, ids[0])
    assert d0.status == "retrying" and d0.attempts == 2
    second_delay = (d0.next_attempt_at - t1)
    assert round(second_delay.total_seconds()) == get_settings().NOTIFY_RETRY_BASE_SECONDS * 2
    # Third attempt succeeds
    t2 = t1 + td(seconds=get_settings().NOTIFY_RETRY_BASE_SECONDS * 2 + 1)
    await notif.process_due_deliveries(db, now=t2)
    db.expire_all()
    d0 = await db.get(_ND, ids[0])
    assert d0.status == "sent" and d0.sent_at is not None and d0.last_error is None
    # Retry limit: a permanently failing channel becomes "failed" after NOTIFY_MAX_ATTEMPTS
    s = get_settings()
    original_send = FlakyChannel.send

    async def always_fail(self, *, recipient, subject, body):
        return SendResult(ok=False, message="постоянная ошибка")
    monkeypatch.setattr(FlakyChannel, "send", always_fail)
    created2 = await notif.process_notification_request(db, {"event_type": "alarm", "house_id": None, "title": "Авария 2", "message": "Текст"})
    await db.commit()
    ids2 = [d.id for d in created2]
    now = t0
    for _ in range(s.NOTIFY_MAX_ATTEMPTS + 2):
        await notif.process_due_deliveries(db, now=now)
        now = now + td(days=1)
    db.expire_all()
    dd = await db.get(_ND, ids2[0])
    assert dd.status == "failed" and dd.attempts == s.NOTIFY_MAX_ATTEMPTS
    # Outbox notification.requested creates deliveries through the background pass
    from app.services.outbox import enqueue_event
    from app.workers.outbox_publisher import run_background_once
    from sqlalchemy import func as safunc
    cnt_before = (await db.execute(select(safunc.count()).select_from(_ND))).scalar_one()
    enqueue_event(db, "notification.requested", None, {"event_type": "alarm", "house_id": None, "title": "Из outbox", "message": "Текст"})
    await db.commit()
    await run_background_once(db)
    after = (await db.execute(select(safunc.count()).select_from(_ND))).scalar_one()
    assert after >= cnt_before + 2


@pytest.mark.asyncio
async def test_web_entry_points_and_admin_assets(client, db):
    for path, marker in [("/admin/login", "Вход в админ-панель"), ("/login", "Вход в диспетчерскую"), ("/admin", "Админ-панель")]:
        r = await client.get(path)
        assert r.status_code == 200 and "text/html" in r.headers["content-type"], path
        assert marker in r.text and '<html lang="ru">' in r.text
    r = await client.get("/static/admin/admin.js")
    assert r.status_code == 200 and "/full" in r.text and "Idempotency" not in r.text
    for marker in ("/admin/notification-rules", "/admin/notification-deliveries", "/admin/notification-deliveries/test"):
        assert marker in r.text, marker
    r = await client.get("/static/admin/admin.css")
    assert r.status_code == 200
    # The admin login page calls the admin login endpoint; the user page calls the user login endpoint
    a = await client.get("/admin/login")
    assert "/api/v1/auth/' + REALM + '/login" in a.text and "REALM = \"admin\"" in a.text
    u = await client.get("/login")
    assert "REALM = \"user\"" in u.text
    # Dashboard page: served from the project's own generated HTML template (not the demo index.html)
    r = await client.get("/dashboard", follow_redirects=False)
    assert r.status_code == 200 and "text/html" in r.headers["content-type"]
    assert r.headers.get("cache-control") == "no-store"
    assert r"Диспетчерская котельных</title>" in r.text
    # The server HTML is generated from the demo index.html by backend/scripts/build_dashboard.py
    from pathlib import Path as _Path
    root = _Path(__file__).resolve().parents[3]
    demo = (root / "index.html").read_text(encoding="utf-8")
    server = (root / "backend" / "app" / "web" / "templates" / "dashboard.html").read_text(encoding="utf-8")
    from scripts.build_dashboard import render, TARGET
    assert TARGET == root / "backend" / "app" / "web" / "templates" / "dashboard.html"
    assert server == render(demo), "dashboard.html is stale: run python backend/scripts/build_dashboard.py"
    # The demo file stays the customer GitHub Pages demo: its own title and no server-only generated header
    assert r"— демо</title>" in demo and "Серверная версия панели" not in demo
    # Both pages keep the same single-file UI: server mode switches on only for /dashboard via http(s)
    for marker in ('id="demo-badge"', "const SERVER_MODE = document.documentElement.classList.contains('server-mode')", "function bootServer()"):
        assert marker in server, marker
    # Unknown API path returns the common error envelope with request id
    r = await client.get("/api/v1/no-such-endpoint")
    assert r.status_code == 404
    j = r.json()
    assert j["error"]["code"] == "NOT_FOUND" and j["error"]["request_id"] and r.headers.get("x-request-id") == j["error"]["request_id"]
    # Every response has a request id header
    assert (await client.get("/health/live")).headers.get("x-request-id")


@pytest.mark.asyncio
async def test_audit_log_fields_filtering_and_append_only(client, db):
    adm, body = await _house(client, db, "KT-403")
    r = await client.get("/api/v1/admin/audit-log?action=boiler_house.full_create", headers=adm["headers"])
    assert r.status_code == 200
    items = r.json()["items"]
    assert len(items) == 1
    a = items[0]
    for k in ("actor_id", "actor_role", "action", "entity_type", "entity_id", "house_id", "after_data", "request_id", "ip_address", "user_agent", "created_at"):
        assert k in a, k
    assert a["actor_role"] == "ADMIN" and a["after_data"]["code"] == "KT-403"
    # Login audit exists too, with masked fields only
    rl = await client.get("/api/v1/admin/audit-log?action=login", headers=adm["headers"])
    assert rl.json()["total"] >= 1
    # No update/delete endpoints on audit log
    assert (await client.patch("/api/v1/admin/audit-log", headers=adm["headers"], json={})).status_code in (404, 405)
    assert (await client.delete("/api/v1/admin/audit-log/x", headers=adm["headers"])).status_code in (404, 405)
    # Pagination and max page size
    assert (await client.get("/api/v1/admin/audit-log?page_size=1000", headers=adm["headers"])).status_code == 422
    # The append-only trigger rejects UPDATE/DELETE on the audit table (PostgreSQL)
    from sqlalchemy import text
    from app.core.config import get_settings
    if get_settings().DATABASE_URL.startswith("postgres"):
        from app.db.session import get_engine
        eng = get_engine()
        async with eng.connect() as conn:
            with pytest.raises(Exception):
                await conn.execute(text("UPDATE audit_log SET action='tampered' WHERE action='boiler_house.full_create'"))
            await conn.rollback()
            with pytest.raises(Exception):
                await conn.execute(text("DELETE FROM audit_log WHERE action='boiler_house.full_create'"))
            await conn.rollback()


@pytest.mark.asyncio
async def test_health_ready_and_data_persist_across_engine_restart(client, db):
    r = await client.get("/health/live")
    assert r.status_code == 200 and r.json() == {"status": "ok"}
    rr = await client.get("/health/ready")
    # PostgreSQL is available in integration tests; Redis may be unavailable -> 503 with postgres ok
    j = rr.json()
    assert j["postgres"] == "ok" and rr.status_code in (200, 503) and "redis" in j
    adm, body = await _house(client, db, "KT-404")
    # Simulate a process restart: dispose the engine and create a new one, then read the data back
    from app.db.session import dispose_engine
    await dispose_engine()
    r2 = await client.get(f"/api/v1/admin/boiler-houses/{body['id']}", headers=adm["headers"])
    assert r2.status_code == 200 and r2.json()["code"] == "KT-404"
    # Login session survives a restart too (stored in PostgreSQL)
    r3 = await client.get("/api/v1/admin/users", headers=adm["headers"])
    assert r3.status_code == 200


@pytest.mark.asyncio
async def test_seed_admin_and_demo_idempotent(client, db, clean_db, monkeypatch):
    from scripts.seed_admin import seed_admin
    from scripts.seed_demo import seed_demo
    # No built-in password: missing env values fail
    monkeypatch.delenv("ADMIN_LOGIN", raising=False)
    monkeypatch.delenv("ADMIN_PASSWORD", raising=False)
    with pytest.raises(SystemExit):
        await seed_admin()
    r1 = await seed_admin(login="root.admin", password="RootAdmin-123456", full_name="Главный администратор")
    assert r1["status"] == "created"
    r2 = await seed_admin(login="root.admin", password="RootAdmin-123456")
    assert r2["status"] == "exists"
    r = await client.post("/api/v1/auth/admin/login", json={"login": "root.admin", "password": "RootAdmin-123456"})
    assert r.status_code == 200 and r.json()["user"]["role"] == "ADMIN"
    # Demo data: refused when DEMO_MODE is false
    with pytest.raises(SystemExit):
        await seed_demo(demo_mode=False)
    res = await seed_demo(demo_mode=True, password="DemoPass-12345")
    assert res["summary"]["houses_created"] == 12 and res["summary"]["users_created"] == 4
    res2 = await seed_demo(demo_mode=True, password="DemoPass-12345")
    assert res2["summary"]["houses_created"] == 0 and res2["summary"]["houses_existing"] == 12 and res2["summary"]["users_created"] == 0
    from sqlalchemy import func
    assert (await db.execute(select(func.count()).select_from(BoilerHouse))).scalar_one() == 12
    assert (await db.execute(select(func.count()).select_from(Camera))).scalar_one() == 48
    assert (await db.execute(select(func.count()).select_from(AccessPoint))).scalar_one() == 48
    # 12 котельных × 9 параметров (8 технологических + газовый учёт gas_flow)
    assert (await db.execute(select(func.count()).select_from(__import__("app.models.telemetry", fromlist=["HouseParameter"]).HouseParameter))).scalar_one() == 108
    # Demo users can log in through the user login and see only assigned houses
    ru = await client.post("/api/v1/auth/user/login", json={"login": "demo.observer", "password": "DemoPass-12345"})
    assert ru.status_code == 200
    houses = (await client.get("/api/v1/houses", headers={"Authorization": "Bearer " + ru.json()["access_token"]})).json()
    assert sorted(h["code"] for h in houses) == ["KT-001", "KT-006"]
    rd = await client.post("/api/v1/auth/user/login", json={"login": "demo.dispatcher", "password": "DemoPass-12345"})
    houses_d = (await client.get("/api/v1/houses", headers={"Authorization": "Bearer " + rd.json()["access_token"]})).json()
    assert len(houses_d) == 6 and any(h["turbine"] for h in houses_d)
    # Simulator produces telemetry for the demo houses and readiness of the demo object
    from scripts.simulate import run_simulation
    stats = await run_simulation(ticks=1, interval=0, with_skud=True)
    assert stats["telemetry_ticks"] == 1 and stats["accepted"] >= 108
    rd2 = (await client.get("/api/v1/houses", headers={"Authorization": "Bearer " + rd.json()["access_token"]})).json()
    assert all(h["status"] == "normal" for h in rd2), [(h["code"], h["status"]) for h in rd2 if h["status"] != "normal"]
