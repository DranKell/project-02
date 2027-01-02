"""In-process background scheduler for development and tests (JOB_RUNNER=inprocess).
In production the same tasks run through Celery beat/worker with Redis."""
import asyncio

from app.core.config import get_settings
from app.core.logging import configure_logging
from app.db.session import get_sessionmaker
from app.workers.outbox_publisher import run_background_once


class InProcessScheduler:
    def __init__(self) -> None:
        self._task: asyncio.Task | None = None
        self._stop = asyncio.Event()
        self.last_result: dict | None = None
        self.runs = 0

    async def _loop(self) -> None:
        s = get_settings()
        interval = max(0.2, s.OUTBOX_POLL_SECONDS)
        maker = get_sessionmaker()
        last_heavy = 0.0
        while not self._stop.is_set():
            try:
                async with maker() as db:
                    import time as _time
                    self.last_result = await run_background_once(db, use_hub=True, heavy=(_time.monotonic() - last_heavy) >= 15.0)
                    if (_time.monotonic() - last_heavy) >= 15.0:
                        last_heavy = _time.monotonic()
                    self.runs += 1
            except Exception:
                try:
                    from app.services.health_monitor import monitor_health_once

                    await monitor_health_once(None)
                except Exception:
                    pass
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=interval)
            except asyncio.TimeoutError:
                pass
            except Exception:
                pass

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._stop.clear()
            self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        self._stop.set()
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=5)
            except Exception:
                self._task.cancel()
            self._task = None


scheduler = InProcessScheduler()
