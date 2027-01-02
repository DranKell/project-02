"""Test configuration. Integration tests run against PostgreSQL (TEST_DATABASE_URL or DATABASE_URL with a *_test database)."""
import asyncio
import base64
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Test-only secrets; no production values are used in tests.
TEST_JWT_SECRET = "test-jwt-secret-" + uuid.uuid4().hex + uuid.uuid4().hex
TEST_ENC_KEY = base64.b64encode(os.urandom(32)).decode()
TEST_DB_URL = os.environ.get("TEST_DATABASE_URL") or os.environ.get("DATABASE_URL") or "postgresql+asyncpg://postgres@127.0.0.1:55432/boiler_test"

os.environ.setdefault("TEST_DATABASE_URL", TEST_DB_URL)
os.environ["DATABASE_URL"] = TEST_DB_URL
os.environ["JWT_SECRET"] = TEST_JWT_SECRET
os.environ["CONNECTION_ENCRYPTION_KEY"] = TEST_ENC_KEY
os.environ["COOKIE_SECURE"] = "false"
os.environ["CORS_ORIGINS"] = "http://testserver,http://localhost:8000"
os.environ["TRUSTED_HOSTS"] = "testserver,localhost,127.0.0.1"
os.environ["JOB_RUNNER"] = "inprocess"
os.environ["SIMULATOR_ENABLED"] = "false"
os.environ["SNAPSHOT_STORAGE"] = "local"
os.environ["SNAPSHOT_LOCAL_DIR"] = str(Path(__file__).resolve().parent / "_snapshots")
os.environ["OUTBOX_POLL_SECONDS"] = "3600"
os.environ["LOGIN_RATE_LIMIT"] = "1000"
os.environ["REFRESH_RATE_LIMIT"] = "1000"
os.environ["SMTP_HOST"] = ""
os.environ["MAX_ADAPTER"] = "disabled"
os.environ["MIKO_PBX_ENABLED"] = "false"
os.environ["MIKO_PBX_HOST"] = ""
os.environ["MIKO_PBX_USERNAME"] = ""
os.environ["MIKO_PBX_PASSWORD"] = ""
os.environ["CAMERA_GATEWAY_URL"] = ""
os.environ["SKUD_ADAPTER"] = "simulator"
# Real commands are disabled by default in the product (.env.example sets SKUD_REAL_COMMANDS_ENABLED=false).
# The shared test settings use "true" so that the explicit REAL_COMMANDS_DISABLED path is tested with a temporary override.
os.environ["SKUD_REAL_COMMANDS_ENABLED"] = "true"
os.environ["OPENSCADA_ADAPTER_ENABLED"] = "false"
os.environ["DEMO_MODE"] = "false"

from app.core.config import get_settings  # noqa: E402

get_settings.cache_clear()


@pytest.fixture(autouse=True)
def _safe_default_adapters():
    """Real notification adapters disabled by default for every test.

    Some tests override MIKO_PBX_ENABLED / SMTP_HOST on the shared Settings object directly (not via monkeypatch);
    reset them after each test so that no test leaks real-adapter flags into the following ones.
    """
    s = get_settings()
    saved = {
        k: getattr(s, k)
        for k in (
            "MIKO_PBX_ENABLED", "SMTP_HOST", "DEMO_MODE", "SIMULATOR_ENABLED",
            "BACKUP_ENABLED", "BACKUP_DIR", "BACKUP_PG_BIN_DIR", "BACKUP_SCHEDULE_TIME",
            "BACKUP_INTERVAL_SECONDS", "BACKUP_KEEP_COUNT", "BACKUP_KEEP_DAYS",
            "HEALTH_MONITOR_ENABLED", "HEALTH_MONITOR_INTERVAL_SECONDS", "HEALTH_MONITOR_FAIL_THRESHOLD",
            "HEALTH_MONITOR_POSTGRES", "HEALTH_MONITOR_REDIS", "HEALTH_ALERT_FALLBACK_EMAILS",
            "JWT_SECRET", "JWT_PREVIOUS_SECRETS",
            "CONNECTION_ENCRYPTION_KEY", "CONNECTION_ENCRYPTION_PREVIOUS_KEYS",
        )
    }
    yield
    for k, v in saved.items():
        setattr(s, k, v)


def is_postgres(url: str) -> bool:
    return url.startswith("postgres")


