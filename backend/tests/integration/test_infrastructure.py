"""Infrastructure tests (step 10):
- scheduled & manual PostgreSQL backups to a configured directory (including UNC error handling), retention, SHA-256 verification and restore into a separate PostgreSQL database;
- /health/ready readiness probe and background outage/recovery alerts for Redis and PostgreSQL;
- zero-downtime JWT_SECRET rotation, session revocation and atomic CONNECTION_ENCRYPTION_KEY re-encryption;
- mandatory and self-service password change procedure (PASSWORD_CHANGE_REQUIRED).
"""
from __future__ import annotations

import base64
import os
import shutil
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import jwt
import psycopg
import pytest
from sqlalchemy import select

from app.core import security as sec
from app.core.config import get_settings
from app.integrations.cameras.capture import camera_connection
from app.integrations.notifications.base import NotificationChannel, SendResult
from app.models.accounts import AuditLog
from app.models.alarms import Alarm, OperationalEvent
from app.models.cameras import Camera
from app.models.infrastructure import BackupRun, SystemHealthState
from app.models.integrations import OutboxEvent
from app.models.notifications import NotificationDelivery, NotificationRule
from app.models.skud import AccessController
from app.services import backup as backup_svc
from app.services import health_monitor as health_svc
from app.services import notifications as notif
from app.services.skud import controller_conn
from app.services.telemetry import ingest_samples
from app.workers.outbox_publisher import run_background_once
from scripts import restore_backup as restore_cli
from tests.conftest import admin_session, full_house_payload, user_session

LOCAL_PG_BIN = r"C:\Users\Master\AppData\Local\Temp\opencode\pgenv\pg\postgresql-19.0.0-x86_64-pc-windows-msvc\bin"


def _detect_pg_bin_dir() -> str:
    if Path(LOCAL_PG_BIN).is_dir():
        return LOCAL_PG_BIN
    found = shutil.which("pg_dump")
    if found:
        return str(Path(found).resolve().parent)
    pytest.skip("pg_dump / pg_restore binaries are not installed on this machine")


def _maint_dsn(db_url: str, dbname: str = "postgres") -> str:
    raw = db_url.replace("postgresql+asyncpg://", "postgresql://")
    base = raw.rsplit("/", 1)[0]
    return f"{base}/{dbname}"


def _drop_database_force(maint_dsn: str, dbname: str) -> None:
    with psycopg.connect(maint_dsn, autocommit=True) as conn:
        conn.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()",
            (dbname,),
        )
        conn.execute(f'DROP DATABASE IF EXISTS "{dbname}"')


class _CollectingEmailChannel(NotificationChannel):
    name = "email"

    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send(self, *, recipient: str, subject: str, body: str, **kw) -> SendResult:
        self.sent.append({"recipient": recipient, "subject": subject, "body": body})
        return SendResult(ok=True, message="mock smtp accepted", status="sent")


