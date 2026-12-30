"""Camera connection probe with timeout (used by the admin test-connection button and background healthcheck)."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.integrations.cameras.capture import camera_connection
from app.integrations.cameras.gateway import adapter_for_camera
from app.models.cameras import Camera
from app.services.context import ClientInfo, utcnow
from app.services.audit import write_audit


@dataclass
class CameraProbeOutcome:
    state: str
    message: str
    simulated: bool
    timed_out: bool = False
    error: str | None = None


async def probe_camera(cam: Camera, *, timeout: float | None = None) -> CameraProbeOutcome:
    """Probe a camera adapter in a worker thread with a hard timeout.

    The adapter call itself (httpx / snapshot / probe) has its own timeout, but a hung DNS or gateway
    must never block the request handler, the healthcheck loop or other cameras. The coroutine is wrapped
    into asyncio.wait_for; on timeout the camera is reported as unknown with a timeout reason."""
    s = get_settings()
    limit = float(timeout if timeout is not None else s.CAMERA_CONNECTION_TIMEOUT_SECONDS)
    adapter = adapter_for_camera(cam)
    conn = camera_connection(cam)
    conn.setdefault("code", cam.code)
    conn.setdefault("name", cam.name)
    try:
        res = await asyncio.wait_for(adapter.probe(conn), timeout=max(0.05, limit))
        return CameraProbeOutcome(state=res.state, message=res.message, simulated=bool(res.simulated))
    except (asyncio.TimeoutError, TimeoutError):
        msg = f"Таймаут проверки камеры ({limit:g} с)"
        return CameraProbeOutcome(state="unknown", message=msg, simulated=bool(getattr(adapter, "simulated", False)), timed_out=True, error="TimeoutError")
    except Exception as exc:  # noqa: BLE001 - adapter failures are reported as unknown
        return CameraProbeOutcome(state="unknown", message=f"Ошибка проверки: {type(exc).__name__}", simulated=False, error=type(exc).__name__)


def apply_probe_result(cam: Camera, outcome: CameraProbeOutcome, *, now=None) -> dict:
    """Apply a probe outcome to the camera fields and return a safe audit snapshot."""
    now = now or utcnow()
    before = {"state": cam.state, "last_check_error": cam.last_check_error}
    cam.state = outcome.state
    cam.last_check_error = None if outcome.state == "online" else (outcome.message or outcome.error or "")[:255]
    if outcome.state == "online":
        cam.last_seen_at = now
    after = {"state": cam.state, "last_check_error": cam.last_check_error}
    return {"before": before, "after": after, "changed": before != after}


async def test_camera_and_record(db: AsyncSession, cam: Camera, *, info: ClientInfo | None = None, now=None, actor=None) -> CameraProbeOutcome:
    """Probe one camera and persist the result (used by the admin test-connection endpoint/background task)."""
    now = now or utcnow()
    outcome = await probe_camera(cam)
    snap = apply_probe_result(cam, outcome, now=now)
    # Audit every explicit admin connection test (the admin actor is recorded when the probe runs).
    await write_audit(
        db, action="camera.test_connection", entity_type="camera", entity_id=cam.id, house_id=cam.house_id,
        before=snap["before"], after={**snap["after"], "message": (outcome.message or "")[:200], "simulated": outcome.simulated, "timed_out": outcome.timed_out},
        actor=actor, actor_login="system" if actor is None else None, actor_role="SYSTEM" if actor is None else None,
        info=info, created_at=now,
    )
    await db.commit()
    return outcome


async def run_camera_healthchecks(db: AsyncSession, *, now=None, limit: int = 50) -> dict:
    """Background camera healthcheck pass with exponential backoff.

    Every camera whose next_health_check_at is due (or not set) is probed with CAMERA_CONNECTION_TIMEOUT_SECONDS.
    Success resets the consecutive failure counter and schedules the next check after
    CAMERA_HEALTHCHECK_INTERVAL_SECONDS. A failure (including timeout) increments health_failures and delays the
    next check exponentially: interval * 2 ** min(failures - 1, 6), capped at MAX_BACKOFF_FACTOR * interval.
    State changes are audited (camera.healthcheck) and camera.status_changed is enqueued."""
    from datetime import timedelta

    from sqlalchemy import or_, select

    from app.models.cameras import Camera
    from app.services.outbox import enqueue_event

    s = get_settings()
    now = now or utcnow()
    interval = max(1.0, float(s.CAMERA_HEALTHCHECK_INTERVAL_SECONDS))
    max_factor = 32.0
    stmt = select(Camera).where(or_(Camera.next_health_check_at.is_(None), Camera.next_health_check_at <= now)).order_by(Camera.house_id, Camera.sort_order, Camera.code).limit(limit)
    cameras = list((await db.execute(stmt)).scalars().all())
    checked = failed = 0
    for cam in cameras:
        outcome = await probe_camera(cam)
        before = {"state": cam.state, "last_check_error": cam.last_check_error}
        cam.last_health_check_at = now
        if outcome.state == "online":
            cam.health_failures = 0
            cam.next_health_check_at = now + timedelta(seconds=interval)
        else:
            cam.health_failures = int(cam.health_failures or 0) + 1
            factor = min(max_factor, float(2 ** min(cam.health_failures - 1, 6)))
            cam.next_health_check_at = now + timedelta(seconds=interval * factor)
            failed += 1
        cam.state = outcome.state
        cam.last_check_error = None if outcome.state == "online" else (outcome.message or outcome.error or "")[:255]
        if outcome.state == "online":
            cam.last_seen_at = now
        after = {
            "state": cam.state, "last_check_error": cam.last_check_error, "health_failures": cam.health_failures,
            "next_health_check_at": cam.next_health_check_at.isoformat() if cam.next_health_check_at else None,
            "timed_out": outcome.timed_out, "simulated": outcome.simulated,
        }
        if before["state"] != cam.state:
            await write_audit(
                db, action="camera.healthcheck", entity_type="camera", entity_id=cam.id, house_id=cam.house_id,
                before=before, after=after, actor_login="system", actor_role="SYSTEM", created_at=now,
            )
        if before["state"] != cam.state:
            enqueue_event(db, "camera.status_changed", cam.house_id, {"camera_id": str(cam.id), "code": cam.code, "state": cam.state, "simulated": cam.is_simulated}, now)
        checked += 1
    if checked:
        await db.commit()
    return {"cameras_checked": checked, "cameras_failed": failed}
