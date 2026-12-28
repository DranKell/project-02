"""In-process per-key async locks for serializing door commands in one API worker.
The database row lock (SELECT ... FOR UPDATE) protects multiple workers."""
import asyncio
from contextlib import asynccontextmanager


class KeyedLocks:
    def __init__(self) -> None:
        self._locks: dict[str, asyncio.Lock] = {}
        self._waiters: dict[str, int] = {}

    @asynccontextmanager
    async def hold(self, key: str):
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
        await lock.acquire()
        try:
            yield
        finally:
            lock.release()
            if not lock.locked():
                self._locks.pop(key, None)


_door_locks = KeyedLocks()


@asynccontextmanager
async def door_point_lock(point_id: str):
    async with _door_locks.hold("door:" + point_id):
        yield
