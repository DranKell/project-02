"""Application configuration. All values come from environment variables."""
from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # General
    APP_NAME: str = "Диспетчерская котельных — backend"
    ENV: str = "development"
    DEMO_MODE: bool = False
    API_PREFIX: str = "/api/v1"
    # Optional path to the single-file dashboard index.html served at /dashboard.
    DASHBOARD_INDEX_HTML: str = ""
    PUBLIC_BASE_URL: str = "http://localhost:8000"
    CORS_ORIGINS: str = "http://localhost:8000,http://127.0.0.1:8000"
    TRUSTED_HOSTS: str = "localhost,127.0.0.1,api,testserver"
    MAX_BODY_BYTES: int = 2 * 1024 * 1024
    MAX_TELEMETRY_BATCH: int = 5000
    MAX_SKUD_BATCH: int = 1000
    MAX_EXPORT_ROWS: int = 200000

    # Database and queue
    DATABASE_URL: str = "postgresql+asyncpg://postgres:postgres@localhost:5432/boiler"
    REDIS_URL: str = "redis://localhost:6379/0"
    CELERY_BROKER_URL: str = ""
    CELERY_RESULT_BACKEND: str = ""
    TEST_DATABASE_URL: str = ""

    # Security
    JWT_SECRET: str = ""
    # Comma-separated previous JWT secrets accepted for signature verification during zero-downtime rotation.
    # New tokens are always signed with JWT_SECRET; remove old secrets once ACCESS_TOKEN_TTL_SECONDS has elapsed.
    JWT_PREVIOUS_SECRETS: str = ""
    JWT_ALGORITHM: str = "HS256"
    ACCESS_TOKEN_TTL_SECONDS: int = 600
    REFRESH_TOKEN_TTL_SECONDS: int = 12 * 3600
    WS_TICKET_TTL_SECONDS: int = 30
    COOKIE_SECURE: bool = True
    # HSTS max-age sent only for HTTPS requests (direct TLS or X-Forwarded-Proto: https behind a trusted proxy).
    HSTS_MAX_AGE_SECONDS: int = 31536000
    REFRESH_COOKIE_ADMIN: str = "bh_admin_refresh"
    REFRESH_COOKIE_USER: str = "bh_user_refresh"
    REFRESH_PATH_ADMIN: str = "/api/v1/auth/admin"
    REFRESH_PATH_USER: str = "/api/v1/auth/user"
    LOGIN_RATE_LIMIT: int = 10
    LOGIN_RATE_WINDOW_SECONDS: int = 60
    REFRESH_RATE_LIMIT: int = 60
    REFRESH_RATE_WINDOW_SECONDS: int = 60
    ARGON2_TIME_COST: int = 2
    ARGON2_MEMORY_COST: int = 65536
    ARGON2_PARALLELISM: int = 2

    # Encryption of connection secrets (AES-GCM). Provide a base64 32-byte key.
    CONNECTION_ENCRYPTION_KEY: str = ""
    # Comma-separated previous AES-GCM keys accepted when decrypting connection secrets before/during re-encryption.
    CONNECTION_ENCRYPTION_PREVIOUS_KEYS: str = ""

    # Telemetry
    # Source monitoring: alert "нет данных с ПЛК" when an active telemetry source has not delivered accepted
    # samples (and did not send telemetry) for longer than SOURCE_NO_DATA_TIMEOUT_SECONDS. A source may override
    # the threshold by no_data_timeout_seconds. Heartbeats are tracked separately and never hide missing data.
    SOURCE_MONITORING_ENABLED: bool = True
    SOURCE_NO_DATA_TIMEOUT_SECONDS: int = 300
    TELEMETRY_CONNECTION_TIMEOUT_SECONDS: int = 120
    TELEMETRY_ARCHIVE_DAYS: int = 90
    AGGREGATE_INTERVAL_MINUTES: int = 10
    AGGREGATE_RETENTION_DAYS: int = 180
    ALARM_SNAPSHOT_ENABLED: bool = True
    SIMULATOR_ENABLED: bool = False
    SIMULATOR_INTERVAL_SECONDS: float = 2.0
    SIMULATOR_HOUSE_CODES: str = ""

    # Cameras
    CAMERA_ADAPTER: str = "media_mtx"  # media_mtx | go2rtc | none
    CAMERA_GATEWAY_URL: str = ""
    CAMERA_CONNECTION_TIMEOUT_SECONDS: float = 3.0
    CAMERA_PLAYBACK_TOKEN_TTL_SECONDS: int = 60
    CAMERA_HEALTHCHECK_INTERVAL_SECONDS: int = 30
    SNAPSHOT_STORAGE: str = "local"
    SNAPSHOT_LOCAL_DIR: str = "./var/snapshots"
    S3_ENDPOINT_URL: str = ""
    S3_BUCKET: str = ""
    S3_ACCESS_KEY: str = ""
    S3_SECRET_KEY: str = ""
    S3_REGION: str = "us-east-1"

    # Access control
    SKUD_ADAPTER: str = "simulator"  # simulator | perco | none
    SKUD_REAL_COMMANDS_ENABLED: bool = False
    SKUD_COMMAND_TIMEOUT_SECONDS: float = 8.0
    SKUD_PERCO_BASE_URL: str = ""
    SKUD_WEBHOOK_SECRET: str = ""
    # Remote door opening restrictions (section 11 of README):
    # - only a user on shift/duty by the schedule may open a door (403 DOOR_NOT_ON_DUTY otherwise);
    # - in quiet hours an explicit confirmation flag and a detailed reason are required (409 DOOR_OPEN_QUIET_HOURS);
    # - per-user rate limit of remote openings (429 DOOR_OPEN_RATE_LIMITED).
    # Quiet-hours and rate limits are for the production configuration: enabled in .env.example, off by default in
    # the library settings so local scenarios are not tied to the wall clock; tests and real installations enable them.
    DOOR_OPEN_REQUIRE_ON_DUTY: bool = True
    DOOR_OPEN_QUIET_HOURS_ENABLED: bool = False
    DOOR_OPEN_QUIET_START: str = "23:00"
    DOOR_OPEN_QUIET_END: str = "07:00"
    DOOR_OPEN_QUIET_MIN_REASON_LENGTH: int = 15
    DOOR_OPEN_RATE_LIMIT_COUNT: int = 0
    DOOR_OPEN_RATE_LIMIT_WINDOW_SECONDS: int = 600

    # Notifications
    EMAIL_ADAPTER: str = "smtp"
    SMTP_HOST: str = ""
    SMTP_PORT: int = 587
    SMTP_USERNAME: str = ""
    SMTP_PASSWORD: str = ""
    SMTP_FROM: str = "noreply@example.local"
    SMTP_USE_TLS: bool = True
    MAX_ADAPTER: str = "disabled"  # disabled | api (requires documented API)
    MAX_API_BASE_URL: str = ""
    MAX_API_TOKEN: str = ""
    NOTIFY_MAX_ATTEMPTS: int = 4
    NOTIFY_RETRY_BASE_SECONDS: int = 30

    # MikoPBX alarm calling (Asterisk AMI/AJAM Originate). Real calls are disabled by default.
    MIKO_PBX_ENABLED: bool = False
    MIKO_PBX_TRANSPORT: str = "ajam"  # ajam | ami
    MIKO_PBX_SCHEME: str = "http"  # ajam only: http | https
    MIKO_PBX_HOST: str = ""
    MIKO_PBX_PORT: int = 0  # 0 -> default (ajam: 8088/8089, ami: 5038)
    MIKO_PBX_VERIFY_TLS: bool = True
    MIKO_PBX_USERNAME: str = ""
    MIKO_PBX_PASSWORD: str = ""
    # Comma-separated list of PBX numbers the backend may use as the calling side / CallerID (one is chosen per call).
    MIKO_PBX_FROM_NUMBERS: str = ""
    MIKO_PBX_ORIGINATE_MODE: str = "external"  # external | internal
    # external mode: Local/<dial_prefix><to>@<context>/n. The context must pass the call to [outgoing].
    MIKO_PBX_ORIGINATE_CONTEXT: str = "callback-originate"
    MIKO_PBX_DIAL_PREFIX: str = ""
    MIKO_PBX_ANSWER_CONTEXT: str = "internal"
    MIKO_PBX_ANSWER_EXTEN: str = "hangup"
    MIKO_PBX_TIMEOUT_SECONDS: float = 8.0
    MIKO_PBX_RING_TIMEOUT_SECONDS: int = 30
    # TTS announcement: the alert phrase ("title: message") is synthesized into a short voice file via the MikoPBX
    # Phrase Studio module REST API (Piper TTS) and played in the call through a dialplan context (voice_announce).
    MIKO_PBX_TTS_ENABLED: bool = False
    MIKO_PBX_TTS_API_URL: str = ""  # e.g. https://192.168.1.10/pbxcore/api/v3/module-phrase-studio (empty -> https://<host>/pbxcore/api/v3/module-phrase-studio)
    MIKO_PBX_TTS_TOKEN: str = ""  # optional Bearer token (empty -> MIKO_PBX_PASSWORD for AJAM, AMI only allows localhost otherwise)
    MIKO_PBX_TTS_VOICE_ID: str = "ru_RU-irina-medium"
    MIKO_PBX_TTS_SAMPLE_RATE: str = "telephony"  # telephony (8 kHz) | native (22 kHz)
    MIKO_PBX_TTS_VERIFY_TLS: bool = True
    MIKO_PBX_TTS_TIMEOUT_SECONDS: float = 12.0
    MIKO_PBX_TTS_CONTEXT: str = "voice_announce"  # dialplan context that generates + plays pv(tts_<id>)
    MIKO_PBX_TTS_PREFIX: str = "alarm-tts-"  # Asterisk variable prefix: title, message, house, phrase_id
    MIKO_PBX_TTS_MAX_LEN: int = 400
    # Call confirmation (answer via AMI events) and sequential escalation.
    # The list defines the dial order: main ring, then backup ring, ...; each ring is called one by one,
    # the next ring starts after NOTIFY_CALL_STEP_SECONDS if nobody answered the previous one.
    NOTIFY_CALL_CONFIRM_ENABLED: bool = True
    NOTIFY_CALL_MAX_WAIT_SECONDS: int = 60
    NOTIFY_CALL_STEP_SECONDS: int = 45
    NOTIFY_CALL_ESCALATION: str = "main,backup"

    # Quiet (night) window for NON-critical notifications (warn/skud/energy): they are deferred until the window
    # ends (status quiet_hours, next_attempt_at = window end). Alarm notifications (event_type=alarm) and test
    # sends are never suppressed. The window is evaluated in SHIFT_TIMEZONE. Disabled by default.
    NOTIFY_QUIET_HOURS_ENABLED: bool = False
    NOTIFY_QUIET_START: str = "23:00"
    NOTIFY_QUIET_END: str = "07:00"

    # Repeats for unacknowledged active alarms: the alarm notification fan-out (email + call escalation) is repeated
    # every NOTIFY_ALARM_REPEAT_INTERVAL_SECONDS, at most NOTIFY_ALARM_REPEAT_MAX times, until the alarm is
    # acknowledged, recovered or downgraded.
    NOTIFY_ALARM_REPEAT_ENABLED: bool = True
    NOTIFY_ALARM_REPEAT_INTERVAL_SECONDS: int = 600
    NOTIFY_ALARM_REPEAT_MAX: int = 3

    # OpenSCADA (read-only adapter; disabled without official documentation)
    OPENSCADA_ADAPTER_ENABLED: bool = False
    OPENSCADA_BASE_URL: str = ""
    OPENSCADA_USERNAME: str = ""
    OPENSCADA_PASSWORD: str = ""

    # Background jobs: "celery" (Redis) or "inprocess" (asyncio, for local development/tests)
    JOB_RUNNER: str = "inprocess"
    OUTBOX_POLL_SECONDS: float = 1.0
    SHIFT_TIMEZONE: str = "Asia/Yekaterinburg"

    # Infrastructure (section 13 of README): scheduled PostgreSQL backups to a configured local or UNC directory
    # (e.g. \\xxx.xxx.xxx.xxx\каталог_резервного_копирования) and /health/ready monitoring with outage alerts.
    BACKUP_ENABLED: bool = False
    BACKUP_DIR: str = ""
    BACKUP_INTERVAL_SECONDS: int = 86400
    # Optional daily time "HH:MM" in SHIFT_TIMEZONE; when empty, backups run every BACKUP_INTERVAL_SECONDS.
    BACKUP_SCHEDULE_TIME: str = ""
    BACKUP_KEEP_COUNT: int = 14
    BACKUP_KEEP_DAYS: int = 30
    BACKUP_TIMEOUT_SECONDS: int = 600
    BACKUP_PG_BIN_DIR: str = ""

    # Background /health/ready monitoring: enabled in .env.example and docker-compose.yml, disabled by default in
    # library settings so local inprocess sessions without a running Redis instance do not emit false alerts.
    HEALTH_MONITOR_ENABLED: bool = False
    HEALTH_MONITOR_INTERVAL_SECONDS: int = 30
    HEALTH_MONITOR_FAIL_THRESHOLD: int = 1
    HEALTH_MONITOR_POSTGRES: bool = True
    HEALTH_MONITOR_REDIS: bool = True
    # Direct SMTP fallback recipients used when PostgreSQL itself is down and DB notification rules cannot be read.
    HEALTH_ALERT_FALLBACK_EMAILS: str = ""

    @property
    def jwt_previous_secret_list(self) -> list[str]:
        out: list[str] = []
        for raw in (self.JWT_PREVIOUS_SECRETS or "").split(","):
            val = raw.strip()
            if val and val != self.JWT_SECRET and val not in out:
                out.append(val)
        return out

    @property
    def jwt_verification_secrets(self) -> list[str]:
        out: list[str] = []
        if self.JWT_SECRET:
            out.append(self.JWT_SECRET)
        for val in self.jwt_previous_secret_list:
            if val not in out:
                out.append(val)
        return out

    @property
    def connection_encryption_previous_list(self) -> list[str]:
        out: list[str] = []
        for raw in (self.CONNECTION_ENCRYPTION_PREVIOUS_KEYS or "").split(","):
            val = raw.strip()
            if val and val != self.CONNECTION_ENCRYPTION_KEY and val not in out:
                out.append(val)
        return out

    @property
    def health_fallback_email_list(self) -> list[str]:
        raw = (self.HEALTH_ALERT_FALLBACK_EMAILS or "").replace(",", ";")
        out: list[str] = []
        for item in raw.split(";"):
            val = item.strip()
            if val and "@" in val and val not in out:
                out.append(val)
        return out

    @property
    def cors_origins_list(self) -> list[str]:
        return [x.strip() for x in self.CORS_ORIGINS.split(",") if x.strip()]

    @property
    def trusted_hosts_list(self) -> list[str]:
        return [x.strip() for x in self.TRUSTED_HOSTS.split(",") if x.strip()]

    @property
    def celery_broker(self) -> str:
        return self.CELERY_BROKER_URL or self.REDIS_URL

    @property
    def celery_backend(self) -> str:
        return self.CELERY_RESULT_BACKEND or self.REDIS_URL

    @property
    def simulator_house_list(self) -> list[str]:
        return [x.strip() for x in self.SIMULATOR_HOUSE_CODES.split(",") if x.strip()]

    @property
    def mikopbx_from_number_list(self) -> list[str]:
        return [x.strip() for x in self.MIKO_PBX_FROM_NUMBERS.split(",") if x.strip()]

    @property
    def call_escalation_list(self) -> list[str]:
        items = [x.strip().lower() for x in (self.NOTIFY_CALL_ESCALATION or "").split(",") if x.strip()]
        return items or ["main"]

    @property
    def is_relational_test(self) -> bool:
        return bool(self.TEST_DATABASE_URL)


@lru_cache
def get_settings() -> Settings:
    return Settings()


def reload_settings() -> Settings:
    """Clear the cache so environment changes (used by tests) take effect."""
    get_settings.cache_clear()
    return get_settings()


class _SettingsProxy:
    """Object-level access to current settings for modules that read attributes lazily."""

    def __getattr__(self, item):  # pragma: no cover - trivial proxy
        return getattr(get_settings(), item)


settings = _SettingsProxy()
