"""Rate limiter abstraction. Uses Redis when available; falls back to an in-process window counter."""
import time

from app.core.config import get_settings
from app.core.exceptions import RateLimitedError


class RateLimiter:
    def __init__(self) -> None:
        self._mem: dict[str, list[float]] = {}
        self._redis = None

    def _get_redis(self):
        if self._redis is False:
            return None
        if self._redis is None:
            try:
                import redis.asyncio as aioredis
                self._redis = aioredis.from_url(get_settings().REDIS_URL, socket_connect_timeout=0.3, socket_timeout=0.3, decode_responses=True)
            except Exception:
                self._redis = False
                return None
        return self._redis

    async def hit(self, key: str, limit: int, window_seconds: int) -> None:
        r = self._get_redis()
        if r is not None:
            try:
                n = await r.incr("rl:" + key)
                if n == 1:
                    await r.expire("rl:" + key, window_seconds)
                if n > limit:
                    raise RateLimitedError()
                return
            except RateLimitedError:
                raise
            except Exception:
                self._redis = False
        now = time.monotonic()
        arr = [t for t in self._mem.get(key, []) if now - t < window_seconds]
        arr.append(now)
        self._mem[key] = arr
        if len(arr) > limit:
            raise RateLimitedError()

    def reset(self) -> None:
        self._mem.clear()
        self._redis = None


limiter = RateLimiter()
