"""WebSocket ticket store, connection hub and Redis pub/sub fan-out. Access filtering happens per connection."""
import asyncio
import json
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone

from app.core.config import get_settings
from app.services.context import normalize_dt, utcnow

LOCAL_CHANNEL = "boiler-house:ws"


@dataclass
class WsTicket:
    user_id: uuid.UUID
    role: str
    realm: str
    session_id: uuid.UUID
    house_ids: list[uuid.UUID]
    expires_at: datetime


def _local_tickets() -> dict[str, WsTicket]:
    global _TICKETS
    if _TICKETS is None:
        _TICKETS = {}
    return _TICKETS


_TICKETS: dict[str, WsTicket] | None = None


async def create_ticket(*, user_id: uuid.UUID, role: str, realm: str, session_id: uuid.UUID, house_ids: list[uuid.UUID], ttl: int) -> str:
    s = get_settings()
    ticket = uuid.uuid4().hex + uuid.uuid4().hex
    exp = normalize_dt(utcnow()) + __import__("datetime").timedelta(seconds=ttl)
    if s.JOB_RUNNER == "celery":
        try:
            import redis.asyncio as aioredis
            r = aioredis.from_url(s.REDIS_URL, socket_connect_timeout=0.5, socket_timeout=0.5)
            await r.setex("wsticket:" + ticket, ttl, json.dumps({"user_id": str(user_id), "role": role, "realm": realm, "session_id": str(session_id), "house_ids": [str(h) for h in house_ids], "expires_at": exp.isoformat()}))
            await r.aclose()
            _local_tickets()[ticket] = WsTicket(user_id, role, realm, session_id, house_ids, exp)
            return ticket
        except Exception:
            pass
    _local_tickets()[ticket] = WsTicket(user_id=user_id, role=role, realm=realm, session_id=session_id, house_ids=house_ids, expires_at=exp)
    return ticket


async def consume_ticket(ticket: str) -> WsTicket | None:
    """One-time ticket: it is removed on the first use."""
    s = get_settings()
    if s.JOB_RUNNER == "celery":
        try:
            import redis.asyncio as aioredis
            r = aioredis.from_url(s.REDIS_URL, socket_connect_timeout=0.5, socket_timeout=0.5)
            raw = await r.getdel("wsticket:" + ticket)
            await r.aclose()
            _local_tickets().pop(ticket, None)
            if raw:
                d = json.loads(raw)
                return WsTicket(user_id=uuid.UUID(d["user_id"]), role=d["role"], realm=d["realm"], session_id=uuid.UUID(d["session_id"]), house_ids=[uuid.UUID(x) for x in d["house_ids"]], expires_at=datetime.fromisoformat(d["expires_at"]))
        except Exception:
            pass
    t = _local_tickets().pop(ticket, None)
    if t is None:
        return None
    if normalize_dt(t.expires_at) < normalize_dt(utcnow()):
        return None
    return t


@dataclass
class Connection:
    ws: object
    user_id: uuid.UUID
    role: str
    session_id: uuid.UUID
    house_ids: set[uuid.UUID]
    is_admin: bool = False
    send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class Hub:
    def __init__(self) -> None:
        self.connections: list[Connection] = []
        self._redis = None
        self._pubsub_task: asyncio.Task | None = None
        self._pubsub_ready = asyncio.Event()

    def register(self, conn: Connection) -> None:
        self.connections.append(conn)

    def unregister(self, conn: Connection) -> None:
        if conn in self.connections:
            self.connections.remove(conn)

    def visible(self, conn: Connection, envelope: dict) -> bool:
        hid = envelope.get("house_id")
        if conn.is_admin:
            return True
        if hid is None:
            # House-less events (e.g. system notes) are delivered only to connections with at least one house
            return bool(conn.house_ids) and envelope.get("event_type") in ("activity.created", "event.created")
        try:
            return uuid.UUID(str(hid)) in conn.house_ids
        except Exception:
            return False

    async def send_local(self, envelope: dict) -> int:
        sent = 0
        dead: list[Connection] = []
        data = json.dumps(envelope, ensure_ascii=False, default=str)
        for conn in list(self.connections):
            if not self.visible(conn, envelope):
                continue
            # Access is re-checked against the database on every delivery: removed assignments stop events at once
            if not conn.is_admin:
                try:
                    from app.db.session import get_sessionmaker
                    from app.services.auth import user_house_ids
                    async with get_sessionmaker()() as db:
                        fresh = set(await user_house_ids(db, conn.user_id))
                    conn.house_ids = fresh
                except Exception:
                    pass
                if not self.visible(conn, envelope):
                    continue
            try:
                async with conn.send_lock:
                    await conn.ws.send_text(data)
                sent += 1
            except Exception:
                dead.append(conn)
        for d in dead:
            self.unregister(d)
        return sent

    async def publish(self, envelope: dict) -> int:
        """Publish an envelope. With Redis the message goes through pub/sub for all API workers; without it - in-process."""
        s = get_settings()
        n = await self.send_local(envelope)
        if s.JOB_RUNNER == "celery" or self._redis is not None:
            try:
                if self._redis is None:
                    import redis.asyncio as aioredis
                    self._redis = aioredis.from_url(s.REDIS_URL, socket_connect_timeout=0.5, socket_timeout=0.5)
                await self._redis.publish(LOCAL_CHANNEL, json.dumps(envelope, ensure_ascii=False, default=str))
            except Exception:
                pass
        return n

    async def start_pubsub(self) -> None:
        s = get_settings()
        try:
            import redis.asyncio as aioredis
            probe = aioredis.from_url(s.REDIS_URL, socket_connect_timeout=0.5, socket_timeout=0.5)
            await probe.ping()
            await probe.aclose()
        except Exception:
            self._redis = None
            return
        self._pubsub_task = asyncio.create_task(self._listen())

    async def _listen(self) -> None:
        import redis.asyncio as aioredis
        s = get_settings()
        while True:
            try:
                r = aioredis.from_url(s.REDIS_URL, socket_connect_timeout=1, socket_timeout=1)
                ps = r.pubsub()
                await ps.subscribe(LOCAL_CHANNEL)
                async for msg in ps.listen():
                    if msg.get("type") != "message":
                        continue
                    try:
                        env = json.loads(msg["data"])
                    except Exception:
                        continue
                    await self.send_local(env)
            except asyncio.CancelledError:
                raise
            except Exception:
                await asyncio.sleep(1.0)

    async def stop(self) -> None:
        if self._pubsub_task is not None:
            self._pubsub_task.cancel()
            try:
                await self._pubsub_task
            except Exception:
                pass
            self._pubsub_task = None
        if self._redis is not None:
            try:
                await self._redis.aclose()
            except Exception:
                pass
            self._redis = None


hub = Hub()