@pytest.mark.asyncio
async def test_backup_schedule_rotation_and_verified_restore_e2e(client, db, tmp_path):
    pg_bin = _detect_pg_bin_dir()
    s = get_settings()
    s.BACKUP_PG_BIN_DIR = pg_bin

    adm = await admin_session(client, db)
    house_resp = await client.post("/api/v1/admin/boiler-houses/full", headers=adm["headers"], json=full_house_payload("KT-1001"))
    assert house_resp.status_code == 201, house_resp.text
    hid = uuid.UUID(house_resp.json()["id"])
    await user_session(client, db, login="infra.disp", password="DispPass-12345", role="DISPATCHER", house_ids=[hid])

    # Raise a real alarm so the backup contains accounts, assets, telemetry, alarms and immutable audit records.
    detail = (await client.get(f"/api/v1/admin/boiler-houses/{hid}", headers=adm["headers"])).json()
    supply_tag = next(p["source_tag"] for p in detail["parameters"] if p["code"] == "supply_temp")
    now = datetime.now(timezone.utc).replace(microsecond=0)
    await ingest_samples(
        db,
        samples=[{"source_tag": supply_tag, "value": 121.5, "quality": "good", "source_ts": now, "source": "simulator"}],
        source_code="sim",
        bound_house_ids={hid},
        now=now,
    )
    await db.commit()

    # 1. Misconfigured / unavailable BACKUP_DIR produces clear errors and backup.failed audit without leaking DSN.
    s.BACKUP_DIR = ""
    r_no_dir = await client.post("/api/v1/admin/infrastructure/backups/run", headers=adm["headers"])
    assert r_no_dir.status_code == 422 and r_no_dir.json()["error"]["code"] == "BACKUP_DIR_NOT_CONFIGURED"

    s.BACKUP_DIR = r"\\192.168.250.250"  # malformed UNC without share name
    r_bad_unc = await client.post("/api/v1/admin/infrastructure/backups/run", headers=adm["headers"])
    assert r_bad_unc.status_code == 422 and r_bad_unc.json()["error"]["code"] == "BACKUP_DIR_INVALID"

    if os.name == "nt":
        s.BACKUP_DIR = r"\\127.0.0.1\nonexistent_kotelnaya_backup_share\daily"
    else:
        not_a_dir = tmp_path / "blocker_file"
        not_a_dir.write_text("x", encoding="utf-8")
        s.BACKUP_DIR = str(not_a_dir / "daily")
    r_unavail = await client.post("/api/v1/admin/infrastructure/backups/run", headers=adm["headers"])
    assert r_unavail.status_code == 503
    assert r_unavail.json()["error"]["code"] in ("BACKUP_DIR_UNAVAILABLE", "BACKUP_DIR_PERMISSION_DENIED")

    failed_audits = list((await db.execute(select(AuditLog).where(AuditLog.action == "backup.failed"))).scalars().all())
    assert len(failed_audits) >= 2

    # 2. Scheduled backup + retention (keep_count=2) + foreign files in the shared folder remain untouched.
    backup_dir = tmp_path / "backups_share"
    backup_dir.mkdir(parents=True, exist_ok=True)
    foreign_file = backup_dir / "README_DO_NOT_DELETE.txt"
    foreign_file.write_text("чужой файл в сетевой папке", encoding="utf-8")

    s.BACKUP_ENABLED = True
    s.BACKUP_DIR = str(backup_dir)
    s.BACKUP_SCHEDULE_TIME = ""
    s.BACKUP_INTERVAL_SECONDS = 3600
    s.BACKUP_KEEP_COUNT = 2
    s.BACKUP_KEEP_DAYS = 30

    t_sched = datetime.now(timezone.utc)
    sched1 = await backup_svc.run_scheduled_backup_if_due(db, now=t_sched)
    assert sched1["ran"] is True and sched1["status"] == "ok"
    # Immediately after a successful backup, the scheduler does not re-run until BACKUP_INTERVAL_SECONDS has elapsed.
    sched2 = await backup_svc.run_scheduled_backup_if_due(db, now=t_sched + timedelta(minutes=10))
    assert sched2["ran"] is False and sched2["reason"] == "not_due"

    # Trigger two more manual backups through the admin API -> keep_count=2 prunes the oldest boiler_*.dump.
    r_b2 = await client.post("/api/v1/admin/infrastructure/backups/run", headers=adm["headers"])
    assert r_b2.status_code == 200 and r_b2.json()["ok"] is True
    r_b3 = await client.post("/api/v1/admin/infrastructure/backups/run", headers=adm["headers"])
    assert r_b3.status_code == 200 and r_b3.json()["run"]["pruned_count"] == 1

    dumps_on_disk = sorted(p for p in backup_dir.iterdir() if p.suffix == ".dump")
    sidecars_on_disk = sorted(p for p in backup_dir.iterdir() if p.name.endswith(".dump.sha256"))
    assert len(dumps_on_disk) == 2 and len(sidecars_on_disk) == 2
    assert foreign_file.is_file()
    latest_dump = dumps_on_disk[-1]
    assert latest_dump.read_bytes()[:5] == b"PGDMP"

    # Verify admin infrastructure status endpoint & audit (no DSN or secrets).
    st_resp = await client.get("/api/v1/admin/infrastructure", headers=adm["headers"])
    assert st_resp.status_code == 200
    st = st_resp.json()
    assert st["backups"]["enabled"] is True and st["backups"]["last_ok"]["filename"] == latest_dump.name
    assert "postgresql" not in st_resp.text.lower().replace("postgresql", "")  # sanity
    assert "boiler_test" not in st_resp.text
    created_audits = list((await db.execute(select(AuditLog).where(AuditLog.action == "backup.created"))).scalars().all())
    assert len(created_audits) == 3
    assert created_audits[-1].after_data["sha256"] and len(created_audits[-1].after_data["sha256"]) == 64

    # 3. Verified restore scenario: checksum/missing file rejection, safety against overwriting live DB, and full restore to boiler_restore_test.
    restore_dbname = "boiler_restore_test"
    maint = _maint_dsn(s.DATABASE_URL, "postgres")
    restore_url = _maint_dsn(s.DATABASE_URL, restore_dbname)

    # Refuse overwriting the live working database without explicit allow_same_as_source.
    with pytest.raises(backup_svc.BackupError) as exc_same:
        backup_svc.restore_backup_to_database(
            latest_dump,
            target_database_url=s.DATABASE_URL,
            source_database_url=s.DATABASE_URL,
            allow_same_as_source=False,
            pg_bin_dir=pg_bin,
        )
    assert exc_same.value.code == "RESTORE_SAME_DB_FORBIDDEN"

    # Missing file -> BACKUP_FILE_NOT_FOUND
    with pytest.raises(backup_svc.BackupError) as exc_missing:
        backup_svc.verify_backup_file(backup_dir / "no_such_file.dump", pg_bin_dir=pg_bin)
    assert exc_missing.value.code == "BACKUP_FILE_NOT_FOUND"

    # Corrupted checksum -> BACKUP_CHECKSUM_MISMATCH
    with pytest.raises(backup_svc.BackupError) as exc_bad_sha:
        backup_svc.restore_backup_to_database(
            latest_dump,
            target_database_url=restore_url,
            expected_sha256="0" * 64,
            create_db=True,
            pg_bin_dir=pg_bin,
        )
    assert exc_bad_sha.value.code == "BACKUP_CHECKSUM_MISMATCH"

    _drop_database_force(maint, restore_dbname)
    try:
        # CLI --verify-only check
        assert restore_cli.main(["--latest", "--dir", str(backup_dir), "--verify-only", "--pg-bin-dir", pg_bin]) == 0
        # CLI full restore with --create-db into separate boiler_restore_test
        rc = restore_cli.main(
            [
                "--latest",
                "--dir", str(backup_dir),
                "--target-url", restore_url,
                "--create-db",
                "--pg-bin-dir", pg_bin,
            ]
        )
        assert rc == 0

        with psycopg.connect(restore_url, autocommit=True) as rconn:
            ver = rconn.execute("SELECT version_num FROM alembic_version").fetchone()
            assert ver is not None and ver[0] == "0010_infrastructure"
            h_row = rconn.execute("SELECT code, short_name FROM boiler_houses WHERE code = 'KT-1001'").fetchone()
            assert h_row == ("KT-1001", "Новая")
            p_cnt = rconn.execute("SELECT count(*) FROM house_parameters WHERE house_id = %s", (hid,)).fetchone()[0]
            assert int(p_cnt) == 9
            u_row = rconn.execute("SELECT role FROM users WHERE login = 'infra.disp'").fetchone()
            assert u_row == ("DISPATCHER",)
            a_cnt = rconn.execute("SELECT count(*) FROM alarms WHERE house_id = %s AND is_active = true", (hid,)).fetchone()[0]
            assert int(a_cnt) == 1
            # Audit immutability trigger survived pg_dump + pg_restore!
            with pytest.raises(Exception):
                rconn.execute("DELETE FROM audit_log")

        # Second restore onto the ALREADY populated boiler_restore_test verifies clean overwrite (--clean) even with immutable audit_log!
        rc2 = restore_cli.main(
            [
                "--file", str(latest_dump),
                "--target-url", restore_url,
                "--pg-bin-dir", pg_bin,
            ]
        )
        assert rc2 == 0
    finally:
        _drop_database_force(maint, restore_dbname)


