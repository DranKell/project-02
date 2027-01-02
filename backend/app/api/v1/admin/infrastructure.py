"""Admin: infrastructure status, /health/ready monitoring, PostgreSQL backups and key/session rotation."""
from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_admin
from app.db.session import get_db
from app.schemas.admin import ReencryptConnectionsRequest, RevokeAllSessionsRequest
from app.services import backup as backup_svc
from app.services import health_monitor as health_svc
from app.services import key_rotation as key_svc
from app.services.context import Principal, client_info, utcnow
from app.workers.outbox_publisher import publish_outbox

router = APIRouter(prefix="/admin/infrastructure", tags=["admin-infrastructure"])


@router.get("", summary="Сводный статус инфраструктуры: /health/ready, резервные копии, ротация ключей и сессии")
async def get_infrastructure_status(
    backups_limit: int = Query(default=20, ge=1, le=100),
    admin: Principal = Depends(get_admin),
    db: AsyncSession = Depends(get_db),
):
    return {
        "now": utcnow(),
        "health": await health_svc.health_monitor_status(db),
        "backups": await backup_svc.backup_public_status(db, limit=backups_limit),
        "security": await key_svc.key_rotation_status(db),
    }


@router.post("/health/check", summary="Выполнить проверку /health/ready с обработкой алертов мониторинга")
async def run_health_check_now(
    admin: Principal = Depends(get_admin),
    db: AsyncSession = Depends(get_db),
):
    check_res = await health_svc.monitor_health_once(db, force=True)
    if check_res.get("db_persisted"):
        try:
            await publish_outbox(db, use_hub=True)
        except Exception:
            await db.rollback()
    return {
        "result": check_res,
        "health": await health_svc.health_monitor_status(db),
    }


@router.post("/backups/run", summary="Создать резервную копию PostgreSQL в BACKUP_DIR")
async def trigger_backup_now(
    request: Request,
    admin: Principal = Depends(get_admin),
    db: AsyncSession = Depends(get_db),
):
    run = await backup_svc.run_backup(db, trigger="manual", actor=admin, info=client_info(request))
    return {
        "ok": True,
        "run": run,
        "backups": await backup_svc.backup_public_status(db, limit=20),
    }


@router.post("/rotate-connection-keys", summary="Перешифровать секреты подключений камер и СКУД текущим CONNECTION_ENCRYPTION_KEY")
async def rotate_connection_keys(
    payload: ReencryptConnectionsRequest,
    request: Request,
    admin: Principal = Depends(get_admin),
    db: AsyncSession = Depends(get_db),
):
    res = await key_svc.reencrypt_connection_secrets(
        db,
        dry_run=bool(payload.dry_run),
        actor=admin,
        info=client_info(request),
    )
    return {
        **res,
        "security": await key_svc.key_rotation_status(db),
    }


@router.post("/sessions/revoke-all", summary="Отозвать активные refresh-сессии (при ротации JWT_SECRET или инциденте)")
async def revoke_sessions(
    payload: RevokeAllSessionsRequest,
    request: Request,
    admin: Principal = Depends(get_admin),
    db: AsyncSession = Depends(get_db),
):
    res = await key_svc.revoke_all_sessions(
        db,
        keep_session_id=(admin.sid if payload.keep_current else None),
        reason=payload.reason,
        actor=admin,
        info=client_info(request),
    )
    return {
        **res,
        "security": await key_svc.key_rotation_status(db),
    }
