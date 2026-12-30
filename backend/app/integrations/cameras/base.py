"""Camera adapter interface. The video server is external: MediaMTX or go2rtc; FastAPI does not serve video."""
from abc import ABC, abstractmethod
from dataclasses import dataclass


@dataclass
class CameraProbeResult:
    state: str  # online | offline | unknown
    message: str = ""
    simulated: bool = False


@dataclass
class PlaybackInfo:
    url: str
    protocol: str  # webrtc | hls
    simulated: bool = False


class CameraAdapter(ABC):
    name = "base"

    @abstractmethod
    async def probe(self, connection: dict) -> CameraProbeResult:
        """Check the camera through the video gateway. Use a timeout and never raise for a connection problem."""

    @abstractmethod
    async def playback(self, connection: dict, *, ttl_seconds: int, token: str = "", camera_id: str = "") -> PlaybackInfo:
        """Return a short-lived playback URL. Never return the raw RTSP URL of the camera."""

    @abstractmethod
    async def snapshot(self, connection: dict, *, timeout: float) -> bytes | None:
        """Return an image for a simulated camera, or None when no snapshot source exists."""
