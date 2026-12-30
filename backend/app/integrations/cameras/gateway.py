"""MediaMTX / go2rtc adapter. The gateway URL comes from configuration; the stream path is the camera code."""
from __future__ import annotations

import httpx

from app.core.config import get_settings
from app.integrations.cameras.base import CameraAdapter, CameraProbeResult, PlaybackInfo
from app.integrations.cameras.simulated import simulated_snapshot_svg


class GatewayCameraAdapter(CameraAdapter):
    name = "media_mtx"

    def __init__(self, kind: str = "media_mtx", base_url: str = "", timeout: float = 3.0):
        self.kind = kind if kind in ("media_mtx", "go2rtc") else "media_mtx"
        self.base_url = (base_url or "").rstrip("/")
        self.timeout = timeout

    @classmethod
    def from_settings(cls) -> "GatewayCameraAdapter":
        s = get_settings()
        return cls(kind=s.CAMERA_ADAPTER, base_url=s.CAMERA_GATEWAY_URL, timeout=s.CAMERA_CONNECTION_TIMEOUT_SECONDS)

    @property
    def configured(self) -> bool:
        return bool(self.base_url)

    async def probe(self, connection: dict) -> CameraProbeResult:
        if not self.configured:
            return CameraProbeResult(state="unknown", message="CAMERA_GATEWAY_URL не задан: состояние камеры неизвестно", simulated=False)
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                r = await client.get(f"{self.base_url}/v3/paths/list" if self.kind == "media_mtx" else f"{self.base_url}/api/streams")
                if r.status_code < 400:
                    return CameraProbeResult(state="online", message="gateway ok", simulated=False)
                return CameraProbeResult(state="offline", message=f"gateway HTTP {r.status_code}", simulated=False)
        except Exception as exc:
            return CameraProbeResult(state="offline", message=f"нет связи с видеошлюзом: {type(exc).__name__}", simulated=False)

    async def playback(self, connection: dict, *, ttl_seconds: int) -> PlaybackInfo:
        if not self.configured:
            raise RuntimeError("CAMERA_GATEWAY_URL не задан")
        # Stream path in MediaMTX/go2rtc is the configured stream name or the camera code (never the raw RTSP URL).
        stream = connection.get("stream") or connection.get("code") or connection.get("path") or "cam"
        stream = str(stream).strip().strip("/") or "cam"
        # The gateway issues short-lived playback links; we never return rtsp://.
        if self.kind == "go2rtc":
            return PlaybackInfo(url=f"{self.base_url}/api/webrtc?src={stream}", protocol="webrtc", simulated=False)
        return PlaybackInfo(url=f"{self.base_url}/webrtc/{stream}", protocol="webrtc", simulated=False)

    async def snapshot(self, connection: dict, *, timeout: float) -> bytes | None:
        return None


class SimulatedCameraAdapter(CameraAdapter):
    name = "simulator"

    async def probe(self, connection: dict) -> CameraProbeResult:
        return CameraProbeResult(state="online", message="симулятор камеры", simulated=True)

    async def playback(self, connection: dict, *, ttl_seconds: int, token: str = "", camera_id: str = "") -> PlaybackInfo:
        # Short-lived simulated playback link bound to the camera playback token. No real video server exists.
        import time

        params = []
        if camera_id:
            params.append(f"camera_id={camera_id}")
        params.append(f"expires={int(time.time()) + int(ttl_seconds)}")
        if token:
            params.append(f"token={token}")
        return PlaybackInfo(url=f"/api/v1/cameras/simulated-stream?{'&'.join(params)}", protocol="hls", simulated=True)

    async def snapshot(self, connection: dict, *, timeout: float) -> bytes | None:
        name = connection.get("name") or connection.get("code") or "Камера"
        return simulated_snapshot_svg(name).encode("utf-8")


def adapter_for_camera(cam) -> CameraAdapter:
    s = get_settings()
    if cam.is_simulated or cam.protocol == "simulator":
        return SimulatedCameraAdapter()
    if s.CAMERA_ADAPTER in ("media_mtx", "go2rtc"):
        return GatewayCameraAdapter.from_settings()
    return GatewayCameraAdapter(kind="none", base_url="", timeout=s.CAMERA_CONNECTION_TIMEOUT_SECONDS)
