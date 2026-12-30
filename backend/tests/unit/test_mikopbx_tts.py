"""MikoPBX TTS unit tests: speech phrase from alerts, Originate parameters with the voice_announce context,
Phrase Studio (Piper) synthesis via REST v3, failure modes and the disabled-by-default behaviour."""
from types import SimpleNamespace

import httpx
import pytest

from app.integrations.notifications import mikopbx as mp


def _settings(**overrides):
    base = dict(
        MIKO_PBX_ENABLED=True, MIKO_PBX_TRANSPORT="ajam", MIKO_PBX_SCHEME="http", MIKO_PBX_HOST="pbx.local",
        MIKO_PBX_PORT=0, MIKO_PBX_VERIFY_TLS=True, MIKO_PBX_USERNAME="caller", MIKO_PBX_PASSWORD="secret",
        MIKO_PBX_FROM_NUMBERS="201,202", MIKO_PBX_ORIGINATE_MODE="external", MIKO_PBX_ORIGINATE_CONTEXT="callback-originate",
        MIKO_PBX_DIAL_PREFIX="", MIKO_PBX_ANSWER_CONTEXT="internal", MIKO_PBX_ANSWER_EXTEN="hangup",
        MIKO_PBX_TIMEOUT_SECONDS=3.0, MIKO_PBX_RING_TIMEOUT_SECONDS=30,
        MIKO_PBX_TTS_ENABLED=True, MIKO_PBX_TTS_API_URL="", MIKO_PBX_TTS_TOKEN="tts-token",
        MIKO_PBX_TTS_VOICE_ID="ru_RU-irina-medium", MIKO_PBX_TTS_SAMPLE_RATE="telephony",
        MIKO_PBX_TTS_VERIFY_TLS=True, MIKO_PBX_TTS_TIMEOUT_SECONDS=5.0, MIKO_PBX_TTS_CONTEXT="voice_announce",
        MIKO_PBX_TTS_PREFIX="alarm-tts-", MIKO_PBX_TTS_MAX_LEN=400,
    )
    base.update(overrides)
    obj = SimpleNamespace(**base)
    obj.mikopbx_from_number_list = [x.strip() for x in obj.MIKO_PBX_FROM_NUMBERS.split(",") if x.strip()]
    return obj


def test_tts_phrase_text_builds_speech_from_alert():
    s = _settings()
    text = mp.tts_phrase_text(title="Давление газа: alarm", message="Давление газа 1.2 кПа — ниже аварийного порога 1.4 кПа", house="Котельная №1", max_len=s.MIKO_PBX_TTS_MAX_LEN)
    assert text == "Котельная №1. Давление газа: alarm. Давление газа 1.2 кПа — ниже аварийного порога 1.4 кПа."
    # No duplication of the title inside the message and no markup
    t2 = mp.tts_phrase_text(title="Авария", message="<b>Котёл 1</b> остановлен", house="Северная")
    assert t2 == "Северная. Авария. Котёл 1 остановлен."
    # Long text is trimmed on a word boundary
    long = mp.tts_phrase_text(title="Тревога", message="слово " * 200, max_len=60)
    assert len(long) <= 62 and long.endswith("….")


def test_tts_api_url_and_token_fallbacks():
    s = _settings()
    assert mp.tts_api_base(s) == "http://pbx.local/pbxcore/api/v3/module-phrase-studio"
    assert mp.tts_api_base(_settings(MIKO_PBX_SCHEME="https")) == "https://pbx.local/pbxcore/api/v3/module-phrase-studio"
    assert mp.tts_api_base(_settings(MIKO_PBX_TTS_API_URL="https://pbx.local/custom/tts/")) == "https://pbx.local/custom/tts"
    assert mp.tts_token(s) == "tts-token"
    assert mp.tts_token(_settings(MIKO_PBX_TTS_TOKEN="")) == "secret"  # fallback to MIKO_PBX_PASSWORD
    assert mp.tts_enabled(_settings()) is True
    assert mp.tts_enabled(_settings(MIKO_PBX_TTS_ENABLED=False)) is False
    assert mp.tts_enabled(_settings(MIKO_PBX_ENABLED=False)) is False


def test_build_originate_params_with_tts_context_and_variables():
    s = _settings()
    p = mp.build_originate_params(s, "+79001234567", "201", tts_phrase_id=42)
    assert p["Channel"] == "Local/79001234567@callback-originate/n"
    assert p["Context"] == "voice_announce" and p["Exten"] == "alarm-tts-answer" and p["Priority"] == "1"
    assert "alarm-tts-phrase_id=42" in p["Variable"] and "alarm-tts-voice=ru_RU-irina-medium" in p["Variable"]
    assert p["Timeout"] == "30000" and p["CallerID"] == "201"
    # Internal mode keeps pt1c_cid and adds the TTS variables in the same comma-separated list
    p2 = mp.build_originate_params(_settings(MIKO_PBX_ORIGINATE_MODE="internal"), "+79001234567", "201", tts_phrase_id=7)
    assert p2["Channel"] == "Local/201@internal-originate" and p2["Context"] == "voice_announce" and p2["Exten"] == "alarm-tts-answer"
    assert p2["Variable"].startswith("pt1c_cid=79001234567,") and "alarm-tts-phrase_id=7" in p2["Variable"]
    # Without TTS the legacy answer context is kept
    p3 = mp.build_originate_params(s, "+79001234567", "201")
    assert p3["Context"] == "internal" and p3["Exten"] == "hangup" and "alarm-tts-phrase_id" not in p3.get("Variable", "")
    # decode_ami_variables reads the AMI/AJAM 'Variable:' list back (including escaped delimiters)
    decoded = mp.decode_ami_variables(mp.build_originate_params(s, "+79001234567", "201", tts_phrase_id=42)["Variable"])
    assert decoded["alarm-tts-phrase_id"] == "42" and decoded["alarm-tts-voice"] == "ru_RU-irina-medium"
    assert mp.decode_ami_variables("a=x\\k y\\e z,b=2") == {"a": "x, y= z", "b": "2"}


