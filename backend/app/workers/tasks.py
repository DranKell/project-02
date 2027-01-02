"""Celery tasks: outbox publication, aggregates, retention, presence cleanup and the simulator loop."""
import asyncio
import threading

from app.workers.celery_app import celery_app


def _run(coro):
    try:
        loop = asyncio.get_event_loop()
        if loop.is_closed():
            raise RuntimeError
    except Exception:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
    return loop.run_until_complete(coro)


async def _with_db(fn):
    from app.db.session import get_sessionmaker
    async with get_sessionmaker()() as db:
        return await fn(db)


@celery_app.task(name="app.workers.tasks.publish_outbox")
def publish_outbox():
    from app.services.source_monitoring import check_sources
    from app.workers.outbox_publisher import publish_outbox as _pub

    async def go(db):
        # "No data from PLC" alerts are checked before the outbox pass so their notification requests are
        # published by the same task.
        try:
            await check_sources(db)
        except Exception:
            await db.rollback()
        # hub.publish fans out to local connections and to Redis pub/sub for all API workers (JOB_RUNNER=celery).
        return await _pub(db, use_hub=True)
    return _run(_with_db(go))


@celery_app.task(name="app.workers.tasks.close_expired_locks")
def close_expired_locks():
    from app.services.skud import auto_close_expired
    return _run(_with_db(lambda db: auto_close_expired(db)))


@celery_app.task(name="app.workers.tasks.build_aggregates")
def build_aggregates():
    from app.services.energy import build_energy_aggregates
    from app.services.telemetry import build_aggregates as _ba, refresh_stale_statuses

    async def go(db):
        await refresh_stale_statuses(db)
        n = await _ba(db)
        e = await build_energy_aggregates(db)
        return {"aggregates": n, "energy_aggregates": e}
    return _run(_with_db(go))


@celery_app.task(name="app.workers.tasks.camera_healthcheck")
def camera_healthcheck():
    from app.services.camera_health import run_camera_healthchecks

    async def go(db):
        return await run_camera_healthchecks(db)
    return _run(_with_db(go))


@celery_app.task(name="app.workers.tasks.apply_retention")
def apply_retention():
    from app.services.telemetry import apply_retention as _ar
    return _run(_with_db(lambda db: _ar(db)))


@celery_app.task(name="app.workers.tasks.health_ready_check")
def health_ready_check():
    from app.services.health_monitor import monitor_health_once
    from app.workers.outbox_publisher import publish_outbox as _pub

    async def go():
        res = await monitor_health_once(None)
        if res.get("db_persisted"):
            async def _flush(db):
                await _pub(db, use_hub=True)
            try:
                await _with_db(_flush)
            except Exception:
                pass
        return res

    return _run(go())


@celery_app.task(name="app.workers.tasks.scheduled_backup")
def scheduled_backup():
    from app.services.backup import run_scheduled_backup_if_due

    return _run(_with_db(lambda db: run_scheduled_backup_if_due(db)))


@celery_app.task(name="app.workers.tasks.capture_snapshot")
def capture_snapshot(alarm_id: str):
    import uuid
    from app.models.alarms import Alarm
    from app.models.assets import BoilerHouse
    from app.services.telemetry import capture_snapshot_safe

    async def go(db):
        alarm = await db.get(Alarm, uuid.UUID(alarm_id))
        if alarm is None:
            return {"ok": False}
        house = await db.get(BoilerHouse, alarm.house_id)
        await capture_snapshot_safe(db, alarm, house)
        await db.commit()
        return {"ok": alarm.snapshot_id is not None, "error": alarm.snapshot_error}
    return _run(_with_db(go))


@celery_app.task(name="app.workers.tasks.simulator_tick")
def simulator_tick():
    from app.integrations.telemetry.simulator import simulator

    async def go(db):
        return await simulator.process_tick(db)
    return _run(_with_db(go))


@celery_app.task(name="app.workers.tasks.simulator_run")
def simulator_run(ticks: int | None = None, interval: float | None = None):
    """Run the simulator loop in a dedicated worker queue."""
    from app.integrations.telemetry.simulator import simulator
    from app.db.session import get_sessionmaker

    async def go():
        return await simulator.run_forever(get_sessionmaker(), ticks=ticks, interval=interval)
    return _run(go())
