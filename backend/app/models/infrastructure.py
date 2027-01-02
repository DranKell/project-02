"""Infrastructure models: scheduled backup runs and /health/ready component states."""
import uuid
from datetime import datetime

from sqlalchemy import BigInteger, Boolean, DateTime, ForeignKey, Index, Integer, String, false
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, UUIDPrimaryKeyMixin, utcnow


class BackupRun(UUIDPrimaryKeyMixin, Base):
    """History of scheduled, manual and CLI PostgreSQL backups (no DSN or credentials stored)."""

    __tablename__ = "backup_runs"
    __table_args__ = (
        Index("ix_backup_runs_started", "started_at"),
        Index("ix_backup_runs_status_started", "status", "started_at"),
    )

    trigger: Mapped[str] = mapped_column(String(16), nullable=False, default="manual")  # scheduled | manual | cli
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="running")  # running | ok | failed
    target_dir: Mapped[str] = mapped_column(String(512), nullable=False, default="")
    filename: Mapped[str | None] = mapped_column(String(255), nullable=True)
    size_bytes: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    pruned_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_message: Mapped[str | None] = mapped_column(String(500), nullable=True)
    triggered_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    triggered_by_login: Mapped[str | None] = mapped_column(String(128), nullable=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class SystemHealthState(Base):
    """Persisted /health/ready state per dependency component (postgres, redis) to deduplicate alerts across workers."""

    __tablename__ = "system_health_states"

    component: Mapped[str] = mapped_column(String(32), primary_key=True)  # postgres | redis
    state: Mapped[str] = mapped_column(String(16), nullable=False, default="ok", server_default="ok")  # ok | degraded
    consecutive_failures: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_ok_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    alert_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=false())
    alert_raised_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    alert_resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
