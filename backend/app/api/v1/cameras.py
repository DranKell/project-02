"""Dashboard cameras: list, short-lived playback token."""
import uuid

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_user, user_house_scope
from app.core.exceptions import NotFoundError
from app.db.session import get_db
from app.models.cameras import Camera
from app.schemas.dashboard import CameraOut, PlaybackTokenOut
from app.services.context import Principal
from app.services.houses import assert_house_access
from app.services.houses_view import camera_playback

router = APIRouter(prefix="/cameras", tags=["cameras"])


def _cam_out(c: Camera) -> dict:
    # Never return the RTSP URL or connection secrets
    return {"id": c.id, "house_id": c.house_id, "code": c.code, "name": c.name, "location": c.location, "protocol": c.protocol, "state": c.state, "last_seen_at": c.last_seen_at, "sort_order": c.sort_order, "simulated": c.is_simulated, "last_check_error": c.last_check_error}


@router.get("", response_model=list[CameraOut], summary="Камеры доступных объектов")
async def list_cameras(house_id: uuid.UUID | None = None, principal: Principal = Depends(get_user), house_ids: list[uuid.UUID] = Depends(user_house_scope), db: AsyncSession = Depends(get_db)):
    if house_id is not None:
        await assert_house_access(db, principal, house_id)
        scope = [house_id]
    else:
        scope = house_ids
    if not scope:
        return []
    rows = list((await db.execute(select(Camera).where(Camera.house_id.in_(scope)).order_by(Camera.house_id, Camera.sort_order, Camera.code))).scalars().all())
    return [_cam_out(c) for c in rows]


@router.post("/{camera_id}/playback-token", response_model=PlaybackTokenOut, summary="Краткоживущий токен воспроизведения (WebRTC/HLS)")
async def playback_token(camera_id: uuid.UUID, principal: Principal = Depends(get_user), db: AsyncSession = Depends(get_db)):
    cam = await db.get(Camera, camera_id)
    if cam is None:
        raise NotFoundError("Камера не найдена")
    await assert_house_access(db, principal, cam.house_id)
    res = await camera_playback(cam)
    return {"camera_id": res["camera_id"], "token": res["token"], "url": res["url"], "protocol": res["protocol"], "expires_in": res["expires_in"], "simulated": res["simulated"]}
