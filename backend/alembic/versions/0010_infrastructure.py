"""Infrastructure: backup_runs, system_health_states and default notification rule "health".

Revision ID: 0010_infrastructure
Revises: 0009_source_monitoring
Create Date: 2027-01-02
"""
import uuid
from datetime import datetime, timezone

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0010_infrastructure"
down_revision = "0009_source_monitoring"
branch_labels = None
depends_on = None

JSON = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def upgrade() -> None:
    op.create_table(
        "backup_runs",
        sa.Column("id", sa.Uuid(), primary_key=True, nullable=False),
        sa.Column("trigger", sa.String(16), nullable=False, server_default="manual"),
        sa.Column("status", sa.String(16), nullable=False, server_default="running"),
        sa.Column("target_dir", sa.String(512), nullable=False, server_default=""),
        sa.Column("filename", sa.String(255), nullable=True),
        sa.Column("size_bytes", sa.BigInteger(), nullable=True),
        sa.Column("sha256", sa.String(64), nullable=True),
        sa.Column("duration_ms", sa.Integer(), nullable=True),
        sa.Column("pruned_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("error_code", sa.String(64), nullable=True),
        sa.Column("error_message", sa.String(500), nullable=True),
        sa.Column("triggered_by", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("triggered_by_login", sa.String(128), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_backup_runs_started", "backup_runs", ["started_at"])
    op.create_index("ix_backup_runs_status_started", "backup_runs", ["status", "started_at"])

    op.create_table(
        "system_health_states",
        sa.Column("component", sa.String(32), primary_key=True, nullable=False),
        sa.Column("state", sa.String(16), nullable=False, server_default="ok"),
        sa.Column("consecutive_failures", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_checked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_ok_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error_code", sa.String(64), nullable=True),
        sa.Column("alert_active", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("alert_raised_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("alert_resolved_at", sa.DateTime(timezone=True), nullable=True),
    )

    bind = op.get_bind()
    rules = sa.table(
        "notification_rules",
        sa.column("id", sa.Uuid()),
        sa.column("code", sa.String()),
        sa.column("name", sa.String()),
        sa.column("event_type", sa.String()),
        sa.column("enabled", sa.Boolean()),
        sa.column("channels", JSON),
        sa.column("recipients", sa.Text()),
        sa.column("template", sa.Text()),
        sa.column("throttle_seconds", sa.Integer()),
        sa.column("updated_by", sa.Uuid()),
        sa.column("created_at", sa.DateTime(timezone=True)),
        sa.column("updated_at", sa.DateTime(timezone=True)),
    )
    exists = bind.execute(sa.select(rules.c.id).where(rules.c.code == "health")).first()
    if exists is None:
        now = datetime.now(timezone.utc)
        bind.execute(
            rules.insert().values(
                id=uuid.uuid4(),
                code="health",
                name="Инфраструктура (недоступность PostgreSQL / Redis)",
                event_type="health",
                enabled=True,
                channels=["email"],
                recipients="admin@example.local; dispatcher@example.local",
                template="{title}: {message}",
                throttle_seconds=0,
                updated_by=None,
                created_at=now,
                updated_at=now,
            )
        )


def downgrade() -> None:
    bind = op.get_bind()
    rules = sa.table("notification_rules", sa.column("code", sa.String()))
    bind.execute(rules.delete().where(rules.c.code == "health"))
    op.drop_table("system_health_states")
    op.drop_index("ix_backup_runs_status_started", table_name="backup_runs")
    op.drop_index("ix_backup_runs_started", table_name="backup_runs")
    op.drop_table("backup_runs")
