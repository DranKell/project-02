"""Rotation of JWT_SECRET / refresh sessions and re-encryption of AES-GCM connection secrets (cameras, SKUD)."""
from __future__ import annotations

import hashlib
import uuid

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import security as sec
from app.core.config import get_settings
from app.core.exceptions import ConflictError
from app.models.accounts import AuthSession, User
from app.models.cameras import Camera
from app.models.skud import AccessController
from app.services.audit import write_audit
from app.services.context import ClientInfo, Principal, utcnow


def jwt_key_fingerprint(raw: str | None = None) -> str:
    s = get_settings()
    val = raw if raw is not None else (s.JWT_SECRET or "")
    if not val:
        return ""
    return hashlib.sha256(b"boiler-house-jwt-fp:" + val.encode("utf-8")).hexdigest()[:12]


async def key_rotation_status(db: AsyncSession) -> dict:
    """Safe diagnostics for JWT_SECRET, CONNECTION_ENCRYPTION_KEY, sessions and must_change_password accounts."""
    s = get_settings()
    cameras = list((await db.execute(select(Camera).where(Camera.connection_encrypted.is_not(None)))).scalars().all())
    controllers = list(
        (await db.execute(select(AccessController).where(AccessController.connection_encrypted.is_not(None)))).scalars().all()
    )

    cam_current = cam_legacy = cam_broken = 0
    for cam in cameras:
        ct = (cam.connection_encrypted or "").strip()
        if not ct:
            continue
        if sec.secret_uses_current_key(ct):
            cam_current += 1
        else:
            try:
                sec.decrypt_secret(ct)
                cam_legacy += 1
            except Exception:
                cam_broken += 1

    ctrl_current = ctrl_legacy = ctrl_broken = 0
    for ctrl in controllers:
        ct = (ctrl.connection_encrypted or "").strip()
        if not ct:
            continue
        if sec.secret_uses_current_key(ct):
            ctrl_current += 1
        else:
            try:
                sec.decrypt_secret(ct)
                ctrl_legacy += 1
            except Exception:
                ctrl_broken += 1

    now = utcnow()
    active_sessions = int(
        (
            await db.execute(
                select(func.count())
                .select_from(AuthSession)
                .where(AuthSession.revoked_at.is_(None), AuthSession.expires_at > now)
            )
        ).scalar_one()
    )
    pending_pwd_changes = int(
        (
            await db.execute(
                select(func.count())
                .select_from(User)
                .where(User.is_active.is_(True), User.must_change_password.is_(True))
            )
        ).scalar_one()
    )

    return {
        "jwt": {
            "algorithm": s.JWT_ALGORITHM,
            "access_ttl_seconds": int(s.ACCESS_TOKEN_TTL_SECONDS),
            "refresh_ttl_seconds": int(s.REFRESH_TOKEN_TTL_SECONDS),
            "active_key_fingerprint": jwt_key_fingerprint(),
            "previous_keys_count": len(s.jwt_previous_secret_list),
            "rotation_window_active": len(s.jwt_previous_secret_list) > 0,
        },
        "connection_encryption": {
            "active_key_fingerprint": sec.aes_key_fingerprint(),
            "previous_keys_count": len(s.connection_encryption_previous_list),
            "cameras_total_encrypted": cam_current + cam_legacy + cam_broken,
            "cameras_current_key": cam_current,
            "cameras_needs_reencrypt": cam_legacy,
            "cameras_undecryptable": cam_broken,
            "controllers_total_encrypted": ctrl_current + ctrl_legacy + ctrl_broken,
            "controllers_current_key": ctrl_current,
            "controllers_needs_reencrypt": ctrl_legacy,
            "controllers_undecryptable": ctrl_broken,
            "needs_reencrypt_total": cam_legacy + ctrl_legacy,
            "undecryptable_total": cam_broken + ctrl_broken,
        },
        "sessions": {
            "active_count": active_sessions,
        },
        "passwords": {
            "pending_mandatory_change_count": pending_pwd_changes,
        },
    }