@pytest.mark.asyncio
async def test_tts_enabled_calls_phrase_studio_then_originate_with_tts_context(monkeypatch):
    s = _settings()
    monkeypatch.setattr(mp, "get_settings", lambda: s)
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path, dict(request.url.params), request.headers.get("authorization", ""), request.content.decode()))
        if request.url.path.endswith("/module-phrase-studio/phrases"):
            import json as _json
            body = _json.loads(request.content.decode())
            assert body == {"text": "Котельная №1. Давление газа: alarm. Ниже аварийного порога.", "voice_id": "ru_RU-irina-medium", "sample_rate": "telephony"}
            assert request.headers.get("authorization") == "Bearer tts-token"
            return httpx.Response(200, json={"success": True, "data": {"phrase_id": 15, "cached": False, "message": "generated"}})
        if request.url.path.endswith("/asterisk/rawman") and request.url.params.get("action") == "login":
            return httpx.Response(200, text="Response: Success\r\nMessage: Authentication accepted\r\n\r\n", headers={"Set-Cookie": "mansession_id=s1; path=/"})
        if request.url.path.endswith("/asterisk/rawman") and request.url.params.get("action") == "originate":
            assert request.url.params["context"] == "voice_announce" and request.url.params["exten"] == "alarm-tts-answer"
            assert "alarm-tts-phrase_id=15" in request.url.params["variable"] and "alarm-tts-voice=ru_RU-irina-medium" in request.url.params["variable"]
            return httpx.Response(200, text="Response: Success\r\nMessage: Originate successfully queued\r\n\r\n")
        return httpx.Response(404)

    ch = mp.MikoPbxCallChannel(http_transport=httpx.MockTransport(handler))
    res = await ch.send(recipient="+79001234567", subject="Авария", body="Давление газа: alarm. Ниже аварийного порога.", phrase_text="Котельная №1. Давление газа: alarm. Ниже аварийного порога.")
    assert res.ok is True and res.status == "queued"
    assert "TTS phrase #15" in res.message and "ответ абонента не подтверждён" in res.message
    paths = [c[1] for c in calls]
    assert paths[0].endswith("/pbxcore/api/v3/module-phrase-studio/phrases") and len(paths) == 3


@pytest.mark.asyncio
async def test_tts_failure_never_calls_without_phrase(monkeypatch):
    s = _settings()
    monkeypatch.setattr(mp, "get_settings", lambda: s)
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        if request.url.path.endswith("/module-phrase-studio/phrases"):
            return httpx.Response(409, json={"success": False, "messages": {"error": ["Engine is not installed"]}})
        return httpx.Response(200, text="Response: Success\r\nMessage: Originate successfully queued\r\n\r\n")

    ch = mp.MikoPbxCallChannel(http_transport=httpx.MockTransport(handler))
    res = await ch.send(recipient="+79001234567", subject="Авария", body="Текст тревоги")
    assert res.ok is False and "не установлен" in res.message
    assert all(p.endswith("/module-phrase-studio/phrases") for p in seen) and len(seen) == 1
    # Other TTS failure modes are mapped to clear messages
    for code, marker in [(401, "токен"), (404, "ModulePhraseStudio"), (500, "HTTP 500")]:
        def h2(request: httpx.Request, code=code) -> httpx.Response:
            return httpx.Response(code, json={})
        ch2 = mp.MikoPbxCallChannel(http_transport=httpx.MockTransport(h2))
        r2 = await ch2.send(recipient="+79001234567", subject="s", body="b")
        assert r2.ok is False and marker in r2.message, (code, r2.message)

    # Timeout
    def h3(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timeout", request=request)
    ch3 = mp.MikoPbxCallChannel(http_transport=httpx.MockTransport(h3))
    r3 = await ch3.send(recipient="+79001234567", subject="s", body="b")
    assert r3.ok is False and "таймаут" in r3.message.lower()


@pytest.mark.asyncio
async def test_tts_disabled_keeps_plain_originate(monkeypatch):
    s = _settings(MIKO_PBX_TTS_ENABLED=False)
    monkeypatch.setattr(mp, "get_settings", lambda: s)
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        if request.url.params.get("action") == "login":
            return httpx.Response(200, text="Response: Success\r\nMessage: Authentication accepted\r\n\r\n", headers={"Set-Cookie": "mansession_id=s1; path=/"})
        if request.url.params.get("action") == "originate":
            assert request.url.params["context"] == "internal" and request.url.params["exten"] == "hangup"
            return httpx.Response(200, text="Response: Success\r\nMessage: Originate successfully queued\r\n\r\n")
        return httpx.Response(404)

    ch = mp.MikoPbxCallChannel(http_transport=httpx.MockTransport(handler))
    res = await ch.send(recipient="+79001234567", subject="s", body="b")
    assert res.ok is True and all("module-phrase-studio" not in p for p in seen)
