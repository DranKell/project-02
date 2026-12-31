"""Shift and duty schedule; deterministic call order inside an escalation ring.

Revision ID: 0005_schedule
Revises: 0004_call_confirm
Create Date: 2026-12-31
"""
from alembic import op
import sqlalchemy as sa

revision = "0005_schedule"
down_revision = "0004_call_confirm"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("notification_deliveries", sa.Column("call_order", sa.Integer(), nullable=False, server_default="0"))
    op.create_table(
        "schedule_entries",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("house_id", sa.Uuid(), sa.ForeignKey("boiler_houses.id", ondelete="CASCADE"), nullable=True),
        sa.Column("kind", sa.String(16), nullable=False, server_default="shift"),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ends_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("note", sa.String(500), nullable=False, server_default=""),
        sa.Column("created_by", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("ends_at > starts_at", name="ck_schedule_entries_period"),
        sa.CheckConstraint("kind IN ('shift', 'duty')", name="ck_schedule_entries_kind"),
    )
    op.create_index("ix_schedule_entries_period", "schedule_entries", ["starts_at", "ends_at"])
    op.create_index("ix_schedule_entries_user_period", "schedule_entries", ["user_id", "starts_at", "ends_at"])
    op.create_index("ix_schedule_entries_house_period", "schedule_entries", ["house_id", "starts_at", "ends_at"])


def downgrade() -> None:
    op.drop_index("ix_schedule_entries_house_period", table_name="schedule_entries")
    op.drop_index("ix_schedule_entries_user_period", table_name="schedule_entries")
    op.drop_index("ix_schedule_entries_period", table_name="schedule_entries")
    op.drop_table("schedule_entries")
    op.drop_column("notification_deliveries", "call_order")