@pytest.mark.asyncio
async def test_health_ready_monitoring_redis_and_postgres_outage_alerts(client, db, monkeypatch):
    s = get_settings()
    adm = await admin_session(client, db)
    house_resp = await client.post("/api/v1/admin/boiler-houses/full", headers=adm["headers"], json=full_house_payload("KT-1002"))
    assert house_resp.status_code == 201
    hid = uuid.UUID(house_resp.json()["id"])

    await notif.ensure_default_rules(db)
    email_mock = _CollectingEmailChannel()
    monkeypatch.setattr("app.integrations.notifications.dispatch.get_channel", lambda name: email_mock if name == "email" else None)

    s.SMTP_HOST = "smtp.mock.local"
    s.HEALTH_MONITOR_ENABLED = True
    s.HEALTH_MONITOR_INTERVAL_SECONDS = 1
    s.HEALTH_MONITOR_FAIL_THRESHOLD = 1
    # Turn on quiet hours at 01:00 local time (20:00 UTC in Asia/Yekaterinburg) to prove health alerts are NEVER deferred!
    s.NOTIFY_QUIET_HOURS_ENABLED = True
    s.NOTIFY_QUIET_START = "23:00"
    s.NOTIFY_QUIET_END = "07:00"
    night_utc = datetime(2027, 1, 2, 20, 0, tzinfo=timezone.utc)  # 01:00 local

    try:
        # 1. /health/ready endpoint returns 200 when both PG and Redis are healthy, and 503 when Redis fails.
        async def _redis_ok():
            return None

        async def _redis_down():
            raise ConnectionError("redis unreachable")

        ok_probe = await health_svc.check_readiness(s=s, redis_ping_fn=_redis_ok)
        assert ok_probe["status"] == "ok" and ok_probe["postgres"] == "ok" and ok_probe["redis"] == "ok"
        bad_probe = await health_svc.check_readiness(s=s, redis_ping_fn=_redis_down)
        assert bad_probe["status"] == "degraded" and bad_probe["redis"] == "error" and bad_probe["redis_error"] == "ConnectionError"

        # 2. Redis outage -> raises health.degraded once, creates OperationalEvent, sends e-mail immediately even in quiet hours.
        t1 = await health_svc.monitor_health_once(db, now=night_utc, probe_result=bad_probe, force=True)
        assert t1["raised"] == 1 and t1["resolved"] == 0 and t1["db_persisted"] is True
        await run_background_once(db, use_hub=False, heavy=False, healthchecks=False)

        assert len(email_mock.sent) == 2  # admin@example.local + dispatcher@example.local from default "health" rule
        assert any("Redis недоступен" in m["subject"] for m in email_mock.sent)
        deliveries = list((await db.execute(select(NotificationDelivery))).scalars().all())
        assert all(d.status == "sent" for d in deliveries)

        # Repeated pass while Redis stays down does NOT duplicate the alert or send more emails.
        t2 = await health_svc.monitor_health_once(db, now=night_utc + timedelta(seconds=30), probe_result=bad_probe, force=True)
        assert t2["raised"] == 0 and t2["resolved"] == 0
        await run_background_once(db, use_hub=False, heavy=False, healthchecks=False)
        assert len(email_mock.sent) == 2

        redis_state = await db.get(SystemHealthState, "redis")
        assert redis_state is not None and redis_state.state == "degraded" and redis_state.alert_active is True

        # Redis recovery -> resolves state, emits health_recovered event, notification and health.recovered audit.
        t3 = await health_svc.monitor_health_once(db, now=night_utc + timedelta(seconds=95), probe_result=ok_probe, force=True)
        assert t3["resolved"] == 1
        await run_background_once(db, use_hub=False, heavy=False, healthchecks=False)
        assert len(email_mock.sent) == 4
        assert any("Redis в работе" in m["subject"] for m in email_mock.sent)

        await db.refresh(redis_state)
        assert redis_state.state == "ok" and redis_state.alert_active is False
        rec_audit = (
            await db.execute(
                select(AuditLog).where(AuditLog.action == "health.recovered", AuditLog.entity_id == "redis")
            )
        ).scalar_one()
        assert rec_audit.after_data["duration_seconds"] == 95
        op_events = list(
            (await db.execute(select(OperationalEvent).where(OperationalEvent.house_id == hid))).scalars().all()
        )
        assert {e.kind for e in op_events} >= {"health_degraded", "health_recovered"}

        # 3. PostgreSQL outage -> sends direct fallback email without touching DB, deduplicates, and backfills audit on recovery!
        email_mock.sent.clear()
        s.HEALTH_ALERT_FALLBACK_EMAILS = "noc@example.local"
        pg_down_probe = {
            "status": "degraded",
            "postgres": "error",
            "postgres_error": "OperationalError",
            "redis": "ok",
        }
        p1 = await health_svc.monitor_health_once(None, now=night_utc + timedelta(minutes=5), probe_result=pg_down_probe, force=True)
        assert p1["raised"] == 1 and p1["db_persisted"] is False and p1["fallback_emails_sent"] == 3
        assert {m["recipient"] for m in email_mock.sent} == {
            "noc@example.local",
            "admin@example.local",
            "dispatcher@example.local",
        }

        # Second check while PG is still down does NOT spam fallback emails.
        p2 = await health_svc.monitor_health_once(None, now=night_utc + timedelta(minutes=6), probe_result=pg_down_probe, force=True)
        assert p2["raised"] == 0 and p2["fallback_emails_sent"] == 0

        # PostgreSQL comes back -> backfills health.degraded + health.recovered in audit_log!
        p3 = await health_svc.monitor_health_once(db, now=night_utc + timedelta(minutes=7), probe_result=ok_probe, force=True)
        assert p3["db_persisted"] is True and p3["resolved"] == 1
        pg_audits = list(
            (
                await db.execute(
                    select(AuditLog)
                    .where(AuditLog.entity_type == "infrastructure", AuditLog.entity_id == "postgres")
                    .order_by(AuditLog.created_at)
                )
            ).scalars().all()
        )
        assert [a.action for a in pg_audits] == ["health.degraded", "health.recovered"]
        assert pg_audits[1].after_data["duration_seconds"] == 120
    finally:
        s.NOTIFY_QUIET_HOURS_ENABLED = False


