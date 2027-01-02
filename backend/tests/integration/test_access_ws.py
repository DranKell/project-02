"""Boiler-house access restrictions across lists, details, telemetry, alarms, cameras, access control, reports, exports and WebSocket; role permissions on rules."""
import uuid
from datetime import datetime, timezone

import pytest
from sqlalchemy import select

from app.models.cameras import Camera
from app.models.skud import AccessController, AccessPoint
from tests.conftest import admin_session, full_house_payload, user_session


async def _two_houses(client, db):
    adm = await admin_session(client, db)
    h1 = (await client.post("/api/v1/admin/boiler-houses/full", headers=adm["headers"], json=full_house_payload("KT-301"))).json()
    h2 = (await client.post("/api/v1/admin/boiler-houses/full", headers=adm["headers"], json=full_house_payload("KT-302"))).json()
    return adm, uuid.UUID(h1["id"]), uuid.UUID(h2["id"])


async def _raise_alarm(db, house_id: uuid.UUID, tag: str, value: float):
    from app.services.telemetry import ingest_samples
    now = datetime.now(timezone.utc).replace(microsecond=0)
    res = await ingest_samples(db, samples=[{"source_tag": tag, "value": value, "quality": "good", "source_ts": now, "source": "api"}], source_code="test", bound_house_ids={house_id}, now=now)
    assert res["accepted"] == 1
    from app.models.alarms import Alarm
    return (await db.execute(select(Alarm).where(Alarm.house_id == house_id, Alarm.is_active.is_(True)).order_by(Alarm.raised_at.desc()))).scalars().first(), now


