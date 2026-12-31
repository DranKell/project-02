"""Shift acceptance and handover records (shift journal).

Revision ID: 0007_shift_handover
Revises: 0006_alarm_repeats
Create Date: 2026-12-31
"""
from alembic import op
import sqlalchemy as sa

revision = "0007_shift_handover"
down_revision = "0006_alarm_repeats"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "shift_handovers",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("kind", sa.String(16), nullable=False, server_default="accept"),
        sa.Column("state", sa.String(16), nullable=False, server_default="draft"),
        sa.Column("house_id", sa.Uuid(), sa.ForeignKey("boiler_houses.id", ondelete="SET NULL"), nullable=True),
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("user_name", sa.String(255), nullable=False, server_default=""),
        sa.Column("user_role", sa.String(32), nullable=True),
        sa.Column("shift_start", sa.DateTime(timezone=True), nullable=False),
        sa.Column("shift_end", sa.DateTime(timezone=True), nullable=False),
        sa.Column("period_start", sa.DateTime(timezone=True), nullable=False),
        sa.Column("period_end", sa.DateTime(timezone=True), nullable=False),
        sa.Column("timezone", sa.String(64), nullable=False, server_default="Asia/Yekaterinburg"),
        sa.Column("comment", sa.String(2000), nullable=False, server_default=""),
        sa.Column("notes", sa.JSON(), nullable=False),
        sa.Column("checklists", sa.JSON(), nullable=False),
        sa.Column("summary", sa.JSON(), nullable=False),
        sa.Column("report_id", sa.Uuid(), sa.ForeignKey("reports.id", ondelete="SET NULL"), nullable=True),
        sa.Column("received_by_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("received_by_name", sa.String(255), nullable=False, server_default=""),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("kind IN ('accept', 'handover')", name="ck_shift_handovers_kind"),
        sa.CheckConstraint("state IN ('draft', 'accepted', 'handed_over')", name="ck_shift_handovers_state"),
    )
    op.create_index("ix_shift_handovers_house_created", "shift_handovers", ["house_id", "created_at"])
    op.create_index("ix_shift_handovers_shift_start", "shift_handovers", ["shift_start"])
    op.create_index("ix_shift_handovers_period", "shift_handovers", ["period_start", "period_end"])


def downgrade() -> None:
    op.drop_index("ix_shift_handovers_period", table_name="shift_handovers")
    op.drop_index("ix_shift_handovers_shift_start", table_name="shift_handovers")
    op.drop_index("ix_shift_handovers_house_created", table_name="shift_handovers")
    op.drop_table("shift_handovers")