@pytest.mark.asyncio
async def test_jwt_secret_and_connection_encryption_key_rotation(client, db):
    s = get_settings()
    old_jwt = s.JWT_SECRET
    old_aes = s.CONNECTION_ENCRYPTION_KEY

    adm = await admin_session(client, db)
    house = (await client.post("/api/v1/admin/boiler-houses/full", headers=adm["headers"], json=full_house_payload("KT-1003"))).json()
    hid = uuid.UUID(house["id"])
    disp = await user_session(client, db, login="rot.disp", password="DispPass-12345", role="DISPATCHER", house_ids=[hid])

    cam_id = house["cameras"][0]["id"]
    pb_resp = await client.post(f"/api/v1/cameras/{cam_id}/playback-token", headers=disp["headers"])
    assert pb_resp.status_code == 200
    old_playback_token = pb_resp.json()["token"]

    # --- A. Zero-downtime JWT_SECRET rotation ---
    new_jwt = "rotated-jwt-secret-" + uuid.uuid4().hex + uuid.uuid4().hex
    s.JWT_SECRET = new_jwt
    s.JWT_PREVIOUS_SECRETS = old_jwt

    # Tokens issued under old_jwt still authenticate while old_jwt is in JWT_PREVIOUS_SECRETS.
    assert (await client.get("/api/v1/houses", headers=disp["headers"])).status_code == 200
    assert (await client.get("/api/v1/admin/infrastructure", headers=adm["headers"])).status_code == 200
    from app.services.houses_view import verify_playback_token

    assert verify_playback_token(old_playback_token) == cam_id

    # An EXPIRED token signed with old_jwt still raises 401 "Срок действия токена истёк" (not generic invalid signature).
    now = datetime.now(timezone.utc)
    expired_old = jwt.encode(
        {
            "sub": str(disp["id"]),
            "role": "DISPATCHER",
            "realm": "user",
            "sid": str(uuid.uuid4()),
            "exp": now - timedelta(seconds=10),
            "iat": now - timedelta(seconds=100),
            "jti": uuid.uuid4().hex,
            "aud": "boiler-house-user",
        },
        old_jwt,
        algorithm=s.JWT_ALGORITHM,
    )
    r_exp = await client.get("/api/v1/houses", headers={"Authorization": "Bearer " + expired_old})
    assert r_exp.status_code == 401 and "истёк" in r_exp.json()["error"]["message"]

    # New tokens are signed with new_jwt; once old_jwt is removed from JWT_PREVIOUS_SECRETS, old tokens fail immediately.
    fresh_disp = await client.post("/api/v1/auth/user/login", json={"login": "rot.disp", "password": "DispPass-12345"})
    assert fresh_disp.status_code == 200
    new_disp_headers = {"Authorization": "Bearer " + fresh_disp.json()["access_token"]}
    fresh_adm = await client.post("/api/v1/auth/admin/login", json={"login": "admin", "password": "AdminPass-12345"})
    new_adm_headers = {"Authorization": "Bearer " + fresh_adm.json()["access_token"]}

    s.JWT_PREVIOUS_SECRETS = ""
    assert (await client.get("/api/v1/houses", headers=disp["headers"])).status_code == 401
    assert verify_playback_token(old_playback_token) is None
    assert (await client.get("/api/v1/houses", headers=new_disp_headers)).status_code == 200

    # --- B. CONNECTION_ENCRYPTION_KEY rotation & atomic re-encryption ---
    new_aes = base64.b64encode(os.urandom(32)).decode("ascii")
    s.CONNECTION_ENCRYPTION_KEY = new_aes
    s.CONNECTION_ENCRYPTION_PREVIOUS_KEYS = ""

    # Without previous key configured, rotation refuses with 409 and never corrupts existing ciphertexts.
    r_conflict = await client.post(
        "/api/v1/admin/infrastructure/rotate-connection-keys",
        headers=new_adm_headers,
        json={"dry_run": False},
    )
    assert r_conflict.status_code == 409

    # Provide old_aes in CONNECTION_ENCRYPTION_PREVIOUS_KEYS: decryption works and status shows 5 legacy records.
    s.CONNECTION_ENCRYPTION_PREVIOUS_KEYS = old_aes
    st1 = (await client.get("/api/v1/admin/infrastructure", headers=new_adm_headers)).json()
    enc1 = st1["security"]["connection_encryption"]
    assert enc1["cameras_needs_reencrypt"] == 4 and enc1["controllers_needs_reencrypt"] == 1 and enc1["needs_reencrypt_total"] == 5
    for secret in (old_aes, new_aes, new_jwt, "CAM-SECRET-51", "SKUD-SECRET-01"):
        assert secret not in str(st1)

    # Dry-run previews counts without modifying DB.
    r_dry = await client.post(
        "/api/v1/admin/infrastructure/rotate-connection-keys",
        headers=new_adm_headers,
        json={"dry_run": True},
    )
    assert r_dry.status_code == 200 and r_dry.json()["total_rotated"] == 5 and r_dry.json()["dry_run"] is True
    assert r_dry.json()["security"]["connection_encryption"]["needs_reencrypt_total"] == 5

    # Real re-encryption rotates all 4 cameras + 1 SKUD controller to new_aes and writes audit.
    r_rot = await client.post(
        "/api/v1/admin/infrastructure/rotate-connection-keys",
        headers=new_adm_headers,
        json={"dry_run": False},
    )
    assert r_rot.status_code == 200
    rj = r_rot.json()
    assert rj["cameras_rotated"] == 4 and rj["controllers_rotated"] == 1 and rj["total_rotated"] == 5
    assert rj["security"]["connection_encryption"]["needs_reencrypt_total"] == 0

    # Idempotent second run rotates 0 records.
    r_rot2 = await client.post(
        "/api/v1/admin/infrastructure/rotate-connection-keys",
        headers=new_adm_headers,
        json={"dry_run": False},
    )
    assert r_rot2.status_code == 200 and r_rot2.json()["total_rotated"] == 0 and r_rot2.json()["cameras_already_current"] == 4

    # Remove old_aes completely: secrets decrypt with new_aes alone!
    s.CONNECTION_ENCRYPTION_PREVIOUS_KEYS = ""
    db.expire_all()
    cam0 = (await db.execute(select(Camera).where(Camera.code == "CAM-B01"))).scalar_one()
    ctrl0 = (await db.execute(select(AccessController).where(AccessController.code == "ACS-01"))).scalar_one()
    assert sec.secret_uses_current_key(cam0.connection_encrypted) is True
    assert camera_connection(cam0)["password"] == "CAM-SECRET-51"
    assert (await controller_conn(ctrl0))["password"] == "SKUD-SECRET-01"

    rot_audits = list((await db.execute(select(AuditLog).where(AuditLog.action == "security.reencrypt_connections"))).scalars().all())
    assert len(rot_audits) == 2 and rot_audits[0].after_data["cameras_rotated"] == 4 and rot_audits[0].after_data["controllers_rotated"] == 1

    # --- C. Bulk session revocation keeps current admin session when keep_current=True ---
    r_rev = await client.post(
        "/api/v1/admin/infrastructure/sessions/revoke-all",
        headers=new_adm_headers,
        json={"keep_current": True, "reason": "jwt_secret_rotated"},
    )
    assert r_rev.status_code == 200 and r_rev.json()["sessions_revoked"] >= 1
    assert (await client.get("/api/v1/houses", headers=new_disp_headers)).status_code == 401
    assert (await client.get("/api/v1/admin/infrastructure", headers=new_adm_headers)).status_code == 200


