"""Source monitoring: heartbeat, telemetry freshness, counters, "no data from PLC" alert and default rule.

Revision ID: 0009_source_monitoring
Revises: 0008_door_limits
Create Date: 2027-01-01
"""
import uuid
from datetime import datetime, timezone

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0009_source_monitoring"
down_revision = "0008_door_limits"
branch_labels = None
depends_on = None

JSON = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def upgrade() -> None:
    op.add_column("integration_credentials", sa.Column("last_heartbeat_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("integration_credentials", sa.Column("last_telemetry_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("integration_credentials", sa.Column("last_error_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("integration_credentials", sa.Column("last_error_code", sa.String(64), nullable=True))
    op.add_column("integration_credentials", sa.Column("last_error_message", sa.String(500), nullable=True))
    op.add_column("integration_credentials", sa.Column("request_count", sa.Integer(), nullable=False, server_default="0"))
    op.add_column("integration_credentials", sa.Column("success_count", sa.Integer(), nullable=False, server_default="0"))
    op.add_column("integration_credentials", sa.Column("error_count", sa.Integer(), nullable=False, server_default="0"))
    op.add_column("integration_credentials", sa.Column("auth_failure_count", sa.Integer(), nullable=False, server_default="0"))
    op.add_column("integration_credentials", sa.Column("heartbeat_count", sa.Integer(), nullable=False, server_default="0"))
    op.add_column("integration_credentials", sa.Column("telemetry_batches", sa.Integer(), nullable=False, server_default="0"))
    op.add_column("integration_credentials", sa.Column("samples_accepted", sa.Integer(), nullable=False, server_default="0"))
    op.add_column("integration_credentials", sa.Column("samples_rejected", sa.Integer(), nullable=False, server_default="0"))
    op.add_column("integration_credentials", sa.Column("monitor_enabled", sa.Boolean(), nullable=False, server_default=sa.true()))
    op.add_column("integration_credentials", sa.Column("no_data_timeout_seconds", sa.Integer(), nullable=True))
    op.add_column("integration_credentials", sa.Column("alert_state", sa.String(16), nullable=False, server_default="ok"))
    op.add_column("integration_credentials", sa.Column("alert_raised_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("integration_credentials", sa.Column("alert_resolved_at", sa.DateTime(timezone=True), nullable=True))

    # Default rule for "no data from PLC" alerts (event_type=source). No throttle: each outage episode is
    # deduplicated by the source alert state, and one source must not silence another source's alert.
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
    exists = bind.execute(sa.select(rules.c.id).where(rules.c.code == "source")).first()
    if exists is None:
        now = datetime.now(timezone.utc)
        bind.execute(
            rules.insert().values(
                id=uuid.uuid4(),
                code="source",
                name="Источники телеметрии (нет данных с ПЛК)",
                event_type="source",
                enabled=True,
                channels=["email"],
                recipients="dispatcher@example.local",
                template="{title}: {message} · {house}",
                throttle_seconds=0,
                updated_by=None,
                created_at=now,
                updated_at=now,
            )
        )


def downgrade() -> None:
    bind = op.get_bind()
    rules = sa.table("notification_rules", sa.column("code", sa.String()))
    bind.execute(rules.delete().where(rules.c.code == "source"))
    op.drop_column("integration_credentials", "alert_resolved_at")
    op.drop_column("integration_credentials", "alert_raised_at")
    op.drop_column("integration_credentials", "alert_state")
    op.drop_column("integration_credentials", "no_data_timeout_seconds")
    op.drop_column("integration_credentials", "monitor_enabled")
    op.drop_column("integration_credentials", "samples_rejected")
    op.drop_column("integration_credentials", "samples_accepted")
    op.drop_column("integration_credentials", "telemetry_batches")
    op.drop_column("integration_credentials", "heartbeat_count")
    op.drop_column("integration_credentials", "auth_failure_count")
    op.drop_column("integration_credentials", "error_count")
    op.drop_column("integration_credentials", "success_count")
    op.drop_column("integration_credentials", "request_count")
    op.drop_column("integration_credentials", "last_error_message")
    op.drop_column("integration_credentials", "last_error_code")
    op.drop_column("integration_credentials", "last_error_at")
    op.drop_column("integration_credentials", "last_telemetry_at")
    op.drop_column("integration_credentials", "last_heartbeat_at")
