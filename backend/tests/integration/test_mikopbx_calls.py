"""MikoPBX alarm calling: SPECIALIST users (notification-only), call fan-out, AJAM originate via background pass, audit without secrets."""
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from sqlalchemy import func, select

from app.core.config import get_settings
from app.models.accounts import AuditLog, User
from app.models.notifications import NotificationDelivery
from tests.conftest import admin_session, full_house_payload, user_session


async def _create_house(client, adm, code="KT-701"):
    r = await client.post("/api/v1/admin/boiler-houses/full", headers=adm["headers"], json=full_house_payload(code))
    assert r.status_code == 201, r.text
    return r.json()["id"]


@pytest.mark.asyncio
async def test_specialist_crud_notification_only_and_no_panel_access(client, db):
    adm = await admin_session(client, db)
    H = adm["headers"]
    # A specialist is created in the users list without a password: alarm calls only, no monitoring.
    r = await client.post("/api/v1/admin/users", headers=H, json={
        "login": "spec.ivanov", "full_name": "Иванов Иван (слесарь)", "role": "SPECIALIST",
        "phone": "+7 (900) 111-22-33", "alarm_call_enabled": True,
    })
    assert r.status_code == 201, r.text
    body = r.json()
    spec_id = body["id"]
    assert body["role"] == "SPECIALIST" and body["phone"] == "+79001112233" and body["alarm_call_enabled"] is True
    assert body["house_ids"] == []
    assert "password" not in r.text.lower() or "password_hash" not in r.text
    # No login is possible either through the user realm or the admin realm (and the password hash is unguessable)
    assert (await client.post("/api/v1/auth/user/login", json={"login": "spec.ivanov", "password": "anything-12345"})).status_code == 401
    assert (await client.post("/api/v1/auth/admin/login", json={"login": "spec.ivanov", "password": "anything-12345"})).status_code == 401
    # House access is not assigned to notification-only specialists
    hid = await _create_house(client, adm)
    assert (await client.put(f"/api/v1/admin/users/{spec_id}/house-access", headers=H, json={"house_ids": [hid]})).status_code == 422
    # Validation: call flag requires a phone; phones are validated; interactive roles still require a password
    assert (await client.post("/api/v1/admin/users", headers=H, json={"login": "spec.nophone", "full_name": "Без телефона", "role": "SPECIALIST", "alarm_call_enabled": True})).status_code == 422
    assert (await client.post("/api/v1/admin/users", headers=H, json={"login": "spec.badphone", "full_name": "Плохой номер", "role": "SPECIALIST", "phone": "abc;drop"})).status_code == 422
    assert (await client.post("/api/v1/admin/users", headers=H, json={"login": "disp.nopw", "full_name": "Без пароля", "role": "DISPATCHER"})).status_code == 422
    # A specialist without a phone can be created (e.g. listed for later); enabling the call requires a phone
    r2 = await client.post("/api/v1/admin/users", headers=H, json={"login": "spec.petrov", "full_name": "Петров Пётр", "role": "SPECIALIST"})
    assert r2.status_code == 201 and r2.json()["phone"] is None and r2.json()["alarm_call_enabled"] is False
    assert (await client.patch(f"/api/v1/admin/users/{r2.json()['id']}", headers=H, json={"alarm_call_enabled": True})).status_code == 422
    # Update phone and opt-in; list shows the specialist fields; audit has phone but no secrets
    ru = await client.patch(f"/api/v1/admin/users/{spec_id}", headers=H, json={"phone": "8 900 111 22 44", "alarm_call_enabled": True})
    assert ru.status_code == 200 and ru.json()["phone"] == "89001112244"
    lst = (await client.get("/api/v1/admin/users?role=SPECIALIST", headers=H)).json()
    assert lst["total"] >= 2 and all(u["role"] == "SPECIALIST" for u in lst["items"])
    au = (await db.execute(select(AuditLog).where(AuditLog.action == "user.create", AuditLog.entity_id == spec_id))).scalars().one()
    # Audit never stores the full phone number: the shared sanitizer masks long digit sequences.
    assert au.after_data["phone"] != "+79001112233" and "79001112233" not in str(au.after_data)
    assert au.after_data["alarm_call_enabled"] is True
    assert "password" not in str(au.after_data).lower()
    # Admin HTML exposes the SPECIALIST role and the phone/call fields
    page = (await client.get("/admin")).text
    assert "SPECIALIST" in page and "u-phone" in page and "u-call" in page
    js = (await client.get("/static/admin/admin.js")).text
    assert "SPECIALIST" in js and "alarm_call_enabled" in js


