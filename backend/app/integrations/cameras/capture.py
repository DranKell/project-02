"""Alarm snapshot capture through an external gateway or the simulator adapter."""
import uuid
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.security import decrypt_secret
from app.integrations.cameras.gateway import adapter_for_camera
from app.integrations.cameras.storage import get_snapshot_storage
from app.models.cameras import Camera, CameraSnapshot


def camera_connection(cam: Camera) -> dict:
    if cam.connection_encrypted:
        try:
            import json
            return json.loads(decrypt_secret(cam.connection_encrypted))
        except Exception:
            return {}
    return {}


async def capture_snapshot(db: AsyncSession, cam: Camera, *, caption: str = "", now: datetime | None = None) -> CameraSnapshot | None:
    """Capture a snapshot for one camera. The snapshot is always marked simulated when the camera is simulated."""
    s = get_settings()
    conn = camera_connection(cam)
    conn.setdefault("name", cam.name)
    conn.setdefault("code", cam.code)
    adapter = adapter_for_camera(cam)
    data = await adapter.snapshot(conn, timeout=s.CAMERA_CONNECTION_TIMEOUT_SECONDS)
    if not data:
        return None
    ts = now or datetime.now(timezone.utc)
    key = f"{cam.house_id}/{cam.id}/{ts.strftime('%Y%m%dT%H%M%S')}-{uuid.uuid4().hex[:8]}.svg"
    meta = await get_snapshot_storage().put(key, data, "image/svg+xml")
    snap = CameraSnapshot(house_id=cam.house_id, camera_id=cam.id, object_key=key, captured_at=ts, media_type="image/svg+xml", checksum=meta["checksum"], size_bytes=meta["size_bytes"], simulated=(cam.is_simulated or adapter.name == "simulator"), caption=caption[:512])
    db.add(snap)
    await db.flush()
    return snap


async def capture_alarm_snapshot(db: AsyncSession, *, house_id: uuid.UUID, caption: str = "", now: datetime | None = None) -> CameraSnapshot | None:
    """Capture a snapshot from the first available camera of the boiler house. Return None when no camera can capture."""
    cams = list((await db.execute(select(Camera).where(Camera.house_id == house_id).order_by(Camera.sort_order, Camera.code))).scalars().all())
    if not cams:
        return None
    for cam in cams:
        try:
            snap = await capture_snapshot(db, cam, caption=caption, now=now)
            if snap is not None:
                snap.caption = f"{cam.name} · {caption}"[:512]
                return snap
        except Exception:
            continue
    return None
