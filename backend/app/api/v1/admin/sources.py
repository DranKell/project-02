"""Admin: integration data sources (PLC) monitoring: status, counters, "no data" alert, monitor switches."""
import uuid

from fastapi import APIRouter, Depends, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_admin
from app.core.config import get_settings
from app.core.exceptions import NotFoundError
from app.db.session import get_db
from app.models.accounts import IntegrationCredential
from app.schemas.admin import IntegrationSourceUpdate
from app.services import source_monitoring as sm
from app.services.audit import write_audit
from app.services.context import Principal, client_info, utcnow

router = APIRouter(prefix="/admin/integration-sources", tags=["admin-sources"])


def _update_snapshot(cred: IntegrationCredential) -> dict:
    return {
        "code": cred.code,
        "name": cred.name,
        "is_active": bool(cred.is_active),
        "monitor_enabled": bool(getattr(cred, "monitor_enabled", True)),
        "no_data_timeout_seconds": getattr(cred, "no_data_timeout_seconds", None),
    }


@router.get("", summary="Статус источников данных (ПЛК): heartbeat, телеметрия, счётчики, тревога «нет данных»")
async def list_sources(admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    now = utcnow()
    s = get_settings()
    creds = list((await db.execute(select(IntegrationCredential).order_by(IntegrationCredential.code))).scalars().all())
    items = []
    for cred in creds:
        houses = await sm.bound_houses(db, cred)
        items.append(sm.source_status_item(cred, houses, now=now, s=s))
    return {
        "items": items,
        "total": len(items),
        "now": now,
        "monitoring_enabled": bool(getattr(s, "SOURCE_MONITORING_ENABLED", True)),
        "default_timeout_seconds": int(getattr(s, "SOURCE_NO_DATA_TIMEOUT_SECONDS", 300) or 300),
        "no_data_count": sum(1 for x in items if x["status"] == sm.STATUS_NO_DATA),
        "status_counts": sm.status_counts(items),
    }


@router.get("/{source_id}", summary="Статус источника данных")
async def get_source(source_id: uuid.UUID, admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    cred = await db.get(IntegrationCredential, source_id)
    if cred is None:
        raise NotFoundError("Источник данных не найден")
    houses = await sm.bound_houses(db, cred)
    return sm.source_status_item(cred, houses, now=utcnow())


@router.patch("/{source_id}", summary="Изменить мониторинг источника (вкл/выкл ключ, мониторинг, порог «нет данных»)")
async def update_source(source_id: uuid.UUID, payload: IntegrationSourceUpdate, request: Request, admin: Principal = Depends(get_admin), db: AsyncSession = Depends(get_db)):
    cred = await db.get(IntegrationCredential, source_id)
    if cred is None:
        raise NotFoundError("Источник данных не найден")
    data = payload.model_dump(exclude_unset=True)
    before = _update_snapshot(cred)
    for k, v in data.items():
        setattr(cred, k, v)
    now = utcnow()
    # Disabling the key/monitoring or raising the threshold resolves an active alert right away.
    resolved = await sm.reconcile_source_alert(db, cred, now=now)
    await db.flush()
    after = _update_snapshot(cred)
    await write_audit(
        db, action="integration.update", entity_type="integration", entity_id=cred.id,
        before=before, after={**after, "alert_resolved": resolved}, actor=admin, info=client_info(request), created_at=now,
    )
    await db.commit()
    houses = await sm.bound_houses(db, cred)
    return sm.source_status_item(cred, houses, now=now)