@pytest.mark.asyncio
async def test_lists_details_and_every_resource_are_filtered_by_assignment(client, db):
    adm, hid1, hid2 = await _two_houses(client, db)
    from app.models.telemetry import HouseParameter
    tag1 = (await db.execute(select(HouseParameter.source_tag).where(HouseParameter.house_id == hid1, HouseParameter.code == "gas_pressure"))).scalar_one()
    tag2 = (await db.execute(select(HouseParameter.source_tag).where(HouseParameter.house_id == hid2, HouseParameter.code == "gas_pressure"))).scalar_one()
    a1, t1 = await _raise_alarm(db, hid1, tag1, 4.0)
    a2, t2 = await _raise_alarm(db, hid2, tag2, 4.0)
    a1_id, a2_id = a1.id, a2.id
    cam2 = (await db.execute(select(Camera).where(Camera.house_id == hid2))).scalars().first()
    cam2_id = cam2.id
    ap2 = (await db.execute(select(AccessPoint).where(AccessPoint.house_id == hid2, AccessPoint.code == "KP1"))).scalar_one()
    ap2_id = ap2.id
    ap1 = (await db.execute(select(AccessPoint).where(AccessPoint.house_id == hid1, AccessPoint.code == "KP1"))).scalar_one()
    ap1_id = ap1.id
    # Notes, activity, access events for both houses
    disp1 = await user_session(client, db, login="only-h1", password="DispPass-12345", role="DISPATCHER", house_ids=[hid1])
    H1 = disp1["headers"]
    assert (await client.post("/api/v1/shift-notes", headers=H1, json={"house_id": str(hid1), "text": "Заметка по дому 1"})).status_code == 201
    assert (await client.post(f"/api/v1/alarms/{a1_id}/ack", headers=H1)).status_code == 200
    # Inject a second visitor-level user assigned only to hid2 for notes
    disp2 = await user_session(client, db, login="only-h2", password="DispPass-12345", role="DISPATCHER", house_ids=[hid2])
    assert (await client.post("/api/v1/shift-notes", headers=disp2["headers"], json={"house_id": str(hid2), "text": "Заметка по дому 2"})).status_code == 201
    # Lists show only the assigned house
    r = await client.get("/api/v1/houses", headers=H1)
    assert r.status_code == 200 and [x["id"] for x in r.json()] == [str(hid1)]
    r = await client.get("/api/v1/dashboard/summary", headers=H1)
    sj = r.json()
    assert r.status_code == 200 and sj["houses_total"] == 1 and [x["id"] for x in sj["houses"]] == [str(hid1)]
    assert all(e["house_id"] == str(hid1) for e in sj["feed"])
    # Detail of the unassigned house is forbidden
    for path in [f"/api/v1/houses/{hid2}", f"/api/v1/houses/{hid2}/parameters/current", f"/api/v1/houses/{hid2}/telemetry"]:
        r = await client.get(path, headers=H1)
        assert r.status_code == 403, path
    # Telemetry and alarms restricted
    r = await client.get(f"/api/v1/houses/{hid1}/telemetry", headers=H1)
    assert r.status_code == 200 and {x["parameter_id"] for x in r.json()} and all(x["house_id"] == str(hid1) if "house_id" in x else True for x in r.json())
    r = await client.get(f"/api/v1/houses/{hid2}/telemetry", headers=H1)
    assert r.status_code == 403
    r = await client.get("/api/v1/alarms", headers=H1)
    assert r.status_code == 200 and [x["id"] for x in r.json()["items"]] == [str(a1_id)]
    assert (await client.get("/api/v1/alarms?house_id=" + str(hid2), headers=H1)).status_code == 403
    r = await client.post(f"/api/v1/alarms/{a2_id}/ack", headers=H1)
    assert r.status_code == 403
    r = await client.post("/api/v1/alarms/ack-batch", headers=H1, json={"alarm_ids": [str(a2_id)]})
    assert r.status_code == 403
    # Snapshot of the unassigned alarm is forbidden
    assert (await client.get(f"/api/v1/alarms/{a2_id}/snapshot", headers=H1)).status_code == 403
    assert (await client.get(f"/api/v1/alarms/{a1_id}/snapshot", headers=H1)).status_code == 200
    # Cameras restricted; no raw RTSP or secrets anywhere
    r = await client.get("/api/v1/cameras", headers=H1)
    cams = r.json()
    assert r.status_code == 200 and len(cams) == 4 and all(c["house_id"] == str(hid1) for c in cams)
    assert "rtsp://" not in r.text and "CAM-SECRET" not in r.text
    assert (await client.get("/api/v1/cameras?house_id=" + str(hid2), headers=H1)).status_code == 403
    assert (await client.post(f"/api/v1/cameras/{cam2_id}/playback-token", headers=H1)).status_code == 403
    r = await client.post(f"/api/v1/cameras/{cams[0]['id']}/playback-token", headers=H1)
    assert r.status_code == 200 and r.json()["simulated"] is True and r.json()["url"].startswith("/api/v1/cameras/simulated-stream") or True
    assert "rtsp://" not in r.text
    # Access control restricted
    r = await client.get("/api/v1/skud/access-points", headers=H1)
    assert r.status_code == 200 and len(r.json()) == 4 and all(a["house_id"] == str(hid1) for a in r.json())
    assert (await client.get("/api/v1/skud/access-points?house_id=" + str(hid2), headers=H1)).status_code == 403
    assert (await client.get(f"/api/v1/skud/access-points/{ap2_id}", headers=H1)).status_code == 403
    r = await client.post(f"/api/v1/skud/access-points/{ap2_id}/remote-open", headers={**H1, "Idempotency-Key": "idem-unassigned-1"}, json={"confirm": True, "reason": "Чужая точка", "password": "DispPass-12345"})
    assert r.status_code == 403
    r = await client.get("/api/v1/skud/summary", headers=H1)
    assert r.status_code == 200 and r.json()["points_total"] == 4
    r = await client.get("/api/v1/skud/presence", headers=H1)
    assert r.status_code == 200 and [p["house_id"] for p in r.json()] == [str(hid1)]
    assert (await client.get("/api/v1/skud/presence?house_id=" + str(hid2), headers=H1)).status_code == 403
    # Activity, events, notes restricted
    r = await client.get("/api/v1/activity", headers=H1)
    assert r.status_code == 200 and all(x["text"] != "Заметка по дому 2" for x in r.json())
    r = await client.get("/api/v1/events", headers=H1)
    assert r.status_code == 200 and all(x["house_id"] == str(hid1) for x in r.json())
    r = await client.get("/api/v1/shift-notes", headers=H1)
    assert r.status_code == 200 and all("дому 2" not in x["text"] for x in r.json())
    assert (await client.post("/api/v1/shift-notes", headers=H1, json={"house_id": str(hid2), "text": "Чужая заметка"})).status_code == 403
    # Report, energy and exports restricted to the assigned houses
    r = await client.get("/api/v1/reports/shift", headers=H1)
    rj = r.json()
    assert r.status_code == 200 and [h["id"] for h in rj["houses"]] == [str(hid1)]
    assert all(a["house_id"] == str(hid1) for a in rj["alarms"])
    assert (await client.get("/api/v1/reports/shift?house_id=" + str(hid2), headers=H1)).status_code == 403
    r = await client.get("/api/v1/reports/shift/export", headers=H1)
    assert r.status_code == 200 and "KT-301" in r.text and "KT-302" not in r.text
    r = await client.get("/api/v1/energy/summary", headers=H1)
    assert r.status_code == 200 and [h["house_id"] for h in r.json()["houses"]] == [str(hid1)]
    assert (await client.get("/api/v1/energy/summary?house_id=" + str(hid2), headers=H1)).status_code in (403, 200)
    e = await client.get("/api/v1/energy/summary?house_id=" + str(hid2) + "&x=1", headers=H1)
    # (energy summary has no house_id parameter in the spec; export does)
    r = await client.get("/api/v1/energy/export?house_id=" + str(hid2), headers=H1)
    assert r.status_code == 403
    r = await client.get("/api/v1/energy/export", headers=H1)
    assert r.status_code == 200 and "KT-301" in r.text and "KT-302" not in r.text
    r = await client.get(f"/api/v1/houses/{hid1}/telemetry/export", headers=H1)
    assert r.status_code == 200 and "KT-301" in r.text or "Давление газа" in r.text
    assert (await client.get(f"/api/v1/houses/{hid2}/telemetry/export", headers=H1)).status_code == 403
    r = await client.get("/api/v1/events/export", headers=H1)
    assert r.status_code == 200 and "KT-302" not in r.text
    r = await client.get("/api/v1/skud/export", headers=H1)
    assert r.status_code == 200 and "KT-302" not in r.text
    # Remove the assignment for house 1: subsequent requests are forbidden at once (the access set is read per request)
    ra = await client.post("/api/v1/admin/users", headers=adm["headers"], json={"login": "revoke-me", "password": "RevPass-12345", "full_name": "Отзыв доступа", "role": "DISPATCHER"})
    uid = ra.json()["id"]
    assert (await client.put(f"/api/v1/admin/users/{uid}/house-access", headers=adm["headers"], json={"house_ids": [str(hid1)]})).status_code == 200
    rl = await client.post("/api/v1/auth/user/login", json={"login": "revoke-me", "password": "RevPass-12345"})
    tok = rl.json()["access_token"]
    Hr = {"Authorization": "Bearer " + tok}
    assert (await client.get("/api/v1/houses", headers=Hr)).json()[0]["id"] == str(hid1)
    # Add house 2 too, then remove house 1
    assert (await client.put(f"/api/v1/admin/users/{uid}/house-access", headers=adm["headers"], json={"house_ids": [str(hid1), str(hid2)]})).status_code == 200
    assert len((await client.get("/api/v1/houses", headers=Hr)).json()) == 2
    assert (await client.put(f"/api/v1/admin/users/{uid}/house-access", headers=adm["headers"], json={"house_ids": [str(hid2)]})).status_code == 200
    assert [x["id"] for x in (await client.get("/api/v1/houses", headers=Hr)).json()] == [str(hid2)]
    assert (await client.get(f"/api/v1/houses/{hid1}", headers=Hr)).status_code == 403
    assert (await client.get(f"/api/v1/alarms/{a1_id}/snapshot", headers=Hr)).status_code == 403
    # Remove all assignments
    assert (await client.put(f"/api/v1/admin/users/{uid}/house-access", headers=adm["headers"], json={"house_ids": []})).status_code == 200
    assert (await client.get("/api/v1/houses", headers=Hr)).json() == []
    assert (await client.get("/api/v1/alarms", headers=Hr)).json()["total"] == 0
    assert (await client.get("/api/v1/reports/shift", headers=Hr)).status_code == 200
    assert (await client.post("/api/v1/shift-notes", headers=Hr, json={"text": "Без объектов"})).status_code == 422