@pytest.fixture(scope="session")
def event_loop():
    """One loop for the whole session so that the async engine pool stays on the same loop."""
    import asyncio as _asyncio

    loop = _asyncio.new_event_loop()
    _asyncio.set_event_loop(loop)
    yield loop
    try:
        loop.run_until_complete(_asyncio.sleep(0))
    finally:
        loop.close()


@pytest.fixture(scope="session", autouse=True)
def _reset_db():
    """Recreate the schema once per session and migrate it with Alembic."""
    from sqlalchemy import text
    import psycopg

    url = get_settings().DATABASE_URL
    if is_postgres(url):
        dsn = url.replace("postgresql+asyncpg://", "postgresql://")
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute("DROP SCHEMA public CASCADE")
            conn.execute("CREATE SCHEMA public")
        from alembic import command
        from alembic.config import Config

        cfg = Config(str(ROOT / "alembic.ini"))
        cfg.set_main_option("script_location", str(ROOT / "alembic"))
        os.chdir(ROOT)
        command.upgrade(cfg, "head")
    yield


@pytest.fixture
async def engine():
    from app.db.session import dispose_engine, get_engine

    await dispose_engine()
    eng = get_engine()
    yield eng
    await dispose_engine()


@pytest.fixture
async def clean_db(engine):
    from sqlalchemy import text

    tables = [
        "backup_runs", "system_health_states", "shift_handovers",
        "call_confirmations", "alarm_calls", "schedule_entries",
        "notification_deliveries", "notification_rules", "integration_idempotency", "outbox_events", "energy_aggregates", "energy_readings",
        "door_commands", "visits", "access_events", "access_grants", "access_cards", "people", "access_points", "access_controllers",
        "camera_events", "camera_snapshots", "cameras", "reports", "shift_notes", "activity_log", "operational_events", "alarms",
        "telemetry_aggregates", "telemetry_current", "house_parameters", "parameter_definitions", "turbines", "boilers",
        "integration_credentials", "user_house_access", "auth_sessions", "boiler_houses", "users",
    ]
    async with engine.begin() as conn:
        if conn.dialect.name == "postgresql":
            await conn.execute(text("DELETE FROM telemetry_samples"))
            await conn.execute(text("TRUNCATE " + ", ".join(tables) + " CASCADE"))
            await conn.execute(text("DELETE FROM audit_log"))
        else:
            for t in tables:
                await conn.execute(text(f"DELETE FROM {t}"))
            await conn.execute(text("DELETE FROM audit_log"))
            await conn.execute(text("DELETE FROM telemetry_samples"))
    from app.integrations.telemetry.simulator import simulator
    simulator._scenario.clear()
    simulator.tick = 0
    from app.websocket.hub import hub
    hub.connections.clear()
    from app.services.rate_limit import limiter
    limiter.reset()
    from app.services.health_monitor import reset_health_monitor_memory
    reset_health_monitor_memory()
    yield


@pytest.fixture
async def db(engine):
    from sqlalchemy.ext.asyncio import async_sessionmaker

    maker = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    async with maker() as session:
        yield session


@pytest.fixture
async def client(clean_db):
    from httpx import ASGITransport, AsyncClient
    from app.main import build_app

    app = build_app()
    from starlette.background import BackgroundTask as _STBackgroundTask

    class _BgASGITransport(ASGITransport):
        """ASGITransport that runs FastAPI BackgroundTasks after the response, like a real server does."""

        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            self._pending_bg = None

        async def __call__(self, scope, receive, send):
            async def send_wrapper(message):
                if message["type"] == "http.response.body" and not message.get("more_body", False):
                    task = message.get("background")
                    if isinstance(task, _STBackgroundTask):
                        self._pending_bg = task
                await send(message)

            await super().__call__(scope, receive, send_wrapper)

        async def handle_async_request(self, request):
            self._pending_bg = None
            resp = await super().handle_async_request(request)
            try:
                # Read the body into memory and close the original response so the background task can run after it.
                await resp.aread()
                await resp.aclose()
            finally:
                task, self._pending_bg = self._pending_bg, None
                if task is not None:
                    await task()
            return resp

    # Lifespan is not started by ASGITransport by default; background behavior is exercised explicitly in tests.
    transport = _BgASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as c:
        yield c


