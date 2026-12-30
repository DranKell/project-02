"""Dashboard cameras: list, short-lived playback token, token-protected simulated playback stream."""
import uuid

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_user, user_house_scope
from app.core.exceptions import ForbiddenError, NotFoundError, UnauthorizedError
from app.db.session import get_db
from app.integrations.cameras.simulated import simulated_snapshot_svg
from app.models.cameras import Camera
from app.schemas.dashboard import CameraOut, PlaybackTokenOut
from app.services.context import Principal, utcnow
from app.services.houses import accessible_house_ids, assert_house_access
from app.services.houses_view import camera_playback, verify_playback_token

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


@router.get("/simulated-stream", summary="Симулированная трансляция камеры (только по краткоживущему playback-токену)")
async def simulated_stream(
    request: Request,
    camera_id: uuid.UUID | None = Query(default=None, description="Идентификатор камеры (должен совпадать с токеном)"),
    token: str | None = Query(default=None, description="Краткоживущий playback-токен из POST /cameras/{id}/playback-token"),
    expires: int | None = Query(default=None, ge=0, description="Unix-время истечения ссылки"),
    db: AsyncSession = Depends(get_db),
):
    """Token-protected simulated camera frame (SVG). No real video server exists.

    The playback token is a short-lived JWT (aud=camera-playback, sub=camera id). The stream endpoint works
    without an interactive session (frames/hls-like polling), but only with a valid token: an expired, forged or
    foreign-camera token is rejected (401). If a user bearer token is also present, the house scope is re-checked (403).
    """
    if not token:
        raise UnauthorizedError("Требуется playback-токен камеры")
    bound_camera = verify_playback_token(token)
    if not bound_camera:
        raise UnauthorizedError("Playback-токен недействителен или истёк")
    if camera_id is not None and str(camera_id) != bound_camera:
        raise ForbiddenError("Playback-токен выдан для другой камеры")
    if expires is not None and expires < int(utcnow().timestamp()) - 1:
        # The URL expiry parameter is an extra guard and can never extend the signed token lifetime.
        raise UnauthorizedError("Ссылка воспроизведения истекла")
    try:
        cam_uuid = uuid.UUID(bound_camera)
    except Exception:
        raise UnauthorizedError("Playback-токен недействителен")
    cam = await db.get(Camera, cam_uuid)
    if cam is None:
        raise NotFoundError("Камера не найдена")
    if not (cam.is_simulated or cam.protocol == "simulator"):
        raise NotFoundError("Симулированная трансляция доступна только для демо-камеры")
    # Optional user session: if the caller is authenticated, the camera must be in the user's house scope.
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        try:
            principal = await get_user(request, db)
        except Exception:
            principal = None
        if principal is not None:
            allowed = set(await accessible_house_ids(db, principal))
            if cam.house_id not in allowed:
                raise ForbiddenError("Нет доступа к камере")
    svg = simulated_snapshot_svg(f"{cam.name} · демо-трансляция")
    return Response(content=svg.encode("utf-8"), media_type="image/svg+xml", headers={"Cache-Control": "no-store", "X-Simulated": "true"})