@pytest.mark.asyncio
async def test_alarm_call_fanout_only_active_specialists_and_delivery_log(client, db, monkeypatch):
    from app.integrations.notifications.base import NotificationChannel, SendResult
    from app.integrations.notifications.dispatch import CHANNELS
    from app.services import notifications as notif

    adm = await admin_session(client, db)
    H = adm["headers"]
    hid = await _create_house(client, adm, "KT-702")
    specs = {}
    for login, phone, active, enabled in [
        ("spec.a", "+79000000001", True, True),
        ("spec.b", "+79000000002", True, True),
        ("spec.off", "+79000000003", True, False),
        ("spec.inactive", "+79000000004", False, True),
    ]:
        r = await client.post("/api/v1/admin/users", headers=H, json={"login": login, "full_name": login, "role": "SPECIALIST", "phone": phone, "alarm_call_enabled": enabled, "is_active": active})
        assert r.status_code == 201, r.text
        specs[login] = r.json()["id"]
    # A monitoring user with a phone is NOT called: only SPECIALIST users participate in alarm calling
    r = await client.post("/api/v1/admin/users", headers=H, json={"login": "disp.phone", "password": "DispPass-12345", "full_name": "Диспетчер с телефоном", "role": "DISPATCHER", "phone": "+79000000005", "alarm_call_enabled": True})
    assert r.status_code == 201
    await notif.ensure_default_rules(db)
    # Fake MikoPBX channel: returns "queued" (call initiated, answer not confirmed)
    sent: list[str] = []

    class FakeCallChannel(NotificationChannel):
        channel = "miko_pbx"

        async def send(self, *, recipient, subject, body):
            sent.append(recipient)
            return SendResult(ok=True, status="queued", message=f"MikoPBX: Originate принят ({recipient}); ответ абонента не подтверждён")

    monkeypatch.setitem(CHANNELS, "miko_pbx", FakeCallChannel())
    created = await notif.process_notification_request(db, {"event_type": "alarm", "house_id": hid, "title": "Давление газа: alarm", "message": "Давление газа 1.2 кПа — ниже аварийного порога 1.4 кПа"})
    await db.commit()
    call_deliveries = [d for d in created if d.channel == "miko_pbx"]
    assert sorted(d.recipient for d in call_deliveries) == ["+79000000001", "+79000000002"]
    assert all(d.status == "pending" for d in call_deliveries)
    call_ids = [d.id for d in call_deliveries]
    n = await notif.process_due_deliveries(db, now=datetime.now(timezone.utc) + timedelta(seconds=1))
    assert n >= 2 and sorted(sent) == ["+79000000001", "+79000000002"]
    db.expire_all()
    for did in call_ids:
        dd = await db.get(NotificationDelivery, did)
        assert dd.status == "queued" and dd.sent_at is not None and dd.last_error is None
        assert "не подтверждён" in (dd.last_message or "")
    # Audit records each call attempt without the full alert body, without secrets and without plain phone numbers
    audits = list((await db.execute(select(AuditLog).where(AuditLog.action == "notification.call"))).scalars().all())
    assert len(audits) == 2
    assert all("7900000000" not in str(a.after_data) for a in audits)
    assert all(a.after_data["status"] == "queued" and a.after_data["channel"] == "miko_pbx" for a in audits)
    assert all("MIKO" not in str(a.after_data) and "password" not in str(a.after_data).lower() for a in audits)
    # Delivery log endpoint: scoped by house access, shows call_status (disabled by default) and call results
    disp = await user_session(client, db, login="calls.disp", password="DispPass-12345", role="DISPATCHER", house_ids=[hid])
    obs = await user_session(client, db, login="calls.obs", password="DispPass-12345", role="OBSERVER")
    r_disp = await client.get("/api/v1/notification-deliveries", headers=disp["headers"])
    assert r_disp.status_code == 200
    j = r_disp.json()
    assert j["call_status"] == {"enabled": False, "configured": False, "transport": "", "tts_enabled": False, "tts_voice": "", "tts_context": ""}
    assert len([x for x in j["items"] if x["channel"] == "miko_pbx"]) == 2
    assert all("body" in x and "last_message" in x for x in j["items"])
    # Observer without house access does not see house-bound deliveries
    r_obs = await client.get("/api/v1/notification-deliveries", headers=obs["headers"])
    assert r_obs.status_code == 200 and r_obs.json()["items"] == []
    # Rule with the call channel can be updated via the dashboard API
    call_rule = next(x for x in (await client.get("/api/v1/notification-rules", headers=disp["headers"])).json() if x["code"] == "call")
    assert call_rule["channels"] == ["miko_pbx"]
    sup = await user_session(client, db, login="calls.sup", password="SupPass-12345", role="SUPERVISOR", house_ids=[hid])
    rp = await client.patch(f"/api/v1/notification-rules/{call_rule['id']}", headers=sup["headers"], json={"channels": ["miko_pbx", "email"], "enabled": True})
    assert rp.status_code == 200 and rp.json()["channels"] == ["miko_pbx", "email"]


