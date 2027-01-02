"""WebSocket endpoint with one-time tickets, ping/pong, session revocation checks and house filtering."""
import asyncio
import json
import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, Query, Request, WebSocket, WebSocketDisconnect
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_admin, get_user, principal_from_token
from app.core.config import get_settings
from app.db.session import get_db, get_sessionmaker
from app.models.accounts import AuthSession, User
from app.models.assets import BoilerHouse
from app.models.alarms import ActivityLog, Alarm, OperationalEvent
from app.models.cameras import Camera
from app.models.skud import AccessPoint, Visit, DoorCommand
from app.models.telemetry import TelemetryCurrent
from app.schemas.auth import WsTicketResponse
from app.services.auth import user_house_ids
from app.services.context import Principal, normalize_dt, utcnow
from app.services.energy import energy_summary
from app.services.skud import skud_summary
from app.websocket.hub import Connection, consume_ticket, create_ticket, hub

router = APIRouter(tags=["websocket"])


@router.post("/auth/user/ws-ticket", response_model=WsTicketResponse, summary="Одноразовый тикет для WebSocket (пользователь)")
async def user_ws_ticket(principal: Principal = Depends(get_user), db: AsyncSession = Depends(get_db)):
    s = get_settings()
    ticket = await create_ticket(user_id=principal.id, role=principal.role, realm="user", session_id=principal.sid, house_ids=await user_house_ids(db, principal.id), ttl=s.WS_TICKET_TTL_SECONDS)
    return {"ticket": ticket, "expires_in": s.WS_TICKET_TTL_SECONDS}


@router.post("/auth/admin/ws-ticket", response_model=WsTicketResponse, summary="Одноразовый тикет для WebSocket (администратор)")
async def admin_ws_ticket(principal: Principal = Depends(get_admin)):
    s = get_settings()
    ticket = await create_ticket(user_id=principal.id, role=principal.role, realm="admin", session_id=principal.sid, house_ids=[], ttl=s.WS_TICKET_TTL_SECONDS)
    return {"ticket": ticket, "expires_in": s.WS_TICKET_TTL_SECONDS}


async def _session_valid(db: AsyncSession, session_id: uuid.UUID, user_id: uuid.UUID) -> tuple[bool, bool]:
    s = await db.get(AuthSession, session_id)
    u = await db.get(User, user_id)
    if s is None or s.revoked_at is not None or u is None or not u.is_active or bool(u.must_change_password):
        return False, False
    exp = normalize_dt(s.expires_at)
    if exp is not None and normalize_dt(utcnow()) > exp:
        return False, False
    return True, True


async def _current_house_ids(db: AsyncSession, user_id: uuid.UUID) -> set[uuid.UUID]:
    return set(await user_house_ids(db, user_id))


async def _snapshot(db: AsyncSession, conn_house_ids: set[uuid.UUID], is_admin: bool) -> dict:
    """REST-equivalent state snapshot for recovery after reconnection, filtered by current access."""
    houses = [h for h in [await db.get(BoilerHouse, hid) for hid in conn_house_ids] if h is not None and not h.is_deleted]
    ids = [h.id for h in houses]
    if not ids:
        return {"type": "snapshot", "houses": [], "active_alarms": [], "ts": utcnow().isoformat()}
    alarms = list((await db.execute(select(Alarm).where(Alarm.house_id.in_(ids), Alarm.is_active.is_(True)))).scalars().all())
    sk = await skud_summary(db, ids, now=utcnow())
    return {
        "type": "snapshot", "ts": utcnow().isoformat(),
        "houses": [_jsonable({"id": h.id, "code": h.code, "name": h.name, "status": h.status, "version": h.version}) for h in houses],
        "active_alarms": [_jsonable({"id": a.id, "house_id": a.house_id, "level": a.level, "message": a.message, "raised_at": a.raised_at, "acked_at": a.acked_at}) for a in alarms],
        "skud": {"inside_now": sk["inside_now"], "locks_unlocked": sk["locks_unlocked"]},
    }


def _jsonable(obj):
    if isinstance(obj, dict):
        return {k: _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [_jsonable(v) for v in obj]
    if isinstance(obj, uuid.UUID):
        return str(obj)
    if isinstance(obj, datetime):
        return obj.isoformat()
    return obj


@router.websocket("/ws")
async def ws_endpoint(websocket: WebSocket, ticket: str = Query(default="")):
    await websocket.accept()
    t = await consume_ticket(ticket) if ticket else None
    if t is None:
        await websocket.close(code=4401)
        return
    maker = get_sessionmaker()
    async with maker() as db:
        ok, _ = await _session_valid(db, t.session_id, t.user_id)
        if not ok:
            await websocket.close(code=4401)
            return
        is_admin = t.realm == "admin" and t.role == "ADMIN"
        house_ids = set() if is_admin else await _current_house_ids(db, t.user_id)
        snap = await _snapshot(db, house_ids, is_admin)
    conn = Connection(ws=websocket, user_id=t.user_id, role=t.role, session_id=t.session_id, house_ids=house_ids, is_admin=is_admin)
    hub.register(conn)
    try:
        await websocket.send_json({"type": "hello", "ticket_used": True, "house_ids": [str(h) for h in house_ids], "event_types": ["telemetry.updated", "house.status_changed", "alarm.raised", "alarm.acknowledged", "alarm.cleared", "camera.status_changed", "skud.access_event", "skud.door_state_changed", "skud.command_updated", "presence.changed"], "version": 1})
        await websocket.send_json(snap)
        while True:
            try:
                raw = await asyncio.wait_for(websocket.receive_text(), timeout=25.0)
            except asyncio.TimeoutError:
                # Idle: recheck the session and send a server ping
                async with maker() as db:
                    ok, _ = await _session_valid(db, conn.session_id, conn.user_id)
                    if ok and not conn.is_admin:
                        fresh = await _current_house_ids(db, conn.user_id)
                        if fresh != conn.house_ids:
                            conn.house_ids = fresh
                if not ok:
                    await websocket.close(code=4401, reason="session_revoked")
                    return
                await websocket.send_json({"type": "ping", "ts": utcnow().isoformat()})
                continue
            try:
                msg = json.loads(raw)
            except Exception:
                continue
            mtype = msg.get("type")
            if mtype == "ping":
                await websocket.send_json({"type": "pong", "ts": utcnow().isoformat()})
            elif mtype == "subscribe" or mtype == "refresh":
                async with maker() as db:
                    ok, _ = await _session_valid(db, conn.session_id, conn.user_id)
                    # Re-read access on every refresh so revoked assignments take effect immediately
                    if ok and not conn.is_admin:
                        conn.house_ids = await _current_house_ids(db, conn.user_id)
                    snap = await _snapshot(db, conn.house_ids, conn.is_admin)
                if not ok:
                    await websocket.close(code=4401, reason="session_revoked")
                    return
                await websocket.send_json(snap)
    except WebSocketDisconnect:
        pass
    except Exception:
        import logging
        logging.getLogger("boiler_house.ws").exception("websocket handler failed")
        try:
            await websocket.close(code=1011)
        except Exception:
            pass
    finally:
        hub.unregister(conn)