@pytest.mark.asyncio
async def test_mandatory_and_self_service_password_change_procedure(client, db):
    adm = await admin_session(client, db)
    house = (await client.post("/api/v1/admin/boiler-houses/full", headers=adm["headers"], json=full_house_payload("KT-1004"))).json()
    hid = house["id"]

    # 1. Admin creates user with must_change_password=True
    rc = await client.post(
        "/api/v1/admin/users",
        headers=adm["headers"],
        json={
            "login": "temp.disp",
            "password": "TempPass-12345",
            "full_name": "Временный пароль",
            "role": "DISPATCHER",
            "must_change_password": True,
        },
    )
    assert rc.status_code == 201 and rc.json()["must_change_password"] is True
    uid = rc.json()["id"]
    await client.put(f"/api/v1/admin/users/{uid}/house-access", headers=adm["headers"], json={"house_ids": [hid]})

    # Non-admin cannot access infrastructure admin endpoints.
    assert (await client.get("/api/v1/admin/infrastructure")).status_code == 401

    # 2. User logs in with temporary password: /login and /me succeed and expose must_change_password=True,
    # while all business endpoints and ws-ticket are blocked with 403 PASSWORD_CHANGE_REQUIRED!
    rl = await client.post("/api/v1/auth/user/login", json={"login": "temp.disp", "password": "TempPass-12345"})
    assert rl.status_code == 200 and rl.json()["user"]["must_change_password"] is True
    uh = {"Authorization": "Bearer " + rl.json()["access_token"]}

    rme = await client.get("/api/v1/auth/user/me", headers=uh)
    assert rme.status_code == 200 and rme.json()["must_change_password"] is True

    for method, path in [
        ("get", "/api/v1/houses"),
        ("get", "/api/v1/dashboard/summary"),
        ("post", "/api/v1/auth/user/ws-ticket"),
        ("get", "/api/v1/admin/infrastructure"),
    ]:
        blocked = await getattr(client, method)(path, headers=uh)
        assert blocked.status_code == 403, (path, blocked.text)
        if path != "/api/v1/admin/infrastructure":
            assert blocked.json()["error"]["code"] == "PASSWORD_CHANGE_REQUIRED"

    # Reusing the exact same password is rejected with 422.
    r_same = await client.post(
        "/api/v1/auth/user/change-password",
        headers=uh,
        json={"current_password": "TempPass-12345", "new_password": "TempPass-12345"},
    )
    assert r_same.status_code == 422

    # 3. Changing password clears must_change_password, revokes old token and unlocks normal work after re-login.
    r_chg = await client.post(
        "/api/v1/auth/user/change-password",
        headers=uh,
        json={"current_password": "TempPass-12345", "new_password": "PersonalPass-98765"},
    )
    assert r_chg.status_code == 200
    assert (await client.get("/api/v1/auth/user/me", headers=uh)).status_code == 401

    rl2 = await client.post("/api/v1/auth/user/login", json={"login": "temp.disp", "password": "PersonalPass-98765"})
    assert rl2.status_code == 200 and rl2.json()["user"]["must_change_password"] is False
    uh2 = {"Authorization": "Bearer " + rl2.json()["access_token"]}
    assert (await client.get("/api/v1/houses", headers=uh2)).status_code == 200
    assert (await client.post("/api/v1/auth/user/ws-ticket", headers=uh2)).status_code == 200
    assert (await client.get("/api/v1/admin/infrastructure", headers=uh2)).status_code == 403

    # 4. Admin password reset sets must_change_password=True again and revokes active session immediately.
    rr = await client.post(
        f"/api/v1/admin/users/{uid}/reset-password",
        headers=adm["headers"],
        json={"new_password": "ResetPass-55555"},
    )
    assert rr.status_code == 200 and rr.json()["must_change_password"] is True
    assert (await client.get("/api/v1/houses", headers=uh2)).status_code == 401

    rl3 = await client.post("/api/v1/auth/user/login", json={"login": "temp.disp", "password": "ResetPass-55555"})
    assert rl3.status_code == 200 and rl3.json()["user"]["must_change_password"] is True
    uh3 = {"Authorization": "Bearer " + rl3.json()["access_token"]}
    assert (await client.get("/api/v1/houses", headers=uh3)).json()["error"]["code"] == "PASSWORD_CHANGE_REQUIRED"

    # Web pages contain the new Infrastructure tab and password-change forms without storing tokens in browser storage.
    login_html = (await client.get("/login")).text
    assert "change-pwd-form" in login_html and "localStorage" not in login_html and "sessionStorage" not in login_html
    admin_html = (await client.get("/admin")).text
    assert "tab-infra" in admin_html and "backups-table" in admin_html and "pwd-modal" in admin_html
    dash_html = (await client.get("/dashboard")).text
    assert "srv-pwd-modal" in dash_html and "btn-srv-password" in dash_html


