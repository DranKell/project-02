"""Admin panel: notification delivery log and test send (email via SMTP channel / MikoPBX call with TTS)."""
import uuid

import httpx
import pytest
from sqlalchemy import select

from tests.conftest import admin_session


@pytest.mark.asyncio
async def test_admin_delivery_log_and_test_email(client, db, monkeypatch):
    from app.integrations.notifications import email_smtp as em
    from app.integrations.notifications.base import SendResult
    from app.models.notifications import NotificationDelivery

    adm = await admin_session(client, db)
    # No token -> 401
    assert (await client.get("/api/v1/admin/notification-deliveries")).status_code == 401
    assert (await client.post("/api/v1/admin/notification-deliveries/test", json={"channel": "email"})).status_code == 401
    # Validation of the test send
    r = await client.post("/api/v1/admin/notification-deliveries/test", headers=adm["headers"], json={"channel": "email"})
    assert r.status_code == 422
    r = await client.post("/api/v1/admin/notification-deliveries/test", headers=adm["headers"], json={"channel": "sms", "recipient": "x@example.local"})
    assert r.status_code == 422
    # Successful test email: delivery created in the background and visible in the log
    calls = []

    async def fake_send(self, *, recipient, subject, body, phrase_text=None):
        calls.append((recipient, subject, body))
        return SendResult(ok=True, message="251 OK")

    monkeypatch.setattr(em.SmtpEmailChannel, "send", fake_send)
    r = await client.post("/api/v1/admin/notification-deliveries/test", headers=adm["headers"], json={"channel": "email", "recipient": "ops@example.local", "title": "Тест связи", "message": "Проверка SMTP"})
    assert r.status_code == 202, r.text
    j = r.json()
    assert j["queued"] == 1 and j["channel"] == "email" and len(j["delivery_ids"]) == 1
    assert calls == [("ops@example.local", "Тест связи", "Проверка SMTP")]
    log = await client.get("/api/v1/admin/notification-deliveries?limit=50", headers=adm["headers"])
    assert log.status_code == 200
    items = log.json()["items"]
    row = next(x for x in items if x["id"] == j["delivery_ids"][0])
    assert row["channel"] == "email" and row["status"] == "sent" and row["attempts"] == 1 and row["recipient"] == "ops@example.local"
    assert log.json()["call_status"]["tts_enabled"] is False
    # Audit of the test send
    from app.models.accounts import AuditLog

    au = list((await db.execute(select(AuditLog).where(AuditLog.action == "notification.test_send"))).scalars().all())
    assert len(au) == 1 and au[0].actor_login == "admin" and au[0].after_data["channel"] == "email" and au[0].after_data["count"] == 1
    # Real channel without SMTP_HOST: failure is recorded honestly (not sent)
    monkeypatch.undo()
    r2 = await client.post("/api/v1/admin/notification-deliveries/test", headers=adm["headers"], json={"channel": "email", "recipient": "ops@example.local"})
    assert r2.status_code == 202
    did = r2.json()["delivery_ids"][0]
    db.expire_all()
    d = (await db.execute(select(NotificationDelivery).where(NotificationDelivery.id == uuid.UUID(did)))).scalar_one()
    assert d.status == "retrying" and d.attempts == 1 and "SMTP_HOST" in (d.last_error or "")
    # Filter by channel
    log2 = await client.get("/api/v1/admin/notification-deliveries?channel=miko_pbx", headers=adm["headers"])
    assert log2.status_code == 200 and all(x["channel"] == "miko_pbx" for x in log2.json()["items"])


