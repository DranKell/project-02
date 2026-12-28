"""MikoPBX alarm calling unit tests: config validation, Originate parameters, phone normalization, response classification."""
from types import SimpleNamespace

import pytest

from app.integrations.notifications import mikopbx as mp
from app.integrations.notifications.base import NotificationChannel, SendResult


def _settings(**overrides):
    base = dict(
        MIKO_PBX_ENABLED=True, MIKO_PBX_TRANSPORT="ajam", MIKO_PBX_SCHEME="http", MIKO_PBX_HOST="pbx.local",
        MIKO_PBX_PORT=0, MIKO_PBX_VERIFY_TLS=True, MIKO_PBX_USERNAME="caller", MIKO_PBX_PASSWORD="secret",
        MIKO_PBX_FROM_NUMBERS="201,202", MIKO_PBX_ORIGINATE_MODE="external", MIKO_PBX_ORIGINATE_CONTEXT="callback-originate",
        MIKO_PBX_DIAL_PREFIX="", MIKO_PBX_ANSWER_CONTEXT="internal", MIKO_PBX_ANSWER_EXTEN="hangup",
        MIKO_PBX_TIMEOUT_SECONDS=3.0, MIKO_PBX_RING_TIMEOUT_SECONDS=30,
    )
    base.update(overrides)
    obj = SimpleNamespace(**base)
    obj.mikopbx_from_number_list = [x.strip() for x in obj.MIKO_PBX_FROM_NUMBERS.split(",") if x.strip()]
    return obj


def test_normalize_phone():
    assert mp.normalize_phone("+7 (900) 123-45-67") == "+79001234567"
    assert mp.normalize_phone(" 8 900 123 45 67 ") == "89001234567"
    assert mp.normalize_phone("201") == "201"
    for bad in [None, "", "abc", "12", "123456789012345678901234", "123;rm -rf /", "+7-900-abc"]:
        assert mp.normalize_phone(bad) is None, bad


def test_validate_config_disabled_and_missing():
    s = _settings(MIKO_PBX_ENABLED=False)
    assert "отключён" in mp.validate_config(s)
    assert "MIKO_PBX_HOST" in mp.validate_config(_settings(MIKO_PBX_HOST=""))
    assert "MIKO_PBX_USERNAME" in mp.validate_config(_settings(MIKO_PBX_PASSWORD=""))
    assert "MIKO_PBX_FROM_NUMBERS" in mp.validate_config(_settings(MIKO_PBX_FROM_NUMBERS=""))
    assert "MIKO_PBX_FROM_NUMBERS" in mp.validate_config(_settings(MIKO_PBX_FROM_NUMBERS="201,abc"))
    assert "MIKO_PBX_ORIGINATE_MODE" in mp.validate_config(_settings(MIKO_PBX_ORIGINATE_MODE="weird"))
    assert "MIKO_PBX_ORIGINATE_CONTEXT" in mp.validate_config(_settings(MIKO_PBX_ORIGINATE_CONTEXT="bad context!"))
    assert "MIKO_PBX_DIAL_PREFIX" in mp.validate_config(_settings(MIKO_PBX_DIAL_PREFIX="9x"))
    assert "MIKO_PBX_TRANSPORT" in mp.validate_config(_settings(MIKO_PBX_TRANSPORT="rest"))
    assert mp.validate_config(_settings()) is None
    assert mp.validate_config(_settings(MIKO_PBX_TRANSPORT="ami", MIKO_PBX_ORIGINATE_MODE="internal")) is None


def test_build_originate_params_external_and_internal():
    s = _settings(MIKO_PBX_DIAL_PREFIX="9")
    p = mp.build_originate_params(s, "+79001234567", "201")
    assert p["Channel"] == "Local/979001234567@callback-originate/n"
    assert p["Context"] == "internal" and p["Exten"] == "hangup" and p["Priority"] == "1"
    assert p["CallerID"] == "201" and p["Timeout"] == "30000" and p["Async"] == "true"
    assert "\n" not in "".join(p.values())
    # Official MikoPBX documented Originate scheme for internal-originate
    s2 = _settings(MIKO_PBX_ORIGINATE_MODE="internal")
    p2 = mp.build_originate_params(s2, "+79001234567", "202")
    assert p2["Channel"] == "Local/202@internal-originate"
    assert p2["Context"] == "all_peers" and p2["Exten"] == "79001234567"
    assert p2["CallerID"] == "202" and p2["Variable"] == "pt1c_cid=79001234567"