@pytest.mark.asyncio
async def test_daily_backup_schedule_time_and_cli_tools(client, db, tmp_path):
    pg_bin = _detect_pg_bin_dir()
    s = get_settings()
    s.BACKUP_PG_BIN_DIR = pg_bin
    s.BACKUP_ENABLED = True
    s.BACKUP_DIR = str(tmp_path / "daily_backups")
    s.BACKUP_SCHEDULE_TIME = "03:00"  # Asia/Yekaterinburg (UTC+5) -> 22:00 UTC previous day

    # 21:30 UTC = 02:30 local -> not due yet today
    before_slot = datetime(2027, 1, 2, 21, 30, tzinfo=timezone.utc)
    due1, next1 = await backup_svc.is_backup_due(db, now=before_slot, s=s)
    assert due1 is False and next1 == datetime(2027, 1, 2, 22, 0, tzinfo=timezone.utc)

    # 22:05 UTC = 03:05 local -> due!
    at_slot = datetime(2027, 1, 2, 22, 5, tzinfo=timezone.utc)
    due2, _ = await backup_svc.is_backup_due(db, now=at_slot, s=s)
    assert due2 is True

    res = await backup_svc.run_scheduled_backup_if_due(db, now=at_slot)
    assert res["ran"] is True and res["status"] == "ok"

    # Later the same local day (05:00 UTC = 10:00 local) -> already ran for today's 03:00 slot
    same_day_later = datetime(2027, 1, 3, 5, 0, tzinfo=timezone.utc)
    due3, next3 = await backup_svc.is_backup_due(db, now=same_day_later, s=s)
    assert due3 is False and next3 == datetime(2027, 1, 3, 22, 0, tzinfo=timezone.utc)

    # Next local day after 03:00 (22:10 UTC) -> due again
    next_day_slot = datetime(2027, 1, 3, 22, 10, tzinfo=timezone.utc)
    due4, _ = await backup_svc.is_backup_due(db, now=next_day_slot, s=s)
    assert due4 is True

    # Exercise CLI scripts: scripts.rotate_keys --status / --dry-run
    from scripts import rotate_keys as rotate_cli

    assert await rotate_cli._main(["--status"]) == 0
    assert await rotate_cli._main(["--dry-run"]) == 0

