"""Append-only audit records and activity log helpers."""
import uuid
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import sanitize
from app.models.accounts import AuditLog, User
from app.models.alarms import ActivityLog
from app.services.context import ClientInfo, Principal, utcnow


def _jsonable(obj):
    """Convert UUID/datetime values so that audit differences are JSON serializable."""
    if isinstance(obj, dict):
        return {str(k): _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [_jsonable(v) for v in obj]
    if isinstance(obj, uuid.UUID):
        return str(obj)
    if isinstance(obj, datetime):
        return obj.isoformat()
    return obj


def _clean(data) -> dict | None:
    """Redact credentials/secrets in audit snapshots while keeping business fields (state, connection_state etc.)."""
    if data is None:
        return None
    return _sanitize_audit(_jsonable(data))


def _sanitize_audit(obj, depth: int = 0):
    if depth > 8:
        return "..."
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            key = str(k)
            low = key.lower()
            # "connection" as a whole blob (camera/СКУД connection settings) is a secret container;
            # "connection_state" and similar state fields are safe business data.
            if low == "connection" or any(s in low for s in ("password", "passwd", "secret", "token", "cookie", "authorization", "card", "credentials", "rtsp")):
                out[key] = "***"
            else:
                out[key] = _sanitize_audit(v, depth + 1)
        return out
    if isinstance(obj, (list, tuple)):
        return [_sanitize_audit(v, depth + 1) for v in obj]
    if isinstance(obj, str):
        from app.core.logging import redact_text

        return redact_text(obj)
    return obj


async def write_audit(
    db: AsyncSession,
    *,
    action: str,
    entity_type: str,
    entity_id: str | uuid.UUID | None = None,
    house_id: uuid.UUID | None = None,
    before: dict | None = None,
    after: dict | None = None,
    actor: Principal | None = None,
    actor_id: uuid.UUID | None = None,
    actor_login: str | None = None,
    actor_role: str | None = None,
    info: ClientInfo | None = None,
    created_at: datetime | None = None,
) -> AuditLog:
    rec = AuditLog(
        actor_id=actor.id if actor else actor_id,
        actor_login=actor.login if actor else actor_login,
        actor_role=actor.role if actor else actor_role,
        action=action,
        entity_type=entity_type,
        entity_id=str(entity_id) if entity_id is not None else None,
        house_id=house_id,
        before_data=_clean(before),
        after_data=_clean(after),
        request_id=info.request_id if info else None,
        correlation_id=info.correlation_id if info else None,
        ip_address=info.ip if info else None,
        user_agent=info.user_agent if info else None,
        created_at=created_at or utcnow(),
    )
    db.add(rec)
    await db.flush()
    return rec


def add_activity(
    db: AsyncSession,
    *,
    text: str,
    type: str = "system",
    house_id: uuid.UUID | None = None,
    actor: Principal | User | None = None,
    actor_name: str | None = None,
    actor_role: str | None = None,
    created_at: datetime | None = None,
) -> ActivityLog:
    rec = ActivityLog(
        house_id=house_id,
        type=type,
        actor_id=actor.id if actor is not None else None,
        actor_name=actor_name if actor_name is not None else (getattr(actor, "full_name", "") or ""),
        actor_role=actor_role if actor_role is not None else (getattr(actor, "role", None)),
        text=text[:1024],
        created_at=created_at or utcnow(),
    )
    db.add(rec)
    return rec


async def list_audit(
    db: AsyncSession,
    *,
    action: str | None = None,
    entity_type: str | None = None,
    entity_id: str | None = None,
    actor_id: uuid.UUID | None = None,
    house_id: uuid.UUID | None = None,
    date_from: datetime | None = None,
    date_to: datetime | None = None,
    page: int = 1,
    page_size: int = 50,
) -> tuple[list[AuditLog], int]:
    stmt = select(AuditLog)
    if action:
        stmt = stmt.where(AuditLog.action == action)
    if entity_type:
        stmt = stmt.where(AuditLog.entity_type == entity_type)
    if entity_id:
        stmt = stmt.where(AuditLog.entity_id == entity_id)
    if actor_id:
        stmt = stmt.where(AuditLog.actor_id == actor_id)
    if house_id:
        stmt = stmt.where(AuditLog.house_id == house_id)
    if date_from:
        stmt = stmt.where(AuditLog.created_at >= date_from)
    if date_to:
        stmt = stmt.where(AuditLog.created_at < date_to)
    total = (await db.execute(select(func.count()).select_from(stmt.subquery()))).scalar_one()
    rows = (await db.execute(stmt.order_by(AuditLog.created_at.desc()).offset((page - 1) * page_size).limit(page_size))).scalars().all()
    return list(rows), int(total)


async def list_audit_for_export(
    db: AsyncSession,
    *,
    action: str | None = None,
    entity_type: str | None = None,
    entity_id: str | None = None,
    actor_id: uuid.UUID | None = None,
    house_id: uuid.UUID | None = None,
    date_from: datetime | None = None,
    date_to: datetime | None = None,
    q: str | None = None,
    limit: int = 200000,
) -> tuple[list[AuditLog], bool]:
    """Audit records for CSV export (newest first) plus a truncated flag when the limit was hit.

    Only safe business fields are exported; ``request_id``/``correlation_id``/``user_agent`` and other
    technical fields are not included by the CSV builder. Snapshots were already sanitized on write."""
    stmt = select(AuditLog)
    if action:
        stmt = stmt.where(AuditLog.action == action)
    if entity_type:
        stmt = stmt.where(AuditLog.entity_type == entity_type)
    if entity_id:
        stmt = stmt.where(AuditLog.entity_id == entity_id)
    if actor_id:
        stmt = stmt.where(AuditLog.actor_id == actor_id)
    if house_id:
        stmt = stmt.where(AuditLog.house_id == house_id)
    if date_from:
        stmt = stmt.where(AuditLog.created_at >= date_from)
    if date_to:
        stmt = stmt.where(AuditLog.created_at < date_to)
    if q:
        like = f"%{q.lower()}%"
        stmt = stmt.where(func.lower(AuditLog.action).like(like) | func.lower(AuditLog.entity_type).like(like) | func.lower(func.coalesce(AuditLog.actor_login, "")).like(like))
    rows = list((await db.execute(stmt.order_by(AuditLog.created_at.desc(), AuditLog.id.desc()).limit(limit + 1))).scalars().all())
    truncated = len(rows) > limit
    return rows[:limit], truncated
