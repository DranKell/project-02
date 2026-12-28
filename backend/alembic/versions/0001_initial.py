"""Initial schema: accounts, boiler houses, telemetry partitions, alarms, cameras, access control, energy, outbox, notifications.

Revision ID: 0001_initial
Revises:
Create Date: 2026-12-26
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from app.db.base import Base
import app.models  # noqa: F401

revision = "0001_initial"
down_revision = None
branch_labels = None
depends_on = None

JSON = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")
TS = sa.DateTime(timezone=True)


def _pk():
    return sa.Column("id", sa.Uuid(), primary_key=True, nullable=False)


def _u():
    return sa.Uuid()


def upgrade() -> None:
    bind = op.get_bind()
    is_pg = bind.dialect.name == "postgresql"

    # ---- accounts ----
    op.create_table(
        "users",
        _pk(), sa.Column("login", sa.String(128), nullable=False, unique=True), sa.Column("password_hash", sa.String(255), nullable=False),
        sa.Column("full_name", sa.String(255), nullable=False), sa.Column("role", sa.String(32), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()), sa.Column("must_change_password", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("last_login_at", TS), sa.Column("created_at", TS, nullable=False), sa.Column("updated_at", TS, nullable=False),
    )
    op.create_index("ix_users_login", "users", ["login"])
    op.create_index("ix_users_role", "users", ["role"])

    op.create_table(
        "boiler_houses",
        _pk(), sa.Column("code", sa.String(32), nullable=False, unique=True), sa.Column("name", sa.String(255), nullable=False),
        sa.Column("short_name", sa.String(95), nullable=False), sa.Column("address", sa.String(255), nullable=False),
        sa.Column("latitude", sa.Float()), sa.Column("longitude", sa.Float()), sa.Column("map_x", sa.Float()), sa.Column("map_y", sa.Float()),
        sa.Column("timezone", sa.String(64), nullable=False), sa.Column("state", sa.String(32), nullable=False), sa.Column("description", sa.Text()),
        sa.Column("status", sa.String(16), nullable=False), sa.Column("last_seen_at", TS), sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("is_deleted", sa.Boolean(), nullable=False, server_default=sa.false()), sa.Column("deleted_at", TS),
        sa.Column("created_at", TS, nullable=False), sa.Column("updated_at", TS, nullable=False),
    )
    op.create_index("ix_boiler_houses_is_deleted", "boiler_houses", ["is_deleted"])

    op.create_table(
        "auth_sessions",
        _pk(), sa.Column("user_id", _u(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("realm", sa.String(16), nullable=False), sa.Column("refresh_hash", sa.String(128), nullable=False), sa.Column("family_id", _u(), nullable=False),
        sa.Column("expires_at", TS, nullable=False), sa.Column("revoked_at", TS), sa.Column("revoked_reason", sa.String(64)),
        sa.Column("ip_address", sa.String(64)), sa.Column("user_agent", sa.String(512)), sa.Column("created_at", TS, nullable=False), sa.Column("rotated_from_id", _u()),
    )
    op.create_index("ix_auth_sessions_user_id", "auth_sessions", ["user_id"])
    op.create_index("ix_auth_sessions_refresh_hash", "auth_sessions", ["refresh_hash"])
    op.create_index("ix_auth_sessions_family_id", "auth_sessions", ["family_id"])
    op.create_index("ix_auth_sessions_user_active", "auth_sessions", ["user_id", "revoked_at"])

    op.create_table(
        "user_house_access",
        _pk(), sa.Column("user_id", _u(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("house_id", _u(), sa.ForeignKey("boiler_houses.id", ondelete="CASCADE"), nullable=False),
        sa.Column("created_by", _u(), sa.ForeignKey("users.id", ondelete="SET NULL")), sa.Column("created_at", TS, nullable=False),
        sa.UniqueConstraint("user_id", "house_id", name="uq_user_house_access_user_house"),
    )
    op.create_index("ix_user_house_access_user_id", "user_house_access", ["user_id"])
    op.create_index("ix_user_house_access_house_id", "user_house_access", ["house_id"])

    op.create_table(
        "audit_log",
        _pk(), sa.Column("actor_id", _u(), sa.ForeignKey("users.id", ondelete="SET NULL")), sa.Column("actor_login", sa.String(128)), sa.Column("actor_role", sa.String(32)),
        sa.Column("action", sa.String(96), nullable=False), sa.Column("entity_type", sa.String(64), nullable=False), sa.Column("entity_id", sa.String(64)), sa.Column("house_id", _u()),
        sa.Column("before_data", JSON), sa.Column("after_data", JSON), sa.Column("request_id", sa.String(64)), sa.Column("correlation_id", sa.String(64)),
        sa.Column("ip_address", sa.String(64)), sa.Column("user_agent", sa.String(512)), sa.Column("created_at", TS, nullable=False),
    )
    op.create_index("ix_audit_log_created", "audit_log", ["created_at"])
    op.create_index("ix_audit_log_entity", "audit_log", ["entity_type", "entity_id"])
    op.create_index("ix_audit_log_actor", "audit_log", ["actor_id"])
    op.create_index("ix_audit_log_house_id", "audit_log", ["house_id"])
    if is_pg:
        op.execute("CREATE FUNCTION audit_log_append_only() RETURNS trigger AS $$ BEGIN RAISE EXCEPTION 'audit_log is append-only'; END; $$ LANGUAGE plpgsql;")
        op.execute("CREATE TRIGGER audit_log_no_update BEFORE UPDATE OR DELETE ON audit_log FOR EACH ROW EXECUTE FUNCTION audit_log_append_only();")

    op.create_table(
        "integration_credentials",
        _pk(), sa.Column("code", sa.String(64), nullable=False, unique=True), sa.Column("name", sa.String(255), nullable=False), sa.Column("token_hash", sa.String(128), nullable=False),
        sa.Column("scopes", JSON, nullable=False), sa.Column("house_ids", JSON, nullable=False), sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("last_used_at", TS), sa.Column("description", sa.Text()), sa.Column("created_at", TS, nullable=False), sa.Column("updated_at", TS, nullable=False),
    )

    # ---- assets ----
    op.create_table(
        "boilers",
        _pk(), sa.Column("house_id", _u(), sa.ForeignKey("boiler_houses.id", ondelete="CASCADE"), nullable=False), sa.Column("code", sa.String(32), nullable=False),
        sa.Column("name", sa.String(255), nullable=False), sa.Column("model", sa.String(255)), sa.Column("serial_number", sa.String(128)),
        sa.Column("nominal_thermal_power_mw", sa.Float(), nullable=False), sa.Column("nominal_electric_power_kw", sa.Float(), nullable=False),
        sa.Column("load_share", sa.Float(), nullable=False), sa.Column("sort_order", sa.Integer(), nullable=False), sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", TS, nullable=False), sa.Column("updated_at", TS, nullable=False),
        sa.UniqueConstraint("house_id", "code", name="uq_boilers_house_code"),
    )
    op.create_index("ix_boilers_house_id", "boilers", ["house_id"])

    op.create_table(
        "turbines",
        _pk(), sa.Column("house_id", _u(), sa.ForeignKey("boiler_houses.id", ondelete="CASCADE"), nullable=False), sa.Column("code", sa.String(32), nullable=False),
        sa.Column("name", sa.String(255), nullable=False), sa.Column("rated_power_kw", sa.Float(), nullable=False), sa.Column("state", sa.String(16), nullable=False),
        sa.Column("generation_kw", sa.Float(), nullable=False), sa.Column("coverage_percent", sa.Float(), nullable=False), sa.Column("sort_order", sa.Integer(), nullable=False), sa.Column("model", sa.String(255)),
        sa.Column("created_at", TS, nullable=False), sa.Column("updated_at", TS, nullable=False),
        sa.UniqueConstraint("house_id", "code", name="uq_turbines_house_code"),
    )
    op.create_index("ix_turbines_house_id", "turbines", ["house_id"])

    # ---- telemetry ----
    op.create_table(
        "parameter_definitions",
        _pk(), sa.Column("code", sa.String(64), nullable=False, unique=True), sa.Column("name", sa.String(255), nullable=False), sa.Column("unit", sa.String(32), nullable=False),
        sa.Column("data_type", sa.String(16), nullable=False), sa.Column("default_decimals", sa.Integer(), nullable=False), sa.Column("description", sa.String(512)),
        sa.Column("created_at", TS, nullable=False), sa.Column("updated_at", TS, nullable=False),
    )

    op.create_table(
        "house_parameters",
        _pk(), sa.Column("house_id", _u(), sa.ForeignKey("boiler_houses.id", ondelete="CASCADE"), nullable=False), sa.Column("boiler_id", _u(), sa.ForeignKey("boilers.id", ondelete="SET NULL")),
        sa.Column("code", sa.String(64), nullable=False), sa.Column("name", sa.String(255), nullable=False), sa.Column("unit", sa.String(32), nullable=False),
        sa.Column("data_type", sa.String(16), nullable=False), sa.Column("decimals", sa.Integer(), nullable=False), sa.Column("source_tag", sa.String(128), nullable=False),
        sa.Column("min_value", sa.Float()), sa.Column("max_value", sa.Float()), sa.Column("warn_low", sa.Float()), sa.Column("warn_high", sa.Float()),
        sa.Column("alarm_low", sa.Float()), sa.Column("alarm_high", sa.Float()), sa.Column("base_value", sa.Float(), nullable=False), sa.Column("sort_order", sa.Integer(), nullable=False),
        sa.Column("simulator_mode", sa.String(16), nullable=False, server_default="real"), sa.Column("created_at", TS, nullable=False), sa.Column("updated_at", TS, nullable=False),
        sa.UniqueConstraint("house_id", "code", name="uq_house_parameters_house_code"),
        sa.CheckConstraint("min_value IS NULL OR max_value IS NULL OR min_value < max_value", name="ck_house_parameters_range"),
    )
    op.create_index("ix_house_parameters_house_id", "house_parameters", ["house_id"])
    op.create_index("ix_house_parameters_house_order", "house_parameters", ["house_id", "sort_order"])
    op.create_index("ix_house_parameters_source_tag", "house_parameters", ["source_tag"])

    op.create_table(
        "telemetry_current",
        _pk(), sa.Column("parameter_id", _u(), sa.ForeignKey("house_parameters.id", ondelete="CASCADE"), nullable=False),
        sa.Column("house_id", _u(), sa.ForeignKey("boiler_houses.id", ondelete="CASCADE"), nullable=False), sa.Column("value", sa.Float()),
        sa.Column("quality", sa.String(16), nullable=False), sa.Column("state", sa.String(16), nullable=False), sa.Column("source", sa.String(16), nullable=False),
        sa.Column("source_ts", TS), sa.Column("received_at", TS), sa.Column("created_at", TS, nullable=False), sa.Column("updated_at", TS, nullable=False),
        sa.UniqueConstraint("parameter_id", name="uq_telemetry_current_parameter"),
    )
    op.create_index("ix_telemetry_current_house_id", "telemetry_current", ["house_id"])
    op.create_index("ix_telemetry_current_parameter_id", "telemetry_current", ["parameter_id"])

    op.create_table(
        "telemetry_samples",
        sa.Column("parameter_id", _u(), sa.ForeignKey("house_parameters.id", ondelete="RESTRICT"), primary_key=True),
        sa.Column("source_ts", TS, primary_key=True),
        sa.Column("house_id", _u(), sa.ForeignKey("boiler_houses.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("value", sa.Float()), sa.Column("quality", sa.String(16), nullable=False), sa.Column("state", sa.String(16), nullable=False),
        sa.Column("source", sa.String(16), nullable=False), sa.Column("received_at", TS, nullable=False), sa.Column("seq", sa.Integer(), primary_key=True),
        postgresql_partition_by="RANGE (source_ts)",
    )
    op.create_index("ix_telemetry_samples_param_ts", "telemetry_samples", ["parameter_id", "source_ts"])
    op.create_index("ix_telemetry_samples_house_ts", "telemetry_samples", ["house_id", "source_ts"])
    if is_pg:
        op.execute("CREATE TABLE telemetry_samples_default PARTITION OF telemetry_samples DEFAULT")

    op.create_table(
        "telemetry_aggregates",
        sa.Column("parameter_id", _u(), sa.ForeignKey("house_parameters.id", ondelete="RESTRICT"), primary_key=True),
        sa.Column("bucket_start", TS, primary_key=True),
        sa.Column("house_id", _u(), sa.ForeignKey("boiler_houses.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("interval_seconds", sa.Integer(), nullable=False), sa.Column("min_value", sa.Float()), sa.Column("max_value", sa.Float()),
        sa.Column("avg_value", sa.Float()), sa.Column("last_value", sa.Float()), sa.Column("sample_count", sa.Integer(), nullable=False),
    )
    op.create_index("ix_telemetry_aggregates_param_bucket", "telemetry_aggregates", ["parameter_id", "bucket_start"])
    op.create_index("ix_telemetry_aggregates_house_bucket", "telemetry_aggregates", ["house_id", "bucket_start"])

    # ---- alarms / events ----
    op.create_table(
        "alarms",
        _pk(), sa.Column("house_id", _u(), sa.ForeignKey("boiler_houses.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("parameter_id", _u(), sa.ForeignKey("house_parameters.id", ondelete="RESTRICT"), nullable=False), sa.Column("parameter_code", sa.String(64), nullable=False),
        sa.Column("level", sa.String(16), nullable=False), sa.Column("value", sa.Float()), sa.Column("threshold", sa.Float()), sa.Column("message", sa.String(512), nullable=False),
        sa.Column("raised_at", TS, nullable=False), sa.Column("acked_at", TS), sa.Column("acked_by", _u(), sa.ForeignKey("users.id", ondelete="SET NULL")), sa.Column("acked_by_name", sa.String(255)),
        sa.Column("recovered_at", TS), sa.Column("recovery_cause", sa.String(64)), sa.Column("snapshot_id", _u()), sa.Column("snapshot_error", sa.String(255)),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
    )
    op.create_index("ix_alarms_house_active", "alarms", ["house_id", "recovered_at"])
    op.create_index("ix_alarms_house_raised", "alarms", ["house_id", "raised_at"])
    op.create_index("ix_alarms_house_level", "alarms", ["house_id", "level"])
    op.create_index("ix_alarms_parameter_id", "alarms", ["parameter_id"])
    op.create_index("ix_alarms_is_active", "alarms", ["is_active"])
    op.create_index("uq_alarms_active_parameter", "alarms", ["parameter_id"], unique=True, postgresql_where=sa.text("is_active"), sqlite_where=sa.text("is_active = 1"))

    op.create_table(
        "operational_events",
        _pk(), sa.Column("house_id", _u(), sa.ForeignKey("boiler_houses.id", ondelete="RESTRICT"), nullable=False), sa.Column("parameter_id", _u(), sa.ForeignKey("house_parameters.id", ondelete="SET NULL")),
        sa.Column("kind", sa.String(32), nullable=False), sa.Column("severity", sa.String(16), nullable=False), sa.Column("title", sa.String(255), nullable=False),
        sa.Column("message", sa.String(1024), nullable=False), sa.Column("created_at", TS, nullable=False),
    )
    op.create_index("ix_operational_events_house_created", "operational_events", ["house_id", "created_at"])

    op.create_table(
        "activity_log",
        _pk(), sa.Column("house_id", _u(), sa.ForeignKey("boiler_houses.id", ondelete="SET NULL")), sa.Column("type", sa.String(32), nullable=False),
        sa.Column("actor_id", _u(), sa.ForeignKey("users.id", ondelete="SET NULL")), sa.Column("actor_name", sa.String(255), nullable=False), sa.Column("actor_role", sa.String(32)),
        sa.Column("text", sa.String(1024), nullable=False), sa.Column("created_at", TS, nullable=False),
    )
    op.create_index("ix_activity_log_created", "activity_log", ["created_at"])
    op.create_index("ix_activity_log_house", "activity_log", ["house_id", "created_at"])

    op.create_table(
        "shift_notes",
        _pk(), sa.Column("house_id", _u(), sa.ForeignKey("boiler_houses.id", ondelete="SET NULL")), sa.Column("author_id", _u(), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("author_name", sa.String(255), nullable=False), sa.Column("author_role", sa.String(32)), sa.Column("text", sa.String(2000), nullable=False), sa.Column("created_at", TS, nullable=False),
    )
    op.create_index("ix_shift_notes_created_at", "shift_notes", ["created_at"])

    op.create_table(
        "reports",
        _pk(), sa.Column("kind", sa.String(32), nullable=False), sa.Column("period_start", TS, nullable=False), sa.Column("period_end", TS, nullable=False),
        sa.Column("timezone", sa.String(64), nullable=False), sa.Column("created_by", _u(), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("created_at", TS, nullable=False), sa.Column("payload", JSON, nullable=False),
    )

    # ---- cameras ----
    op.create_table(
        "cameras",
        _pk(), sa.Column("house_id", _u(), sa.ForeignKey("boiler_houses.id", ondelete="CASCADE"), nullable=False), sa.Column("code", sa.String(32), nullable=False),
        sa.Column("name", sa.String(255), nullable=False), sa.Column("location", sa.String(255), nullable=False), sa.Column("protocol", sa.String(16), nullable=False),
        sa.Column("connection_encrypted", sa.Text()), sa.Column("secret_ref", sa.String(255)), sa.Column("state", sa.String(16), nullable=False), sa.Column("last_seen_at", TS),
        sa.Column("sort_order", sa.Integer(), nullable=False), sa.Column("is_simulated", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("last_check_error", sa.String(255)), sa.Column("created_at", TS, nullable=False), sa.Column("updated_at", TS, nullable=False),
        sa.UniqueConstraint("house_id", "code", name="uq_cameras_house_code"),
    )
    op.create_index("ix_cameras_house_id", "cameras", ["house_id"])

    op.create_table(
        "camera_snapshots",
        _pk(), sa.Column("house_id", _u(), sa.ForeignKey("boiler_houses.id", ondelete="RESTRICT"), nullable=False), sa.Column("camera_id", _u(), sa.ForeignKey("cameras.id", ondelete="SET NULL")),
        sa.Column("object_key", sa.String(512), nullable=False), sa.Column("captured_at", TS, nullable=False), sa.Column("media_type", sa.String(32), nullable=False),
        sa.Column("checksum", sa.String(64), nullable=False), sa.Column("size_bytes", sa.Integer(), nullable=False), sa.Column("simulated", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("error", sa.String(255)), sa.Column("caption", sa.String(512), nullable=False),
    )
    op.create_index("ix_camera_snapshots_house_id", "camera_snapshots", ["house_id"])
    op.create_index("ix_camera_snapshots_camera_id", "camera_snapshots", ["camera_id"])
    op.create_index("ix_camera_snapshots_captured_at", "camera_snapshots", ["captured_at"])

    op.create_table(
        "camera_events",
        _pk(), sa.Column("house_id", _u(), sa.ForeignKey("boiler_houses.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("camera_id", _u(), sa.ForeignKey("cameras.id", ondelete="CASCADE"), nullable=False), sa.Column("state", sa.String(16), nullable=False),
        sa.Column("occurred_at", TS, nullable=False), sa.Column("message", sa.String(255), nullable=False), sa.Column("simulated", sa.Boolean(), nullable=False, server_default=sa.true()),
    )
    op.create_index("ix_camera_events_house_id", "camera_events", ["house_id"])
    op.create_index("ix_camera_events_camera_id", "camera_events", ["camera_id"])

    # ---- access control ----
    op.create_table(
        "access_controllers",
        _pk(), sa.Column("house_id", _u(), sa.ForeignKey("boiler_houses.id", ondelete="CASCADE"), nullable=False), sa.Column("code", sa.String(32), nullable=False),
        sa.Column("name", sa.String(255), nullable=False), sa.Column("vendor", sa.String(64), nullable=False), sa.Column("adapter_type", sa.String(32), nullable=False),
        sa.Column("connection_encrypted", sa.Text()), sa.Column("connection_state", sa.String(16), nullable=False), sa.Column("last_seen_at", TS), sa.Column("last_error", sa.String(255)),
        sa.Column("created_at", TS, nullable=False), sa.Column("updated_at", TS, nullable=False),
        sa.UniqueConstraint("house_id", "code", name="uq_access_controllers_house_code"),
    )
    op.create_index("ix_access_controllers_house_id", "access_controllers", ["house_id"])

    op.create_table(
        "access_points",
        _pk(), sa.Column("house_id", _u(), sa.ForeignKey("boiler_houses.id", ondelete="CASCADE"), nullable=False),
        sa.Column("controller_id", _u(), sa.ForeignKey("access_controllers.id", ondelete="CASCADE"), nullable=False), sa.Column("code", sa.String(32), nullable=False),
        sa.Column("name", sa.String(255), nullable=False), sa.Column("kind", sa.String(16), nullable=False), sa.Column("location", sa.String(255), nullable=False),
        sa.Column("remote_open_enabled", sa.Boolean(), nullable=False, server_default=sa.false()), sa.Column("default_open_seconds", sa.Integer(), nullable=False),
        sa.Column("connection_state", sa.String(16), nullable=False), sa.Column("lock_state", sa.String(16), nullable=False), sa.Column("door_state", sa.String(16), nullable=False),
        sa.Column("sort_order", sa.Integer(), nullable=False), sa.Column("lock_until", TS), sa.Column("is_simulated", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", TS, nullable=False), sa.Column("updated_at", TS, nullable=False),
        sa.UniqueConstraint("house_id", "code", name="uq_access_points_house_code"),
        sa.CheckConstraint("default_open_seconds >= 1 AND default_open_seconds <= 30", name="ck_access_points_open_seconds_range"),
    )
    op.create_index("ix_access_points_house_id", "access_points", ["house_id"])
    op.create_index("ix_access_points_controller_id", "access_points", ["controller_id"])

    op.create_table(
        "people",
        _pk(), sa.Column("full_name", sa.String(255), nullable=False), sa.Column("position", sa.String(255)), sa.Column("organization", sa.String(255)),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()), sa.Column("created_at", TS, nullable=False), sa.Column("updated_at", TS, nullable=False),
    )
    op.create_table(
        "access_cards",
        _pk(), sa.Column("person_id", _u(), sa.ForeignKey("people.id", ondelete="CASCADE"), nullable=False), sa.Column("card_hash", sa.String(128), nullable=False, unique=True),
        sa.Column("card_masked", sa.String(32), nullable=False), sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()), sa.Column("expires_at", TS),
        sa.Column("created_at", TS, nullable=False), sa.Column("updated_at", TS, nullable=False),
    )
    op.create_index("ix_access_cards_person_id", "access_cards", ["person_id"])
    op.create_table(
        "access_grants",
        _pk(), sa.Column("card_id", _u(), sa.ForeignKey("access_cards.id", ondelete="CASCADE"), nullable=False),
        sa.Column("access_point_id", _u(), sa.ForeignKey("access_points.id", ondelete="CASCADE"), nullable=False), sa.Column("valid_from", TS), sa.Column("valid_to", TS),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()), sa.Column("created_at", TS, nullable=False), sa.Column("updated_at", TS, nullable=False),
        sa.UniqueConstraint("card_id", "access_point_id", name="uq_access_grants_card_point"),
    )
    op.create_index("ix_access_grants_card_id", "access_grants", ["card_id"])
    op.create_index("ix_access_grants_access_point_id", "access_grants", ["access_point_id"])

    op.create_table(
        "access_events",
        _pk(), sa.Column("house_id", _u(), sa.ForeignKey("boiler_houses.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("controller_id", _u(), sa.ForeignKey("access_controllers.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("access_point_id", _u(), sa.ForeignKey("access_points.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("person_id", _u(), sa.ForeignKey("people.id", ondelete="SET NULL")), sa.Column("external_event_id", sa.String(128), nullable=False),
        sa.Column("direction", sa.String(16), nullable=False), sa.Column("result", sa.String(16), nullable=False), sa.Column("method", sa.String(32), nullable=False),
        sa.Column("cause", sa.String(128)), sa.Column("event_ts", TS, nullable=False), sa.Column("raw_payload", JSON), sa.Column("received_at", TS, nullable=False),
        sa.Column("simulated", sa.Boolean(), nullable=False, server_default=sa.true()), sa.Column("is_anomaly", sa.Boolean(), nullable=False, server_default=sa.false()), sa.Column("anomaly_note", sa.String(255)),
        sa.UniqueConstraint("controller_id", "external_event_id", name="uq_access_events_controller_external"),
    )
    op.create_index("ix_access_events_house_ts", "access_events", ["house_id", "event_ts"])
    op.create_index("ix_access_events_point_ts", "access_events", ["access_point_id", "event_ts"])
    op.create_index("ix_access_events_result_ts", "access_events", ["result", "event_ts"])

    op.create_table(
        "visits",
        _pk(), sa.Column("house_id", _u(), sa.ForeignKey("boiler_houses.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("person_id", _u(), sa.ForeignKey("people.id", ondelete="RESTRICT"), nullable=False), sa.Column("entered_at", TS, nullable=False), sa.Column("exited_at", TS),
        sa.Column("entry_event_id", _u(), sa.ForeignKey("access_events.id", ondelete="SET NULL")), sa.Column("exit_event_id", _u(), sa.ForeignKey("access_events.id", ondelete="SET NULL")),
        sa.Column("opened_at", TS, nullable=False),
    )
    op.create_index("ix_visits_house_open", "visits", ["house_id", "exited_at"])
    op.create_index("ix_visits_person_house", "visits", ["person_id", "house_id", "exited_at"])
    op.create_index("ix_visits_opened_at", "visits", ["opened_at"])
    op.create_index("uq_visits_open_person_house", "visits", ["person_id", "house_id"], unique=True, postgresql_where=sa.text("exited_at IS NULL"), sqlite_where=sa.text("exited_at IS NULL"))
    op.create_index("ix_visits_person_open", "visits", ["person_id"], postgresql_where=sa.text("exited_at IS NULL"), sqlite_where=sa.text("exited_at IS NULL"))
    op.create_index("ix_visits_exit_recent", "visits", ["house_id", "exited_at"])

    op.create_table(
        "door_commands",
        _pk(), sa.Column("house_id", _u(), sa.ForeignKey("boiler_houses.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("access_point_id", _u(), sa.ForeignKey("access_points.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("controller_id", _u(), sa.ForeignKey("access_controllers.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("command", sa.String(16), nullable=False), sa.Column("state", sa.String(16), nullable=False),
        sa.Column("requested_by", _u(), sa.ForeignKey("users.id", ondelete="SET NULL")), sa.Column("requested_by_name", sa.String(255), nullable=False),
        sa.Column("reason", sa.String(512), nullable=False), sa.Column("open_seconds", sa.Integer()), sa.Column("idempotency_key", sa.String(128), nullable=False),
        sa.Column("external_command_id", sa.String(128)), sa.Column("error_message", sa.String(512)), sa.Column("simulated", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("sent_at", TS), sa.Column("acked_at", TS), sa.Column("finished_at", TS), sa.Column("created_at", TS, nullable=False), sa.Column("updated_at", TS, nullable=False),
        sa.UniqueConstraint("idempotency_key", name="uq_door_commands_idempotency"),
    )
    op.create_index("ix_door_commands_house_id", "door_commands", ["house_id"])
    op.create_index("ix_door_commands_point_created", "door_commands", ["access_point_id", "created_at"])

    # ---- energy ----
    op.create_table(
        "energy_readings",
        _pk(), sa.Column("house_id", _u(), sa.ForeignKey("boiler_houses.id", ondelete="RESTRICT"), nullable=False), sa.Column("boiler_id", _u(), sa.ForeignKey("boilers.id", ondelete="SET NULL")),
        sa.Column("reading_ts", TS, nullable=False), sa.Column("electric_power_kw", sa.Float()), sa.Column("thermal_power_gcalh", sa.Float()), sa.Column("gas_m3h", sa.Float()),
        sa.Column("specific_gas", sa.Float()), sa.Column("efficiency_pct", sa.Float()), sa.Column("makeup_pct", sa.Float()), sa.Column("shift_kwh", sa.Float()),
        sa.Column("source", sa.String(16), nullable=False), sa.Column("turbine_state", sa.String(16)), sa.Column("turbine_generation_kw", sa.Float()), sa.Column("created_at", TS, nullable=False),
    )
    op.create_index("ix_energy_readings_house_ts", "energy_readings", ["house_id", "reading_ts"])

    op.create_table(
        "energy_aggregates",
        sa.Column("house_id", _u(), sa.ForeignKey("boiler_houses.id", ondelete="RESTRICT"), primary_key=True),
        sa.Column("boiler_id", _u(), sa.ForeignKey("boilers.id", ondelete="SET NULL"), primary_key=True, nullable=True),
        sa.Column("bucket_start", TS, primary_key=True),
        sa.Column("electric_kwh", sa.Float(), nullable=False), sa.Column("thermal_gcal", sa.Float(), nullable=False), sa.Column("gas_m3", sa.Float(), nullable=False),
        sa.Column("turbine_kwh", sa.Float(), nullable=False), sa.Column("sample_count", sa.Integer(), nullable=False), sa.Column("source", sa.String(16), nullable=False), sa.Column("bucket_start_key", sa.String(40), nullable=False),
    )
    op.create_index("ix_energy_aggregates_house_bucket", "energy_aggregates", ["house_id", "bucket_start"])
    op.create_index("uq_energy_aggregates_house_boiler_bucket", "energy_aggregates", ["house_id", "boiler_id", "bucket_start"], unique=True)

    # ---- outbox / idempotency ----
    op.create_table(
        "outbox_events",
        _pk(), sa.Column("event_type", sa.String(64), nullable=False), sa.Column("house_id", _u()), sa.Column("payload", JSON, nullable=False),
        sa.Column("occurred_at", TS, nullable=False), sa.Column("created_at", TS, nullable=False), sa.Column("published_at", TS), sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("last_error", sa.String(255)),
    )
    op.create_index("ix_outbox_events_house_id", "outbox_events", ["house_id"])
    op.create_index("ix_outbox_unpublished", "outbox_events", ["published_at", "created_at"])

    op.create_table(
        "integration_idempotency",
        _pk(), sa.Column("source_code", sa.String(64), nullable=False), sa.Column("operation", sa.String(64), nullable=False), sa.Column("idem_key", sa.String(128), nullable=False),
        sa.Column("result", JSON, nullable=False), sa.Column("created_at", TS, nullable=False),
        sa.UniqueConstraint("source_code", "operation", "idem_key", name="uq_integration_idempotency_key"),
    )

    # ---- notifications ----
    op.create_table(
        "notification_rules",
        _pk(), sa.Column("code", sa.String(64), nullable=False), sa.Column("name", sa.String(255), nullable=False), sa.Column("event_type", sa.String(32), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()), sa.Column("channels", JSON, nullable=False), sa.Column("recipients", sa.Text(), nullable=False),
        sa.Column("template", sa.Text(), nullable=False), sa.Column("throttle_seconds", sa.Integer(), nullable=False), sa.Column("updated_by", _u(), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("created_at", TS, nullable=False), sa.Column("updated_at", TS, nullable=False), sa.UniqueConstraint("code", name="uq_notification_rules_code"),
    )
    op.create_table(
        "notification_deliveries",
        _pk(), sa.Column("rule_id", _u(), sa.ForeignKey("notification_rules.id", ondelete="SET NULL")), sa.Column("house_id", _u(), sa.ForeignKey("boiler_houses.id", ondelete="SET NULL")),
        sa.Column("channel", sa.String(16), nullable=False), sa.Column("recipient", sa.String(255), nullable=False), sa.Column("subject", sa.String(255), nullable=False),
        sa.Column("body", sa.Text(), nullable=False), sa.Column("status", sa.String(16), nullable=False), sa.Column("attempts", sa.Integer(), nullable=False), sa.Column("last_error", sa.String(512)),
        sa.Column("next_attempt_at", TS), sa.Column("created_at", TS, nullable=False), sa.Column("sent_at", TS), sa.Column("updated_at", TS, nullable=False),
    )
    op.create_index("ix_notification_deliveries_created", "notification_deliveries", ["created_at"])
    op.create_index("ix_notification_deliveries_rule", "notification_deliveries", ["rule_id", "created_at"])


def downgrade() -> None:
    bind = op.get_bind()
    for table in [
        "notification_deliveries", "notification_rules", "integration_idempotency", "outbox_events", "energy_aggregates", "energy_readings",
        "door_commands", "visits", "access_events", "access_grants", "access_cards", "people", "access_points", "access_controllers",
        "camera_events", "camera_snapshots", "cameras", "reports", "shift_notes", "activity_log", "operational_events", "alarms",
        "telemetry_aggregates", "telemetry_samples", "telemetry_current", "house_parameters", "parameter_definitions", "turbines", "boilers",
        "integration_credentials", "audit_log", "user_house_access", "auth_sessions", "boiler_houses", "users",
    ]:
        if table == "telemetry_samples" and bind.dialect.name == "postgresql":
            op.execute("DROP TABLE IF EXISTS telemetry_samples_default")
        op.drop_table(table)
    if bind.dialect.name == "postgresql":
        op.execute("DROP FUNCTION IF EXISTS audit_log_append_only()")