async def reencrypt_connection_secrets(
    db: AsyncSession,
    *,
    dry_run: bool = False,
    actor: Principal | None = None,
    info: ClientInfo | None = None,
) -> dict:
    """Atomically re-encrypt all Camera and AccessController secrets with the active CONNECTION_ENCRYPTION_KEY."""
    s = get_settings()
    cameras = list((await db.execute(select(Camera).order_by(Camera.code))).scalars().all())
    controllers = list((await db.execute(select(AccessController).order_by(AccessController.code))).scalars().all())

    cam_rotated = cam_current = 0
    ctrl_rotated = ctrl_current = 0
    undecryptable: list[dict] = []

    planned_cam: list[tuple[Camera, str]] = []
    for cam in cameras:
        ct = (cam.connection_encrypted or "").strip()
        if not ct:
            continue
        if sec.secret_uses_current_key(ct):
            cam_current += 1
            continue
        try:
            plaintext = sec.decrypt_secret(ct)
        except Exception:
            undecryptable.append({"entity_type": "camera", "id": str(cam.id), "code": cam.code})
            continue
        new_ct = sec.encrypt_secret(plaintext)
        if not sec.secret_uses_current_key(new_ct):
            raise RuntimeError("Re-encrypted camera ciphertext failed primary-key verification")
        planned_cam.append((cam, new_ct))

    planned_ctrl: list[tuple[AccessController, str]] = []
    for ctrl in controllers:
        ct = (ctrl.connection_encrypted or "").strip()
        if not ct:
            continue
        if sec.secret_uses_current_key(ct):
            ctrl_current += 1
            continue
        try:
            plaintext = sec.decrypt_secret(ct)
        except Exception:
            undecryptable.append({"entity_type": "access_controller", "id": str(ctrl.id), "code": ctrl.code})
            continue
        new_ct = sec.encrypt_secret(plaintext)
        if not sec.secret_uses_current_key(new_ct):
            raise RuntimeError("Re-encrypted controller ciphertext failed primary-key verification")
        planned_ctrl.append((ctrl, new_ct))

    if undecryptable:
        await db.rollback()
        raise ConflictError(
            "Часть зашифрованных параметров подключения не удалось расшифровать: добавьте прежний ключ в CONNECTION_ENCRYPTION_PREVIOUS_KEYS перед ротацией",
            undecryptable,
        )

    cam_rotated = len(planned_cam)
    ctrl_rotated = len(planned_ctrl)
    fp = sec.aes_key_fingerprint()

    if not dry_run:
        for cam, new_ct in planned_cam:
            cam.connection_encrypted = new_ct
        for ctrl, new_ct in planned_ctrl:
            ctrl.connection_encrypted = new_ct
        await db.flush()
        await write_audit(
            db,
            action="security.reencrypt_connections",
            entity_type="infrastructure",
            entity_id="connection_encryption",
            after={
                "key_fingerprint": fp,
                "previous_keys_configured": len(s.connection_encryption_previous_list),
                "cameras_rotated": cam_rotated,
                "cameras_already_current": cam_current,
                "controllers_rotated": ctrl_rotated,
                "controllers_already_current": ctrl_current,
            },
            actor=actor,
            actor_login=None if actor else "cli",
            actor_role=None if actor else "SYSTEM",
            info=info,
        )
        await db.commit()

    return {
        "ok": True,
        "dry_run": bool(dry_run),
        "key_fingerprint": fp,
        "cameras_rotated": cam_rotated,
        "cameras_already_current": cam_current,
        "controllers_rotated": ctrl_rotated,
        "controllers_already_current": ctrl_current,
        "total_rotated": cam_rotated + ctrl_rotated,
    }


async def revoke_all_sessions(
    db: AsyncSession,
    *,
    keep_session_id: uuid.UUID | None = None,
    reason: str = "security_rotation",
    actor: Principal | None = None,
    info: ClientInfo | None = None,
) -> dict:
    """Revoke all active refresh sessions (optionally keeping the caller's current admin session)."""
    now = utcnow()
    clean_reason = (reason or "security_rotation").strip()[:64]
    stmt = update(AuthSession).where(AuthSession.revoked_at.is_(None)).values(revoked_at=now, revoked_reason=clean_reason)
    if keep_session_id is not None:
        stmt = stmt.where(AuthSession.id != keep_session_id)
    res = await db.execute(stmt)
    revoked_count = int(res.rowcount or 0)
    await write_audit(
        db,
        action="auth.revoke_all_sessions",
        entity_type="infrastructure",
        entity_id="auth_sessions",
        after={
            "sessions_revoked": revoked_count,
            "keep_current": keep_session_id is not None,
            "reason": clean_reason,
        },
        actor=actor,
        actor_login=None if actor else "cli",
        actor_role=None if actor else "SYSTEM",
        info=info,
        created_at=now,
    )
    await db.commit()
    return {"ok": True, "sessions_revoked": revoked_count, "keep_current": keep_session_id is not None}