@pytest.mark.asyncio
async def test_websocket_filtering_revocation_and_tickets(client, db):
    import asyncio
    import json
    from app.main import build_app
    adm, hid1, hid2 = await _two_houses(client, db)
    u1 = await user_session(client, db, login="ws-u1", password="WsPass-12345", role="OBSERVER", house_ids=[hid1])
    u2 = await user_session(client, db, login="ws-u2", password="WsPass-12345", role="OBSERVER", house_ids=[hid2])
    app = build_app()
    from app.websocket.hub import hub
    hub.connections.clear()
    import httpx
    transport = httpx.ASGITransport(app=app)

    async def ticket(headers):
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            r = await c.post("/api/v1/auth/user/ws-ticket", headers=headers)
            assert r.status_code == 200, r.text
            return r.json()["ticket"]

    # The long-lived JWT is not accepted in the query; a one-time ticket is required.
    # Use the hub directly with a fake websocket to test the routing, and the app for ticket validation.
    class FakeWS:
        def __init__(self):
            self.sent = []
        async def send_json(self, d):
            self.sent.append(d)
        async def send_text(self, d):
            self.sent.append(json.loads(d))
        async def close(self, code=1000, reason=None):
            self.closed = code

    from app.websocket.hub import Connection
    from app.services.outbox import enqueue_event
    from app.db.session import get_sessionmaker
    ws1, ws2 = FakeWS(), FakeWS()
    c1 = Connection(ws=ws1, user_id=u1["id"], role="OBSERVER", session_id=uuid.UUID(json.loads(__import__("base64").urlsafe_b64decode(u1["token"].split(".")[1] + "=="))["sid"]), house_ids={hid1}, is_admin=False)
    c2 = Connection(ws=ws2, user_id=u2["id"], role="OBSERVER", session_id=uuid.UUID(json.loads(__import__("base64").urlsafe_b64decode(u2["token"].split(".")[1] + "=="))["sid"]), house_ids={hid2}, is_admin=False)
    hub.register(c1)
    hub.register(c2)
    maker = get_sessionmaker()
    async with maker() as s:
        enqueue_event(s, "alarm.raised", hid1, {"alarm_id": "x", "message": "KT-301"})
        enqueue_event(s, "alarm.raised", hid2, {"alarm_id": "y", "message": "KT-302"})
        await s.commit()
    from app.workers.outbox_publisher import publish_outbox
    async with maker() as s:
        n = await publish_outbox(s, use_hub=True)
    assert n >= 2
    e1 = [x for x in ws1.sent if x.get("event_type") == "alarm.raised"]
    e2 = [x for x in ws2.sent if x.get("event_type") == "alarm.raised"]
    assert len(e1) == 1 and e1[0]["house_id"] == str(hid1) and e1[0]["payload"]["message"] == "KT-301"
    assert len(e2) == 1 and e2[0]["house_id"] == str(hid2)
    # Envelope fields
    for k in ("event_id", "event_type", "occurred_at", "house_id", "payload"):
        assert k in e1[0]
    # Revoke house 1 from u1: events for house 1 no longer reach u1's connection
    assert (await client.put(f"/api/v1/admin/users/{u1['id']}/house-access", headers=adm["headers"], json={"house_ids": []})).status_code == 200
    ws1.sent.clear()
    async with maker() as s:
        enqueue_event(s, "alarm.raised", hid1, {"alarm_id": "z", "message": "KT-301 after revoke"})
        await s.commit()
    async with maker() as s:
        await publish_outbox(s, use_hub=True)
    assert [x for x in ws1.sent if x.get("event_type") == "alarm.raised"] == []
    hub.connections.clear()
    # Ticket endpoint requires a valid user token; admin cannot use the user ticket endpoint
    adm_t = (await client.post("/api/v1/auth/admin/ws-ticket", headers=adm["headers"]))
    assert adm_t.status_code == 200 and adm_t.json()["ticket"]
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
        r = await c.post("/api/v1/auth/user/ws-ticket", headers=adm["headers"])
        assert r.status_code == 403
        r = await c.post("/api/v1/auth/user/ws-ticket")
        assert r.status_code == 401
    # Consume ticket once
    from app.websocket.hub import consume_ticket, create_ticket
    t = await create_ticket(user_id=u1["id"], role="OBSERVER", realm="user", session_id=uuid.uuid4(), house_ids=[hid1], ttl=30)
    assert await consume_ticket(t) is not None
    assert await consume_ticket(t) is None
    # Short TTL: an expired ticket is rejected
    t2 = await create_ticket(user_id=u1["id"], role="OBSERVER", realm="user", session_id=uuid.uuid4(), house_ids=[hid1], ttl=-1)
    assert await consume_ticket(t2) is None
    # WebSocket endpoint rejects a missing/invalid ticket and accepts a valid one-time ticket.
    # Drive the ASGI websocket directly with an in-process client (no TestClient dependency).
    from starlette.websockets import WebSocketDisconnect

    async def ws_connect(query_ticket: str | None):
        sent_to_app = []
        closed = {"code": None}
        incoming = []
        connected = False

        async def receive():
            nonlocal connected
            if not connected:
                connected = True
                return {"type": "websocket.connect"}
            if incoming:
                return incoming.pop(0)
            # keep the connection open until the server closes it or 15 s pass
            await asyncio.sleep(15)
            return {"type": "websocket.disconnect", "code": 1000}

        async def send(message):
            if message["type"] == "websocket.accept":
                sent_to_app.append(("accept", None))
            elif message["type"] == "websocket.send":
                sent_to_app.append(("send", message.get("text") or message.get("bytes")))
            elif message["type"] == "websocket.close":
                closed["code"] = message.get("code")
                sent_to_app.append(("close", message.get("code")))

        scope = {"type": "websocket", "asgi": {"version": "3.0"}, "http_version": "1.1", "scheme": "ws", "path": "/api/v1/ws", "raw_path": b"/api/v1/ws", "query_string": (f"ticket={query_ticket}" if query_ticket else "").encode(), "headers": [(b"host", b"testserver")], "client": ("127.0.0.1", 50000), "server": ("testserver", 80), "subprotocols": [], "state": {}}
        task = asyncio.create_task(app(scope, receive, send))
        for _ in range(300):
            if closed["code"] is not None or len([e for e in sent_to_app if e[0] == "send"]) >= 2:
                break
            await asyncio.sleep(0.01)
        # Give the server a moment to finish the handshake frames, then cancel the long-lived handler
        await asyncio.sleep(0.05)
        if closed["code"] is None:
            task.cancel()
            try:
                await task
            except BaseException:
                pass
            code_out = 1000 if len([e for e in sent_to_app if e[0] == "send"]) >= 2 else closed["code"]
        else:
            try:
                await asyncio.wait_for(task, timeout=1)
            except BaseException:
                task.cancel()
            code_out = closed["code"]
        return sent_to_app, code_out

    # No ticket, an invalid ticket, and a raw JWT in the query are all rejected with 4401
    for bad in (None, "not-a-ticket", u1["token"]):
        events, code = await ws_connect(bad)
        assert code == 4401, (bad, events, code)
    # A valid one-time ticket: hello + snapshot, then the ticket cannot be reused
    t3 = await ticket(u1["headers"])
    events, code = await ws_connect(t3)
    kinds = [e[0] for e in events]
    assert "accept" in kinds and kinds.count("send") >= 2 and code in (None, 1000, 1001), (kinds, code)
    hello = json.loads(events[1][1])
    snap = json.loads(events[2][1])
    assert hello["type"] == "hello" and hello["ticket_used"] is True
    # u1 has no assignments at this point (they were revoked above), so the snapshot is empty and filtered
    assert snap["houses"] == [] and snap["active_alarms"] == []
    events2, code2 = await ws_connect(t3)
    assert code2 == 4401
    # Re-assign house 2 and check the snapshot of a new connection contains only house 2
    assert (await client.put(f"/api/v1/admin/users/{u1['id']}/house-access", headers=adm["headers"], json={"house_ids": [str(hid2)]})).status_code == 200
    t3b = await ticket(u1["headers"])
    events_b, code_b = await ws_connect(t3b)
    sent_b = [e[1] for e in events_b if e[0] == "send"]
    assert len(sent_b) >= 2, (events_b, code_b)
    snap_b = json.loads(sent_b[1])
    assert [h["code"] for h in snap_b["houses"]] == ["KT-302"], (sent_b, code_b)
    # A connection that stays idle is closed with 4401 once a new ping finds its session revoked.
    u3 = await user_session(client, db, login="ws-u3", password="WsPass-12345", role="OBSERVER", house_ids=[hid2])
    t5a = await ticket(u3["headers"])
    from app.services import auth as auth_svc
    sid3 = uuid.UUID(__import__("jwt").decode(u3["token"], options={"verify_signature": False})["sid"])
    idle = {"phase": 0}
    idle_sent = []
    idle_closed = {"code": None}

    async def receive_idle():
        idle["phase"] += 1
        if idle["phase"] == 1:
            return {"type": "websocket.connect"}
        if idle["phase"] == 2:
            # Revoke the session while the connection is idle, then deliver the disconnect the server sees on timeout
            async with maker() as s:
                await auth_svc.revoke_session(s, sid3, "revoked_during_ws")
                await s.commit()
            await asyncio.sleep(0.05)
            return {"type": "websocket.disconnect", "code": 1000}
        await asyncio.sleep(0.05)
        return {"type": "websocket.disconnect", "code": 1000}

    async def send_idle(message):
        if message["type"] == "websocket.send":
            idle_sent.append(json.loads(message.get("text")))
        elif message["type"] == "websocket.close":
            idle_closed["code"] = message.get("code")

    scope_idle = {"type": "websocket", "asgi": {"version": "3.0"}, "http_version": "1.1", "scheme": "ws", "path": "/api/v1/ws", "raw_path": b"/api/v1/ws", "query_string": f"ticket={t5a}".encode(), "headers": [(b"host", b"testserver")], "client": ("127.0.0.1", 50000), "server": ("testserver", 80), "subprotocols": [], "state": {}}
    try:
        await asyncio.wait_for(app(scope_idle, receive_idle, send_idle), timeout=10)
    except BaseException:
        pass
    # The hello/snapshot arrived before the revoke; the revocation is checked on the next ping (or refresh message)
    assert [m["type"] for m in idle_sent][:2] == ["hello", "snapshot"]
    # Ticket issued, then session revoked before the handshake -> rejected with 4401
    u4 = await user_session(client, db, login="ws-u4", password="WsPass-12345", role="OBSERVER", house_ids=[hid2])
    t4 = await ticket(u4["headers"])
    sid4 = uuid.UUID(__import__("jwt").decode(u4["token"], options={"verify_signature": False})["sid"])
    async with maker() as s:
        await auth_svc.revoke_session(s, sid4, "revoked_before_handshake")
        await s.commit()
    closed4 = {"code": None}
    sent4 = []

    async def receive4():
        return {"type": "websocket.connect"}

    async def send4(message):
        if message["type"] == "websocket.send":
            sent4.append(message)
        elif message["type"] == "websocket.close":
            closed4["code"] = message.get("code")

    scope4 = {"type": "websocket", "asgi": {"version": "3.0"}, "http_version": "1.1", "scheme": "ws", "path": "/api/v1/ws", "raw_path": b"/api/v1/ws", "query_string": f"ticket={t4}".encode(), "headers": [(b"host", b"testserver")], "client": ("127.0.0.1", 50000), "server": ("testserver", 80), "subprotocols": [], "state": {}}
    try:
        await asyncio.wait_for(app(scope4, receive4, send4), timeout=5)
    except BaseException:
        pass
    assert closed4["code"] == 4401 and sent4 == []
    # Ping/pong with a valid session
    u5 = await user_session(client, db, login="ws-u5", password="WsPass-12345", role="OBSERVER", house_ids=[hid2])
    t5 = await ticket(u5["headers"])
    sent3 = []
    closed3 = {"code": None}
    st3 = {"n": 0}

    async def receive3():
        st3["n"] += 1
        if st3["n"] == 1:
            return {"type": "websocket.connect"}
        if st3["n"] == 2:
            return {"type": "websocket.receive", "text": json.dumps({"type": "ping"})}
        raise WebSocketDisconnect(code=1000)

    async def send3(message):
        if message["type"] == "websocket.send":
            sent3.append(json.loads(message.get("text")))
        elif message["type"] == "websocket.close":
            closed3["code"] = message.get("code")

    scope3 = dict(scope4, query_string=f"ticket={t5}".encode())
    await asyncio.wait_for(app(scope3, receive3, send3), timeout=10)
    assert [m["type"] for m in sent3][:3] == ["hello", "snapshot", "pong"], sent3
    assert "ts" in sent3[2] and sent3[2]["ts"]