def test_choose_from_number_stable_and_from_list():
    s = _settings()
    nums = s.mikopbx_from_number_list
    a = mp.choose_from_number("+79001234567", nums)
    assert a == mp.choose_from_number("+79001234567", nums)
    assert a in nums
    picks = {mp.choose_from_number(f"+790000000{i:02d}", nums) for i in range(40)}
    assert picks == set(nums)  # both configured numbers are used


def test_judge_originate_only_explicit_queue_is_success():
    assert mp._judge_originate({"response": "Success", "message": "Originate successfully queued"})[0] is True
    ok, msg = mp._judge_originate({"response": "Error", "message": "Originate failed"})
    assert ok is False and "Originate failed" in msg
    ok, msg = mp._judge_originate({"response": "Error", "message": "Permission denied"})
    assert ok is False
    # A vague Success must not be treated as a confirmed call
    ok, msg = mp._judge_originate({"response": "Success", "message": "Something"})
    assert ok is False and "неожиданный" in msg
    assert mp._judge_originate({"response": "Success", "message": "Originate failure"})[0] is False
    assert mp._judge_originate({})[0] is False


@pytest.mark.asyncio
async def test_channel_disabled_by_default_returns_failure(monkeypatch):
    s = _settings(MIKO_PBX_ENABLED=False)
    monkeypatch.setattr(mp, "get_settings", lambda: s)
    res = await mp.MikoPbxCallChannel().send(recipient="+79001234567", subject="s", body="b")
    assert res.ok is False and "MIKO_PBX_ENABLED" in res.message


@pytest.mark.asyncio
async def test_channel_rejects_bad_phone_without_network(monkeypatch):
    s = _settings()
    monkeypatch.setattr(mp, "get_settings", lambda: s)
    res = await mp.MikoPbxCallChannel().send(recipient="not-a-phone", subject="s", body="b")
    assert res.ok is False and "номер" in res.message.lower()


@pytest.mark.asyncio
async def test_channel_calls_ajam_and_never_claims_answer(monkeypatch):
    """AJAM: login -> originate with the same cookie jar; a queued originate is ok with status='queued'."""
    import httpx

    s = _settings()
    monkeypatch.setattr(mp, "get_settings", lambda: s)
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path, dict(request.url.params), request.headers.get("cookie", "")))
        action = request.url.params.get("action")
        if action == "login":
            assert request.url.params["username"] == "caller" and request.url.params["secret"] == "secret"
            return httpx.Response(200, text="Response: Success\r\nMessage: Authentication accepted\r\n\r\n", headers={"Set-Cookie": "mansession_id=abc123; path=/"})
        if action == "originate":
            assert "mansession_id=abc123" in request.headers.get("cookie", "")
            assert request.url.params["channel"] == "Local/79001234567@callback-originate/n"
            assert request.url.params["exten"] == "hangup" and request.url.params["context"] == "internal"
            assert request.url.params["callerid"] in ("201", "202")
            return httpx.Response(200, text="Response: Success\r\nMessage: Originate successfully queued\r\n\r\n")
        return httpx.Response(404)

    ch = mp.MikoPbxCallChannel(http_transport=httpx.MockTransport(handler))
    res = await ch.send(recipient="+7 (900) 123-45-67", subject="s", body="b")
    assert res.ok is True and res.status == "queued"
    assert "ответ абонента не подтверждён" in res.message
    assert "secret" not in res.message
    assert [x[0] for x in seen] == ["/asterisk/rawman", "/asterisk/rawman"]