@pytest.mark.asyncio
async def test_admin_test_call_uses_tts_and_honest_status(client, db, monkeypatch):
    import app.integrations.notifications.mikopbx as mp
    from app.core.config import get_settings
    from app.integrations.notifications.dispatch import CHANNELS
    from tests.conftest import full_house_payload

    s = get_settings()
    overrides = {
        "MIKO_PBX_ENABLED": True, "MIKO_PBX_TRANSPORT": "ajam", "MIKO_PBX_SCHEME": "http", "MIKO_PBX_HOST": "pbx.example",
        "MIKO_PBX_PORT": 8088, "MIKO_PBX_USERNAME": "ami", "MIKO_PBX_PASSWORD": "ami-secret", "MIKO_PBX_FROM_NUMBERS": "201",
        "MIKO_PBX_TIMEOUT_SECONDS": 2.0, "MIKO_PBX_RING_TIMEOUT_SECONDS": 20,
        "MIKO_PBX_TTS_ENABLED": True, "MIKO_PBX_TTS_API_URL": "http://pbx.example/pbxcore/api/v3/module-phrase-studio",
        "MIKO_PBX_TTS_TOKEN": "tts-bearer", "MIKO_PBX_TTS_VOICE_ID": "ru_RU-irina-medium", "MIKO_PBX_TTS_SAMPLE_RATE": "telephony",
    }
    old = {k: getattr(s, k) for k in overrides}
    for k, v in overrides.items():
        setattr(s, k, v)
    try:
        adm = await admin_session(client, db)
        # A specialist to call when no explicit number is given
        await client.post("/api/v1/admin/users", headers=adm["headers"], json={"login": "test.spec", "full_name": "Тест Спец", "role": "SPECIALIST", "phone": "+7 900 555-44-33", "alarm_call_enabled": True})
        seen = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/module-phrase-studio/phrases"):
                seen.append(("tts", request.content.decode()))
                return httpx.Response(200, json={"success": True, "data": {"phrase_id": 5, "cached": True}})
            if request.url.params.get("action") == "login":
                return httpx.Response(200, text="Response: Success\r\nMessage: Authentication accepted\r\n\r\n", headers={"Set-Cookie": "mansession_id=t; path=/"})
            if request.url.params.get("action") == "originate":
                seen.append(("originate", dict(request.url.params)))
                return httpx.Response(200, text="Response: Success\r\nMessage: Originate successfully queued\r\n\r\n")
            return httpx.Response(404)

        monkeypatch.setitem(CHANNELS, "miko_pbx", mp.MikoPbxCallChannel(http_transport=httpx.MockTransport(handler)))
        r = await client.post("/api/v1/admin/notification-deliveries/test", headers=adm["headers"], json={"channel": "miko_pbx", "title": "Проверка обзвона", "message": "Это тестовый звонок"})
        assert r.status_code == 202, r.text
        j = r.json()
        assert j["queued"] == 1 and j["call_status"]["tts_enabled"] is True and j["call_status"]["tts_voice"] == "ru_RU-irina-medium"
        assert seen[0][0] == "tts" and "Это тестовый звонок" in seen[0][1]
        orig = seen[1][1]
        assert seen[1][0] == "originate" and orig["context"] == "voice_announce" and "alarm-tts-phrase_id=5" in orig["variable"]
        assert orig["channel"] == "Local/79005554433@callback-originate/n"
        log = (await client.get("/api/v1/admin/notification-deliveries?channel=miko_pbx", headers=adm["headers"])).json()
        row = next(x for x in log["items"] if x["id"] == j["delivery_ids"][0])
        assert row["status"] == "queued" and "TTS phrase #5" in (row["last_message"] or "") and "ответ абонента не подтверждён" in (row["last_message"] or "")
        # Explicit invalid phone -> 422
        rb = await client.post("/api/v1/admin/notification-deliveries/test", headers=adm["headers"], json={"channel": "miko_pbx", "recipient": "abc"})
        assert rb.status_code == 422
        # Disabled MikoPBX: no call is claimed, failure is recorded
        s.MIKO_PBX_ENABLED = False
        r3 = await client.post("/api/v1/admin/notification-deliveries/test", headers=adm["headers"], json={"channel": "miko_pbx", "recipient": "+79001112233"})
        assert r3.status_code == 202
        db.expire_all()
        from app.models.notifications import NotificationDelivery

        d3 = list((await db.execute(select(NotificationDelivery).where(NotificationDelivery.id == uuid.UUID(r3.json()["delivery_ids"][0])))).scalars().all())[0]
        assert d3.status == "retrying" and "отключён" in (d3.last_error or "")
    finally:
        for k, v in old.items():
            setattr(s, k, v)
    _ = full_house_payload
