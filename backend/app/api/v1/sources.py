"""Dashboard API: integration data sources (PLC) status for accessible boiler houses."""
from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_user
from app.core.config import get_settings
from app.db.session import get_db
from app.models.accounts import IntegrationCredential
from app.services import source_monitoring as sm
from app.services.context import Principal, utcnow
from app.services.houses import accessible_house_ids

router = APIRouter(prefix="/integration-sources", tags=["sources"])


@router.get("", summary="Статус источников данных (ПЛК) по доступным котельным")
async def list_my_sources(principal: Principal = Depends(get_user), db: AsyncSession = Depends(get_db)):
    """Active telemetry sources that feed at least one accessible boiler house.

    Regular users see only status/freshness of sources of their houses; internal diagnostics (error details,
    counters, credential flags) stay in the admin API."""
    now = utcnow()
    s = get_settings()
    accessible = set(await accessible_house_ids(db, principal))
    items = []
    if accessible:
        creds = list((await db.execute(
            select(IntegrationCredential).where(IntegrationCredential.is_active.is_(True)).order_by(IntegrationCredential.code)
        )).scalars().all())
        for cred in creds:
            houses = await sm.bound_houses(db, cred)
            visible = [h for h in houses if h.id in accessible]
            if not visible:
                continue
            items.append(sm.user_source_item(cred, visible, now=now, s=s))
    return {
        "items": items,
        "total": len(items),
        "now": now,
        "monitoring_enabled": bool(getattr(s, "SOURCE_MONITORING_ENABLED", True)),
        "no_data_count": sum(1 for x in items if x["status"] == sm.STATUS_NO_DATA),
        "status_counts": sm.status_counts(items),
    }