@pytest.mark.asyncio
async def test_channel_ajam_denied_login_and_error_originate(monkeypatch):
    import httpx

    s = _settings(MIKO_PBX_ORIGINATE_MODE="internal")
    monkeypatch.setattr(mp, "get_settings", lambda: s)

    def login_denied(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="Response: Error\r\nMessage: Authentication failed\r\n\r\n")

    ch = mp.MikoPbxCallChannel(http_transport=httpx.MockTransport(login_denied))
    res = await ch.send(recipient="+79001234567", subject="s", body="b")
    assert res.ok is False and "вход отклонён" in res.message and "secret" not in res.message

    def orig_failed(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("action") == "login":
            return httpx.Response(200, text="Response: Success\r\n\r\n", headers={"Set-Cookie": "mansession_id=x; path=/"})
        assert request.url.params["channel"].startswith("Local/20")
        return httpx.Response(200, text="Response: Error\r\nMessage: Originate failed\r\n\r\n")

    ch2 = mp.MikoPbxCallChannel(http_transport=httpx.MockTransport(orig_failed))
    res2 = await ch2.send(recipient="+79001234567", subject="s", body="b")
    assert res2.ok is False and "отклонила Originate" in res2.message


@pytest.mark.asyncio
async def test_channel_network_error_is_failure(monkeypatch):
    import httpx

    s = _settings()
    monkeypatch.setattr(mp, "get_settings", lambda: s)

    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    ch = mp.MikoPbxCallChannel(http_transport=httpx.MockTransport(boom))
    res = await ch.send(recipient="+79001234567", subject="s", body="b")
    assert res.ok is False and "недоступен" in res.message


@pytest.mark.asyncio
async def test_channel_ami_originate_over_tcp(monkeypatch):
    """Raw AMI transport: Login -> Originate, explicit queued response; secret never echoed."""
    import asyncio

    s = _settings(MIKO_PBX_TRANSPORT="ami", MIKO_PBX_ORIGINATE_MODE="internal")
    monkeypatch.setattr(mp, "get_settings", lambda: s)
    received: list[str] = []

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        try:
            writer.write(b"Asterisk Call Manager/5.0.4\r\n")
            await writer.drain()
            while True:
                buf = b""
                while not buf.endswith(b"\r\n\r\n"):
                    chunk = await asyncio.wait_for(reader.read(2048), timeout=3)
                    if not chunk:
                        return
                    buf += chunk
                text = buf.decode()
                received.append(text)
                action = next((ln.split(":", 1)[1].strip() for ln in text.split("\r\n") if ln.lower().startswith("action:")), "")
                if action == "Login":
                    writer.write(b"Response: Success\r\nMessage: Authentication accepted\r\n\r\n")
                elif action == "Originate":
                    writer.write(b"Response: Success\r\nMessage: Originate successfully queued\r\n\r\n")
                await writer.drain()
        finally:
            writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    s.MIKO_PBX_HOST = "127.0.0.1"
    s.MIKO_PBX_PORT = port
    try:
        ch = mp.MikoPbxCallChannel()
        res = await ch.send(recipient="+79001234567", subject="s", body="b")
    finally:
        server.close()
        await server.wait_closed()
    assert res.ok is True and res.status == "queued" and "ответ абонента не подтверждён" in res.message
    joined = "\n".join(received)
    assert "Action: Login" in joined and "Username: caller" in joined and "Secret: secret" in joined
    assert "Action: Originate" in joined and ("Channel: Local/201@internal-originate" in joined or "Channel: Local/202@internal-originate" in joined)
    assert "Context: all_peers" in joined and "Exten: 79001234567" in joined and "Variable: pt1c_cid=79001234567" in joined
    assert "secret" not in res.message


@pytest.mark.asyncio
async def test_ami_ami_login_rejected(monkeypatch):
    import asyncio

    s = _settings(MIKO_PBX_TRANSPORT="ami")
    monkeypatch.setattr(mp, "get_settings", lambda: s)

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        try:
            writer.write(b"Asterisk Call Manager/5.0.4\r\n")
            await writer.drain()
            await asyncio.wait_for(reader.read(2048), timeout=3)
            writer.write(b"Response: Error\r\nMessage: Authentication failed\r\n\r\n")
            await writer.drain()
        finally:
            writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    s.MIKO_PBX_HOST = "127.0.0.1"
    s.MIKO_PBX_PORT = port
    try:
        res = await mp.MikoPbxCallChannel().send(recipient="+79001234567", subject="s", body="b")
    finally:
        server.close()
        await server.wait_closed()
    assert res.ok is False and "вход отклонён" in res.message


def test_send_result_status_default():
    # Existing channels keep default empty status -> attempt_delivery stores "sent"
    assert SendResult(ok=True).status == ""
    assert issubclass(mp.MikoPbxCallChannel, NotificationChannel)