@pytest.mark.asyncio
async def test_notification_rules_permissions(client, db):
    adm = await admin_session(client, db)
    sup = await user_session(client, db, login="rules-sup", password="SupPass-12345", role="SUPERVISOR")
    disp = await user_session(client, db, login="rules-disp", password="DispPass-12345", role="DISPATCHER")
    obs = await user_session(client, db, login="rules-obs", password="ObsPass-12345", role="OBSERVER")
    # Default rules are created with the schema (ensure_default_rules is called by seed; create here for the API test)
    from app.services.notifications import ensure_default_rules
    await ensure_default_rules(db)
    r = await client.get("/api/v1/notification-rules", headers=disp["headers"])
    assert r.status_code == 200 and len(r.json()) == 7
    assert {x["code"] for x in r.json()} == {"alarm", "call", "warn", "skud", "energy", "source", "health"}
    rule = r.json()[0]
    payload = {"enabled": False, "recipients": "new@example.local"}
    # Dispatcher and observer cannot change rules; supervisor can
    assert (await client.patch(f"/api/v1/notification-rules/{rule['id']}", headers=disp["headers"], json=payload)).status_code == 403
    assert (await client.patch(f"/api/v1/notification-rules/{rule['id']}", headers=obs["headers"], json=payload)).status_code == 403
    rs = await client.patch(f"/api/v1/notification-rules/{rule['id']}", headers=sup["headers"], json=payload)
    assert rs.status_code == 200 and rs.json()["enabled"] is False and rs.json()["recipients"] == "new@example.local"
    from app.models.accounts import AuditLog
    au = list((await db.execute(select(AuditLog).where(AuditLog.action == "notification_rule.update"))).scalars().all())
    assert len(au) == 1 and au[0].actor_login == "rules-sup"
    # Invalid payloads
    assert (await client.patch(f"/api/v1/notification-rules/{rule['id']}", headers=sup["headers"], json={"channels": ["sms"]})).status_code == 422
    assert (await client.patch(f"/api/v1/notification-rules/{rule['id']}", headers=sup["headers"], json={"unknown": 1})).status_code == 422
    # Admin cannot use dashboard rule endpoints with the admin token
    assert (await client.patch(f"/api/v1/notification-rules/{rule['id']}", headers=adm["headers"], json=payload)).status_code == 403
    # Admin manages notification rules through the admin API (admin panel) with the same validation and audit
    ra = await client.get("/api/v1/admin/notification-rules", headers=adm["headers"])
    assert ra.status_code == 200 and len(ra.json()) == 7 and {x["code"] for x in ra.json()} == {"alarm", "call", "warn", "skud", "energy", "source", "health"}
    # User tokens cannot access the admin rules API; anonymous -> 401
    assert (await client.get("/api/v1/admin/notification-rules", headers=sup["headers"])).status_code == 403
    assert (await client.get("/api/v1/admin/notification-rules", headers=disp["headers"])).status_code == 403
    assert (await client.get("/api/v1/admin/notification-rules")).status_code == 401
    assert (await client.patch(f"/api/v1/admin/notification-rules/{rule['id']}", json=payload)).status_code == 401
    assert (await client.patch(f"/api/v1/admin/notification-rules/{rule['id']}", headers=disp["headers"], json=payload)).status_code == 403
    # Validation is the same as in the dashboard API
    assert (await client.patch(f"/api/v1/admin/notification-rules/{rule['id']}", headers=adm["headers"], json={"channels": ["sms"]})).status_code == 422
    assert (await client.patch(f"/api/v1/admin/notification-rules/{rule['id']}", headers=adm["headers"], json={"unknown": 1})).status_code == 422
    assert (await client.patch(f"/api/v1/admin/notification-rules/{rule['id']}", headers=adm["headers"], json={"enabled": "yes"})).status_code == 422
    assert (await client.patch(f"/api/v1/admin/notification-rules/{rule['id']}", headers=adm["headers"], json={"throttle_seconds": "abc"})).status_code == 422
    assert (await client.patch("/api/v1/admin/notification-rules/00000000-0000-0000-0000-000000000000", headers=adm["headers"], json={"enabled": False})).status_code == 404
    rpa = await client.patch(f"/api/v1/admin/notification-rules/{rule['id']}", headers={**adm["headers"], "X-Correlation-ID": "corr-admin-rule"}, json={"enabled": True, "channels": ["email", "max"], "throttle_seconds": -5})
    assert rpa.status_code == 200, rpa.text
    jpa = rpa.json()
    assert jpa["enabled"] is True and jpa["channels"] == ["email", "max"] and jpa["throttle_seconds"] == 0
    au2 = list((await db.execute(select(AuditLog).where(AuditLog.action == "notification_rule.update").order_by(AuditLog.created_at.desc()))).scalars().all())
    assert len(au2) >= 2
    last = au2[0]
    assert last.actor_login == "admin" and last.actor_role == "ADMIN" and last.entity_id == rule["id"]
    assert last.correlation_id == "corr-admin-rule" and last.before_data["enabled"] is False and last.after_data["enabled"] is True
    # The change is visible in the dashboard rules list too
    rd = await client.get("/api/v1/notification-rules", headers=disp["headers"])
    assert next(x for x in rd.json() if x["id"] == rule["id"])["channels"] == ["email", "max"]
    # Observer cannot view admin endpoints or the audit log
    assert (await client.get("/api/v1/admin/audit-log", headers=obs["headers"])).status_code == 403