# ---------------- Helpers ----------------
def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def full_house_payload(code: str = "KT-013", **overrides) -> dict:
    payload = {
        "code": code, "name": f"Котельная {code} «Новая»", "short_name": "Новая", "address": "ул. Примерная, 13",
        "latitude": 56.83, "longitude": 60.60, "map_x": 640, "map_y": 280, "timezone": "Asia/Yekaterinburg",
        "description": "Новый объект диспетчеризации",
        "boilers": [
            {"code": "B01", "name": "Котёл №1", "model": "Указать модель", "serial_number": "SN-001", "nominal_thermal_power_mw": 2.5, "nominal_electric_power_kw": 45, "load_share": 0.56},
            {"code": "B02", "name": "Котёл №2", "model": "Указать модель", "serial_number": "SN-002", "nominal_thermal_power_mw": 2.0, "nominal_electric_power_kw": 40, "load_share": 0.44},
        ],
        "parameters": [
            {"code": "gas_pressure", "name": "Давление газа", "unit": "кПа", "data_type": "number", "decimals": 2, "source_tag": f"{code}.GAS.PRESSURE", "min_value": 1.0, "max_value": 4.4, "warn_low": 1.7, "warn_high": 3.4, "alarm_low": 1.4, "alarm_high": 3.8, "base_value": 2.48, "boiler_code": None, "sort_order": 10},
            {"code": "boiler_pressure", "name": "Давление в котле", "unit": "МПа", "data_type": "number", "decimals": 2, "source_tag": f"{code}.B01.PRESSURE", "min_value": 0.25, "max_value": 1.05, "warn_low": 0.40, "warn_high": 0.85, "alarm_low": 0.30, "alarm_high": 0.95, "base_value": 0.62, "boiler_code": "B01", "sort_order": 20},
            {"code": "supply_temp", "name": "Температура подачи", "unit": "°C", "data_type": "number", "decimals": 1, "source_tag": f"{code}.SUPPLY.T", "min_value": 65, "max_value": 125, "warn_low": 80, "warn_high": 110, "alarm_low": 70, "alarm_high": 115, "base_value": 94.2, "boiler_code": None, "sort_order": 30},
            {"code": "return_temp", "name": "Температура обратки", "unit": "°C", "data_type": "number", "decimals": 1, "source_tag": f"{code}.RETURN.T", "min_value": 35, "max_value": 85, "warn_low": 48, "warn_high": 72, "alarm_low": 42, "alarm_high": 76, "base_value": 60.8, "boiler_code": None, "sort_order": 40},
            {"code": "flow", "name": "Расход воды", "unit": "т/ч", "data_type": "number", "decimals": 1, "source_tag": f"{code}.FLOW", "min_value": 60, "max_value": 210, "warn_low": 95, "warn_high": 180, "alarm_low": 80, "alarm_high": 190, "base_value": 142, "boiler_code": None, "sort_order": 50},
            {"code": "water_level", "name": "Уровень воды в котле", "unit": "%", "data_type": "number", "decimals": 0, "source_tag": f"{code}.B01.LEVEL", "min_value": 15, "max_value": 95, "warn_low": 33, "warn_high": 76, "alarm_low": 25, "alarm_high": 82, "base_value": 56, "boiler_code": "B01", "sort_order": 60},
            {"code": "draft", "name": "Разрежение в топке", "unit": "Па", "data_type": "number", "decimals": 0, "source_tag": f"{code}.B01.DRAFT", "min_value": -90, "max_value": 0, "warn_low": -68, "warn_high": -20, "alarm_low": -76, "alarm_high": -12, "base_value": -42, "boiler_code": "B01", "sort_order": 70},
            {"code": "flue_temp", "name": "Температура уходящих газов", "unit": "°C", "data_type": "number", "decimals": 0, "source_tag": f"{code}.B01.FLUE.T", "min_value": 90, "max_value": 215, "warn_low": 110, "warn_high": 180, "alarm_low": 95, "alarm_high": 195, "base_value": 148, "boiler_code": "B01", "sort_order": 80},
            # Глобальный параметр учёта: расход газа по счётчику ПЛК (м³/ч)
            {"code": "gas_flow", "name": "Расход газа", "unit": "м³/ч", "data_type": "number", "decimals": 1, "source_tag": f"{code}.H.GAS_FLOW", "min_value": 0, "max_value": 5000, "warn_low": 0, "warn_high": 5000, "alarm_low": 0, "alarm_high": 5000, "base_value": 1500, "boiler_code": None, "sort_order": 90},
        ],
        "cameras": [
            {"code": "CAM-B01", "name": "Котёл №1 · общий план", "location": "Котельный зал", "protocol": "rtsp", "connection": {"url": "rtsp://192.168.10.51:554/Streaming/Channels/101", "username": "CHANGE_ME", "password": "CAM-SECRET-51"}, "sort_order": 10},
            {"code": "CAM-BURNER", "name": "Горелка · фронтальный вид", "location": "Котёл №1", "protocol": "rtsp", "connection": {"url": "rtsp://192.168.10.52:554/Streaming/Channels/101", "username": "CHANGE_ME", "password": "CAM-SECRET-52"}, "sort_order": 20},
            {"code": "CAM-PUMPS", "name": "Насосная группа", "location": "Насосная", "protocol": "rtsp", "connection": {"url": "rtsp://192.168.10.53:554/Streaming/Channels/101", "username": "CHANGE_ME", "password": "CAM-SECRET-53"}, "sort_order": 30},
            {"code": "CAM-YARD", "name": "Территория · въезд", "location": "КПП-1", "protocol": "rtsp", "connection": {"url": "rtsp://192.168.10.54:554/Streaming/Channels/101", "username": "CHANGE_ME", "password": "CAM-SECRET-54"}, "sort_order": 40},
        ],
        "skud": {
            "controller": {"code": "ACS-01", "name": "Контроллер СКУД объекта", "vendor": "PERCo", "adapter_type": "simulator", "connection": {"base_url": "https://skud.example.internal", "username": "CHANGE_ME", "password": "SKUD-SECRET-01"}},
            "access_points": [
                {"code": "KP1", "name": "КПП-1 · центральный вход", "kind": "turnstile", "location": "Центральный вход", "remote_open_enabled": True, "default_open_seconds": 5},
                {"code": "KP2", "name": "КПП-2 · служебный вход", "kind": "turnstile", "location": "Служебный вход", "remote_open_enabled": True, "default_open_seconds": 5},
                {"code": "BOILER", "name": "Котельная · вход в котельный зал", "kind": "door", "location": "Котельный зал", "remote_open_enabled": True, "default_open_seconds": 5},
                {"code": "WAREHOUSE", "name": "Склад · мастерская", "kind": "door", "location": "Склад и мастерская", "remote_open_enabled": False, "default_open_seconds": 5},
            ],
        },
        "turbine": None,
    }
    payload.update(overrides)
    return payload