@pytest.mark.asyncio
async def test_mikopbx_ajam_end_to_end_background_and_disabled_state(client, db, monkeypatch):
    from app.integrations.notifications.dispatch import CHANNELS
    from app.integrations.notifications.mikopbx import MikoPbxCallChannel
    from app.services import notifications as notif
    from app.services.outbox import enqueue_event
    from app.workers.outbox_publisher import run_background_once

    s = get_settings()
    old = {k: getattr(s, k) for k in (
        "MIKO_PBX_ENABLED", "MIKO_PBX_TRANSPORT", "MIKO_PBX_SCHEME", "MIKO_PBX_HOST", "MIKO_PBX_PORT", "MIKO_PBX_USERNAME", "MIKO_PBX_PASSWORD",
        "MIKO_PBX_FROM_NUMBERS", "MIKO_PBX_ORIGINATE_MODE", "MIKO_PBX_ORIGINATE_CONTEXT", "MIKO_PBX_DIAL_PREFIX", "MIKO_PBX_ANSWER_CONTEXT",
        "MIKO_PBX_ANSWER_EXTEN", "MIKO_PBX_TIMEOUT_SECONDS", "MIKO_PBX_RING_TIMEOUT_SECONDS",
    )}
    adm = await admin_session(client, db)
    H = adm["headers"]
    hid = await _create_house(client, adm, "KT-703")
    r = await client.post("/api/v1/admin/users", headers=H, json={"login": "spec.e2e", "full_name": "Специалист ЭП", "role": "SPECIALIST", "phone": "+7 900 555-66-77", "alarm_call_enabled": True})
    assert r.status_code == 201, r.text
    await notif.ensure_default_rules(db)
    requests_seen: list[dict] = []

    def ajam(request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        requests_seen.append(params)
        if params.get("action") == "login":
            return httpx.Response(200, text="Response: Success\r\nMessage: Authentication accepted\r\n\r\n", headers={"Set-Cookie": "mansession_id=e2e; path=/"})
        if params.get("action") == "originate":
            assert "mansession_id=e2e" in request.headers.get("cookie", "")
            return httpx.Response(200, text="Response: Success\r\nMessage: Originate successfully queued\r\n\r\n")
        return httpx.Response(404)

    try:
        # 1) Real adapter enabled with a mocked AJAM transport: background pass creates and attempts the call
        s.MIKO_PBX_ENABLED = True
        s.MIKO_PBX_TRANSPORT = "ajam"
        s.MIKO_PBX_SCHEME = "http"
        s.MIKO_PBX_HOST = "pbx.example.local"
        s.MIKO_PBX_PORT = 0
        s.MIKO_PBX_USERNAME = "alarm-bot"
        s.MIKO_PBX_PASSWORD = "PbxSecret-987"
        s.MIKO_PBX_FROM_NUMBERS = "201,202"
        s.MIKO_PBX_ORIGINATE_MODE = "external"
        s.MIKO_PBX_ORIGINATE_CONTEXT = "callback-originate"
        s.MIKO_PBX_DIAL_PREFIX = ""
        monkeypatch.setitem(CHANNELS, "miko_pbx", MikoPbxCallChannel(http_transport=httpx.MockTransport(ajam)))
        enqueue_event(db, "notification.requested", uuid.UUID(hid), {"event_type": "alarm", "house_id": hid, "title": "Авария", "message": "Параметр вышел за аварийный порог"})
        await db.commit()
        await run_background_once(db, use_hub=False, heavy=False)
        rows = list((await db.execute(select(NotificationDelivery).where(NotificationDelivery.channel == "miko_pbx"))).scalars().all())
        assert len(rows) == 1
        d = rows[0]
        assert d.recipient == "+79005556677" and d.status == "queued" and d.attempts == 1
        assert "ответ абонента не подтверждён" in (d.last_message or "")
        assert d.last_error is None
        assert [p.get("action") for p in requests_seen] == ["login", "originate"]
        orig = requests_seen[1]
        assert orig["channel"] == "Local/79005556677@callback-originate/n"
        assert orig["exten"] == "hangup" and orig["context"] == "internal"
        assert orig["callerid"] in ("201", "202")
        assert orig["timeout"] == str(int(s.MIKO_PBX_RING_TIMEOUT_SECONDS * 1000))
        assert orig["async"] == "true" and orig["priority"] == "1"
        # No secret appears in delivery records, audit, or API responses
        assert "PbxSecret-987" not in (d.last_message or "") and "alarm-bot" not in (d.last_message or "")
        audit_rows = list((await db.execute(select(AuditLog).where(AuditLog.action == "notification.call"))).scalars().all())
        assert audit_rows and "PbxSecret-987" not in str(audit_rows[-1].after_data) and "alarm-bot" not in str(audit_rows[-1].after_data)
        disp = await user_session(client, db, login="calls.e2e.disp", password="DispPass-12345", role="DISPATCHER", house_ids=[hid])
        r_del = await client.get("/api/v1/notification-deliveries?channel=miko_pbx", headers=disp["headers"])
        assert r_del.status_code == 200
        assert r_del.json()["call_status"] == {"enabled": True, "configured": True, "transport": "ajam", "tts_enabled": False, "tts_voice": "", "tts_context": ""}
        assert "PbxSecret-987" not in r_del.text and "pbx.example.local" not in r_del.text
        # 2) Disabled by default: a new alarm creates a pending call record that is not attempted immediately,
        #    and the retry loop records an honest failure ("обзвон отключён") instead of success.
        s.MIKO_PBX_ENABLED = False
        monkeypatch.setitem(CHANNELS, "miko_pbx", MikoPbxCallChannel())
        rule = (await db.execute(select(notif.NotificationRule).where(notif.NotificationRule.code == "call"))).scalar_one()
        rule.throttle_seconds = 0
        await db.commit()
        created2 = await notif.process_notification_request(db, {"event_type": "alarm", "house_id": hid, "title": "Авария 2", "message": "Текст"})
        await db.commit()
        calls2 = [x for x in created2 if x.channel == "miko_pbx"]
        assert len(calls2) == 1 and calls2[0].status == "pending"
        call2_id = calls2[0].id
        # Outbox publisher does not attempt the call when MikoPBX is disabled
        enqueue_event(db, "notification.requested", uuid.UUID(hid), {"event_type": "alarm", "house_id": hid, "title": "Авария 3", "message": "Текст"})
        await db.commit()
        await run_background_once(db, use_hub=False, heavy=False)
        db.expire_all()
        db.expire_all()
        d2 = await db.get(NotificationDelivery, call2_id)
        # Either still pending or already retrying after process_due_deliveries in the same pass; never sent/queued
        assert d2.status in ("pending", "retrying") and d2.sent_at is None
        assert d2.last_error and "MIKO_PBX_ENABLED" in d2.last_error
    finally:
        for k, v in old.items():
            setattr(s, k, v)
