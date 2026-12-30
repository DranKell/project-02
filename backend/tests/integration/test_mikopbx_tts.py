"""Integration: MikoPBX alarm calling with TTS — the alert phrase is synthesized via Phrase Studio (Piper) and
the answered call plays it through the voice_announce context; message without "***" for secret/token words."""
import json
import uuid
from datetime import datetime, timezone

import httpx
import pytest
from sqlalchemy import select

from app.core.config import get_settings
from app.models.notifications import NotificationDelivery
from tests.conftest import admin_session, full_house_payload


def _enable_tts_env(monkeypatch):
    env = {
        "MIKO_PBX_ENABLED": "true", "MIKO_PBX_TRANSPORT": "ajam", "MIKO_PBX_SCHEME": "http", "MIKO_PBX_HOST": "pbx.example",
        "MIKO_PBX_PORT": "8088", "MIKO_PBX_USERNAME": "ami", "MIKO_PBX_PASSWORD": "ami-secret", "MIKO_PBX_FROM_NUMBERS": "201",
        "MIKO_PBX_TIMEOUT_SECONDS": "2", "MIKO_PBX_RING_TIMEOUT_SECONDS": "20",
        "MIKO_PBX_TTS_ENABLED": "true", "MIKO_PBX_TTS_API_URL": "http://pbx.example/pbxcore/api/v3/module-phrase-studio",
        "MIKO_PBX_TTS_TOKEN": "tts-bearer", "MIKO_PBX_TTS_VOICE_ID": "ru_RU-irina-medium", "MIKO_PBX_TTS_SAMPLE_RATE": "telephony",
        "MIKO_PBX_TTS_CONTEXT": "voice_announce", "MIKO_PBX_TTS_PREFIX": "alarm-tts-",
    }
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    s = get_settings()
    for k, v in env.items():
        monkeypatch.setattr(s, k, v, raising=False)
    return s


