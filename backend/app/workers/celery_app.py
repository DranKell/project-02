"""Celery application (worker and beat) using Redis as broker and result backend."""
from celery import Celery
from celery.schedules import schedule

from app.core.config import get_settings

_settings = get_settings()

celery_app = Celery("boiler_house", broker=_settings.celery_broker, backend=_settings.celery_backend, include=["app.workers.tasks"])
celery_app.conf.update(
    timezone="UTC",
    task_always_eager=False,
    worker_prefetch_multiplier=1,
    task_acks_late=True,
    broker_connection_retry_on_startup=True,
    beat_schedule={
        "publish-outbox": {"task": "app.workers.tasks.publish_outbox", "schedule": schedule(_settings.OUTBOX_POLL_SECONDS)},
        "close-expired-locks": {"task": "app.workers.tasks.close_expired_locks", "schedule": 2.0},
        "build-aggregates": {"task": "app.workers.tasks.build_aggregates", "schedule": 60.0},
        "camera-healthcheck": {"task": "app.workers.tasks.camera_healthcheck", "schedule": max(1.0, float(_settings.CAMERA_HEALTHCHECK_INTERVAL_SECONDS))},
        "health-ready-check": {"task": "app.workers.tasks.health_ready_check", "schedule": max(5.0, float(_settings.HEALTH_MONITOR_INTERVAL_SECONDS))},
        "scheduled-backup": {"task": "app.workers.tasks.scheduled_backup", "schedule": 60.0},
        "retention": {"task": "app.workers.tasks.apply_retention", "schedule": 3600.0},
    },
)