async def seed_user(db, *, login: str, password: str, role: str, full_name: str | None = None, active: bool = True):
    from app.core import security as sec
    from app.models.accounts import User

    user = User(login=login, password_hash=sec.hash_password(password), full_name=full_name or login, role=role, is_active=active)
    db.add(user)
    await db.commit()
    await db.refresh(user)
    return user


async def grant_houses(db, user_id, house_ids):
    from app.models.accounts import UserHouseAccess

    for hid in house_ids:
        db.add(UserHouseAccess(user_id=user_id, house_id=hid))
    await db.commit()


async def admin_session(client, db, login: str = "admin", password: str = "AdminPass-12345") -> dict:
    """Create an administrator (if needed), log in through the admin endpoint and return headers + user."""
    from sqlalchemy import select
    from app.models.accounts import User

    existing = (await db.execute(select(User).where(User.login == login))).scalar_one_or_none()
    if existing is None:
        await seed_user(db, login=login, password=password, role="ADMIN", full_name="Администратор")
    r = await client.post("/api/v1/auth/admin/login", json={"login": login, "password": password})
    assert r.status_code == 200, r.text
    data = r.json()
    return {"headers": {"Authorization": "Bearer " + data["access_token"]}, "token": data["access_token"], "user": data["user"], "cookies": r.cookies}


async def user_session(client, db, *, login: str, password: str, role: str, house_ids=None, full_name: str | None = None) -> dict:
    from sqlalchemy import select
    from app.models.accounts import User

    existing = (await db.execute(select(User).where(User.login == login))).scalar_one_or_none()
    if existing is None:
        existing = await seed_user(db, login=login, password=password, role=role, full_name=full_name)
    if house_ids:
        await grant_houses(db, existing.id, house_ids)
    r = await client.post("/api/v1/auth/user/login", json={"login": login, "password": password})
    assert r.status_code == 200, r.text
    data = r.json()
    return {"headers": {"Authorization": "Bearer " + data["access_token"]}, "token": data["access_token"], "user": data["user"], "cookies": r.cookies, "id": existing.id}