@pytest.mark.asyncio
async def test_alarm_call_synthesizes_alert_phrase_and_originates_with_tts_context(client, db, monkeypatch):
    import app.integrations.notifications.mikopbx as mp
    from app.services import notifications as notif
    from app.workers.outbox_publisher import run_background_once

    s = _enable_tts_env(monkeypatch)
    adm = await admin_session(client, db)
    r0 = await client.post("/api/v1/admin/boiler-houses/full", headers=adm["headers"], json=full_house_payload("KT-715"))
    assert r0.status_code == 201, r0.text
    hid = uuid.UUID(r0.json()["id"])
    # A SPECIALIST with a phone and the call flag
    rs = await client.post("/api/v1/admin/users", headers=adm["headers"], json={"login": "tts.spec", "full_name": "Специалист TTS", "role": "SPECIALIST", "phone": "+7 900 777-88-99", "alarm_call_enabled": True})
    assert rs.status_code == 201, rs.text
    await notif.ensure_default_rules(db)
    # Make the call rule immediate for the test
    call_rule = (await db.execute(select(notif.NotificationRule).where(notif.NotificationRule.code == "call"))).scalar_one()
    call_rule.throttle_seconds = 0
    await db.commit()
    calls: list[tuple[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/module-phrase-studio/phrases"):
            body = json.loads(request.content.decode())
            calls.append(("tts", body))
            assert request.headers.get("authorization") == "Bearer tts-bearer"
            assert body["voice_id"] == "ru_RU-irina-medium" and body["sample_rate"] == "telephony"
            return httpx.Response(200, json={"success": True, "data": {"phrase_id": 77, "cached": False}})
        action = request.url.params.get("action")
        if action == "login":
            return httpx.Response(200, text="Response: Success\r\nMessage: Authentication accepted\r\n\r\n", headers={"Set-Cookie": "mansession_id=tt; path=/"})
        if action == "originate":
            calls.append(("originate", dict(request.url.params)))
            return httpx.Response(200, text="Response: Success\r\nMessage: Originate successfully queued\r\n\r\n")
        return httpx.Response(404)

    monkeypatch.setattr(mp, "mikopbx_channel", mp.MikoPbxCallChannel(http_transport=httpx.MockTransport(handler)))
    from app.integrations.notifications.dispatch import CHANNELS

    monkeypatch.setitem(CHANNELS, "miko_pbx", mp.mikopbx_channel)
    # An alert phrase containing the words "секрет"/"пароль"/"token" must stay intact in the spoken text
    from app.services.outbox import enqueue_event

    enqueue_event(db, "notification.requested", hid, {
        "event_type": "alarm", "house_id": str(hid), "house_full": "Новая",
        "title": "Пароль / токен: авария", "message": "Давление газа 1.2 кПа — ниже порога, проверьте котёл",
    })
    await db.commit()
    res = await run_background_once(db, use_hub=False, heavy=False, healthchecks=False)
    assert res["outbox_published"] >= 1
    assert calls and calls[0][0] == "tts"
    body = calls[0][1]
    assert body["text"] == "Новая. Пароль / токен: авария. Давление газа 1.2 кПа — ниже порога, проверьте котёл."
    assert "***" not in body["text"]
    orig = calls[1][1]
    assert calls[1][0] == "originate"
    assert orig["context"] == "voice_announce" and orig["exten"] == "alarm-tts-answer"
    assert "alarm-tts-phrase_id=77" in orig["variable"] and "alarm-tts-voice=ru_RU-irina-medium" in orig["variable"]
    assert orig["async"] == "true" and orig["timeout"] == "20000"
    rows = list((await db.execute(select(NotificationDelivery).where(NotificationDelivery.channel == "miko_pbx", NotificationDelivery.house_id == hid))).scalars().all())
    assert len(rows) == 1
    d = rows[0]
    assert d.status == "queued" and d.recipient == "+79007778899"
    assert "TTS phrase #77" in (d.last_message or "") and "ответ абонента не подтверждён" in (d.last_message or "")
    # The phone is not written in clear text to the audit record
    from app.models.accounts import AuditLog

    au = list((await db.execute(select(AuditLog).where(AuditLog.action == "notification.call"))).scalars().all())
    assert au and "79007778899" not in json.dumps(au[0].after_data, ensure_ascii=False)
    # Delivery log API shows the TTS state in the public call status (a dashboard user of this house)
    from tests.conftest import user_session

    u = await user_session(client, db, login="tts-disp", password="DispPass-12345", role="DISPATCHER", house_ids=[hid])
    rl = await client.get("/api/v1/notification-deliveries", headers=u["headers"])
    assert rl.status_code == 200
    assert rl.json()["call_status"]["tts_enabled"] is True and rl.json()["call_status"]["tts_voice"] == "ru_RU-irina-medium"
    assert any(x["channel"] == "miko_pbx" and x["status"] == "queued" for x in rl.json()["items"])


@pytest.mark.asyncio
async def test_tts_enabled_but_engine_missing_fails_delivery_without_originate(client, db, monkeypatch):
    import app.integrations.notifications.mikopbx as mp
    from app.services import notifications as notif
    from app.workers.outbox_publisher import run_background_once

    _enable_tts_env(monkeypatch)
    adm = await admin_session(client, db)
    r0 = await client.post("/api/v1/admin/boiler-houses/full", headers=adm["headers"], json=full_house_payload("KT-716"))
    hid = uuid.UUID(r0.json()["id"])
    await client.post("/api/v1/admin/users", headers=adm["headers"], json={"login": "tts.spec2", "full_name": "Спец 2", "role": "SPECIALIST", "phone": "+7 900 111-22-33", "alarm_call_enabled": True})
    await notif.ensure_default_rules(db)
    call_rule = (await db.execute(select(notif.NotificationRule).where(notif.NotificationRule.code == "call"))).scalar_one()
    call_rule.throttle_seconds = 0
    await db.commit()
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        if request.url.path.endswith("/module-phrase-studio/phrases"):
            return httpx.Response(404)
        return httpx.Response(200, text="Response: Success\r\nMessage: Originate successfully queued\r\n\r\n")

    monkeypatch.setattr(mp, "mikopbx_channel", mp.MikoPbxCallChannel(http_transport=httpx.MockTransport(handler)))
    from app.integrations.notifications.dispatch import CHANNELS

    monkeypatch.setitem(CHANNELS, "miko_pbx", mp.mikopbx_channel)
    from app.services.outbox import enqueue_event

    enqueue_event(db, "notification.requested", hid, {"event_type": "alarm", "house_id": str(hid), "house_full": "Новая", "title": "Авария", "message": "Давление газа ниже порога"})
    await db.commit()
    await run_background_once(db, use_hub=False, heavy=False, healthchecks=False)
    # Only the TTS request happened: no call without the phrase
    assert seen and all(p.endswith("/module-phrase-studio/phrases") for p in seen)
    rows = list((await db.execute(select(NotificationDelivery).where(NotificationDelivery.channel == "miko_pbx", NotificationDelivery.house_id == hid))).scalars().all())
    assert len(rows) == 1
    d = rows[0]
    assert d.status in ("retrying", "failed") and d.attempts == 1
    assert "ModulePhraseStudio" in (d.last_error or "") and "не установлен" in (d.last_error or "")
