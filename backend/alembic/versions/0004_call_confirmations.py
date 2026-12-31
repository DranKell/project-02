"""Call confirmation (answer via AMI events) and sequential alarm call escalation.

Revision ID: 0004_call_confirm
Revises: 0003_camera_health
Create Date: 2026-12-31
"""
from alembic import op
import sqlalchemy as sa

revision = "0004_call_confirm"
down_revision = "0003_camera_health"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("notification_deliveries", sa.Column("call_state", sa.String(16), nullable=True))
    op.add_column("notification_deliveries", sa.Column("call_answered_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("notification_deliveries", sa.Column("call_ended_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("notification_deliveries", sa.Column("call_duration_seconds", sa.Integer(), nullable=True))
    op.add_column("notification_deliveries", sa.Column("call_hangup_cause", sa.String(64), nullable=True))
    op.add_column("notification_deliveries", sa.Column("escalation_level", sa.Integer(), nullable=True))
    op.add_column("notification_deliveries", sa.Column("specialist_user_id", sa.Uuid(), nullable=True))
    op.create_index("ix_notification_deliveries_call_state", "notification_deliveries", ["channel", "call_state"])

    op.add_column("users", sa.Column("call_level", sa.String(32), nullable=False, server_default="main"))

    op.create_table(
        "call_confirmations",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("delivery_id", sa.Uuid(), sa.ForeignKey("notification_deliveries.id", ondelete="CASCADE"), nullable=False),
        sa.Column("house_id", sa.Uuid(), sa.ForeignKey("boiler_houses.id", ondelete="SET NULL"), nullable=True),
        sa.Column("recipient", sa.String(255), nullable=False, server_default=""),
        sa.Column("specialist_user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("call_state", sa.String(16), nullable=False, server_default="pending"),
        sa.Column("answered_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("duration_seconds", sa.Integer(), nullable=True),
        sa.Column("hangup_cause", sa.String(64), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("delivery_id", name="uq_call_confirmations_delivery"),
    )
    op.create_table(
        "alarm_calls",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("alarm_id", sa.Uuid(), sa.ForeignKey("alarms.id", ondelete="CASCADE"), nullable=False),
        sa.Column("house_id", sa.Uuid(), sa.ForeignKey("boiler_houses.id", ondelete="SET NULL"), nullable=True),
        sa.Column("escalation_level", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("state", sa.String(16), nullable=False, server_default="dialing"),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_attempt_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("answered_by", sa.String(255), nullable=True),
        sa.Column("answered_delivery_id", sa.Uuid(), sa.ForeignKey("notification_deliveries.id", ondelete="SET NULL"), nullable=True),
        sa.Column("answered_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("alarm_id", name="uq_alarm_calls_alarm"),
    )
    op.create_index("ix_alarm_calls_state_next", "alarm_calls", ["state", "next_attempt_at"])


def downgrade() -> None:
    op.drop_index("ix_alarm_calls_state_next", table_name="alarm_calls")
    op.drop_table("alarm_calls")
    op.drop_table("call_confirmations")
    op.drop_index("ix_notification_deliveries_call_state", table_name="notification_deliveries")
    op.drop_column("users", "call_level")
    for col in ("specialist_user_id", "escalation_level", "call_hangup_cause", "call_duration_seconds", "call_ended_at", "call_answered_at", "call_state"):
        op.drop_column("notification_deliveries", col)
