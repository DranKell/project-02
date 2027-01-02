# Диспетчерская котельных — backend и подключение панели

Проект состоит из двух совместимых частей:

- **Автономное демо `index.html`** — один самодостаточный HTML-файл без CDN и сборки. Открывается по `file://`, публикуется на GitHub Pages: <https://drankell.github.io/project-02/> и остаётся демо для заказчика. Вне адреса `/dashboard` по `http://`/`https://` (в том числе на GitHub Pages) работает прежний демонстрационный режим с демо-переключателем роли.
- **Собственная HTML проекта (`/dashboard`)** — `backend/app/web/templates/dashboard.html`, отдельный файл, который **генерируется из демо `index.html`** скриптом `backend/scripts/build_dashboard.py` (`python backend/scripts/build_dashboard.py`, проверка `--check` выполняется тестом). Он повторяет внешний вид, структуру экранов и сценарии демо, но это собственный файл проекта: `GET /dashboard` отдаёт его, а `index.html` в корне не трогается и на GitHub Pages остаётся демо.
- **Серверный режим** — FastAPI-backend (`backend/`) с PostgreSQL, Alembic, админ-панелью, REST API `/api/v1`, WebSocket, фоновыми задачами и интеграциями. Открывая `/dashboard`, страница того же дизайна автоматически подключается к API, использует настоящую авторизацию и показывает данные из PostgreSQL.

После правок демо `index.html` пересоберите серверную HTML: `python backend/scripts/build_dashboard.py` (иначе тест `test_dashboard_html_is_generated_from_demo_index` сообщит об устаревшем `dashboard.html`).

Демо-роль в серверном режиме не подменяет авторизацию: выбор роли, кнопки демо-имитации, пауза и переключение ГТУ отключены, а действия идут через API с проверкой прав и доступных пользователю котельных.

Для запуска всего проекта на Windows одним файлом добавлены `start.bat` (локальный запуск с PostgreSQL или `start.bat --docker` через Docker Compose) и `stop.bat` — см. раздел 3.4. Обзвон специалистов при аварии через АТС MikoPBX (Asterisk AMI/AJAM `Originate`, по умолчанию выключен) и голосовая фраза из алерта через TTS-модуль MikoPBX «Студия фраз» (Piper) описаны в разделе 16.

## 1. Архитектура

```text
Браузер
  ├─ /login            → вход пользователя панели (realm user)
  ├─ /dashboard        → собственная HTML проекта (templates/dashboard.html, генерируется из index.html) в серверном режиме (REST + WebSocket)
  ├─ /admin/login      → вход администратора (realm admin)
  └─ /admin            → админ-панель (Jinja2 + vanilla JS)

FastAPI (backend/app)
  ├─ /api/v1/auth/admin/*, /api/v1/auth/user/*  → раздельные входы, refresh-cookie, access JWT в памяти
  ├─ /api/v1/houses, /alarms, /skud, /energy, /reports, /shifts, /telemetry, /cameras, /notification-rules, /notification-deliveries, /integration-sources
  ├─ /api/v1/admin/*   → пользователи (включая SPECIALIST — специалистов оповещения), котельные, подключения, люди/карты, аудит
  ├─ /api/v1/integrations/{source_code}/* → приём телеметрии и событий СКУД по ключу источника
  ├─ /api/v1/ws?ticket=…                 → WebSocket по одноразовому тикету
  └─ /api/v1/…         → единый конверт ошибок {error:{code,message,details,request_id}}

PostgreSQL 16+ (в Docker Compose) / 19 (локальная проверка)
  ├─ SQLAlchemy 2 async + asyncpg, Alembic (0001_initial → 0009_source_monitoring)
  ├─ transactional outbox → WebSocket-события и уведомления
  └─ журнал аудита append-only (триггер в PostgreSQL)

Redis 7
  ├─ Celery broker/result backend и pub/sub WebSocket для нескольких API-процессов
  └─ одноразовые WS-тикеты при JOB_RUNNER=celery

Фоновые задачи
  ├─ JOB_RUNNER=celery: worker + beat (outbox, автозакрытие замков, агрегаты, retention)
  └─ JOB_RUNNER=inprocess: планировщик внутри процесса API (разработка/тесты)

Интеграции
  ├─ симулятор телеметрии/СКУД (scripts.simulate, помечается simulated)
  ├─ HTTP ingestion API для реальных источников (телеметрия, события и состояния СКУД, камеры)
  ├─ адаптеры OpenSCADA, PERCo, MediaMTX/go2rtc, SMTP, MAX (по умолчанию выключены/ограничены)
  └─ обзвон специалистов при аварии через MikoPBX (AMI/AJAM Originate, MIKO_PBX_*, по умолчанию выключен)
```

Основные каталоги:

```text
index.html                         автономное демо (GitHub Pages, для заказчика) — не меняется под сервер
backend/app/web/templates/dashboard.html  собственная HTML проекта для /dashboard (генерируется из index.html)
backend/scripts/build_dashboard.py генератор dashboard.html из index.html (--check для тестов)
start.bat, stop.bat                запуск/остановка всего проекта на Windows (локально или --docker)
docker-compose.yml                 postgres, redis, api, worker, beat, simulator
backend/
  .env.example                     шаблон переменных окружения
  Dockerfile, pyproject.toml       образ Python 3.12 и зависимости
  alembic/versions/0001_initial.py начальная схема БД
  alembic/versions/0002_specialists_and_call_rule.py  телефон/флаг обзвона специалистов, last_message доставки, правило call
  scripts/bootstrap_local.py       помощник start.bat: .env, проверка/создание БД
  app/main.py                      сборка FastAPI, middleware, health
  app/api/v1/                      REST API, auth, интеграции, WebSocket
  app/api/v1/admin/                админ-API: пользователи, котельные, прочее
  app/core/                        конфигурация, безопасность, права, ошибки
  app/models/                      SQLAlchemy-модели
  app/schemas/                     Pydantic-схемы запросов/ответов
  app/services/                    бизнес-логика: телеметрия, аварии, СКУД, отчёты
  app/integrations/                адаптеры и симуляторы
  app/workers/                     Celery-задачи, in-process планировщик, outbox
  app/websocket/hub.py             WS-подключения, тикеты, публикация событий
  app/web/                         страницы входа, админка, статика
  scripts/                         seed_admin.py, seed_demo.py, simulate.py
  tests/                           unit, security, integration (PostgreSQL), live acceptance
  tests/conftest.py                настройка тестовой БД и окружения
```

## 2. Требования и переменные окружения

### 2.1. Требования

- Python 3.12+ (для локального запуска и тестов).
- PostgreSQL 16+; в `docker-compose.yml` используется `postgres:16-alpine`. В ходе разработки миграции и тесты проверены на локальном PostgreSQL 19.
- Redis 7+ — для Celery, публикации WS-событий между процессами и проверки `/health/ready`. Для одиночного локального процесса с `JOB_RUNNER=inprocess` API работает и без Redis, но `/health/ready` вернёт `503 degraded`.
- Docker Engine и Docker Compose v2 — для запуска через `docker-compose.yml` (в среде разработки Docker Compose не был установлен; см. раздел 14).
- Современный браузер (Chrome/Edge/Firefox) для панели и автономного демо.

### 2.2. Файл окружения

```bash
cp backend/.env.example backend/.env
```

Заполните все значения `CHANGE_ME`. Секреты не коммитятся: `backend/.env` исключён в `.gitignore`.

```bash
# JWT_SECRET (не короче 32 символов)
python -c "import secrets; print(secrets.token_hex(48))"
# CONNECTION_ENCRYPTION_KEY (base64 от 32 случайных байт)
python -c "import os,base64; print(base64.b64encode(os.urandom(32)).decode())"
```

### 2.3. Переменные окружения

Полный шаблон с комментариями — `backend/.env.example`. Основные переменные:

**Общие и HTTP**

| Переменная | По умолчанию | Назначение |
|---|---|---|
| `APP_NAME` | `Диспетчерская котельных — backend` | название приложения в OpenAPI |
| `ENV` | `development` | окружение (`development`/`production`) |
| `DEMO_MODE` | `false` | разрешает `scripts.seed_demo`; в production `false` |
| `API_PREFIX` | `/api/v1` | префикс REST API |
| `DASHBOARD_INDEX_HTML` | пусто | переопределение пути к HTML для `/dashboard`; если пусто, отдаётся собственный шаблон `backend/app/web/templates/dashboard.html` (сгенерирован из демо `index.html` скриптом `backend/scripts/build_dashboard.py`), затем `/app/frontend/index.html` в Docker-образе |
| `PUBLIC_BASE_URL` | `http://localhost:8000` | публичный адрес для проверки Origin |
| `CORS_ORIGINS` | `http://localhost:8000,http://127.0.0.1:8000` | разрешённые Origin через запятую |
| `TRUSTED_HOSTS` | `localhost,127.0.0.1,api,testserver` | доверенные Host-заголовки |
| `MAX_BODY_BYTES` | `2097152` | максимальный размер тела запроса |
| `MAX_TELEMETRY_BATCH` | `5000` | максимум отсчётов в пакете телеметрии |
| `MAX_SKUD_BATCH` | `1000` | максимум событий/состояний СКУД в пакете |
| `MAX_EXPORT_ROWS` | `200000` | максимум строк в CSV-экспорте |

**PostgreSQL, Redis, очередь**

| Переменная | По умолчанию | Назначение |
|---|---|---|
| `DATABASE_URL` | `postgresql+asyncpg://postgres:postgres@localhost:5432/boiler` | строка подключения SQLAlchemy asyncpg |
| `REDIS_URL` | `redis://localhost:6379/0` | Redis для pub/sub, тикетов, health |
| `POSTGRES_PASSWORD` | — | пароль пользователя `boiler` в `docker-compose.yml` (только локальная разработка) |
| `CELERY_BROKER_URL` | пусто → `REDIS_URL` | брокер Celery |
| `CELERY_RESULT_BACKEND` | пусто → `REDIS_URL` | backend результатов Celery |
| `TEST_DATABASE_URL` | пусто | отдельная тестовая БД PostgreSQL; в `conftest.py` переопределяет `DATABASE_URL` |

**Безопасность и сессии**

| Переменная | По умолчанию | Назначение |
|---|---|---|
| `JWT_SECRET` | пусто | обязательный секрет подписи access JWT и playback-токенов камер |
| `JWT_PREVIOUS_SECRETS` | пусто | предыдущие JWT-секреты через запятую для плавной ротации без обрыва активных токенов (новые токены подписываются только `JWT_SECRET`) |
| `JWT_ALGORITHM` | `HS256` | алгоритм JWT |
| `ACCESS_TOKEN_TTL_SECONDS` | `600` | время жизни access-токена |
| `REFRESH_TOKEN_TTL_SECONDS` | `43200` | время жизни refresh-сессии (12 ч) |
| `WS_TICKET_TTL_SECONDS` | `30` | TTL одноразового WS-тикета |
| `COOKIE_SECURE` | `true` (в `.env.example` `false`) | `Secure` у refresh-cookie; для HTTPS — `true`, для локального http — `false` |
| `REFRESH_COOKIE_ADMIN` / `REFRESH_COOKIE_USER` | `bh_admin_refresh` / `bh_user_refresh` | имена HttpOnly refresh-cookie |
| `REFRESH_PATH_ADMIN` / `REFRESH_PATH_USER` | `/api/v1/auth/admin` / `/api/v1/auth/user` | пути действия cookie |
| `LOGIN_RATE_LIMIT`, `LOGIN_RATE_WINDOW_SECONDS` | `10`, `60` | лимит попыток входа с IP |
| `REFRESH_RATE_LIMIT`, `REFRESH_RATE_WINDOW_SECONDS` | `60`, `60` | лимит обновлений токена |
| `ARGON2_TIME_COST`, `ARGON2_MEMORY_COST`, `ARGON2_PARALLELISM` | `2`, `65536`, `2` | параметры Argon2id |
| `CONNECTION_ENCRYPTION_KEY` | пусто | обязательный base64-ключ AES-GCM для секретов подключений (камеры, СКУД) |
| `CONNECTION_ENCRYPTION_PREVIOUS_KEYS` | пусто | предыдущие ключи AES-GCM через запятую на время ротации и перешифровки (`scripts.rotate_keys` / `/api/v1/admin/infrastructure/rotate-connection-keys`) |

**Телеметрия, аварии, симулятор**

| Переменная | По умолчанию | Назначение |
|---|---|---|
| `TELEMETRY_CONNECTION_TIMEOUT_SECONDS` | `120` | через сколько секунд без данных объект считается offline |
| `SOURCE_MONITORING_ENABLED` | `true` | мониторинг источников телеметрии (ПЛК): тревога «Нет данных с ПЛК», если активный источник со scope `telemetry:write` не передаёт принятые данные дольше порога |
| `SOURCE_NO_DATA_TIMEOUT_SECONDS` | `300` | порог «нет данных с ПЛК» по умолчанию, секунд (для конкретного источника можно задать `no_data_timeout_seconds`, 1–86400) |
| `TELEMETRY_ARCHIVE_DAYS` | `90` | глубина хранения сырой телеметрии |
| `AGGREGATE_INTERVAL_MINUTES` | `10` | шаг агрегатов телеметрии |
| `AGGREGATE_RETENTION_DAYS` | `180` | хранение агрегатов |
| `ALARM_SNAPSHOT_ENABLED` | `true` | снимок камеры при аварии |
| `SIMULATOR_ENABLED` | `false` | встроенный цикл симулятора в API (`inprocess`) / сервис `simulator` в Compose |
| `SIMULATOR_INTERVAL_SECONDS` | `2.0` | интервал тиков симулятора |
| `SIMULATOR_HOUSE_CODES` | пусто | ограничить симулятор кодами объектов через запятую |

**Камеры**

| Переменная | По умолчанию | Назначение |
|---|---|---|
| `CAMERA_ADAPTER` | `media_mtx` | `media_mtx` / `go2rtc` / `none` |
| `CAMERA_GATEWAY_URL` | пусто | адрес видеошлюза; без него реальные камеры не опрашиваются |
| `CAMERA_CONNECTION_TIMEOUT_SECONDS` | `3.0` | таймаут видеошлюза |
| `CAMERA_PLAYBACK_TOKEN_TTL_SECONDS` | `60` | TTL токена воспроизведения |
| `CAMERA_HEALTHCHECK_INTERVAL_SECONDS` | `30` | интервал healthcheck камер |
| `SNAPSHOT_STORAGE` | `local` | `local` или S3-совместимое хранилище |
| `SNAPSHOT_LOCAL_DIR` | `./var/snapshots` | локальный каталог снимков (в Compose — volume) |
| `S3_ENDPOINT_URL`, `S3_BUCKET`, `S3_ACCESS_KEY`, `S3_SECRET_KEY`, `S3_REGION` | пусто / `us-east-1` | параметры S3-хранилища снимков |

**СКУД**

| Переменная | По умолчанию | Назначение |
|---|---|---|
| `SKUD_ADAPTER` | `simulator` | `simulator` / `perco` / `none` |
| `SKUD_REAL_COMMANDS_ENABLED` | `false` | разрешение реальных команд дверей; по умолчанию выключено |
| `DOOR_OPEN_REQUIRE_ON_DUTY` | `true` | удалённое открытие только сотруднику на смене/дежурстве по графику (для сотрудников с признаком «ведётся график» или с записями в графике); `false` — отключить проверку |
| `DOOR_OPEN_QUIET_HOURS_ENABLED` | `true` в `.env.example` (в настройках по умолчанию `false`) | тихое окно удалённого открытия: нужны `confirm_quiet_hours=true` и подробная причина |
| `DOOR_OPEN_QUIET_START` / `DOOR_OPEN_QUIET_END` | `23:00` / `07:00` | границы тихого окна в `SHIFT_TIMEZONE` (через полночь) |
| `DOOR_OPEN_QUIET_MIN_REASON_LENGTH` | `15` | минимальная длина причины открытия в тихое окно |
| `DOOR_OPEN_RATE_LIMIT_COUNT` | `5` | лимит удалённых открытий на сотрудника за окно (`0` — без лимита; в настройках по умолчанию `0`) |
| `DOOR_OPEN_RATE_LIMIT_WINDOW_SECONDS` | `600` | скользящее окно лимита, секунд |
| `SKUD_COMMAND_TIMEOUT_SECONDS` | `8.0` | ожидание подтверждения контроллера |
| `SKUD_PERCO_BASE_URL` | пусто | базовый URL адаптера PERCo (при наличии документированного API) |
| `SKUD_WEBHOOK_SECRET` | пусто | секрет webhook-контроллера |

**Уведомления и OpenSCADA**

| Переменная | По умолчанию | Назначение |
|---|---|---|
| `EMAIL_ADAPTER` | `smtp` | e-mail-канал |
| `SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME`, `SMTP_PASSWORD`, `SMTP_FROM`, `SMTP_USE_TLS` | пусто / `587` / `noreply@example.local` / `true` | параметры SMTP; при пустом `SMTP_HOST` отправка недоступна |
| `MAX_ADAPTER` | `disabled` | `disabled` / `api`; API MAX не выдумывается |
| `MAX_API_BASE_URL`, `MAX_API_TOKEN` | пусто | параметры MAX (при наличии официального API) |
| `NOTIFY_MAX_ATTEMPTS`, `NOTIFY_RETRY_BASE_SECONDS` | `4`, `30` | повторы доставки уведомлений |
| `MIKO_PBX_ENABLED` | `false` | включение реального обзвона специалистов при аварии через MikoPBX (AMI/AJAM `Originate`); по умолчанию выключен |
| `MIKO_PBX_TRANSPORT` | `ajam` | транспорт: `ajam` (HTTP/HTTPS `rawman`) или `ami` (TCP) |
| `MIKO_PBX_SCHEME`, `MIKO_PBX_HOST`, `MIKO_PBX_PORT`, `MIKO_PBX_VERIFY_TLS` | `http`, пусто, `0`, `true` | адрес AMI/AJAM MikoPBX; `0` — порт по умолчанию (AJAM 8088/8089, AMI 5038) |
| `MIKO_PBX_USERNAME`, `MIKO_PBX_PASSWORD` | пусто | логин/пароль пользователя AMI MikoPBX («Система → Доступ к AMI», права `write=originate`, сетевой фильтр на IP backend) |
| `MIKO_PBX_FROM_NUMBERS` | `201` | один из указанных номеров АТС, от имени которого звонит backend (через запятую; выбирается детерминированно по получателю) |
| `MIKO_PBX_ORIGINATE_MODE`, `MIKO_PBX_ORIGINATE_CONTEXT`, `MIKO_PBX_DIAL_PREFIX`, `MIKO_PBX_ANSWER_CONTEXT`, `MIKO_PBX_ANSWER_EXTEN` | `external`, `callback-originate`, пусто, `internal`, `hangup` | схема `Originate`: `external` — прямой вызов `Local/<dial_prefix><номер>@<context>/n` с переходом в `[outgoing]` (см. раздел 16); `internal` — документированная схема MikoPBX `Local/<номер АТС>@internal-originate` → `all_peers` |
| `MIKO_PBX_TIMEOUT_SECONDS`, `MIKO_PBX_RING_TIMEOUT_SECONDS` | `8.0`, `30` | таймаут ответа AMI/AJAM и время дозвона (передаётся как `Timeout` в мс) |
| `MIKO_PBX_TTS_ENABLED` | `false` | включить голосовую фразу из алерта (TTS): синтез через модуль MikoPBX «Студия фраз» (ModulePhraseStudio, Piper) и проигрывание после ответа абонента |
| `MIKO_PBX_TTS_API_URL` | пусто | базовый URL REST API модуля; пусто → `<MIKO_PBX_SCHEME>://<MIKO_PBX_HOST>/pbxcore/api/v3/module-phrase-studio` |
| `MIKO_PBX_TTS_TOKEN` | пусто | Bearer-токен модуля Phrase Studio; пусто → `MIKO_PBX_PASSWORD` (для AJAM; при AMI только localhost) |
| `MIKO_PBX_TTS_VOICE_ID`, `MIKO_PBX_TTS_SAMPLE_RATE` | `ru_RU-irina-medium`, `telephony` | голос Piper и частота синтеза (`telephony` = 8 кГц, `native` = 22 кГц) |
| `MIKO_PBX_TTS_VERIFY_TLS`, `MIKO_PBX_TTS_TIMEOUT_SECONDS` | `true`, `12.0` | проверка TLS и таймаут запроса синтеза |
| `MIKO_PBX_TTS_CONTEXT`, `MIKO_PBX_TTS_PREFIX` | `voice_announce`, `alarm-tts-` | контекст dialplan MikoPBX, который проигрывает фразу после ответа, и префикс переменных канала (`alarm-tts-phrase_id`) |
| `MIKO_PBX_TTS_MAX_LEN` | `400` | максимальная длина произносимой фразы (символов) |
| `NOTIFY_CALL_CONFIRM_ENABLED` | `true` | подтверждение ответа абонента по AMI-событиям (`OriginateResponse`/`Hangup`/`answer`); действует вместе с `MIKO_PBX_ENABLED=true` |
| `NOTIFY_CALL_ESCALATION` | `main,backup` | круги эскалации обзвона через запятую — значения `call_level` специалистов; в первом круге первыми идут дежурные/сменные из графика |
| `NOTIFY_CALL_STEP_SECONDS` | `45` | ожидание ответа на один номер: по истечении звонок получает `no_answer`, набирается следующий номер/круг |
| `NOTIFY_CALL_MAX_WAIT_SECONDS` | `60` | максимальное время ожидания зависшего вызова (`queued`) до принудительного закрытия как `no_answer` |
| `NOTIFY_ALARM_REPEAT_ENABLED` | `true` | повторы уведомлений (e-mail + обзвон) по активной неподтверждённой аварии уровня `alarm`; прекращаются при квитировании, восстановлении, понижении до `warn` или исчерпании лимита |
| `NOTIFY_ALARM_REPEAT_INTERVAL_SECONDS` | `600` | интервал между повторами по необработанной аварии, секунд |
| `NOTIFY_ALARM_REPEAT_MAX` | `3` | максимальное число повторов по одной аварии (`0` — повторы выключены) |
| `NOTIFY_QUIET_HOURS_ENABLED` | `false` | тихое (ночное) окно: некритичные уведомления (`warn`, `skud`, `energy`) откладываются до конца окна; аварии (`alarm`), тревоги источников «нет данных с ПЛК» (`source`), тревоги инфраструктуры (`health`) и тестовые отправки доставляются всегда |
| `NOTIFY_QUIET_START`, `NOTIFY_QUIET_END` | `23:00`, `07:00` | границы тихого окна `HH:MM` в часовом поясе `SHIFT_TIMEZONE`; окно может переходить через полночь |
| `OPENSCADA_ADAPTER_ENABLED` | `false` | включение read-only адаптера OpenSCADA |
| `OPENSCADA_BASE_URL`, `OPENSCADA_USERNAME`, `OPENSCADA_PASSWORD` | пусто | параметры OpenSCADA |

**Фоновые задачи и seed**

| Переменная | По умолчанию | Назначение |
|---|---|---|
| `JOB_RUNNER` | `inprocess` (в `.env.example` — `inprocess`; в `docker-compose.yml` для API/worker/beat переопределён на `celery`) | `celery` или `inprocess` |
| `OUTBOX_POLL_SECONDS` | `1.0` | период публикации outbox |
| `SHIFT_TIMEZONE` | `Asia/Yekaterinburg` | часовой пояс графика смен и дежурств: наивные даты API/админки считаются местными в этом поясе, в БД хранятся UTC |
| `BACKUP_ENABLED` | `false` | автоматическое резервное копирование PostgreSQL (`pg_dump -Fc` + `.sha256`) по расписанию |
| `BACKUP_DIR` | пусто (в `.env.example` `\\xxx.xxx.xxx.xxx\каталог_резервного_копирования`) | целевой каталог резервного копирования: локальный путь, том контейнера или сетевой UNC-каталог SMB (`\\xxx.xxx.xxx.xxx\каталог_резервного_копирования`) |
| `BACKUP_INTERVAL_SECONDS` | `86400` | период между плановыми резервными копиями в секундах (когда `BACKUP_SCHEDULE_TIME` не задан) |
| `BACKUP_SCHEDULE_TIME` | пусто (в `.env.example` `03:00`) | ежедневное время запуска `ЧЧ:ММ` в часовом поясе `SHIFT_TIMEZONE` |
| `BACKUP_KEEP_COUNT`, `BACKUP_KEEP_DAYS` | `14`, `30` | ротация старых дампов `boiler_*.dump` по количеству и возрасту (`0` — без ограничения; посторонние файлы в каталоге не затрагиваются) |
| `BACKUP_TIMEOUT_SECONDS`, `BACKUP_PG_BIN_DIR` | `600`, пусто | таймаут `pg_dump`/`pg_restore` и необязательный каталог с утилитами PostgreSQL (если их нет в `PATH`) |
| `HEALTH_MONITOR_ENABLED` | `true` в `.env.example` и `docker-compose.yml` (в библиотечных настройках по умолчанию `false`) | фоновая проверка `/health/ready` с однократной тревогой `health.degraded` при отказе PostgreSQL или Redis и `health.recovered` при восстановлении |
| `HEALTH_MONITOR_INTERVAL_SECONDS`, `HEALTH_MONITOR_FAIL_THRESHOLD` | `30`, `1` (`2` в `.env.example`) | интервал фоновой проверки `/health/ready` и число подряд сбоев до поднятия тревоги |
| `HEALTH_MONITOR_POSTGRES`, `HEALTH_MONITOR_REDIS` | `true`, `true` | контроль готовности PostgreSQL и Redis в фоновом мониторе |
| `HEALTH_ALERT_FALLBACK_EMAILS` | пусто | резервные адреса e-mail для прямой аварийной отправки через SMTP при недоступности самого PostgreSQL |
| `ADMIN_LOGIN`, `ADMIN_PASSWORD`, `ADMIN_FULL_NAME` | пусто / `Администратор` | первый администратор для `scripts.seed_admin` (пароль ≥ 12 символов) |
| `DEMO_USER_PASSWORD` | пусто | пароль демо-пользователей; если пусто, `seed_demo` генерирует и печатает один раз |

## 3. Запуск

### 3.1. Docker Compose (PostgreSQL, Redis, API, worker, beat, симулятор)

```bash
cp backend/.env.example backend/.env
# отредактируйте backend/.env: JWT_SECRET, CONNECTION_ENCRYPTION_KEY, DEMO_MODE и др.

docker compose up -d --build
docker compose exec api alembic upgrade head

# Bootstrap первого администратора (пароль передаётся в окружении, не в файле)
docker compose exec -e ADMIN_LOGIN=admin -e ADMIN_PASSWORD='ЗаменитеНаДлинныйПароль-123' api \
  python -m scripts.seed_admin

# Демо-данные (нужен DEMO_MODE=true; можно передать переменные в exec)
docker compose exec -e DEMO_MODE=true -e DEMO_USER_PASSWORD='DemoPass-12345' api \
  python -m scripts.seed_demo
```

Сервисы `docker-compose.yml`:

- `postgres` — `postgres:16-alpine`, БД `boiler`, пользователь `boiler`, volume `pgdata`; порт 5432 не опубликован наружу (доступен только внутри сети Compose).
- `redis` — `redis:7-alpine` с `appendonly yes`, volume `redisdata`.
- `api` — `uvicorn app.main:app --host 0.0.0.0 --port 8000`, публикует порт `8000`; healthcheck `/health/live`; volume `snapshots`; `JOB_RUNNER=celery`. `/dashboard` отдаётся из собственного шаблона `backend/app/web/templates/dashboard.html` внутри образа (демо `./index.html` в контейнер не монтируется).
- `worker` — `celery -A app.workers.celery_app:celery_app worker --loglevel=INFO --concurrency=2`.
- `beat` — `celery -A app.workers.celery_app:celery_app beat --loglevel=INFO`; расписание: публикация outbox (`OUTBOX_POLL_SECONDS`), автозакрытие замков каждые 2 с, агрегаты каждые 60 с, проверка камер (`CAMERA_HEALTHCHECK_INTERVAL_SECONDS`), мониторинг `/health/ready` (`HEALTH_MONITOR_INTERVAL_SECONDS`), проверка окна резервного копирования каждые 60 с, retention каждый час.
- `simulator` — запускает `python -X utf8 -m scripts.simulate` только если `SIMULATOR_ENABLED=true` в окружении контейнера; иначе спит. После изменения `.env` пересоздайте контейнеры: `docker compose up -d`.

Проверка готовности:

```bash
curl http://localhost:8000/health/live     # {"status":"ok"}
curl http://localhost:8000/health/ready    # проверяет PostgreSQL и Redis; 503 и status=degraded при сбое
```

> Значения `postgres`/`boiler_dev_only` в `docker-compose.yml` предназначены только для локального запуска. Для production измените пароли, включите `COOKIE_SECURE=true`, настройте HTTPS-прокси и не публикуйте инфраструктурные порты.

### 3.2. Локальный запуск без Docker

```bash
cd backend
python -m venv .venv
# Linux/macOS:
source .venv/bin/activate
# Windows PowerShell:
# .venv\Scripts\Activate.ps1

pip install -e .
cp .env.example .env
# укажите DATABASE_URL, REDIS_URL, JWT_SECRET, CONNECTION_ENCRYPTION_KEY;
# для локального http установите COOKIE_SECURE=false

alembic upgrade head
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

Для локального запуска должны быть доступны PostgreSQL и (для полного режима) Redis. При `JOB_RUNNER=inprocess` планировщик outbox/автозакрытия/агрегатов работает внутри процесса API; для одного процесса API допустимо отсутствие Redis, но `/health/ready` будет `degraded`. Для многопроцессного API и production используйте `JOB_RUNNER=celery` и запустите отдельно worker и beat:

```bash
celery -A app.workers.celery_app:celery_app worker --loglevel=INFO --concurrency=2
celery -A app.workers.celery_app:celery_app beat --loglevel=INFO
```

### 3.3. Симулятор

При `SIMULATOR_ENABLED=true` и `JOB_RUNNER=inprocess` цикл симулятора стартует вместе с API. В Compose для этого предназначен сервис `simulator` (флаг `SIMULATOR_ENABLED=true`). Также симулятор можно запускать вручную:

```bash
cd backend
python -X utf8 -m scripts.simulate --ticks 3 --interval 2
python -X utf8 -m scripts.simulate --house KT-001 --scenario KT-001:gas_pressure=warn_high
python -X utf8 -m scripts.simulate --ticks 1 --no-skud
```

Симулятор генерирует телеметрию, события СКУД и помечает их как `simulated`. Сценарий `KT-001:gas_pressure=warn_high` позволяет проверить жизненный цикл предупреждения/аварии; после проверки верните значения/пороги или пересоздайте демо-БД.

### 3.4. Запуск всего проекта одним файлом на Windows (`start.bat`)

В корне репозитория лежат `start.bat` и `stop.bat`. Скрипт запускает **весь проект** (PostgreSQL-проверку, миграции, администратора, демо-данные, API и фоновые задачи) и открывает браузер:

```bat
start.bat                  :: локальный запуск: Python 3.12+, PostgreSQL, миграции, seed, API на http://127.0.0.1:8000
start.bat --demo           :: то же + DEMO_MODE=true и демо-данные (12 котельных, demo.dispatcher и др.)
start.bat --no-open        :: не открывать браузер
start.bat --migrate-only   :: только подготовить .env, применить миграции и создать администратора, без запуска сервера
start.bat --docker         :: весь стек через Docker Compose (postgres, redis, api, worker, beat, simulator)
start.bat --docker --demo  :: Docker Compose + демо-данные
stop.bat                   :: остановить локальный uvicorn на порту 8000
stop.bat --docker          :: остановить контейнеры Docker Compose
```

Что делает локальный `start.bat`:

1. Находит Python 3.12+ (`py -3.12`, `python` или переменная `PYTHON_EXE`) и при необходимости ставит зависимости `pip install -e ".[dev]"`.
2. Готовит `backend\.env` из `backend\.env.example`: генерирует `JWT_SECRET`, `CONNECTION_ENCRYPTION_KEY`, `ADMIN_PASSWORD`, выставляет `COOKIE_SECURE=false` для локального `http://127.0.0.1:8000`, `postgres`-пользователя в `DATABASE_URL` по умолчанию и `JOB_RUNNER=inprocess`. Для существующего `.env` уже заполненные секреты не перезаписываются.
3. Проверяет PostgreSQL из `DATABASE_URL`. Если сервер не отвечает, пытается запустить службу Windows `postgresql-x64-16…19`; если БД из `DATABASE_URL` ещё нет — создаёт её через служебную БД `postgres` (`scripts/bootstrap_local.py ensure-db`). Для нестандартного порта/пользователя/пароля укажите свой `DATABASE_URL` в `backend\.env`.
4. Применяет `alembic upgrade head` (включая `0002_specialists_call` и `0003_camera_health`), создаёт администратора (`scripts.seed_admin`) и при `DEMO_MODE=true` — демо-данные (`scripts.seed_demo`).
5. Запускает `uvicorn app.main:app` на `127.0.0.1:8000` с `JOB_RUNNER=inprocess`: планировщик outbox/уведомлений/обзвона/healthcheck камер и симулятор (при `SIMULATOR_ENABLED=true`; `--demo` выставляет `DEMO_MODE=true` и `SIMULATOR_ENABLED=true`) работают внутри процесса API. Выводит адреса и логин/пароль администратора в консоль (пароль хранится в `backend\.env`, в Git не попадает) и открывает `/admin/login` (и `/dashboard` в демо-режиме).

`start.bat --docker` проверяет `docker compose`, готовит `backend\.env`, поднимает `docker compose up -d --build`, ждёт `/health/live`, выполняет `alembic upgrade head`, `scripts.seed_admin` и (при `DEMO_MODE=true`) `scripts.seed_demo` в контейнере `api`.

> В среде разработки `start.bat --migrate-only` и полный локальный запуск `start.bat --demo --no-open` проверены на Windows с PostgreSQL 19 (порт 55432, `DATABASE_URL` из `backend\.env`): API ответил на `/health/live`, `/openapi.json` содержит 150 операций (актуальная сборка; 123 пути), браузерный smoke — см. раздел 12. Ветка `--docker` проверена только статически: Docker Compose в среде разработки не установлен.

## 4. Миграции базы данных

Миграции:
- `backend/alembic/versions/0001_initial.py` (`revision = "0001_initial"`): аккаунты, сессии, доступ к котельным, аудит (append-only триггер), котельные и оборудование, телеметрия с партиционированием, аварии, камеры, СКУД, энергетика, outbox, уведомления, интеграционные ключи и идемпотентность.
- `backend/alembic/versions/0002_specialists_and_call_rule.py` (`revision = "0002_specialists_call"`): поля `users.phone`, `users.alarm_call_enabled`, `notification_deliveries.last_message` и правило уведомлений `call` («Обзвон специалистов при аварии», канал `miko_pbx`, шаблон по умолчанию).

```bash
# Docker Compose
docker compose exec api alembic upgrade head
docker compose exec api alembic current

# Локально из backend/ с настроенным DATABASE_URL
alembic upgrade head
```

Тесты автоматически пересоздают схему в тестовой БД и применяют миграции Alembic.

## 5. Первый администратор

```bash
# Docker Compose
docker compose exec -e ADMIN_LOGIN=admin -e ADMIN_PASSWORD='ЗаменитеНаДлинныйПароль-123' api \
  python -m scripts.seed_admin

# Локально из backend/
ADMIN_LOGIN=admin ADMIN_PASSWORD='ЗаменитеНаДлинныйПароль-123' ADMIN_FULL_NAME='Администратор' \
  python -X utf8 -m scripts.seed_admin
```

- Обязательные переменные: `ADMIN_LOGIN`, `ADMIN_PASSWORD`; пароль — не менее 12 символов. Встроенного пароля нет.
- `ADMIN_FULL_NAME` необязателен, по умолчанию «Администратор».
- Скрипт идемпотентен: если администратор уже создан, пароль не меняется; отключённый администратор снова активируется. Если логин занят пользователем с другой ролью — ошибка.
- Вход администратора: `http://localhost:8000/admin/login` (realm `admin`, только роль `ADMIN`).

## 6. Демо-режим и ограничения

`seed_demo` выполняется только при `DEMO_MODE=true` и создаёт:

- 12 котельных `KT-001`…`KT-012` (у каждой 2–3 котла, 4 камеры, контроллер СКУД `ACS-01`, 4 точки доступа `KP1`, `KP2`, `BOILER`, `WAREHOUSE`, 9 параметров — 8 технологических и глобальный параметр учёта «Расход газа» `gas_flow`, м³/ч, с демо-базой по объекту);
- ГТУ `GTU-200` на `KT-001` и `GTU-800` на `KT-006`;
- демо-пользователей и их доступ к объектам:

| Логин | Роль | Доступные котельные |
|---|---|---|
| `demo.supervisor` | `SUPERVISOR` | `KT-001`…`KT-006` |
| `demo.dispatcher` | `DISPATCHER` | `KT-001`…`KT-006` |
| `demo.observer` | `OBSERVER` | `KT-001`, `KT-006` |
| `demo.dispatcher.south` | `DISPATCHER` | `KT-007`…`KT-012` |

Пароль задаётся `DEMO_USER_PASSWORD`; если переменная пуста, генерируется случайный `Demo-…` и печатается один раз при создании пользователей. Скрипт идемпотентен: существующие объекты и пользователи пропускаются; при повторном запуске пароль уже существующих пользователей не меняется и не печатается. Также создаются 7 правил уведомлений по умолчанию (`alarm`, `call`, `warn`, `skud`, `energy`, `source`, `health`).

Ограничения демо-режима и серверного стенда:

- `DEMO_MODE=true` разрешает `seed_demo` и учебные сценарии демо-аварий через API (`/api/v1/demo/scenarios…`, раздел 9.9); при `DEMO_MODE=false` сценарии отвечают `403 DEMO_MODE_DISABLED`. Демо-роль в интерфейсе `/dashboard` не заменяет вход — пользователь обязан войти через `/login`, а права и доступные объекты определяются сервером.
- Симулятор телеметрии и СКУД, демо-камеры и снимки помечаются `simulated`; это не данные реального оборудования.
- Реальные адаптеры PERCo, OpenSCADA, MAX, MediaMTX/go2rtc, S3 и SMTP по умолчанию не подключены и не проверялись на реальном оборудовании (подробно в разделе 14).
- Управления котлами и технологическим оборудованием нет; ГТУ в серверном интерфейсе доступна только для просмотра.
- В серверном UI архивы `#/archive` — демонстрационная ретроспектива в браузере (не из API), погода запрашивается браузером у Open-Meteo, CSV/сменный отчёт формируются в браузере; серверные эндпоинты телеметрии/отчётов/экспорта при этом доступны в API (см. раздел 15).
- `POST /api/v1/reports/shift/pdf` возвращает информационный JSON: PDF формируется печатью браузера.

## 7. Адреса OpenAPI, health и веб-страниц

| Адрес | Назначение |
|---|---|
| `GET /docs` | Swagger UI |
| `GET /redoc` | ReDoc |
| `GET /openapi.json` | схема OpenAPI (актуальная сборка: 150 операций, 123 пути) |
| `GET /health/live` | liveness: `200 {"status":"ok"}` |
| `GET /health/ready` | готовность PostgreSQL и Redis; `200` или `503 {"status":"degraded",...}` |
| `GET /` | редирект на `/login` |
| `GET /login` | страница входа пользователя панели (SUPERVISOR/DISPATCHER/OBSERVER) |
| `GET /admin/login` | страница входа администратора (только ADMIN) |
| `GET /admin` | админ-панель (Jinja2 + vanilla JS) |
| `GET /dashboard` | отдаёт **собственный** шаблон `backend/app/web/templates/dashboard.html` (`Cache-Control: no-store`), сгенерированный из демо `index.html` скриптом `backend/scripts/build_dashboard.py`; порядок поиска: `DASHBOARD_INDEX_HTML` (если задан), шаблон, `/app/frontend/index.html` |
| `/static/...` | статика админки (`admin.css`, `admin.js`) |
| `/api/v1/...` | REST API; неизвестный путь API возвращает `404` в едином конверте ошибок |

Формат ошибок:

```json
{
  "error": {
    "code": "VALIDATION_ERROR",
    "message": "Ошибка валидации запроса",
    "details": [],
    "request_id": "..."
  }
}
```

Даты и время в API — UTC в ISO 8601; ответы содержат заголовок `X-Request-ID`.

### 7.1. HTTP-заголовки безопасности

Middleware `RequestContextMiddleware` добавляет к каждому HTTP-ответу (API, `/docs`, `/admin`, `/dashboard`, `/static`):

- `X-Content-Type-Options: nosniff`
- `X-Frame-Options: DENY`
- `Referrer-Policy: strict-origin-when-cross-origin`
- `Content-Security-Policy: default-src 'self'; img-src 'self' data: blob:; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; connect-src 'self' ws: wss:; frame-ancestors 'none'; base-uri 'self'; form-action 'self'`
- `Permissions-Policy: camera=(), microphone=(), geolocation=()`
- `Cross-Origin-Opener-Policy: same-origin`
- `Strict-Transport-Security: max-age=31536000; includeSubDomains` — только для HTTPS-запросов (`https` напрямую или `X-Forwarded-Proto: https` от доверенного reverse proxy), чтобы локальный `http://127.0.0.1` не закреплялся в браузере. Длительность настраивается `HSTS_MAX_AGE_SECONDS` (по умолчанию 31536000).

### 7.2. HTTPS за reverse proxy и mTLS (опция развёртывания)

Backend сам TLS не завершает — HTTPS и сертификаты обеспечивает reverse proxy (nginx, Traefik, Caddy) перед `api:8000`:

1. Прокси работает на 443 с валидным сертификатом, пересылает `Host`, `X-Forwarded-For`, `X-Forwarded-Proto: https`, а в `TRUSTED_HOSTS` и `CORS_ORIGINS` указывается реальный домен (и `COOKIE_SECURE=true` в `backend/.env`).
2. Дополнительно к заголовкам backend прокси может выставлять свои `Strict-Transport-Security`, `X-Content-Type-Options`, `X-Frame-Options` (дубли не мешают — backend добавляет заголовок, только если его ещё нет).
3. **mTLS** — новое требование/опция развёртывания: для mTLS клиентская проверка включается на reverse proxy (например, nginx `ssl_verify_client on; ssl_client_certificate ...; ssl_verify_depth 2;` или Traefik `clientAuth`), backend при этом не требует клиентский сертификат и продолжает принимать запросы только от прокси внутри сети. Для «трёх контуров»/интеграционного обмена mTLS рекомендуется включать с обеих сторон: клиентские сертификаты для источников телеметрии/СКУД и для доступа персонала. В репозитории mTLS по умолчанию не настроен (как и HTTPS) — это конфигурация развёртывания, а не код приложения; наличие/поведение прокси в тестах не проверялось (раздел 14.2).

### 7.3. Фоновые проверки камер (healthcheck)

`run_background_once` и Celery-задача `app.workers.tasks.camera_healthcheck` (расписание `camera-healthcheck` с интервалом `CAMERA_HEALTHCHECK_INTERVAL_SECONDS`, по умолчанию 30 с) проверяют камеры, у которых наступило `next_health_check_at`:

- проверка адаптера ограничена таймаутом `CAMERA_CONNECTION_TIMEOUT_SECONDS`;
- отказ или таймаут увеличивает `health_failures` и откладывает следующую попытку экспоненциально: `интервал × 2^(failures−1)`, но не более `интервал × 32`;
- успех сбрасывает счётчик и возвращает базовый интервал;
- изменение состояния (`camera.state`) пишется в аудит (`camera.healthcheck`) и событие `camera.status_changed`;
- поля `health_failures`, `last_health_check_at`, `next_health_check_at` добавлены миграцией `0003_camera_health` (`down_revision=0002_specialists_call`).

Ручные проверки соединения в админ-панели (`POST /api/v1/admin/cameras/{id}/test-connection` и `POST /api/v1/admin/access-controllers/{id}/test-connection`) выполняются фоновой задачей с таймаутом: ответ `202 Accepted` с `task_id` и `pending: true`, результат — `GET .../test-connection/status?task_id=...` либо в самом объекте (`state`/`connection_state`, `last_check_error`/`last_error`). Результат проверки пишется в аудит (`camera.test_connection` / `access_controller.test_connection`).

## 8. Аутентификация, роли и вход

Два независимых realm:

- **admin** — только роль `ADMIN`; эндпоинты `/api/v1/auth/admin/*`; refresh-cookie `bh_admin_refresh` с `HttpOnly`, `SameSite=Strict`, `Path=/api/v1/auth/admin`.
- **user** — роли `SUPERVISOR`, `DISPATCHER`, `OBSERVER`; эндпоинты `/api/v1/auth/user/*`; refresh-cookie `bh_user_refresh` с `HttpOnly`, `SameSite=Strict`, `Path=/api/v1/auth/user`.

Access-токен — JWT Bearer, хранится фронтендом только в памяти (не в `localStorage`/`sessionStorage`). Refresh-токен ротируется при каждом `/refresh`; повторное использование старого refresh-токена отзывает всю семейство сессий. При входе не из своего realm (например, ADMIN через `/auth/user/login`) возвращается `401` без раскрытия причины.

### 8.1. Вход администратора

```bash
curl -i -c admin.cookies -H "Content-Type: application/json" \
  -d '{"login":"admin","password":"ЗаменитеНаДлинныйПароль-123"}' \
  http://localhost:8000/api/v1/auth/admin/login
```

Ответ `200` (поля токена и пользователя):

```json
{
  "access_token": "<JWT>",
  "token_type": "bearer",
  "expires_in": 600,
  "user": {
    "id": "<uuid>",
    "login": "admin",
    "full_name": "Администратор",
    "role": "ADMIN",
    "realm": "admin",
    "permissions": ["manage_connections", "manage_houses", "manage_notification_rules", "manage_users", "view_security_audit"],
    "is_active": true,
    "house_ids": []
  }
}
```

Повторное получение access-токена (использует cookie, тело не нужно):

```bash
curl -s -b admin.cookies -c admin.cookies -X POST \
  http://localhost:8000/api/v1/auth/admin/refresh
```

Выход и отзыв сессии:

```bash
curl -s -b admin.cookies -c admin.cookies -X POST \
  http://localhost:8000/api/v1/auth/admin/logout
```

Админ-API вызывается с заголовком `Authorization: Bearer <ADMIN_ACCESS_TOKEN>`. Также доступны `GET /api/v1/auth/admin/me` и `POST /api/v1/auth/admin/change-password` (`{"current_password":"...","new_password":"..."}` — отзывает все сессии).

### 8.2. Вход пользователя панели

```bash
curl -i -c user.cookies -H "Content-Type: application/json" \
  -d '{"login":"demo.dispatcher","password":"DemoPass-12345"}' \
  http://localhost:8000/api/v1/auth/user/login

# Обновление access-токена по HttpOnly cookie
curl -s -b user.cookies -c user.cookies -X POST \
  http://localhost:8000/api/v1/auth/user/refresh

# Текущий пользователь
curl -s -H "Authorization: Bearer $USER_TOKEN" \
  http://localhost:8000/api/v1/auth/user/me

# Выход
curl -s -b user.cookies -c user.cookies -X POST \
  http://localhost:8000/api/v1/auth/user/logout
```

В ответе `/auth/user/me` и `/login` поле `house_ids` содержит UUID доступных котельных; `permissions` — список разрешений роли.

### 8.3. Матрица прав

| Роль | Просмотр объектов | Квитирование аварий | Заметки смены | Удалённое открытие/закрытие дверей | Правила уведомлений | Админ-API |
|---|---|---|---|---|---|---|
| `OBSERVER` | да | нет | нет | нет | нет | нет |
| `DISPATCHER` | да | да | да | да | только просмотр | нет |
| `SUPERVISOR` | да | да | да | да | да | нет |
| `ADMIN` | только админ-API | — | — | — | через админ-API | да |
| `SPECIALIST` | нет | нет | нет | нет | нет | нет |

`SPECIALIST` — специалист оповещения (слесарь, электрик, главный инженер и т.п.): заводится в списке пользователей (`POST /api/v1/admin/users`), может не входить в панель и не участвовать в мониторинге. Вход в realm `user`/`admin` для него невозможен (роль не входит ни в один realm), доступ к котельным не назначается (`PUT .../house-access` возвращает `422`), пароль необязателен. У специалиста есть телефон `phone` и флаг `alarm_call_enabled`; при аварии backend обзванивает только активных `SPECIALIST` с `alarm_call_enabled=true` и заполненным телефоном (раздел 16). Остальные роли при желании тоже могут иметь телефон и флаг, но в обзвоне не участвуют.

Любое действие с котельной проверяет, что объект назначен пользователю в `user_house_access`; чужая котельная даёт `403`, неавторизованный запрос — `401`.

## 9. Админ-API: пользователи, доступ к объектам, полное создание котельной

Примеры ниже используют `$ADMIN_TOKEN` из входа администратора.

### 9.1. Список котельных и создание пользователей

```bash
curl -s -H "Authorization: Bearer $ADMIN_TOKEN" \
  "http://localhost:8000/api/v1/admin/boiler-houses?page=1&page_size=50"

# Создать диспетчера (пароль от 8 символов)
curl -s -X POST -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -d '{"login":"dispatcher.kt13","password":"ChangeMe-12345","full_name":"Диспетчер новой котельной","role":"DISPATCHER"}' \
  http://localhost:8000/api/v1/admin/users

# Назначить пользователю котельные (замените USER_ID и HOUSE_IDS)
curl -s -X PUT -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -d '{"house_ids":["<HOUSE_UUID_1>","<HOUSE_UUID_2>"]}' \
  http://localhost:8000/api/v1/admin/users/<USER_ID>/house-access
```

Дополнительно: `GET/PATCH /api/v1/admin/users/{id}`, `POST /api/v1/admin/users/{id}/deactivate`, `POST /api/v1/admin/users/{id}/reset-password`, `GET /api/v1/admin/users/{id}/house-access`. Роли при создании: `ADMIN`, `SUPERVISOR`, `DISPATCHER`, `OBSERVER`, `SPECIALIST`.

**«Мои объекты» и массовое назначение пользователей (п.9).** Список пользователей фильтруется по котельной: `GET /api/v1/admin/users?house_id=<HOUSE_UUID>` вернёт только пользователей, назначенных на этот объект (можно комбинировать с `q`, `role`, `is_active`; неизвестный UUID объекта даёт пустой список, некорректный UUID — `422`).

```bash
# Пользователи, у которых в «Моих объектах» есть котельная
curl -s -H "Authorization: Bearer $ADMIN_TOKEN" \
  "http://localhost:8000/api/v1/admin/users?house_id=<HOUSE_UUID>&page_size=200"

# Массовое назначение: mode = add | remove | replace
curl -s -X POST -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -d '{"user_ids":["<USER_UUID_1>","<USER_UUID_2>"],"house_ids":["<HOUSE_UUID_1>","<HOUSE_UUID_2>"],"mode":"add"}' \
  http://localhost:8000/api/v1/admin/users/bulk-house-access
```

Правила `POST /api/v1/admin/users/bulk-house-access` (`HouseAccessBulkRequest`: `user_ids` 1–500, `house_ids` до 500, `mode` по умолчанию `add`; повторы id схлопываются): `add` добавляет объекты к существующим, `remove` снимает только перечисленные, `replace` заменяет весь список (пустой `house_ids` в режиме `replace` очищает доступ — в UI требуется подтверждение). Пользователи `ADMIN` и `SPECIALIST` не получают доступ к котельным: они не изменяются и возвращаются в `skipped` с `reason="role_has_no_house_access"`. Неизвестный или удалённый (`is_deleted=true`) объект отклоняется с `422` **до** любых изменений, неизвестный пользователь — `404` (атомарность: при ошибке не меняется никто). Изменения выполняются одной транзакцией; на каждого изменённого пользователя пишется аудит `user.house_access.update` (`after.source="bulk"`, `before/after.house_ids`), плюс один сводный `user.house_access.bulk` (`mode`, `house_ids`, `users`, `changed`, `skipped`, итоговый доступ по пользователям); пароли, телефоны и секреты в аудит не попадают. Ответ: `{mode, updated, users:[{user_id, login, house_ids, changed}], skipped:[{user_id, login, role, reason}]}`. Если список не изменился, `changed=false`, `updated` не увеличивается, но запись `user.house_access.bulk` фиксируется.

Поля специалиста оповещения (`SPECIALIST`) в `POST/PATCH /api/v1/admin/users` и `UserOut`:

- `phone` — телефон для обзвона (нормализуется: пробелы, дефисы и скобки убираются, ведущий `+` сохраняется; проверяется, что это цифры/`+`, 3–20 цифр);
- `alarm_call_enabled` — участвовать в обзвоне при аварии (по умолчанию `false`; включать без `phone` нельзя — `422`);
- `password` для `SPECIALIST` необязателен (без него вход невозможен в принципе, так как роль не входит ни в один realm; в БД хранится случайный неснижаемый хеш).

```bash
# Создать специалиста оповещения (не входит в панель, доступ к котельным не нужен)
curl -s -X POST -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -d '{"login":"spec.ivanov","full_name":"Иванов Иван (слесарь)","role":"SPECIALIST","phone":"+7 900 111-22-33","alarm_call_enabled":true}' \
  http://localhost:8000/api/v1/admin/users

# Изменить телефон/флаг обзвона или отключить участие
curl -s -X PATCH -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -d '{"phone":"+7 900 111-22-44","alarm_call_enabled":true}' \
  http://localhost:8000/api/v1/admin/users/<USER_ID>
```

В админ-панели `/admin` таблица пользователей содержит столбцы «Телефон» и «Обзвон», а в модалке создания/редактирования появились роль «Специалист оповещения (SPECIALIST)», поле телефона и флажок «Обзвон при аварии»; блок доступных котельных для `SPECIALIST` скрыт. Полный телефон в аудит не пишется: общий санитайзер аудита маскирует длинные последовательности цифр (в аудите остаётся `+***` / `***NNNN`).

### 9.3. Правила уведомлений в админ-панели

Администратор управляет правилами уведомлений как из API, так и из админ-панели (вкладка «Правила уведомлений»): список, редактирование названия, получателей, шаблона, паузы `throttle_seconds`, включения и каналов `email`/`max`/`miko_pbx`.

| Метод | Путь | Доступ |
|---|---|---|
| `GET` | `/api/v1/admin/notification-rules` | admin-токен (`ADMIN`) |
| `PATCH` | `/api/v1/admin/notification-rules/{rule_id}` | admin-токен (`ADMIN`) |
| `GET/PATCH` | `/api/v1/notification-rules`, `/api/v1/notification-rules/{rule_id}` | user-токен; изменять может только `SUPERVISOR` (`manage_notification_rules`) |

```bash
curl -s -H "Authorization: Bearer $ADMIN_TOKEN" http://localhost:8000/api/v1/admin/notification-rules

# Переключить правило: каналы email+max, пауза 60 с
curl -s -X PATCH -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -d '{"enabled":true,"channels":["email","max"],"throttle_seconds":60}' \
  http://localhost:8000/api/v1/admin/notification-rules/<RULE_ID>
```

Валидация та же, что в пользовательском API (`422` на неизвестные поля, неизвестный канал, не-bool `enabled`, нецелый `throttle_seconds`), каждое изменение пишется в аудит (`notification_rule.update`) с `before`/`after` и актором-администратором. Пользовательский токен на admin-эндпоинтах получает `403`.

### 9.4. Журнал уведомлений и тестовая отправка (админ-панель)

Вкладка «Журнал уведомлений» показывает все доставки (e-mail, MAX, обзвон MikoPBX) со статусами: «отправлено», «вызов инициирован (ответ не подтверждён)», «ответ получен» (`answered`), «нет ответа» (`no_answer`), «в очереди», «повтор…», «отложено (тихое окно)» (`quiet_hours`), «ошибка», число попыток, ответ адаптера, а для звонков — колонку «Подтверждение / круг» (`call_state`, причина закрытия `close_reason`, время ответа, круг эскалации) и номер повтора (`repeat_index`); в шапке — состояние обзвона (`enabled`/`configured`, параметры повторов), TTS (включён/голос) и тихое окно (`quiet_hours`). Отдельный блок показывает ход обзвона по авариям (`alarm-calls`: состояние `dialing`/`waiting`/`answered`/`exhausted`, кто ответил, текущий круг, причина закрытия, счётчик и время следующих повторов аварии).

| Метод | Путь | Назначение |
|---|---|---|
| `GET` | `/api/v1/admin/notification-deliveries?limit=200&channel=...` | все доставки (без фильтра по котельным), `call_status` и `call_status.sequential`, `quiet_hours` |
| `POST` | `/api/v1/admin/notification-deliveries/test` | тестовая доставка `{"channel":"email","recipient":"...","title":"...","message":"..."}` или `{"channel":"miko_pbx","recipient":"+7...","title":"...","message":"..."}` (пустой телефон — все активные `SPECIALIST` с флагом обзвона); `202` + фоновый `attempt_delivery`, запись в аудит `notification.test_send` |
| `GET` | `/api/v1/admin/alarm-calls?limit=100` | журнал обзвона по авариям: `AlarmCall` (состояние, круг, число попыток, кто и когда ответил) и уровни `NOTIFY_CALL_ESCALATION` |

Тест реально отправляет письмо через SMTP или инициирует `Originate` (с TTS-фразой из заголовка и текста, если `MIKO_PBX_TTS_ENABLED=true`); без настроенного канала/АТС доставка честно получит «повтор/ошибка» с причиной, а не «отправлено».

Тот же тест доступен из серверной панели `/dashboard` (пользовательский токен): `POST /api/v1/notification-deliveries/test` — `DISPATCHER` и `SUPERVISOR` (`OBSERVER` → `403`, без токена — `401`), тело то же (`channel`: `email`|`miko_pbx`, `recipient`, `title` ≤ 200, `message` ≤ 500; для `miko_pbx` пустой `recipient` — все активные `SPECIALIST` с флагом обзвона), ответ `202 {queued, channel, call_status, quiet_hours, delivery_ids}`, отправка в фоне, запись в аудит `notification.test_send` без получателя и текста. Общая логика вынесена в `services.notifications.send_test_deliveries`. В серверном UI кнопка «Тестовое уведомление» на странице «Правила уведомлений» открывает окно выбора канала, получателя, заголовка и сообщения (для звонка — текст фразы TTS) и после отправки обновляет журнал доставки; в автономном демо (`file://`) поведение прежнее (запись в журнал браузера).

### 9.9. Сценарии демо-аварий (обучение персонала)

Учебные тревоги через API, без управления оборудованием: сценарий записывает симулированное значение параметра за аварийный порог и сразу прогоняет его через обычный конвейер телеметрии (классификация → `Alarm` → `OperationalEvent` → `notification.requested` → e-mail/обзвон по правилам), сброс возвращает базовое значение (авария восстанавливается, `alarm.cleared`). Работает **только при `DEMO_MODE=true`** (иначе `403 DEMO_MODE_DISABLED`, каталог — `enabled:false`).

| Метод | Путь | Назначение |
|---|---|---|
| `GET` | `/api/v1/demo/scenarios?house_id=` | каталог доступных сценариев по доступным пользователю котельным (`enabled`, `can_run`, `scenarios`, `houses[].scenarios` с параметром, базовым значением, целевым значением, порогом и единицей) |
| `POST` | `/api/v1/demo/scenarios/start` | запуск: `{"scenario_id":"gas_pressure_low","house_id":"..."}` → `201` (параметр, значение, состояние `alarm`, принятый отсчёт), запись в журнал действий (`type=control`) и аудит `demo_scenario.start`; авария, события и `notification.requested` создаются обычным конвейером телеметрии |
| `POST` | `/api/v1/demo/scenarios/reset` | сброс: параметр → `base_value`, состояние `normal`, авария `is_active=false`, `alarm.cleared`; журнал действий и аудит `demo_scenario.reset` |

Сценарии (`services/demo_scenarios.py`): `gas_pressure_low` (падение давления газа), `supply_temp_high` (перегрев подачи), `water_level_low` (низкий уровень воды), `boiler_pressure_high`, `draft_low` (потеря разрежения), `return_temp_low`, `flow_low`, `flue_temp_high`. Доступны `DISPATCHER` и `SUPERVISOR` (нужен `ACK_ALARMS`), `OBSERVER` — `403` на запуск/сброс (`GET` — только просмотр); чужая котельная — `403`, неизвестный сценарий — `404 SCENARIO_NOT_FOUND`. Сценарий предлагается только для симулированных параметров: `simulator_mode="simulated"`, либо (в демо/симуляторном запуске: `DEMO_MODE=true` или `SIMULATOR_ENABLED=true`) параметров, не помеченных как реальный ПЛК (`simulator_mode="real_plc"` → `409 SCENARIO_REAL_PARAMETER`, значение не меняется); при запуске/сбросе параметр переводится в `simulator_mode="simulated"`, а само значение закрепляется в симуляторе на 30 минут (`SCENARIO_HOLD_SECONDS`): тики симулятора не сбрасывают учебную аварию до квитирования; сброс (`reset`) снимает закрепление, и симулятор сразу возвращается к обычному базовому дрейфу (повторно авария от него не поднимается). Параметры без аварийных порогов не предлагаются, повторный запуск при активной аварии не создаёт вторую запись `Alarm`. Секреты в аудит не попадают. В серверном UI на странице «Правила уведомлений» (`#/notify`) добавлена панель «Сценарии демо-аварий (обучение)»: выбор объекта, карточки сценариев с текущим/целевым значением, кнопки «Запустить» и «Сбросить» (недоступны `OBSERVER` и при `DEMO_MODE=false`), после действия обновляются снимок и журнал доставки; в автономном демо панель скрыта.

### 9.5. График смен и дежурств

Администратор ведёт график через API и во вкладке «График смен» админ-панели (`/admin`): тип записи `shift` (смена) или `duty` (дежурство), пользователь, котельная (пусто — все объекты), начало/окончание и примечание. Наивные даты в API и полях `datetime-local` интерпретируются в `SHIFT_TIMEZONE` (по умолчанию `Asia/Yekaterinburg`), даты с часовым поясом конвертируются в UTC; в БД время хранится в UTC. В ответах есть `starts_at`/`ends_at` (UTC), `starts_at_local`/`ends_at_local`, `starts_at_input`/`ends_at_input` (для формы), `status` (`active`/`upcoming`/`finished`) и `active_now`.

| Метод | Путь | Назначение |
|---|---|---|
| `GET` | `/api/v1/admin/schedule?date_from=&date_to=&house_id=&user_id=&kind=&active_now=&page=&page_size=` | список записей (`Page[dict]`), фильтры необязательны; `house_id` включает и записи «на все объекты» |
| `GET` | `/api/v1/admin/schedule/now?house_id=` | кто сейчас на смене/дежурстве (`items`, `duty`, `shift`), порядок обзвона `call_recipients` и признак `call_ready` |
| `POST` | `/api/v1/admin/schedule` | создать запись (`user_id`, `kind`, `starts_at`, `ends_at`, `house_id`, `note`) → `201` |
| `GET/PATCH/DELETE` | `/api/v1/admin/schedule/{entry_id}` | получить / изменить / удалить запись |

Правила валидации (ошибки — `422`/`409` в едином конверте):
- окончание строго позже начала, длительность одной записи — не более 31 дня;
- пользователь должен существовать и быть активным, котельная — существовать и не быть удалённой;
- **у одного сотрудника не может быть пересекающихся записей** любого типа (смена/дежурство) — `409` с `details[0].entry_id` конфликтующей записи; смежные интервалы не считаются пересечением;
- **на один объект (или на все объекты сразу) в каждый момент — один дежурный** в пределах своего scope (`house_id` конкретной котельной или `NULL` — «все объекты»); смены других сотрудников могут идти параллельно;
- изменения пишутся в аудит `schedule.create`/`schedule.update`/`schedule.delete` (`entity_type=schedule_entry`) с `before`/`after`; телефон в аудит не попадает.

Приоритет обзвона при аварии (раздел 16.2): в первом круге (`escalation_level=0`, `call_order` по порядку) первыми идут активные `SPECIALIST` с флагом обзвона и телефоном, назначенные по графику на это время: **дежурные раньше сменных, конкретная котельная раньше «все объекты»**, затем по началу записи/ФИО/логину; после них — специалисты `call_level=main`. Если в первом круге не нашлось никого, используется fallback на всех активных специалистов с флагом обзвона. Следующие круги (`NOTIFY_CALL_ESCALATION` = `main,backup`) набираются только по `call_level`, уже обзвонённые номера исключаются. График только задаёт порядок обзвона: пользователи мониторинга и отключённые специалисты не звонятся.

### 9.6. Повторы по необработанным авариям и тихое окно

**Повторы.** Активная авария уровня `alarm`, которую никто не подтвердил, повторно уведомляет ответственных: e-mail-рассылки и последовательный обзвон запускаются заново каждые `NOTIFY_ALARM_REPEAT_INTERVAL_SECONDS` секунд (по умолчанию 600), но не более `NOTIFY_ALARM_REPEAT_MAX` раз (по умолчанию 3). Состояние повторов хранится в `alarms` (`repeat_count`, `next_repeat_at`, `last_repeat_at`, `repeat_stopped_at`, `repeat_stop_reason`; эти же поля есть в ответах `/api/v1/alarms` и `/api/v1/admin/alarm-calls`), номер цикла доставки — в `notification_deliveries.repeat_index` (0 — первичное уведомление, 1..N — повтор), прямая ссылка на аварию — `notification_deliveries.alarm_id`. Повторы запускает `services/alarm_repeats.py` в фоновом проходе `outbox_publisher` (`run_background_once`): пока идёт звонок текущего цикла (`AlarmCall.state=waiting` или есть pending/queued-звонки), повтор откладывается; перед новым повтором незавершённые звонки прошлого цикла отменяются (`call_state=skipped`, `AlarmCall.close_reason=repeat`). Троттлинг правила (`throttle_seconds`) действует на первичные уведомления по каждой аварии отдельно и не подавляет повторы.

Повторы прекращаются с причиной `repeat_stop_reason` (`acked`, `recovered`, `downgraded`, `max_repeats`, `disabled`), обзвон — с `AlarmCall.close_reason` (`acked`, `recovered`, `downgraded`, `repeat`, `alarm_deleted`), оставшиеся звонки получают `failed`/`call_state=skipped` и понятную причину в `last_error`:
- `acked` — аварию квитировали (`POST /api/v1/alarms/{id}/ack` или `/ack-batch`; в ответе аварии есть поля повторов, у batch — `calls_cancelled`);
- `recovered` — параметр вернулся в норму;
- `downgraded` — авария понижена до `warn`;
- `max_repeats` — исчерпан лимит `NOTIFY_ALARM_REPEAT_MAX`, либо повторы выключены (`disabled`);
- `repeat` — предыдущий цикл обзвона заменён новым повтором;
- `alarm_deleted` — запись аварии удалена (retention), пока звонки ещё были в очереди.

Повторная эскалация `warn → alarm` снова включает повторы (если лимит не исчерпан) и запускает обзвон с первого круга. Аудит: `alarm.repeat`, `alarm.repeat_stopped`, `notification.call_closed` — без телефонов, текста уведомлений и секретов. Настройки повторов отдаются в `call_status` (`repeat_enabled`, `repeat_interval_seconds`, `repeat_max`).

**Тихое (ночное) окно.** При `NOTIFY_QUIET_HOURS_ENABLED=true` в интервале `NOTIFY_QUIET_START`–`NOTIFY_QUIET_END` (по умолчанию 23:00–07:00 в `SHIFT_TIMEZONE`) некритичные уведомления `warn`/`skud`/`energy` не отправляются, а получают статус `quiet_hours`, `next_attempt_at` = конец окна и описание в `last_message`; попытка при этом не расходуется. После окончания окна `process_due_deliveries` отправляет их как обычно. Аварии (`event_type=alarm`), тревоги «нет данных с ПЛК» (`event_type=source`) и тестовые отправки (`rule_id IS NULL`) не откладываются никогда. Откладывание фиксируется в аудите `notification.quiet_deferred` без получателя, текста и персональных данных. Состояние окна отдают `quiet_hours` в `GET /api/v1/admin/notification-deliveries`, `POST /api/v1/admin/notification-deliveries/test` и `GET /api/v1/notification-deliveries`.

### 9.7. Приём и передача смены, сменный отчёт

Смена — фиксированное окно 08:00–20:00 (дневная) или 20:00–08:00 (ночная) в часовом поясе объекта (для «всех объектов» — `SHIFT_TIMEZONE`). Записи хранятся в таблице `shift_handovers` (миграция `0007_shift_handover`, время в UTC): `kind` = `accept` (приём смены, состояние `accepted`) или `handover` (передача смены, состояние `handed_over`), пользователь и его роль, `shift_start`/`shift_end`, период, часовой пояс, чек-лист (`checklists`), комментарий, заметки, итоги смены (`summary`) и ссылка на отчёт (`report_id`). На одну смену в пределах scope (`house_id` конкретной котельной или `NULL` — все объекты) можно оформить **один приём и одну передачу** — повторная попытка возвращает `409 CONFLICT` с `details[0].entry_id` уже существующей записи.

| Метод | Путь | Назначение |
|---|---|---|
| `GET` | `/api/v1/shifts/current?house_id=&tz=` | состояние текущей смены: окно, `checks` (шаблоны чек-листов `accept`/`handover`), записи `accept`/`handover`, `can_accept`/`can_handover`, активные заметки смены и открытые аварии/предупреждения |
| `POST` | `/api/v1/shifts` | принять (`kind=accept`) или передать (`kind=handover`) смену: `house_id` (необязательно — все объекты), `checklist` (`[{id, checked, comment}]`), `comment`, для передачи — `received_by_name` или `received_by_id` и `notes` (заметки следующей смене); без отмеченного пункта чек-листа — `422` (обход только `force=true` явно) |
| `GET` | `/api/v1/shifts?house_id=&kind=&date_from=&date_to=&page=&page_size=` | журнал приёмов и передач в пределах доступных котельных |
| `GET` | `/api/v1/shifts/{record_id}` | запись; для `handover` — с вложенным `report` |
| `GET` | `/api/v1/shifts/{record_id}/report` | JSON отчёта о передаче смены |
| `GET` | `/api/v1/shifts/{record_id}/report/export` | CSV отчёта о передаче смены (итоги, объекты, активные аварии, чек-лист, заметки смены и заметки следующей смене) |
| `GET` | `/api/v1/admin/shifts`, `/api/v1/admin/shifts/{id}/report`, `/api/v1/admin/shifts/{id}/report/export` | тот же журнал и отчёты в админ-панели (вкладка «Смены», только `ADMIN`) |

Права и правила: приём и передача доступны `DISPATCHER` и `SUPERVISOR` по доступным им котельным (чужая котельная — `403`); `OBSERVER` видит состояние и отчёты, но получает `403` на `POST`; имена пунктов и подсказки чек-листа задаются сервером, неизвестные `id` отбрасываются. При передаче сервер сохраняет `Report(kind="shift", payload={"kind":"handover",...})` — это и есть сменный отчёт о передаче (доступен и после смены). В серверном UI на странице «Сменный отчёт» (`#/report`) добавлена панель «Приём и передача смены» с кнопками «Принять смену» и «Передать смену…» (модальные окна с чек-листом, получателем, заметками и комментарием); после передачи открывается сохранённый отчёт, кнопка «Экспорт (CSV)» отдаёт CSV серверного отчёта. В админ-панели вкладка «Смены» показывает журнал записей (фильтры по типу и объекту), JSON отчёта во всплывающем окне и его CSV. Аудит: `shift.accept` / `shift.handover` (`entity_type=shift_handover`) с чек-листом (без телефонов и секретов); запись пишется также в журнал действий (`activity_log`, `type=system`) и транслируется в WebSocket `activity.created`.

### 9.8. Мониторинг источников данных (ПЛК): heartbeat, счётчики, тревога «нет данных»

Активный интеграционный ключ со scope `telemetry:write`, у которого включён мониторинг (`monitor_enabled=true`) и есть хотя бы одна привязанная неудалённая котельная, считается **отслеживаемым**. Свежесть данных определяется по `last_telemetry_at` (время последнего пакета телеметрии, в котором был хотя бы один **принятый** отсчёт), а если телеметрии ещё не было — по `created_at` ключа. Heartbeat подтверждает только связь и **не заменяет данные телеметрии** и не снимает тревогу.

| Метод | Путь | Доступ | Назначение |
|---|---|---|---|
| `POST` | `/api/v1/integrations/{source_code}/heartbeat` | ключ источника (активный, отдельный scope не нужен) | отметить связь: `last_heartbeat_at`, `heartbeat_count`, `success_count`; ответ `{ok, source_code, received_at, alert_state}` |
| `GET` | `/api/v1/admin/integration-sources` | admin-токен (`ADMIN`) | все источники: статус, привязанные объекты, свежесть, heartbeat, счётчики, последняя ошибка, состояние тревоги; `monitoring_enabled`, `default_timeout_seconds`, `no_data_count` |
| `GET` | `/api/v1/admin/integration-sources/{source_id}` | admin-токен (`ADMIN`) | статус одного источника |
| `PATCH` | `/api/v1/admin/integration-sources/{source_id}` | admin-токен (`ADMIN`) | `is_active`, `monitor_enabled`, `no_data_timeout_seconds` (1–86400); аудит `integration.update` без секретов; отключение ключа/мониторинга или повышение порога сразу снимает активную тревогу |
| `GET` | `/api/v1/integration-sources` | user-токен | статусы активных источников только по доступным пользователю котельным: статус, свежесть, привязанные (доступные) объекты; без счётчиков, текста ошибок и внутренних полей |

Статусы источника: `ok` — данные поступают; `no_data` — порог превышен (или активна тревога); `disabled` — ключ отключён (`is_active=false`); `unmonitored` — мониторинг выключен, ключ без scope `telemetry:write` или нет привязанных объектов. В `PATCH` передаются только изменяемые поля, неизвестные поля — `422`, чужой/несуществующий `source_id` — `404`.

Счётчики в `integration_credentials` (и в `counters` ответа админ-API): `request_count`, `success_count`, `error_count`, `auth_failure_count`, `heartbeat_count`, `telemetry_batches`, `samples_accepted`, `samples_rejected`; плюс `last_error_at`, `last_error_code`, `last_error_message` (только код ошибки/тип исключения и счётчики, без значений телеметрии, токенов и хэшей). Ошибки аутентификации (`401`, неверный/неактивный ключ) увеличивают `auth_failure_count` и `error_count`, отсутствие scope — `error_count` (`SCOPE_FORBIDDEN`), некорректный пакет — `VALIDATION_ERROR`, превышение лимита — `PAYLOAD_TOO_LARGE`; всё это коммитится отдельно до возврата ошибки. Повтор с тем же `Idempotency-Key` (`replayed: true`) учитывается как запрос, но не увеличивает счётчики пакетов/отсчётов.

**Тревога «Нет данных с ПЛК».** Если отслеживаемый источник не передавал принятые данные дольше порога (`no_data_timeout_seconds` источника или `SOURCE_NO_DATA_TIMEOUT_SECONDS`, по умолчанию 300 с; при `SOURCE_MONITORING_ENABLED=false` мониторинг выключен), фоновая проверка `services/source_monitoring.py:check_sources` (вызывается в `run_background_once` и в задаче `publish_outbox` **до** публикации outbox) один раз поднимает тревогу: `alert_state=no_data`, `alert_raised_at`, событие `OperationalEvent(kind=source_no_data, severity=warn)` по **каждой** привязанной котельной, одно `notification.requested` с `event_type=source` (правило `source`, e-mail, `throttle_seconds=0`), запись аудита `source.no_data`. Повторные фоновые проходы тревогу не дублируют. Тревога снимается автоматически (`alert_state=ok`, `alert_resolved_at`, аудит `source.no_data_resolved` с причиной): `telemetry_resumed` — пришёл пакет с принятыми отсчётами; `source_disabled`/`monitoring_disabled`/`not_telemetry_source`/`no_houses`/`timeout_not_exceeded` — при отключении ключа или мониторинга, снятии привязки, повышении порога. Откладывание уведомлений в тихое окно к `source` не применяется (доставляется сразу).

В админ-панели `/admin` вкладка **«Статусы источников»** (ранее «Источники»): сводные карточки по статусам (`ok`/`no_data`/`unmonitored`/`disabled`), поиск по коду, названию и объекту, фильтр по статусу, таблица со статусами, объектами, временем последней телеметрии и возрастом, heartbeat, порогом, счётчиками, последней ошибкой, переключателем мониторинга и активной тревогой. В ответы `GET /api/v1/admin/integration-sources` и `GET /api/v1/integration-sources` добавлено поле `status_counts` (`{ok, no_data, disabled, unmonitored}`). Секреты и `token_hash` не возвращаются ни в одном ответе, событии, уведомлении или записи аудита.

### 9.10. Глобальный параметр «Расход газа» и учёт газа (сутки / час / минута)

Во всех объектах (демо, новая котельная через `/full` с кнопкой «Заполнить 9 типовых», пример схемы) есть параметр **`gas_flow` — «Расход газа», м³/ч** — показание счётчика газа с ПЛК (глобальный для проекта параметр учёта). Он приходит обычной телеметрией (`POST /integrations/{source_code}/telemetry/batch`, `source_tag` вида `KT013.H.GAS_FLOW`), аварийной классификации не имеет (`warn_high`/`alarm_high` = граница шкалы), поэтому аварий не поднимает; в демо-генераторе симулируется с плавным дрейфом вокруг базового значения.

- **«Датчики и пороги»** карточки объекта: под 8 технологическими датчиками добавлена строка «Расход газа» (бейдж «учёт газа», текущее значение м³/ч, подсказка «за сутки N м³ · X м³/мин · за час ≈ N м³»), клик открывает график параметра (без линий аварийных порогов, вместо них — сводка учёта); в серверном режиме строка появляется, только если параметр `gas_flow` заведён у объекта.
- **Раздел «Энергия»**: в KPI и в разрезе по объектам добавлены плитка «Расход газа по счётчикам (учёт)» (суммарно м³/ч, м³/мин, накоплено за сутки, объектов с учётом) и плитка «Электроэнергия по объектам (учёт)» (кВт, за смену кВт·ч — по аналогии с электроучётом); в таблице — группа колонок «Учёт газа по счётчику ПЛК»: расход м³/ч, за минуту м³/мин, прогноз за сутки (м³/ч × 24), накоплено за сутки м³ (сбрасывается в 00:00 по часовому поясу объекта). При отсутствии `gas_flow` у объекта колонки учёта показывают «—», прогноз берётся из оценки по КПД (газ расчётный × 24). Экспорт CSV (браузерный и `GET /api/v1/energy/export`) дополнен теми же колонками и строкой «итого».
- **API**: `GET /api/v1/energy/summary` — у каждого объекта `gas_metered`, `gas_flow_m3h`, `gas_flow_m3_min`, `gas_flow_m3_day` (накоплено за сутки по счётчику: закрытые 10-минутные интервалы из `energy_aggregates.gas_m3` + текущий незакрытый «хвост» по показанию), `gas_flow_m3_day_forecast`, `gas_m3_day_estimated`; в итогах `total_gas_flow_m3h`, `total_gas_flow_m3_min`, `total_gas_m3_day`, `total_gas_flow_m3_day_forecast`, `total_gas_m3_day_estimated`, `gas_metered_houses`. `GET /api/v1/houses` и `/houses/{id}` отдают `gas_flow_m3h`, `gas_flow_m3_min`, `gas_flow_m3_day`; `GET /api/v1/dashboard/summary` — `energy.total_gas_flow_m3h`/`total_gas_flow_m3_min`/`total_gas_m3_day`. Агрегаты энергии (`build_energy_aggregates`) при наличии счётчика пишут в `gas_m3` фактический расход по нему (иначе — расчётную оценку). Проверено в `test_reports_energy.py` (накопление за сутки от полуночи по часовому поясу объекта, прогноз, отсутствие счётчика, экспорт CSV) и `test_demo_scenarios.py`; реальный ПЛК/счётчик газа не проверялся.

### 9.11. Интерфейс (п.9): «Мои объекты», поиск по объекту, массовое назначение, карточка объекта и «Статусы источников»

Пункт 9 плана — небольшие улучшения интерфейса (новых миграций и переменных окружения не требует):

- **Админ-панель, вкладка «Пользователи и мои объекты».** Поиск по логину/ФИО дополнен фильтром по объекту (`#users-house`, запрос `GET /api/v1/admin/users?house_id=…`): показываются только пользователи, назначенные на выбранную котельную. В таблице колонка «Мои объекты» выводит коды котельных чипами (подсказка — код, название и адрес). В модалке пользователя блок «Мои объекты пользователя» получил поиск по коду/названию/адресу и кнопки «Отметить видимые» / «Снять видимые» (отметки скрытых поиском объектов сохраняются).
- **Массовое назначение.** В таблице пользователей появились чекбоксы (общий «выбрать всех» не затрагивает `ADMIN`/`SPECIALIST`, у них чекбокс отключён), панель «Выбрано: N», выбор режима (`Добавить объекты` / `Убрать объекты` / `Заменить список объектов`), мультивыбор объектов и кнопка «Назначить выбранным» с подтверждением (для `replace` с пустым списком — отдельное подтверждение очистки). Вызов — `POST /api/v1/admin/users/bulk-house-access` (см. раздел 9.1), результат показывается уведомлением («обновлено пользователей N, пропущено M»), ошибки — в блоке ошибок вкладки; после успеха выбор сбрасывается и список перезагружается.
- **Карточка объекта в оперативной сводке (`#/` и `/dashboard`).** Плашка статуса «нет связи» сделана контрастной (белый текст на тёмном фоне `#475569`), а у карточки в статусе `offline` показывается отдельная плашка **«НЕТ СВЯЗИ С ОБЪЕКТОМ»** (белый текст на тёмно-красном фоне `#7f1d1d` с рамкой `#fca5a5`) и строка **«Последнее обновление: ДД.ММ.ГГГГ ЧЧ:ММ:СС»**. Время берётся из `last_seen_at` сервера (в списке `/api/v1/houses` и детали объекта; при WS-событии `telemetry.updated` обновляется временем получения) — это время последних фактически полученных данных объекта; если данных ещё не было, выводится «данных ещё не было». В шапке выбранного объекта строка «последнее обновление» показывает то же значение (раньше показывались локальные часы). В автономном демо время последнего обновления ведётся симулятором (`lastSeenAt` обновляется на каждом такте), а в шапке объекта добавлена демо-кнопка **«Имитировать потерю связи»** (только демо-режим, скрыта в серверном режиме и для ролей без права управления): объект перестаёт обновляться и получает статус `offline` — на карточке видны плашка «НЕТ СВЯЗИ С ОБЪЕКТОМ» и застывшее время последнего обновления; повторное нажатие («Вернуть связь (демо)») или «Сбросить» возвращает объект в строй, остальные объекты продолжают работать. В серверном режиме статус `offline` и `last_seen_at` вычисляет backend по таймауту связи.

Проверено: интеграционные тесты `tests/integration/test_users_bulk_access.py` (фильтр `house_id`, режимы `add`/`remove`/`replace`, пропуск `ADMIN`/`SPECIALIST`, атомарность при неизвестном/удалённом объекте и неизвестном пользователе, валидация схемы, `403` для пользовательского токена, аудит); синтаксис `admin.js` и обоих `<script>` в `index.html` проверен esprima, `dashboard.html` пересобран (`build_dashboard.py --check`). Браузерный/CDP-прогон новых элементов в среде не выполнялся; вычисление статуса `offline` и `last_seen_at` на backend проверяется тестами (`test_telemetry_alarms.py`, `unit/test_core.py`), отображение карточки в браузере — не проверялось.

### 9.2. Полное создание котельной одним запросом `/full`

Админ-панель `/admin` формирует payload и отправляет **один** запрос `POST /api/v1/admin/boiler-houses/full`. Сервер валидирует дочерние записи (уникальные коды, существование котлов у параметров, порядок порогов, сумма `load_share` активных котлов = `1.0`) и создаёт всё в одной транзакции: при ошибке любой дочерней записи откатываются все изменения.

Сохраните пример в `house.json`:

```json
{
  "code": "KT-013",
  "name": "Котельная №13 «Новая»",
  "short_name": "Новая",
  "address": "ул. Примерная, 13",
  "latitude": 56.83,
  "longitude": 60.60,
  "map_x": 640,
  "map_y": 280,
  "timezone": "Asia/Yekaterinburg",
  "description": "Новый объект диспетчеризации",
  "boilers": [
    {
      "code": "B01",
      "name": "Котёл №1",
      "model": "Указать модель",
      "serial_number": "SN-001",
      "nominal_thermal_power_mw": 2.5,
      "nominal_electric_power_kw": 45,
      "load_share": 0.56
    },
    {
      "code": "B02",
      "name": "Котёл №2",
      "model": "Указать модель",
      "serial_number": "SN-002",
      "nominal_thermal_power_mw": 2.0,
      "nominal_electric_power_kw": 40,
      "load_share": 0.44
    }
  ],
  "parameters": [
    {
      "code": "gas_pressure",
      "name": "Давление газа",
      "unit": "кПа",
      "data_type": "number",
      "decimals": 2,
      "source_tag": "KT13.GAS.PRESSURE",
      "min_value": 1.0,
      "max_value": 4.4,
      "warn_low": 1.7,
      "warn_high": 3.4,
      "alarm_low": 1.4,
      "alarm_high": 3.8,
      "base_value": 2.48,
      "boiler_code": null,
      "sort_order": 10
    }
  ],
  "cameras": [
    {
      "code": "CAM-B01",
      "name": "Котёл №1 · общий план",
      "location": "Котельный зал",
      "protocol": "rtsp",
      "connection": {
        "url": "rtsp://192.168.10.51:554/Streaming/Channels/101",
        "username": "CHANGE_ME",
        "password": "CHANGE_ME"
      },
      "sort_order": 10
    }
  ],
  "skud": {
    "controller": {
      "code": "ACS-01",
      "name": "Контроллер СКУД объекта",
      "vendor": "PERCo",
      "adapter_type": "simulator",
      "connection": {
        "base_url": "https://skud.example.internal",
        "username": "CHANGE_ME",
        "password": "CHANGE_ME"
      }
    },
    "access_points": [
      {
        "code": "KP1",
        "name": "КПП-1 · центральный вход",
        "kind": "turnstile",
        "location": "Центральный вход",
        "remote_open_enabled": true,
        "default_open_seconds": 5
      }
    ]
  },
  "turbine": null
}
```

```bash
curl -i -X POST \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  --data-binary @house.json \
  http://localhost:8000/api/v1/admin/boiler-houses/full
```

Ответ `201 Created`:

```json
{
  "id": "<HOUSE_UUID>",
  "code": "KT-013",
  "version": 1,
  "boilers": [{"id": "<uuid>", "code": "B01"}, {"id": "<uuid>", "code": "B02"}],
  "parameters": [{"id": "<uuid>", "code": "gas_pressure"}],
  "cameras": [{"id": "<uuid>", "code": "CAM-B01"}],
  "access_controller": {"id": "<uuid>", "code": "ACS-01"},
  "access_points": [{"id": "<uuid>", "code": "KP1"}],
  "turbine": null,
  "warnings": []
}
```

Примечания:

- Секреты подключений камер и СКУД шифруются `CONNECTION_ENCRYPTION_KEY` (AES-GCM) и не возвращаются API.
- Если указать `adapter_type: "perco"` при выключенном адаптере PERCo, котельная создаётся с предупреждением в `warnings`; реальное соединение не выполняется.
- Ошибка в дочерней записи (например, дублирующийся код, неизвестный `boiler_code`, сумма долей ≠ 1.0, неверный порядок порогов) возвращает `422` с деталями и не оставляет частично созданных записей.
- Также доступны `GET/PATCH/DELETE /api/v1/admin/boiler-houses/{id}`, CRUD котлов/параметров/камер/контроллера/точек доступа/ГТУ, массовое редактирование (`bulk`) и оптимистичная блокировка через `If-Match` (версия объекта).

## 10. Интеграционный API: ключи источников, телеметрия, события СКУД

Интеграционные эндпоинты `/api/v1/integrations/{source_code}/...` аутентифицируются **не пользовательским JWT**, а ключом источника: заголовок `X-Integration-Token: <token>` или `Authorization: Bearer <token>`. В БД хранится только `SHA-256(token)` в hex в `integration_credentials.token_hash`. Ключ имеет `scopes` и список доступных объектов `house_ids` (JSON-массив UUID-строк).

### 10.1. Провизнинг источника

Отдельного admin-эндпоинта для создания интеграционных ключей нет; запись создаётся SQL-командой (или миграцией/скриптом эксплуатации). Пример для Docker Compose (замените `demo-source` и код котельной `KT-001`; домен котельной должен существовать, например после `seed_demo`):

```bash
SOURCE_TOKEN="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
TOKEN_HASH="$(python -c 'import hashlib,sys; print(hashlib.sha256(sys.argv[1].encode()).hexdigest())' "$SOURCE_TOKEN")"

docker compose exec -T postgres psql -U boiler -d boiler -v ON_ERROR_STOP=1 -v token_hash="$TOKEN_HASH" <<'SQL'
INSERT INTO integration_credentials
  (id, code, name, token_hash, scopes, house_ids, is_active, description, created_at, updated_at)
VALUES
  (gen_random_uuid(),
   'demo-source',
   'Демо-источник телеметрии и СКУД',
   :'token_hash',
   '["telemetry:write","skud:events","skud:states","camera:states"]'::jsonb,
   (SELECT jsonb_build_array(id::text) FROM boiler_houses WHERE code = 'KT-001'),
   true,
   'Учебный источник',
   now(),
   now())
ON CONFLICT (code) DO UPDATE SET
  name = EXCLUDED.name,
  token_hash = EXCLUDED.token_hash,
  scopes = EXCLUDED.scopes,
  house_ids = EXCLUDED.house_ids,
  is_active = true,
  updated_at = now();
SQL

echo "SOURCE_TOKEN=$SOURCE_TOKEN"   # сохраните токен: в БД хранится только его SHA-256
```

Чтобы привязать источник к нескольким котельным, замените подзапрос на `(SELECT jsonb_agg(id::text) FROM boiler_houses WHERE code IN ('KT-001','KT-002'))`. Для локального PostgreSQL без Docker выполните тот же `INSERT` через `psql` с вашими параметрами подключения.

Scopes:

- `telemetry:write` — `POST /api/v1/integrations/{source_code}/telemetry/batch`;
- `skud:events` — `POST /api/v1/integrations/{source_code}/skud/events`;
- `skud:states` — `POST /api/v1/integrations/{source_code}/skud/states`;
- `camera:states` — `POST /api/v1/integrations/{source_code}/camera/states`.

Неизвестный/неактивный ключ или отсутствие scope дают `401`/`403`; в аудит пишется `integration.auth_failed` без секрета. Параметр `Idempotency-Key` для телеметрии и событий СКУД необязателен, но при повторной отправке с тем же ключом возвращается сохранённый результат с `"replayed": true` и повторной обработки нет.

### 10.2. Пакет телеметрии

`source_tag` должен совпадать с `HouseParameter.source_tag` котельной из `house_ids`. В демо-данных для `KT-001` это, например, `KT001.H.GAS_PRESSURE` (параметр объекта) и `KT001.B01.BOILER_PRESSURE` (параметр котла `B01`): формат `KT001.<H|B01>.<CODE_UPPER>`.

```bash
TS="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
curl -i -X POST \
  -H "X-Integration-Token: $SOURCE_TOKEN" \
  -H "Idempotency-Key: telemetry-kt001-20261228-001" \
  -H "Content-Type: application/json" \
  -d "{\"source\":\"api\",\"samples\":[{\"source_tag\":\"KT001.H.GAS_PRESSURE\",\"value\":2.47,\"quality\":\"good\",\"source_ts\":\"$TS\",\"source\":\"api\"}]}" \
  http://localhost:8000/api/v1/integrations/demo-source/telemetry/batch
```

Ответ `200`:

```json
{
  "accepted": 1,
  "rejected": 0,
  "errors": [],
  "house_ids": ["<HOUSE_UUID>"]
}
```

Повтор с тем же `Idempotency-Key` вернёт тот же ответ с `"replayed": true`. Если тег не найден — `errors: [{"index":0,"source_tag":"...","error":"SOURCE_TAG_NOT_FOUND"}]`; если котельная не привязана к ключу — `HOUSE_NOT_BOUND`. Значения выше `warn_high`/ниже `warn_low` создают предупреждение, выше `alarm_high`/ниже `alarm_low` — аварию; `quality=bad` не заменяет последнее хорошее значение. События `telemetry.updated` уходят в WebSocket через outbox.

### 10.3. События доступа СКУД

```bash
TS="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
curl -i -X POST \
  -H "X-Integration-Token: $SOURCE_TOKEN" \
  -H "Idempotency-Key: skud-kt001-20261228-001" \
  -H "Content-Type: application/json" \
  -d "{\"events\":[{\"external_event_id\":\"PERCO-0001\",\"house_id\":\"<HOUSE_UUID>\",\"controller_code\":\"ACS-01\",\"access_point_code\":\"KP1\",\"event_ts\":\"$TS\",\"direction\":\"in\",\"result\":\"granted\",\"method\":\"card\",\"person_id\":null,\"card_number\":\"0001234567\",\"simulated\":false}]}" \
  http://localhost:8000/api/v1/integrations/demo-source/skud/events
```

Ответ `200`:

```json
{
  "accepted": 1,
  "duplicates": 0,
  "anomalies": 0,
  "results": [
    {
      "external_event_id": "PERCO-0001",
      "status": "accepted",
      "event_id": "<EVENT_UUID>",
      "visit_delta": null,
      "anomaly": null
    }
  ],
  "house_ids": ["<HOUSE_UUID>"]
}
```

- Повтор `external_event_id` для того же контроллера не создаёт дубль: `duplicates++`, а в `results` — `{"status":"duplicate","event_id":"..."}`.
- Событие `granted` с `direction: "in"`/`"out"` меняет открытые визиты и присутствие **только если найден человек** (`person_id` или активная карта по `card_number`). Без человека событие сохраняется, но `visit_delta: null`.
- `denied` не меняет присутствие; `out` без открытого визита сохраняется с `is_anomaly: true` и `anomaly: "Выход без открытого визита"` (счётчик присутствия не становится отрицательным).
- Повтор всего запроса с тем же `Idempotency-Key` возвращает закэшированный результат с `"replayed": true`.

Пример состояний точек доступа и камер (отдельные scopes):

```bash
curl -s -X POST -H "X-Integration-Token: $SOURCE_TOKEN" -H "Idempotency-Key: skud-state-001" -H "Content-Type: application/json" \
  -d '{"states":[{"access_point_code":"KP1","controller_code":"ACS-01","connection_state":"online","lock_state":"locked","door_state":"closed"}]}' \
  http://localhost:8000/api/v1/integrations/demo-source/skud/states
# {"updated":1}
# повтор с тем же ключом: {"updated":1,"replayed":true} — состояния повторно не применяются

curl -s -X POST -H "X-Integration-Token: $SOURCE_TOKEN" -H "Idempotency-Key: cam-state-001" -H "Content-Type: application/json" \
  -d '{"states":[{"camera_code":"CAM-B01","state":"online"}]}' \
  http://localhost:8000/api/v1/integrations/demo-source/camera/states
# {"updated":1}
# повтор с тем же ключом: {"updated":1,"replayed":true} — дубли CameraEvent не создаются
```

`Idempotency-Key` для `skud/states` и `camera/states` необязателен (без него запросы работают как прежде). Изменения состояний точек доступа, контроллеров и камер из интеграции пишутся в журнал аудита (`access_point.state_update`, `access_controller.state_update`, `camera.state_update`, `access_event.ingest`) с безопасными `before`/`after` (без секретов и номеров карт) и `correlation_id`/`request_id`/IP запроса; `actor_role` = `SYSTEM`, `actor_login` = `system` (симулятор) или `integration:<source_code>` (события).

Правила уведомлений `skud` и `energy` не «мёртвые»: отказ/аномалия СКУД и превышение удельного расхода газа/низкий КПД (порог 130 м³/Гкал и КПД < 80 %, расчёт по текущей телеметрии в `build_energy_aggregates`) создают событие `notification.requested`, которое из outbox превращается в доставки с учётом `throttle_seconds` правила.

### 10.4. Heartbeat и мониторинг источника (ПЛК)

```bash
curl -s -X POST -H "X-Integration-Token: $SOURCE_TOKEN" \
  http://localhost:8000/api/v1/integrations/demo-source/heartbeat
# {"ok":true,"source_code":"demo-source","received_at":"...Z","alert_state":"ok"}
```

Heartbeat требует только действующий ключ (scope не проверяется), обновляет `last_heartbeat_at`/`heartbeat_count` и не считается телеметрией: `last_telemetry_at` не меняется, тревога «Нет данных с ПЛК» не снимается. Счётчики запросов/ошибок, `last_error_code` и порог `no_data_timeout_seconds` доступны в `GET /api/v1/admin/integration-sources`; пользовательский `GET /api/v1/integration-sources` отдаёт только статус и свежесть по доступным котельным. Подробно о статусах, тревоге, правиле `source` и автоподтверждении — раздел 9.8.

## 11. Команда двери с `Idempotency-Key`

Команда доступна ролям `DISPATCHER` и `SUPERVISOR` (у `OBSERVER` — `403`), только по точке доступа назначенной пользователю котельной, с `remote_open_enabled=true` для открытия. Требуется подтверждение паролем текущего пользователя (step-up), `confirm=true`, причина не короче 3 символов и `Idempotency-Key` длиной 8–128 символов. `open_seconds` — от 1 до 30 (по умолчанию `default_open_seconds` точки).

```bash
# 1. Получить access-токен пользователя (см. раздел 8.2) и точки доступа
curl -s -H "Authorization: Bearer $USER_TOKEN" \
  "http://localhost:8000/api/v1/skud/access-points?house_id=<HOUSE_UUID>"
# выберите id точки KP1 с remote_open_enabled=true → POINT_ID

# 2. Открыть дверь
curl -i -X POST \
  -H "Authorization: Bearer $USER_TOKEN" \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: door-kp1-20261228-001" \
  -d '{"confirm":true,"reason":"Пропуск подрядчика","password":"DemoPass-12345","open_seconds":5}' \
  "http://localhost:8000/api/v1/skud/access-points/$POINT_ID/remote-open"
```

Первый запрос возвращает `201 Created` с объектом команды:

```json
{
  "id": "<COMMAND_UUID>",
  "house_id": "<HOUSE_UUID>",
  "access_point_id": "<POINT_UUID>",
  "command": "open",
  "state": "succeeded",
  "requested_by": "<USER_UUID>",
  "requested_by_name": "Диспетчер (демо)",
  "reason": "Пропуск подрядчика",
  "open_seconds": 5,
  "idempotency_key": "door-kp1-20261228-001",
  "simulated": true,
  "replayed": false,
  "error_message": null
}
```

- Повтор с тем же `Idempotency-Key` возвращает `200` с тем же `id` и `"replayed": true`, повторная отправка на контроллер не выполняется.
- Другая команда на ту же точку, пока предыдущая в состоянии `requested`/`sent`/`acknowledged`, возвращает `409`; проверка сериализуется блокировкой строки и advisory-lock в PostgreSQL.
- Досрочное закрытие: `POST /api/v1/skud/access-points/{point_id}/remote-close` с теми же заголовками и телом (`confirm`, `reason`, `password`; `command` будет `"close"`).
- Статус команды: `GET /api/v1/skud/commands/{command_id}`; журнал: `GET /api/v1/skud/commands?house_id=<HOUSE_UUID>&limit=100`.
- Аудит: `GET /api/v1/admin/audit-log?entity_type=door_command` (или `?action=skud.door_command`) — фиксируются инициатор, причина, команда, состояние, `simulated`, `lock_state`/`door_state`, `early_close`; неверный пароль пишется как `skud.command_stepup_failed`. Пароль и номера карт не попадают в аудит и raw-payload.
- Безопасность реальных команд: при `SKUD_REAL_COMMANDS_ENABLED=false` реальная точка получает `409 REAL_COMMANDS_DISABLED`; при offline/unknown контроллере — `409 CONTROLLER_OFFLINE`. Неподтверждённая команда никогда не считается успехом: `failed`/`cancelled` не меняют последнее известное состояние замка, `timeout` переводит `lock_state`/`door_state` в `unknown` и сбрасывает `lock_until`. Только подтверждённое `succeeded` с `lock_state=unlocked` разблокирует замок; для симулятора автозакрытие выполняет планировщик по `lock_until`.

### 11.2. Экспорт аудита и аварий, аварийная карточка

| Метод | Путь | Назначение |
|---|---|---|
| `GET` | `/api/v1/admin/audit-log/export?action=&entity_type=&entity_id=&actor_id=&house_id=&date_from=&date_to=&q=` | CSV журнала аудита (`Пользователь;Роль;Действие;Сущность;Объект сущности;Котельная;Было;Стало;Время (UTC)`) — те же фильтры, что у `GET /admin/audit-log`, не более `MAX_EXPORT_ROWS` строк; `request_id`/`user_agent` и прочие технические поля не выгружаются, снимки уже обезличены при записи. Экспорт фиксируется в аудите `audit_log.export` (набор фильтров и число строк); только `ADMIN` |
| `GET` | `/api/v1/alarms/export?house_id=&level=&state=&date_from=&date_to=` | CSV журнала аварий и квитирования в пределах доступных пользователю котельных: ID, объект, параметр, уровень, значение/порог, сообщение, поднято/квитировано/кем, восстановлено/причина, активна, повторов, следующий повтор/остановка/причина, состояние обзвона, снимок. Экспорт фиксируется как `alarm.export` |
| `GET` | `/api/v1/activity/export?type=&house_id=&q=&date_from=&date_to=&limit=` | CSV журнала действий диспетчера с теми же фильтрами, что у `GET /activity`; фиксируется как `activity.export` |
| `GET` | `/api/v1/admin/alarms/export?house_id=&level=&state=&date_from=&date_to=` | тот же экспорт аварий по всем объектам для админ-панели (`alarm.export`, `admin: true`) |
| `GET` | `/api/v1/alarms/{alarm_id}/card` | аварийная карточка: параметр/порог/значение, статус квитирования и восстановления, повторы, запись обзвона (`AlarmCall`), события `OperationalEvent` по параметру с момента подъёма, действия/заметки, хронология `timeline` (поднята → события → квитирование → восстановление → обзвон/ответ → заметки); доступ по котельным (`401`/`403`/`404`) |

В серверном UI журнал (`#/log`): кнопки «Экспорт (CSV)» у аварий и у действий в серверном режиме выгружают серверные CSV с учётом выбранных фильтров (объект/состояние/тип/поиск), экспорт попадает в аудит; у каждой серверной аварии есть кнопка «Карточка» (также иконка в ленте событий на сводке) — окно с хронологией, событиями, повторами и обзвоном, кнопки «Принять» и «Карточка (CSV)». В админ-панели добавлены экспорт журнала аудита и экспорт аварий в CSV (`/admin/audit-log/export`, `/admin/alarms/export`).

### 11.1. Ограничения удалённого открытия двери

Кроме проверки прав (`OPERATE_ACCESS_POINTS`), пароля и подтверждения (`confirm=true`), сервер проверяет **до создания команды** (миграция `0008_door_limits`):

| Уровень | Настройка | Поведение и код ошибки |
|---|---|---|
| Точка доступа: запрет | `access_points.remote_open_blocked` (API/SQL/админка) | `409 DOOR_OPEN_BLOCKED` — открытие запрещено настройками точки |
| Точка доступа: окно | `remote_open_window_start`/`remote_open_window_end` (`ЧЧ:ММ`, `SHIFT_TIMEZONE`, через полночь) | `409 DOOR_OPEN_OUTSIDE_WINDOW` — вне окна; окно задаётся парой, совпадающие границы и «одна граница без второй» — `422` |
| Группа доступа | `access_points.access_group` + `users.access_group` | `403 DOOR_ACCESS_GROUP_FORBIDDEN`, если у точки и сотрудника заданы разные группы; пустая группа — без ограничения |
| График смен | `DOOR_OPEN_REQUIRE_ON_DUTY` (по умолчанию `true`) | открывать может только сотрудник на смене/дежурстве по графику (`ScheduleEntry` для его котельной или все объекты) → иначе `403 DOOR_NOT_ON_DUTY`. Правило действует для сотрудников с признаком «ведётся график смен» (`users.has_schedule=true`, чекбокс в форме пользователя) или у которых уже есть записи в графике; сотрудникам, которым график не ведётся, время не ограничивает. `OBSERVER`/`ADMIN` не входят в контур диспетчеров |
| Тихое окно | `DOOR_OPEN_QUIET_HOURS_ENABLED` (в `.env.example` `true`, в библиотечных настройках по умолчанию `false`), `DOOR_OPEN_QUIET_START`/`END` = `23:00`–`07:00`, `DOOR_OPEN_QUIET_MIN_REASON_LENGTH=15` | без `confirm_quiet_hours=true` → `409 DOOR_OPEN_QUIET_HOURS`; с подтверждением, но причиной короче 15 символов → `422 DOOR_OPEN_QUIET_REASON_TOO_SHORT` |
| Лимит частоты | `DOOR_OPEN_RATE_LIMIT_COUNT=5` за `DOOR_OPEN_RATE_LIMIT_WINDOW_SECONDS=600` (на сотрудника; `0` — без лимита) | `429 DOOR_OPEN_RATE_LIMITED` с `retry_after_seconds` в `details`; считается по БД (таблица `door_commands`, команды `open`), переживает перезапуск и работает при нескольких API-процессах; `remote-close` в лимит не входит |

Все отклонённые попытки (кроме отключённого `remote_open_enabled` и тихих окон/групп до записи) фиксируются в аудите `skud.door_open_blocked` (действие, код, причина, точка, группа, идемпотентный ключ; пароль не пишется) и не создают `DoorCommand`. В серверном UI окно удалённого открытия запрашивает `GET /api/v1/skud/door-limits` (публичные параметры ограничений + статус сотрудника: на смене/дежурстве ли он, актив ли тихое окно), показывает подсказку и при активном тихом окне — чекбокс подтверждения и требование подробной причины; сервер всё равно проверяет каждое условие сам. Админка настраивает `access_group`, `remote_open_blocked` и окно на точке, `has_schedule` и `access_group` у пользователя. Проверено интеграционными тестами `test_door_limits.py`; реальный контроллер СКУД не проверялся.

## 12. Тесты

Тесты находятся в `backend/tests`:

- `unit/test_core.py` — базовые unit-проверки;
- `unit/test_mikopbx.py` — обзвон MikoPBX: валидация `MIKO_PBX_*`, выбор номера АТС, параметры `Originate` (`external`/`internal`), классификация ответа AMI/AJAM (только явный `Originate successfully queued` — успех, с пометкой «ответ не подтверждён»), AJAM через mock HTTP, сырой AMI через локальный TCP-сервер, отключённое состояние; разбор AMI-событий `OriginateResponse`/`Hangup`;
- `unit/test_mikopbx_tts.py`, `integration/test_mikopbx_tts.py` — TTS через ModulePhraseStudio (REST-контракт, кэш фраз, честные ошибки) и `Originate` в контекст `voice_announce`;
- `security/test_security.py` — безопасность (пароли, JWT, секреты, права, отсутствие данных и селектора ролей в `/admin`);
- `integration/test_auth.py`, `test_houses_admin.py`, `test_telemetry_alarms.py`, `test_skud.py`, `test_reports_energy.py`, `test_access_ws.py`, `test_audit_fixes.py`, `test_admin_notifications.py` — интеграционные тесты на PostgreSQL;
- `integration/test_mikopbx_calls.py` — специалисты `SPECIALIST` (создание без пароля, без входа, без доступа к котельным), обзвон только активных специалистов с флагом, статус `queued`, **последовательный обзвон**: один звонок в полёте на аварию, таймаут без ответа → `no_answer` и следующий номер, подтверждение ответа через `mark_call_answered`/AMI-события останавливает эскалацию (остальные звонки `skipped`, `AlarmCall.state=answered`), аудит `notification.call`/`notification.call_answered` без секретов/телефонов, сквозной фоновый проход `run_background_once` с AJAM mock и отключённым по умолчанию состоянием;
- `integration/test_schedule.py` — график смен и дежурств: CRUD, фильтры, `/now`, перевод наивного/aware времени через `SHIFT_TIMEZONE` в UTC, валидация периода/пользователя/котельной, пересечения записей одного сотрудника (`409`), уникальность дежурного в пределах scope (`house_id`/«все объекты»), права администратора (`401`), аудит `schedule.create/update/delete` без телефонов, приоритет дежурного/сменного в `call_order` первого круга, последующие круги по `call_level`, fallback `*all*`;
- `integration/test_alarm_repeats.py` — повторы по активной неподтверждённой аварии (первичное уведомление + 3 повтора, отсутствие дублей, остановка по лимиту `max_repeats`, квитирование одиночное и пакетное с отменой звонков, восстановление и понижение до `warn` с `close_reason`, повторная эскалация `warn → alarm`), per-alarm троттлинг (второе правило не подавляется), тихое окно через полночь в `SHIFT_TIMEZONE`, отложенная отправка после окна, аварии и тестовые отправки не откладываются, аудит `alarm.repeat`/`notification.call_closed`/`notification.quiet_deferred` без телефонов и секретов;
- `integration/test_shifts.py` — приём и передача смены: `GET /shifts/current`, `POST /shifts` (`accept`/`handover`, чек-лист с обязательной отметкой, получатель, заметки), запрет второй записи в той же смене (`409` с `entity_id` в `details`), отчёт о передаче (`Report kind=shift`), JSON и CSV отчёта, RBAC (`OBSERVER` — `403` на `POST`, чужая котельная — `403`), передача по всем объектам разом, итоги смены с активной аварией и заметкой, аудит `shift.accept`/`shift.handover` без секретов, админ-журнал `/admin/shifts` (`401` без токена, `403` для пользовательского токена, `404` для неизвестной записи);
- `integration/test_door_limits.py` — ограничения удалённого открытия: запрет на точке (`409 DOOR_OPEN_BLOCKED`), окно точки (вне окна `409 DOOR_OPEN_OUTSIDE_WINDOW`, парные границы, `422` на одну границу/равные), группа доступа (`403 DOOR_ACCESS_GROUP_FORBIDDEN`, совпадение групп), график (без смены `403 DOOR_NOT_ON_DUTY`, запись на смену/дежурство разрешает, чужая котельная не считается, сотрудник без графика не ограничен, `/skud/door-limits`), тихое окно (`409 DOOR_OPEN_QUIET_HOURS`, короткая причина `422`, с подтверждением и подробной причиной разрешено), лимит частоты (`429 DOOR_OPEN_RATE_LIMITED` с `retry_after_seconds`, персональный для каждого, `remote-close` не считается), аудит `skud.door_open_blocked` без пароля;
- `integration/test_exports_card.py` — экспорт аудита CSV (`GET /api/v1/admin/audit-log/export`: фильтры `action`/`entity_type`/`entity_id`/`actor_id`/`house_id`/`date_from`/`date_to`/`q`, без технических полей, аудит `audit_log.export`), экспорт аварий CSV (`GET /api/v1/alarms/export` с фильтрами `house_id`/`level`/`state`/`date_from`/`date_to` в пределах доступных котельных и `GET /api/v1/admin/alarms/export` по всем объектам, поля квитирования/восстановления/повторов/обзвона/снимка, аудит `alarm.export`), экспорт действий (`GET /api/v1/activity/export`, аудит `activity.export`), аварийная карточка `GET /api/v1/alarms/{id}/card` (параметр/порог, хронология «поднята → события → квитирование/заметка», события журнала, обзвон, доступ по котельным, `401`/`403`/`404`);
- `integration/test_users_bulk_access.py` — п.9: фильтр пользователей по котельной (`house_id`, включая сочетание с `q` и некорректный UUID), массовое назначение `POST /api/v1/admin/users/bulk-house-access` (`add`/`remove`/`replace`, очистка `replace` с пустым списком, идемпотентность, дедупликация id, пропуск `ADMIN`/`SPECIALIST` с `role_has_no_house_access`), атомарность (неизвестный/удалённый объект — `422`, неизвестный пользователь — `404`, без частичных изменений), валидация схемы (`422`), запрет для пользовательского токена (`401`/`403`), аудит `user.house_access.update` (`source=bulk`) и `user.house_access.bulk` без паролей;
- `integration/test_demo_scenarios.py` — сценарии демо-аварий и тестовое уведомление из панели: при `DEMO_MODE=false` — `403 DEMO_MODE_DISABLED` и пустой каталог; с `DEMO_MODE=true` — полная цепочка «сценарий → `ingest_samples` → `Alarm`/`OperationalEvent`/outbox → `run_background_once` → доставки e-mail (мок SMTP) и звонок (мок AJAM/AMI с TTS) → `POST /alarms/{id}/ack` (эскалация закрыта, `close_reason=acked`) → сброс (параметр = `base_value`, авария `is_active=false`, `alarm.cleared`, повторный запуск создаёт новую аварию)», права (`OBSERVER` — `403`, чужая котельная — `403`), только симулированные параметры (реальный ПЛК — `409 SCENARIO_REAL_PARAMETER`), журнал действий и аудит `demo_scenario.start`/`reset` без секретов; `POST /api/v1/notification-deliveries/test` — `401` без токена, `403` для `OBSERVER`, валидация `422`, честная ошибка при пустом `SMTP_HOST`, доставка e-mail (мок) и звонок MikoPBX (мок, пустой номер — все специалисты), аудит `notification.test_send` без получателя/текста/секретов;
- `integration/test_infrastructure.py` — п.10 «Инфраструктура»: плановое и ручное резервное копирование PostgreSQL (`pg_dump -Fc` + `.sha256` в указываемый каталог `BACKUP_DIR`, ротация по `BACKUP_KEEP_COUNT` без удаления посторонних файлов, ежедневное расписание `BACKUP_SCHEDULE_TIME` в `SHIFT_TIMEZONE`, понятные ошибки и `backup.failed` при пустом/некорректном/недоступном каталоге и UNC-пути), проверенный сценарий восстановления через `scripts.restore_backup` в отдельную БД `boiler_restore_test` (отказ перезаписи рабочей БД без `--allow-overwrite`, отказ при отсутствующем файле и несовпадении SHA-256, проверка `alembic_version == 0010_infrastructure`, объектов, параметров, аварий, пользователей и триггера неизменяемости `audit_log`, повторное чистое восстановление `--clean`), мониторинг `/health/ready` (однократная тревога `health.degraded`, уведомление по правилу `health` без подавления тихим окном и `health.recovered` при падении/восстановлении Redis; прямая аварийная отправка через мок SMTP и дозапись аудита при падении/восстановлении PostgreSQL), бесшовная ротация `JWT_SECRET` (`JWT_PREVIOUS_SECRETS` для access- и playback-токенов, отзыв сессий `revoke-all`), ротация `CONNECTION_ENCRYPTION_KEY` (`CONNECTION_ENCRYPTION_PREVIOUS_KEYS`, `dry_run` и атомарная перешифровка камер и контроллеров СКУД без утечки секретов) и процедура обязательной/самостоятельной смены паролей (`403 PASSWORD_CHANGE_REQUIRED` до смены временного пароля);
- `integration/test_acceptance_live.py` — приёмочный тест через реальный процесс uvicorn (порт 18091): админ-вход, `/full`, пользователи и роли, симулятор, WebSocket, сохранность после перезапуска.

Интеграционные тесты используют PostgreSQL, а не SQLite-замену. `TEST_DATABASE_URL` должен указывать на отдельную тестовую БД: `conftest.py` пересоздаёт схему `public` и накатывает Alembic. Не направляйте тесты на production-БД.

```bash
cd backend
pip install -e ".[dev]"

# Создайте отдельную БД, например:
# createdb -U boiler boiler_test

# Linux/macOS:
export TEST_DATABASE_URL="postgresql+asyncpg://boiler:boiler_dev_only@localhost:5432/boiler_test"
export PYTHONUTF8=1
pytest

# Windows PowerShell:
$env:TEST_DATABASE_URL = "postgresql+asyncpg://boiler:boiler_dev_only@localhost:5432/boiler_test"
$env:PYTHONUTF8 = "1"
pytest

# Отдельный live-тест (порт 18091 должен быть свободен)
pytest tests/integration/test_acceptance_live.py
```

В среде разработки последний полный прогон на PostgreSQL 19 дал **141 passed** (включая live-тест, тесты последовательного обзвона/подтверждения ответа, TTS, графика смен, повторов и тихого окна, приёма и передачи смены, ограничений удалённого открытия дверей, экспортов и карточки аварии, мониторинга источников/ПЛК, демо-сценариев и тестового уведомления из панели, фильтра пользователей по котельной и массового назначения доступа, а также инфраструктуры: резервного копирования/восстановления, мониторинга `/health/ready`, ротации ключей и процедуры смены паролей). Для проверки миграций отдельно: `alembic upgrade head` и `alembic current` (миграции `0001_initial` → `0010_infrastructure` проверены на PostgreSQL 19, включая `downgrade 0009_source_monitoring` и повторный `upgrade head`). В `conftest.py` автофикстура возвращает после каждого теста флаги адаптеров, бэкапов, health-мониторинга и ключей к значениям по умолчанию (реальные адаптеры в тестах остаются выключены). В `test_audit_fixes.py::test_energy_below_efficiency_creates_notification` тестовые отсчёты помечены источником `simulator`, чтобы их не перекрыл посторонний тик симулятора (параметры котельной создаются в режиме `real`).

> В `docker-compose.yml` порт PostgreSQL не опубликован на хост. Для тестов с PostgreSQL из Compose опубликуйте порт `5432` в локальной конфигурации или запускайте тесты против отдельного локального PostgreSQL, как в примере выше.

## 13. Инфраструктура: резервное копирование PostgreSQL, восстановление, мониторинг `/health/ready`, ротация ключей и смена паролей

### 13.1. Резервное копирование по расписанию в указываемый каталог

Сервис `app/services/backup.py` выполняет резервное копирование PostgreSQL в кастомном формате (`pg_dump -Fc --no-owner --no-privileges`) с атомарной записью (`.part` → проверка заголовка `PGDMP` → подсчёт SHA-256 → `<имя>.dump` + `<имя>.dump.sha256`), ротацией старых копий и записью в таблицу `backup_runs` и журнал аудита (`backup.created` / `backup.failed`, без паролей и `DATABASE_URL`).

Настройка в `backend/.env`:

```ini
BACKUP_ENABLED=true
# Сетевой UNC-каталог (Windows / SMB) или локальный путь / смонтированный том контейнера:
BACKUP_DIR=\\xxx.xxx.xxx.xxx\каталог_резервного_копирования
# Ежедневный запуск в 03:00 по SHIFT_TIMEZONE (либо пусто -> каждые BACKUP_INTERVAL_SECONDS):
BACKUP_SCHEDULE_TIME=03:00
BACKUP_INTERVAL_SECONDS=86400
BACKUP_KEEP_COUNT=14
BACKUP_KEEP_DAYS=30
BACKUP_TIMEOUT_SECONDS=600
# Если pg_dump / pg_restore не в системном PATH:
BACKUP_PG_BIN_DIR=
```

- При работе службы под Windows учётная запись службы должна иметь права записи на сетевую шару `\\xxx.xxx.xxx.xxx\каталог_резервного_копирования`. При работе в Docker на Linux смонтируйте SMB/CIFS-шару хоста в `/app/var/backups` и укажите `BACKUP_DIR=/app/var/backups` (в `backend/Dockerfile` установлен `postgresql-client`).
- Ротация затрагивает только файлы шаблона `boiler_*Z*.dump` и их `.sha256`; посторонние файлы в сетевом каталоге никогда не удаляются.
- Ручной запуск: кнопка **«Создать резервную копию»** во вкладке **«Инфраструктура»** админ-панели (`POST /api/v1/admin/infrastructure/backups/run`) или CLI:

```bash
cd backend
python -m scripts.run_backup
# или с явным каталогом:
python -m scripts.run_backup --dir "\\\\xxx.xxx.xxx.xxx\\каталог_резервного_копирования"
```

### 13.2. Проверенный сценарий восстановления (`scripts.restore_backup`)

Перед началом восстановления утилита `backend/scripts/restore_backup.py` проверяет наличие файла, сигнатуру `PGDMP`, совпадение контрольной суммы SHA-256 с `<имя>.dump.sha256` и оглавление архива (`pg_restore --list`), поэтому повреждённый архив отбрасывается **до** очистки целевой БД. Перезапись рабочей `DATABASE_URL` запрещена без явного флага `--allow-overwrite`.

```bash
cd backend

# 1. Проверить целостность последнего дампа в BACKUP_DIR без восстановления:
python -m scripts.restore_backup --latest --verify-only

# 2. Тестовое восстановление последнего дампа в отдельную проверочную БД (рекомендуется регулярно):
python -m scripts.restore_backup --latest \
  --target-url "postgresql://boiler:ПАРОЛЬ@localhost:5432/boiler_verify" \
  --create-db

# 3. Боевое восстановление в рабочую БД (предварительно остановите api / worker / beat / simulator):
# docker compose stop api worker beat simulator
python -m scripts.restore_backup --latest \
  --target-url "postgresql://boiler:ПАРОЛЬ@localhost:5432/boiler" \
  --allow-overwrite
# docker compose start api worker beat simulator
```

Ручной вариант через контейнеры Docker Compose также остаётся доступен:

```bash
docker compose exec -T postgres pg_dump -U boiler -Fc --file=/tmp/boiler.dump boiler
docker compose cp postgres:/tmp/boiler.dump ./boiler.dump

docker compose stop api worker beat simulator
docker compose cp ./boiler.dump postgres:/tmp/boiler.dump
docker compose exec -T postgres pg_restore -U boiler -d boiler --clean --if-exists /tmp/boiler.dump
docker compose start api worker beat simulator
```

Снимки камер хранятся отдельно в volume `snapshots` (или в S3) и в дамп PostgreSQL не входят — их следует копировать отдельно.

### 13.3. Проверка `/health/ready` в мониторинге и тревоги при падении PostgreSQL / Redis

- **Внешний мониторинг (Zabbix / Prometheus Blackbox / Uptime Kuma):** опрашивайте `GET /health/ready`. При доступности PostgreSQL и Redis возвращается `200 OK` (`{"status":"ok","postgres":"ok","redis":"ok","postgres_latency_ms":...,"redis_latency_ms":...}`); при отказе любой зависимости — `503 Service Unavailable` (`status: "degraded"` и имя класса ошибки без утечки DSN/паролей).
- **Встроенный фоновый мониторинг (`HEALTH_MONITOR_ENABLED=true`):** задача `health_ready_check` (Celery beat и in-process планировщик) проверяет `/health/ready` каждые `HEALTH_MONITOR_INTERVAL_SECONDS` секунд:
  - при падении **Redis** (PostgreSQL доступен) в `system_health_states` фиксируется переход в `degraded`, по активным объектам создаётся `OperationalEvent(kind="health_degraded", severity="alarm")`, в журнал аудита пишется `health.degraded`, и отправляется уведомление по правилу `health` (не откладывается тихим окном). Повторные проверки не дублируют тревогу; при восстановлении создаётся `health.recovered` с длительностью простоя;
  - при падении **PostgreSQL** (БД недоступна для записи) инцидент фиксируется в памяти процесса и критическом логе, выполняется прямая аварийная отправка через SMTP на `HEALTH_ALERT_FALLBACK_EMAILS` и закэшированных получателей правила `health`, а сразу после восстановления PostgreSQL история `health.degraded` + `health.recovered` автоматически дозаписывается в `audit_log` и `system_health_states`.

### 13.4. Ротация `JWT_SECRET` и `CONNECTION_ENCRYPTION_KEY`

**Плавная ротация `JWT_SECRET` (без разрыва текущих сессий):**
1. Сгенерируйте новый секрет (`python -c "import secrets; print(secrets.token_hex(48))"`).
2. Поместите прежний секрет в `JWT_PREVIOUS_SECRETS`, а новый — в `JWT_SECRET`, перезапустите сервисы. Новые access- и playback-токены подписываются новым секретом, ранее выданные продолжают приниматься до истечения их TTL (`ACCESS_TOKEN_TTL_SECONDS`, по умолчанию 10 мин).
3. Через 10–15 минут очистите `JWT_PREVIOUS_SECRETS` и перезапустите сервисы.
4. **При компрометации ключа (экстренная ротация):** задайте новый `JWT_SECRET`, оставьте `JWT_PREVIOUS_SECRETS` пустым и отзовите все refresh-сессии кнопкой **«Отозвать сессии пользователей»** во вкладке «Инфраструктура» (`POST /api/v1/admin/infrastructure/sessions/revoke-all`) или командой `python -m scripts.rotate_keys --revoke-sessions`.

**Ротация `CONNECTION_ENCRYPTION_KEY` (секреты подключений камер и контроллеров СКУД, AES-GCM):**
1. Сгенерируйте новый 32-байтный ключ (`python -c "import os,base64; print(base64.b64encode(os.urandom(32)).decode())"`).
2. Перенесите текущий ключ в `CONNECTION_ENCRYPTION_PREVIOUS_KEYS`, новый запишите в `CONNECTION_ENCRYPTION_KEY`, перезапустите сервисы.
3. Проверьте и выполните атомарную перешифровку из вкладки **«Инфраструктура»** админ-панели (**«Перешифровать секреты подключений»**) или через CLI:
   ```bash
   cd backend
   python -m scripts.rotate_keys --dry-run
   python -m scripts.rotate_keys
   ```
4. Убедитесь, что `needs_reencrypt_total = 0` (`python -m scripts.rotate_keys --status`), удалите `CONNECTION_ENCRYPTION_PREVIOUS_KEYS` из `.env` и перезапустите сервисы. В журнал аудита записывается `security.reencrypt_connections` только с коротким отпечатком ключа и счётчиками записей (сами ключи и параметры подключений не логируются).

### 13.5. Процедура смены паролей

- **Самостоятельная смена пароля:** кнопка **«Пароль»** в верхней панели `/dashboard` (`POST /api/v1/auth/user/change-password`) и кнопка **«Сменить пароль»** в шапке `/admin` (`POST /api/v1/auth/admin/change-password`). Требуется текущий пароль; новый пароль — не менее 8 символов и должен отличаться от текущего. После смены все активные сессии пользователя отзываются (`revoked_reason=password_changed`), пишется аудит `auth.password_changed` без паролей.
- **Принудительная смена временного пароля (`must_change_password=true`):** выставляется автоматически при сбросе пароля администратором (`POST /api/v1/admin/users/{id}/reset-password`) и при создании пользователя с флажком «Потребовать смену пароля при первом входе». Пока флаг активен, все защищённые рабочие эндпоинты и WebSocket возвращают `403 PASSWORD_CHANGE_REQUIRED`; страницы `/login`, `/admin/login`, `/dashboard` и `/admin` сразу переводят пользователя на форму установки нового личного пароля.

## 14. Внешние адаптеры: подключение, проверенные и непроверенные соединения

### 14.1. Как подключать

- **Телеметрия реального источника** — предпочтительный проверенный путь: `POST /api/v1/integrations/{source_code}/telemetry/batch` (раздел 10) с ключом источника, привязанным к котельным, и `source_tag`, совпадающими с параметрами объектов. Параметры реального ПЛК помечаются `simulator_mode="real_plc"`: сценарии демо-аварий и симулятор их не трогают.
- **СКУД реального контроллера** — события через `POST .../skud/events`, состояния через `POST .../skud/states`; для реальных команд дверей адаптер должен быть настроен и включён `SKUD_REAL_COMMANDS_ENABLED=true`. Пока используется `SKUD_ADAPTER=perco`, `SKUD_PERCO_BASE_URL` и `adapter_type=perco`; адаптер **не содержит выдуманных URL PERCo**: без официальной документации API он возвращает `unknown`/`failed` и никогда не сообщает физический успех.
- **OpenSCADA (read-only)** — `OPENSCADA_ADAPTER_ENABLED=true`, `OPENSCADA_BASE_URL`, `OPENSCADA_USERNAME`, `OPENSCADA_PASSWORD`. Адаптер умеет проверить доступность `OPENSCADA_BASE_URL` (`health`), но не выдумывает конечные точки чтения: `read()` вернёт ошибку «документированные конечные точки OpenSCADA не настроены», пока они не реализованы по официальной документации.
- **Камеры (MediaMTX / go2rtc)** — `CAMERA_ADAPTER=media_mtx` или `go2rtc`, `CAMERA_GATEWAY_URL` (базовый URL шлюза). Адаптер проверяет `/v3/paths/list` (MediaMTX) или `/api/streams` (go2rtc), выдаёт краткоживущие ссылки воспроизведения WebRTC (без возврата `rtsp://` и секретов): имя потока берётся из `connection["code"]` (код камеры), например `{CAMERA_GATEWAY_URL}/webrtc/CAM-B01` для MediaMTX или `{CAMERA_GATEWAY_URL}/api/webrtc?src=CAM-B01` для go2rtc. Демо-камеры получают ссылку `/api/v1/cameras/simulated-stream?...&token=...`, которая отдаёт SVG-кадр только по действующему playback-токену этой камеры. Проверка состояния камер выполняется в фоне (`camera_healthcheck`, таймаут + экспоненциальный backoff, раздел 7.3). Реальные RTSP-потоки в браузерном демо не проверялись. Снимки: `SNAPSHOT_STORAGE=local` с `SNAPSHOT_LOCAL_DIR` или S3-совместимое хранилище (`S3_*`).
- **E-mail** — `EMAIL_ADAPTER=smtp`, `SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME`, `SMTP_PASSWORD`, `SMTP_FROM`, `SMTP_USE_TLS`. При пустом `SMTP_HOST` доставка не выполняется и получает явный статус ошибки; реальный SMTP не проверялся.
- **MAX** — `MAX_ADAPTER=disabled` по умолчанию. При `api` с `MAX_API_BASE_URL` и `MAX_API_TOKEN` адаптер всё равно не содержит выдуманных конечных точек и возвращает ошибку до появления официальной документации API; реальная отправка не проверялась.
- **Обзвон MikoPBX** — `MIKO_PBX_ENABLED=false` по умолчанию. При включении: `MIKO_PBX_TRANSPORT=ajam|ami`, `MIKO_PBX_HOST`, `MIKO_PBX_USERNAME`, `MIKO_PBX_PASSWORD` (пользователь AMI MikoPBX с правом `originate`), `MIKO_PBX_FROM_NUMBERS` (один из указанных номеров АТС выбирается по получателю), `MIKO_PBX_ORIGINATE_MODE=external|internal`. Подробная настройка АТС, ограничения и что именно проверено — в разделе 16.
- **Симуляторы** — `SIMULATOR_ENABLED=true`, `SIMULATOR_INTERVAL_SECONDS`, `scripts.simulate`, `SKUD_ADAPTER=simulator` (по умолчанию). Симулированные данные и команды помечаются `simulated=true`/`X-Simulated: true`.
- **Reverse proxy, HTTPS и mTLS (опция развёртывания)** — backend работает по HTTP внутри сети за nginx/Traefik/Caddy; прокси завершает TLS, пересылает `X-Forwarded-Proto: https` (тогда backend добавляет HSTS, раздел 7.1) и при необходимости требует клиентские сертификаты (mTLS: `ssl_verify_client on` + `ssl_client_certificate` в nginx или `clientAuth` в Traefik). В backend отдельной настройки mTLS нет; `COOKIE_SECURE=true` и реальные `TRUSTED_HOSTS`/`CORS_ORIGINS` задаются в `backend/.env`. Настроенный HTTPS/mTLS-прокси не проверялся в среде разработки (см. ниже).

**Правила уведомлений по умолчанию:** в серверной БД семь правил — `alarm` (аварии, e-mail), `call` (обзвон специалистов MikoPBX при аварии), `warn` (предупреждения, e-mail), `skud` (отказ/аномалии СКУД, e-mail), `energy` (энергоэффективность: удельный расход газа > 130 м³/Гкал или КПД < 80 %, e-mail), `source` (нет данных с ПЛК, e-mail, без throttle — тревоги разных источников не подавляют друг друга), `health` (инфраструктура: недоступность PostgreSQL / Redis по `/health/ready`, e-mail, без throttle и без подавления тихим окном). В автономном демо `index.html` (без сервера) показываются **4** правила (`alarm`, `warn`, `door`, `energy`) — без серверного обзвона MikoPBX; `door` там заменяет серверное `skud`.

### 14.2. Проверено и не проверено

**Проверено в ходе разработки:**

- PostgreSQL 19: миграции `0001_initial` → `0002_specialists_call` → `0003_camera_health` → `0004_call_confirm` → `0005_schedule` → `0006_alarm_repeats` → `0007_shift_handover` → `0008_door_limits` → `0009_source_monitoring` → `0010_infrastructure`, идемпотентный `seed_demo`, `seed_admin`, полный набор тестов (**141 passed**) на реальном PostgreSQL, включая live-процесс uvicorn, симулятор, WebSocket и перезапуск.
- Последовательный обзвон и подтверждение ответа (миграция `0004_call_confirm`): звонки идут строго по одному на аварию, круг эскалации из `NOTIFY_CALL_ESCALATION`, таймаут `NOTIFY_CALL_STEP_SECONDS` → `no_answer`, ответ по AMI-событиям (`OriginateResponse`/`Hangup`/`answer`) → `answered` и отмена остальных номеров (`skipped`), исчерпание → `exhausted`, журнал `/api/v1/admin/alarm-calls`; проверено интеграционными тестами на PostgreSQL и local TCP/HTTP-моках AMI/AJAM, **реальная АТС и реальные AMI-события не проверялись** (раздел 16.4).
- График смен и дежурств (миграция `0005_schedule`): модель `ScheduleEntry`, API `/api/v1/admin/schedule` + `/now`, вкладка «График смен» в `/admin`, проверка пересечений записей сотрудника и единственности дежурного в scope, приоритет дежурного/сменного в первом круге обзвона, `call_order` в `NotificationDelivery`, аудит без персональных данных — проверено интеграционными тестами `test_schedule.py`.
- Повторы по необработанным авариям и тихое окно (миграция `0006_alarm_repeats`): поля повторов в `alarms`, `notification_deliveries.alarm_id`/`repeat_index`, `alarm_calls.close_reason`; `services/alarm_repeats.py` и `services/quiet_hours.py`; остановка повторов и обзвона при квитировании (включая пакетное), восстановлении, понижении до `warn`, по лимиту; отложенная отправка некритичных уведомлений `warn`/`skud`/`energy` до конца тихого окна (окно через полночь в `SHIFT_TIMEZONE`), аварии и тестовые отправки не откладываются; аудит без телефонов и текста — проверено интеграционными тестами `test_alarm_repeats.py` на PostgreSQL 19.
- Приём и передача смены (миграция `0007_shift_handover`): модель `ShiftHandover`, API `/api/v1/shifts` (`/current`, `POST`, журнал, запись, JSON и CSV отчёта о передаче) и `/api/v1/admin/shifts`; серверные чек-листы, запрет повторной записи в ту же смену (`409`), сменный отчёт `Report(kind=shift, state=handover)` со сводкой (объекты, активные аварии, действия, заметки), RBAC (`DISPATCHER`/`SUPERVISOR` — запись, `OBSERVER` — только просмотр), панель «Приём и передача смены» на странице «Сменный отчёт» серверного UI и вкладка «Смены» в админ-панели, аудит `shift.accept`/`shift.handover` — проверено интеграционными тестами `test_shifts.py` на PostgreSQL 19.
- Ограничения удалённого открытия двери (миграция `0008_door_limits`): запрет/окно/группа точки доступа, признак «ведётся график» и группа сотрудника, проверка «на смене/дежурстве» по `ScheduleEntry`, тихое окно с подтверждением и подробной причиной, лимит частоты открытий на сотрудника (по БД); `GET /api/v1/skud/door-limits`, коды `DOOR_OPEN_BLOCKED`, `DOOR_OPEN_OUTSIDE_WINDOW`, `DOOR_ACCESS_GROUP_FORBIDDEN`, `DOOR_NOT_ON_DUTY`, `DOOR_OPEN_QUIET_HOURS`, `DOOR_OPEN_QUIET_REASON_TOO_SHORT`, `DOOR_OPEN_RATE_LIMITED`, аудит `skud.door_open_blocked`; UI-подсказки и чекбокс подтверждения в окне открытия, поля в админке — проверено интеграционными тестами `test_door_limits.py` на PostgreSQL 19.
- Мониторинг источников данных/ПЛК (миграция `0009_source_monitoring`): поля `integration_credentials` (`last_heartbeat_at`, `last_telemetry_at`, `last_error_*`, счётчики запросов/успехов/ошибок/отказов аутентификации/heartbeat/пакетов/отсчётов, `monitor_enabled`, `no_data_timeout_seconds`, `alert_state`, `alert_raised_at`/`alert_resolved_at`), правило уведомлений `source`, сервис `services/source_monitoring.py`, `POST /api/v1/integrations/{source_code}/heartbeat` (действующий ключ без дополнительного scope; heartbeat не заменяет телеметрию и не снимает тревогу), счётчики и ошибки аутентификации/валидации/лимита пакета, фоновая проверка `check_sources` в `run_background_once` и `publish_outbox` до публикации outbox, однократная тревога «Нет данных с ПЛК» (`source_no_data` по каждой привязанной котельной, одно `notification.requested` с `event_type=source`, аудит `source.no_data`), автоподтверждение при возобновлении принятой телеметрии/отключении ключа/мониторинга/снятии привязки (аудит `source.no_data_resolved` с причиной), `GET/PATCH /api/v1/admin/integration-sources` (+ `/{id}`) и пользовательский `GET /api/v1/integration-sources` с фильтром по доступным котельным, вкладка «Источники» в админ-панели; секреты/`token_hash` не возвращаются и не пишутся в аудит — проверено интеграционными тестами `test_source_monitoring.py` на PostgreSQL 19 (без реального ПЛК).
- Демо-данные и тестовые сценарии (шаг 8, без новых миграций): тестовое уведомление из серверной панели (`POST /api/v1/notification-deliveries/test`, общий сервис `send_test_deliveries`, модалка в `#/notify`, реальная отправка e-mail/звонка через адаптеры, `403` для `OBSERVER` и чужая котельная для сценариев, аудит `notification.test_send` без получателя и текста) и учебные сценарии демо-аварий (`/api/v1/demo/scenarios`, `start`, `reset`; только при `DEMO_MODE=true` и для симулированных параметров; цепочка авария → события/outbox → доставки и последовательный обзвон → квитирование → восстановление; панель в `#/notify`) — проверено интеграционными тестами `test_demo_scenarios.py` на PostgreSQL 19 с моками SMTP и AJAM/AMI (реальные SMTP и MikoPBX не использовались). Дополнительно выполнен ручной smoke на реальном процессе uvicorn (`DEMO_MODE=true`, `SIMULATOR_ENABLED=true`, временная БД): `seed_demo`, вход `demo.dispatcher`/`demo.observer`, каталог 8 сценариев по 6 объектам, запуск «Падение давления газа» (1.2 кПа, авария), фоновый планировщик создал e-mail-доставки (честная ошибка без `SMTP_HOST`), авария удержалась после нескольких тиков симулятора, квитирование, сброс (2.48, `normal`, повторной аварии нет), тестовое уведомление `202` → `retrying` с пояснением про `SMTP_HOST`, `403` для `OBSERVER`, запись в журнал действий, `/dashboard` содержит новые панель и модалку. Браузерный (CDP) прогон новых элементов не выполнялся (headless-браузер в среде не запускался).
- Интерфейс п.9 (без новых миграций): фильтр пользователей по котельной `GET /api/v1/admin/users?house_id=…` и массовое назначение `POST /api/v1/admin/users/bulk-house-access` (режимы `add`/`remove`/`replace`, пропуск `ADMIN`/`SPECIALIST`, атомарность, аудит `user.house_access.update`/`user.house_access.bulk`) — проверено интеграционными тестами `test_users_bulk_access.py` на PostgreSQL 19; в админ-панели вкладка «Пользователи и мои объекты» (фильтр по объекту, чипы котельных, массовое назначение, поиск объекта в модалке) и страница «Статусы источников» (сводные карточки, поиск, фильтр по статусу, `status_counts` в API); в оперативной сводке карточка объекта показывает контрастную плашку «НЕТ СВЯЗИ С ОБЪЕКТОМ» и «Последнее обновление: ДД.ММ.ГГГГ ЧЧ:ММ:СС» (в серверном режиме — по `last_seen_at`, в демо — часы симулятора и демо-кнопка «Имитировать потерю связи»). Синтаксис JS проверен esprima, `dashboard.html` пересобран, но браузерный/CDP-прогон этих элементов не выполнялся.
- Инфраструктура п.10 (миграция `0010_infrastructure`): резервное копирование PostgreSQL (`pg_dump -Fc` + `.sha256`, расписание по интервалу и по `BACKUP_SCHEDULE_TIME`, ротация по количеству, обработка ошибок UNC/недоступного каталога) и полное восстановление через `scripts.restore_backup` (`pg_restore`) в отдельную БД `boiler_restore_test` со сверкой SHA-256, схемы `0010_infrastructure`, данных и триггера неизменяемости `audit_log` — проверено автотестами `test_infrastructure.py` на локальном PostgreSQL 19 и локальных каталогах (**реальная удалённая SMB/UNC-шара в сети не проверялась**, так как сетевая шара в среде разработки отсутствует); мониторинг `/health/ready` и тревоги `health.degraded`/`health.recovered` при падении/восстановлении Redis и PostgreSQL проверены на моках отказов Redis/PostgreSQL и моке SMTP-канала; ротация `JWT_SECRET` (`JWT_PREVIOUS_SECRETS`, отзыв сессий), ротация `CONNECTION_ENCRYPTION_KEY` (перешифровка камер и контроллеров СКУД) и обязательная/самостоятельная смена паролей (`403 PASSWORD_CHANGE_REQUIRED`) проверены интеграционными тестами `test_infrastructure.py`, синтаксис JS (`admin.js`, `login.html`, `index.html`) проверен esprima (браузерный CDP-прогон новых форм не выполнялся).
- Закрытие 11 пунктов аудита (новые тесты в `tests/integration/test_audit_fixes.py` и `tests/security/test_security.py`): админ-API и вкладка правил уведомлений; рабочие правила `skud`/`energy` (доставка через outbox с throttle); фоновый healthcheck камер с таймаутом и экспоненциальным backoff (`0003_camera_health`); `test-connection` камер и контроллеров как фоновая задача (202 + `/test-connection/status`) с таймаутом и аудитом; воспроизведение камер (`simulated-stream` только по подписанному playback-токену, `GatewayCameraAdapter` использует код потока); идемпотентность `skud/states` и `camera/states` по `Idempotency-Key` (`replayed: true`, без дублей `CameraEvent`); `reports/shift/pdf` закрыт авторизацией и scope; `start.bat --demo` включает `SIMULATOR_ENABLED=true`; аудит интеграционных изменений состояний (`access_event.ingest`, `access_point.state_update`, `access_controller.state_update`, `camera.state_update`) с безопасными `before`/`after`; заголовки безопасности и HSTS для HTTPS; обновлён README (mTLS, заголовки, 5 правил vs 4 в автономном демо).
- REST API и входы admin/user, раздельные cookie, роли и ограничения доступа к объектам, идемпотентность телеметрии/СКУД/команд дверей, аудит без секретов.
- Обзвон MikoPBX: адаптер AJAM/AMI проверен unit-тестами с mock HTTP и локальным TCP-сервером (реальная АТС не использовалась), фоновый проход `run_background_once` с мок-AJAM, запись `queued` («вызов инициирован, ответ не подтверждён»), отключённое по умолчанию состояние (`MIKO_PBX_ENABLED=false`) даёт честную ошибку/ожидание, а не успех; специалисты `SPECIALIST` и журнал доставки проверены интеграционными тестами и CDP smoke (админка: столбцы «Телефон»/«Обзвон», роль `SPECIALIST` в модалке; `/dashboard`: правила из `/api/v1/notification-rules`, чекбокс «Обзвон (MikoPBX)», журнал доставки с сервера; на момент CDP smoke было 5 правил, после добавления правила `source` сервер отдаёт 6 — UI правил проверен интеграционными тестами, повторный CDP smoke не выполнялся).
- `start.bat --migrate-only` и локальный запуск `start.bat --demo --no-open` на Windows (PostgreSQL 19, порт 55432): API `/health/live` 200, `/openapi.json` — 150 операций / 123 пути (актуальная сборка); автономный `file://` по-прежнему показывает 12 карточек и 4 правила с новым чекбоксом обзвона; `build_dashboard.py --check` и `git diff --check` чистые, интеграционные тесты на PostgreSQL — 141 passed (после п.10), браузерный smoke новых модалок/вкладки не повторялся.
- Серверный режим `dashboard.html` (генерируется из `index.html`) в headless Chrome (CDP): загрузка `/dashboard`, вход `demo.dispatcher`/`demo.observer`, карточки/разделы/вкладки, СКУД-модалка, заметки, аварии и квитирование, снимок, автозакрытие двери, скрытие демо-элементов, отсутствие токенов в `localStorage`/`sessionStorage`; автономный `file://` режим — 12 карточек без ошибок консоли.
- Интеграционный API с реальными HTTP-запросами (в автотестах), JWT/refresh-ротация, WS-тикеты и закрытие `4401`.

**Не проверено (требует реального стенда/оборудования):**

- Docker Compose целиком (`docker compose up --build`, сервисы worker/beat/simulator) — Docker Compose не был установлен в среде разработки; конфигурация подготовлена, но в реальном Compose-стенде не запускалась.
- Реальный PERCo (контроллер, API, команды дверей), реальный OpenSCADA/ПЛК (источник телеметрии, отправка heartbeat с контроллера, реальные пропуски данных), реальный MAX, реальный SMTP-сервер (тестовое уведомление из панели и из админки проверено на моке SMTP-канала; без `SMTP_HOST` фиксируется честная ошибка).
- Реальный видеошлюз MediaMTX/go2rtc, RTSP-камеры и S3-хранилище снимков; воспроизведение WebRTC в браузере.
- HTTPS-прокси и mTLS (nginx/Traefik/Caddy с сертификатами), `COOKIE_SECURE=true` на реальном домене, production-нагрузка и реальные интеграционные ключи заказчика; заголовки безопасности и HSTS проверены только на уровне ASGI-приложения (unit/интеграционные тесты).
- Реальная АТС MikoPBX (AJAM/AMI, `Originate` на внешний номер, дозвон и ответ абонента, CDR, сценарий с `internal-originate`): проверялись только протокол на mock-транспорте и логика backend; реальный звонок не выполнялся.
- Ветка `start.bat --docker` в реальном Docker Compose (в среде разработки Docker Compose не установлен).

## 15. Подключение текущего фронтенда

### 15.1. Базовый URL и режимы

- Открытие `index.html` по `file://`, на GitHub Pages или по любому пути, кроме `/dashboard`/`/dashboard/`, по `http(s)` включает **автономное демо** (12 объектов, демо-роль, имитация, локальный архив, погода Open-Meteo). Дизайн не изменён.
- На сервере `GET /dashboard` отдаёт собственную HTML проекта (`backend/app/web/templates/dashboard.html`, сгенерированную из `index.html`); при `location.protocol` `http:`/`https:` и `pathname` `/dashboard` или `/dashboard/` включается серверный режим. Демо `index.html` в корне не изменяется и на GitHub Pages работает как раньше.
- `API_BASE = '/api/v1'` — тот же origin, что и `/dashboard`; хардкода хоста нет. WebSocket использует `ws://`/`wss://` от текущего origin. При публикации за reverse proxy проксируйте `/api/v1`, `/api/v1/ws`, `/login`, `/admin`, `/dashboard`, `/static` на API-сервис.
- Токен доступа хранится только в памяти JS; refresh — в HttpOnly `SameSite=Strict` cookie; на `401` выполняется single-flight `POST /auth/user/refresh` и повтор запроса.
- В серверном режиме скрыты/отключены: демо-переключатель роли, кнопки симуляции, пауза, демо-уведомления и переключение ГТУ; роль, ФИО и `house_ids` берутся из `/auth/user/me`; при отсутствии сессии показывается оверлей «Требуется вход» со ссылкой на `/login`.

### 15.2. Оба входа

| Страница | Запрос входа | Cookie | Успешный переход | Дальнейшая загрузка |
|---|---|---|---|---|
| `/login` | `POST /api/v1/auth/user/login` (`login`, `password`) | `bh_user_refresh` (`Path=/api/v1/auth/user`) | `/dashboard` | `POST /api/v1/auth/user/refresh` → `GET /api/v1/auth/user/me` → снимки REST |
| `/admin/login` | `POST /api/v1/auth/admin/login` (`login`, `password`) | `bh_admin_refresh` (`Path=/api/v1/auth/admin`) | `/admin` | `admin.js`: `POST /api/v1/auth/admin/refresh` → админ-API с Bearer в памяти |

Админ-панель и `/login` используют `fetch` с `credentials: 'same-origin'`, access-токен не сохраняют в `localStorage`/`sessionStorage` (и `login.html` также не пишет его в `sessionStorage`). Выход пользователя — `POST /api/v1/auth/user/logout` с последующим переходом на `/login`.

### 15.3. REST-снимки при загрузке `/dashboard`

После успешного `/auth/user/refresh` и `/auth/user/me` фронтенд загружает:

- `GET /api/v1/houses` — список доступных котельных с координатами карты, статусами, счётчиками и агрегатами;
- `GET /api/v1/houses/{id}` для выбранных/всех доступных объектов — котлы, параметры, камеры, точки доступа, СКУД, ГТУ, энергопотребление;
- `GET /api/v1/events?limit=300`, `GET /api/v1/alarms?page_size=300`, `GET /api/v1/activity?limit=300`, `GET /api/v1/shift-notes?limit=200`;
- `GET /api/v1/skud/access-points`, `GET /api/v1/skud/events?limit=200`, `GET /api/v1/skud/presence`, `GET /api/v1/skud/summary`, `GET /api/v1/skud/commands?limit=100`;
- `GET /api/v1/notification-rules`;
- `GET /api/v1/notification-deliveries?limit=100` — журнал доставки уведомлений (E-mail, MAX, обзвон MikoPBX) с флагом `call_status` (`enabled`, `configured`, `transport` без секретов и адреса АТС).

При переподключении WS и событиях `subscribe`/`refresh` сервер присылает `snapshot` для сверки состава объектов и активных аварий; при изменении состава котельных фронтенд перезагружает снимок.

### 15.4. WebSocket-тикеты и события

```bash
curl -s -X POST -H "Authorization: Bearer $USER_TOKEN" \
  http://localhost:8000/api/v1/auth/user/ws-ticket
# {"ticket":"<одноразовый_тикет>","expires_in":30}
```

- Подключение: `GET /api/v1/ws?ticket=<ticket>` (WebSocket `ws://`/`wss://`). Тикет одноразовый, TTL 30 с (`WS_TICKET_TTL_SECONDS`). Для админ-панели аналогично `POST /api/v1/auth/admin/ws-ticket`.
- Первые сообщения сервера: `{"type":"hello",...}` (список `event_types`), затем `{"type":"snapshot","houses":[...],"active_alarms":[...],"skud":{...},"ts":...}`.
- Далее приходят события в конверте `{"event_id":"...","event_type":"...","occurred_at":"...","house_id":"...","payload":{...}}`: `telemetry.updated`, `house.status_changed`, `alarm.raised`, `alarm.acknowledged`, `alarm.cleared`, `camera.status_changed`, `skud.access_event`, `skud.door_state_changed`, `skud.command_updated`, `presence.changed`, `activity.created`, `event.created`.
- Сервер отправляет `{"type":"ping"}` каждые 25 с простоя; клиент отвечает `pong`. Клиент может отправить `{"type":"ping"}`, `{"type":"subscribe"}` или `{"type":"refresh"}` — в ответ придёт актуальный `snapshot`.
- При недействительном/просроченном тикете, отзыве сессии или потере прав соединение закрывается с кодом `4401`; фронтенд пытается обновить токен/переподключиться, при неудаче — переходит на `/login`. Доступ к событиям фильтруется по текущим `house_ids` пользователя на сервере при каждой доставке.

### 15.5. Действия из интерфейса

| Действие UI | Запрос |
|---|---|
| Квитировать аварию/предупреждение | `POST /api/v1/alarms/{alarm_id}/ack` |
| Квитировать несколько | `POST /api/v1/alarms/ack-batch` с `{"alarm_ids":[...]}` |
| Открыть снимок камеры по аварии | `GET /api/v1/alarms/{alarm_id}/snapshot` (blob, `X-Simulated`) |
| Добавить заметку смены | `POST /api/v1/shift-notes` с `{"house_id":"...","text":"..."}` |
| Открыть дверь | `POST /api/v1/skud/access-points/{id}/remote-open` с `Idempotency-Key`, `confirm`, `reason`, `password`, `open_seconds` |
| Закрыть дверь досрочно | `POST /api/v1/skud/access-points/{id}/remote-close` с тем же форматом |
| Сохранить правила уведомлений (включая канал `miko_pbx` — «Обзвон (MikoPBX)») | `PATCH /api/v1/notification-rules/{rule_id}` (только `SUPERVISOR`; для `DISPATCHER`/`OBSERVER` кнопка сохранения заблокирована) |
| Принять / передать смену (панель «Приём и передача смены» на странице «Сменный отчёт») | `GET /api/v1/shifts/current`, `POST /api/v1/shifts` (`kind=accept|handover`), `GET /api/v1/shifts/{id}/report`, `GET /api/v1/shifts/{id}/report/export` |
| Тестовое уведомление (кнопка на странице «Правила уведомлений», окно выбора канала/получателя/текста) | `POST /api/v1/notification-deliveries/test` (реальная отправка e-mail/звонка в фоне, `202`), затем `GET /api/v1/notification-deliveries` |
| Запустить / сбросить сценарий демо-аварии (панель «Сценарии демо-аварий (обучение)» на странице «Правила уведомлений») | `GET /api/v1/demo/scenarios`, `POST /api/v1/demo/scenarios/start`, `POST /api/v1/demo/scenarios/reset` (`DEMO_MODE=true`, только симулированные параметры) |
| Выйти | `POST /api/v1/auth/user/logout` |

### 15.6. Карта «ответ API → карточки и таблицы»

| Ответ API | Куда попадает в интерфейсе |
|---|---|
| `GET /houses` + `GET /houses/{id}` | Сводные карточки объектов (`HOUSES`), счётчики статусов «В норме / предупреждения / аварии / offline», карта `#/map`, параметры мнемосхемы (в т.ч. «Расход газа» — параметр учёта `gas_flow` в «Датчики и пороги», раздел 9.10), котлы и панель «Агрегаты котельной · энергопотребление», состав камер, точек доступа и ГТУ; в серверном режиме ГТУ только отображается |
| `GET /energy/summary`, `GET /energy/export` | Раздел `#/energy`: KPI «Расход газа по счётчикам (учёт)» и «Электроэнергия по объектам (учёт)», таблица с группой колонок учёта газа (м³/ч, м³/мин, прогноз за сутки, накоплено за сутки), CSV с теми же колонками; `gas_flow_m3h`/`gas_flow_m3_day` из `/houses` подставляются в строку «Расход газа» датчиков |
| `GET /events` + `GET /alarms` | Верхний баннер аварий/предупреждений, тосты, счётчики непринятых, вкладка «Журнал» (`#/log`): жизненный цикл «поднято → принято → восстановлено», кнопки квитирования, снимок при аварии |
| `GET /activity` + `GET /shift-notes` | Журнал действий диспетчера и заметки смены в `#/log`; заметки дедуплицируются при слиянии с WS-событиями |
| `GET /skud/access-points`, `/skud/events`, `/skud/presence`, `/skud/summary`, `/skud/commands` | Раздел `#/skud`, вкладка «СКУД» карточки объекта: счётчики проходов/внутри/замков, лента проходов, кто внутри, журнал команд, модалка удалённого открытия/досрочного закрытия |
| `GET /notification-rules` | Раздел `#/notify`: в серверном режиме 5 карточек (аварии, предупреждения, СКУД, энергоэффективность, нет данных с ПЛК) + отдельное серверное правило обзвона `call`, показанное как канал «Обзвон (MikoPBX)» в карточке «Аварии» (его переключатель меняет и правило `call`); каналы (E-mail, MAX, «Обзвон (MikoPBX)»), получатели, шаблоны; кнопка «Тестовое уведомление» открывает окно реальной отправки (`POST /notification-deliveries/test`); ниже — панель «Сценарии демо-аварий (обучение)» (`/demo/scenarios…`) |
| `GET /demo/scenarios`, `POST /demo/scenarios/start`, `POST /demo/scenarios/reset` | Панель «Сценарии демо-аварий (обучение)» в `#/notify` (только серверный режим): выбор объекта, карточки сценариев с базовым/целевым значением и порогом, статус «авария активна», кнопки «Запустить»/«Сбросить»; при `DEMO_MODE=false` — пояснение и пустой список; после запуска/сброса обновляются снимок (`srvSyncNow`) и журнал доставки |
| `GET /notification-deliveries` | Журнал доставки внизу раздела `#/notify` в серверном режиме: реальные записи доставок из PostgreSQL (E-mail/MAX/обзвон MikoPBX), статусы (`отправлено`, `вызов инициирован (ответ не подтверждён)`, `в очереди`, `повтор…`, `ошибка`), попытки и сообщение адаптера; в мета-строке — статус обзвона MikoPBX (`включён`/`отключён`) |
| WS-события (`telemetry.updated`, `alarm.*`, `skud.*`, `presence.changed`, `activity.created`, `camera.status_changed`, `house.status_changed`) | Живое обновление значений параметров, статусов и бейджей, баннеров/аварий, замков и ленты СКУД, присутствия, камер и журналов без перезагрузки страницы |
| `GET /auth/user/me`, `POST /auth/user/refresh`, `POST /auth/user/ws-ticket` | Бейдж пользователя и роли, статус «СЕРВЕР · ОНЛАЙН», WS-подключение, проверка сессии при загрузке и переподключении |

### 15.7. Что в серверном UI работает иначе

- `#/archive` — демонстрационная ретроспектива, формируемая в браузере; серверные `GET /api/v1/houses/{id}/telemetry` и `/telemetry/export` доступны в API, но UI-архив их не использует (в интерфейсе есть пометка об этом).
- Погода — как и в автономном демо, запрашивается браузером у Open-Meteo; серверный backend погоду не проксирует.
- Сменный отчёт в серверном режиме строится по данным сервера (объекты, активные аварии, действия и заметки за смену, состояние приёма/передачи); при оформленной передаче смены в документ добавляется сохранённый отчёт о передаче из `/api/v1/shifts/{id}/report`, а кнопка «Экспорт (CSV)» отдаёт CSV этого отчёта (`/api/v1/shifts/{id}/report/export`). Без передачи кнопка «Экспорт (CSV)» выгружает табличный CSV по текущим данным снимка (в демо — как раньше). Серверные `GET /api/v1/reports/shift`, `/reports/shift/export`, `/api/v1/shifts/current`, `/shifts`, `/shifts/{id}/report`, `/shifts/{id}/report/export`, `/energy/export`, `/events/export`, `/skud/export`, `/houses/{id}/telemetry/export` существуют в API. `GET /api/v1/reports/shift/pdf` возвращает информационный ответ (PDF — печатью браузера).
- Вкладка камер получает список и состояния камер из `/houses/{id}`; видеопотоки в демо-стенде имитируются в браузере. Серверный API воспроизведения (`/api/v1/cameras`, `POST /api/v1/cameras/{id}/playback-token`) и интеграционный приём состояний камер реализованы, но реальный видеошлюз не проверялся. Для демо-камеры `playback-token` возвращает `url` вида `/api/v1/cameras/simulated-stream?camera_id=...&expires=...&token=...` — SVG-кадр отдаётся только с действующим playback-токеном этой камеры (`401`/`403` иначе); реальная камера получает WebRTC-ссылку шлюза с именем потока = код камеры (`connection["code"]`) и никогда не `rtsp://`.
- `GET /api/v1/reports/shift/pdf` требует пользовательский токен (как и остальные отчёты) и учитывает scope по котельным: без токена `401`, админ-токен `403`, чужая котельная `403`.
- ГТУ: сервер отдаёт состояние, в серверном UI управление заблокировано (в API нет команды управления ГТУ).
- Уведомления email/MAX и обзвон MikoPBX зависят от внешних адаптеров (разделы 14 и 16); тестовая кнопка в серверном UI реально ставит в очередь доставку через `POST /api/v1/notification-deliveries/test` (e-mail через SMTP-адаптер или звонок через MikoPBX); реальные адаптеры по умолчанию выключены (`SMTP_HOST=""`, `MIKO_PBX_ENABLED=false`) и без настройки доставка честно получает статус «повтор/ошибка» с причиной. В автономном демо (`file://`) канал «Обзвон (MikoPBX)» — локальная имитация (запись в журнал браузера), реальные звонки выполняет только backend.
- Сценарии демо-аварий в серверном UI работают только при `DEMO_MODE=true` и только по симулированным параметрам (падение давления газа, перегрев подачи, низкий уровень воды и др., раздел 9.9); в автономном демо остаётся прежняя демо-имитация «Смоделировать аварию»/«Сброс» (скрыта в серверном режиме).

## 16. Обзвон специалистов при аварии через MikoPBX

### 16.1. Что подтверждено документацией MikoPBX

Изучены официальная документация MikoPBX (<https://www.mikopbx.ru/>, <https://docs.mikopbx.com/>) и исходный код `mikopbx/Core` (Asterisk-конфиги `ManagerConf`, `HttpConf`, `ExtensionsConf`, `InternalContexts`, `OutgoingContext`, `Util::amiOriginate`, `AsteriskManager::Originate`):

- **REST API v3** (`/pbxcore/api/v3/...`, Bearer API-ключ или JWT; раздел «Система → API ключи») предназначен для управления АТС: сотрудники, добавочные, очереди, CDR, статус. **Эндпоинта исходящего вызова (`originate`/`call`) в нём нет** — для звонка он не используется.
- **AMI** (Asterisk Manager Interface, TCP-порт 5038, всегда включён в `manager.conf`) и **AJAM** (тот же AMI поверх HTTP/HTTPS: порт 8088/8089, префикс `/asterisk/`, `rawman`; `AJAMEnabled=1` по умолчанию) — документированный способ выполнить `Action: Originate`.
- Внешний доступ к AMI/AJAM требует пользователя AMI: «Система → Доступ к AMI» (`AsteriskManagerUsers`) с логином/паролем, правом `write=originate` (класс `Originate`: только запись) и сетевым фильтром, разрешающим IP backend. Встроенный пользователь `phpagi/phpagi` ограничен `127.0.0.1`.
- Документированный пример `Originate` в MikoPBX: `Channel: Local/<внутренний номер>@internal-originate`, `Context: all_peers`, `Exten: <номер назначения>`, `Priority: 1`, `CallerID`, `Variable: pt1c_cid=<...>`, `Async: true`.
- **Важное ограничение:** в этой документированной схеме `Local/<номер>@internal-originate` сначала вызывается внутренний номер (или очередь), и только потом набирается `Exten`. Прямой вызов внешнего/мобильного номера без внутреннего участника в документации MikoPBX не описан. В официальном FAQ MikoPBX «Callback: перезваниваем клиенту и заводим в IVR» показан другой рабочий шаблон: собственный контекст `[callback-originate]` с `Goto(outgoing,${EXTEN},1)` и `Originate` с `Channel: Local/<внешний номер>@callback-originate/n`, `Context: internal`, `Exten: hangup`, `Async: true` — этот шаблон и выбран режимом по умолчанию (`external`).
- Модуль `ModuleAutoDialer` (отдельный модуль MikoPBX со своим REST API `/pbxcore/api/module-dialer/v1` и cookie-сессией `/admin-cabinet/session/start`) в стандартную поставку не входит и в backend не используется.

### 16.2. Как это реализовано в backend

- **Специалисты — в списке пользователей.** Роль `SPECIALIST` (разделы 8.3 и 9.1): создаётся в `/admin` или `POST /api/v1/admin/users`; в мониторинге и панели не участвует, вход невозможен, доступ к котельным не назначается, пароль необязателен. Поля: `phone` (нормализуется) и `alarm_call_enabled` (флаг участия в обзвоне). Изменения пишутся в аудит `user.create`/`user.update` без полного телефона.
- **Правило уведомлений `call`** («Обзвон специалистов при аварии», `event_type=alarm`, канал `miko_pbx`, `throttle_seconds=120`) создаётся миграцией `0002_specialists_call` и `ensure_default_rules`. Канал `miko_pbx` разрешён в `PATCH /api/v1/notification-rules/{id}` наряду с `email`/`max`; в UI `/dashboard` у каждого правила есть чекбокс «Обзвон (MikoPBX)».
- **Fan-out при аварии и последовательный обзвон.** Когда `_apply_transition` в `services/telemetry.py` фиксирует переход в `alarm`, в outbox пишется `notification.requested` (`event_type=alarm`). Outbox-publisher вызывает `process_notification_request`: для правила с каналом `miko_pbx` и `event_type=alarm` создаётся **первый круг** (`escalation_level=0`, `call_order` = 0, 1, 2, …). В первом круге первыми идут активные `SPECIALIST` с `alarm_call_enabled=true` и телефоном, назначенные по графику смен/дежурств (раздел 9.5): дежурные раньше сменных, конкретная котельная раньше «все объекты», затем специалисты `call_level=main`; если в первом круге не нашлось никого — fallback на всех активных специалистов с флагом обзвона. Явные номера из поля `recipients` правила добавляются последними. Пользователи мониторинга в обзвон не попадают, даже если у них заполнен телефон. На каждого специалиста создаётся запись `NotificationDelivery` (`channel='miko_pbx'`, `status='pending'`, `specialist_user_id`, `call_order`, `tts_text` с `alarm_id`/`escalation_level`).
- **Строго последовательный обзвон и эскалация.** `call_tracking.dispatch_sequential_calls` (вызывается фоновым планировщиком) набирает **один номер на аварию**: пока звонок в полёте (`status='queued'`, `call_state='pending'`), остальные номера ждут. Завершение/таймаут без ответа (`NOTIFY_CALL_STEP_SECONDS` или AMI-событие `Hangup`) переводит звонок в `no_answer`/`busy`/`failed`, после чего набирается следующий номер по `(escalation_level, call_order, created_at, id)`. Когда круг исчерпан, создаётся следующий круг из `NOTIFY_CALL_ESCALATION` (`main` → `backup` → …) с исключением уже обзвонённых номеров (только по `call_level`); после последнего круга `AlarmCall.state=exhausted`. Зависшие `queued`-вызовы закрывает `finalize_unanswered` по `NOTIFY_CALL_MAX_WAIT_SECONDS` как `no_answer` — статус `sent` без подтверждения не ставится никогда.
- **Подтверждение ответа.** При `MIKO_PBX_ENABLED=true` и `NOTIFY_CALL_CONFIRM_ENABLED=true` watcher AMI-событий (`apply_call_event`) получает `OriginateResponse`/`Hangup`/`answer` по `ActionID=alarmcall-<delivery_id>` (или `tts_delivery_id`) и вызывает `mark_call_answered`: доставка получает `status='answered'`, `call_state='answered'`, `call_answered_at`, запись `CallConfirmation`, а `AlarmCall` — `state='answered'`, `answered_by`/`answered_delivery_id`/`answered_at`; все оставшиеся `pending`/`queued`-звонки этой аварии переводятся в `failed`/`call_state='skipped'` (для ещё звонящего канала best-effort отправляется AMI `Hangup`), эскалация останавливается. Длительность разговора считается по `Hangup` после ответа. Если подтверждение выключено, доставка остаётся `queued` («ответ не подтверждён»).
- **Защита от параллельных звонков и повторов.** `process_due_deliveries` не трогает `miko_pbx`-доставки правила `call` (звонки идут только через `dispatch_sequential_calls`); тестовая отправка (`rule_id IS NULL`) выполняется фоновым `attempt_delivery`. Успешный `queued`/`answered` не ретраится; первичный повторный звонок тому же специалисту по тому же правилу ограничен `throttle_seconds=120` (для аварии троттлинг считается отдельно по каждой аварии — `alarm_id`), а повторы по необработанной аварии (`is_repeat=true`, раздел 9.6) троттлинг обходят; `outbox_publisher` инициирует звонок сразу только для первого в очереди в пределах текущего цикла повтора (`escalation_level`, `call_order`, `created_at`, `id`, одинаковый `repeat_index`). Доставки прошлых циклов не набираются (`skipped`, «Устаревшее уведомление — заменено повтором»); звонки по квитированной/восстановленной/пониженной аварии отменяются с `AlarmCall.close_reason` (`acked`/`recovered`/`downgraded`/`repeat`/`alarm_deleted`) и записью аудита `notification.call_closed` без телефона.
- **Повторы по необработанной аварии и тихое окно (раздел 9.6).** `services/alarm_repeats.py` в `run_background_once` планирует повтор (`notification.requested` с `is_repeat=true`, `repeat_index=1..NOTIFY_ALARM_REPEAT_MAX`) через `NOTIFY_ALARM_REPEAT_INTERVAL_SECONDS` после первичного уведомления, если авария всё ещё активна, не квитирована и имеет уровень `alarm`. В активном цикле обзвона (ожидание или pending/queued-звонки текущего `repeat_index`) повтор откладывается; перед новым повтором незавершённые звонки прошлого цикла отменяются с `close_reason=repeat`, а `AlarmCall` сбрасывается на первый круг нового цикла. `services/quiet_hours.py` откладывает некритичные доставки `warn`/`skud`/`energy` на конец окна (`status=quiet_hours`, без траты попытки); `alarm` и тестовые отправки не откладываются.
- **Адаптер `integrations/notifications/mikopbx.py`** (`MikoPbxCallChannel`, канал `miko_pbx`):
  - проверяет конфигурацию `MIKO_PBX_*` (при `MIKO_PBX_ENABLED=false` возвращает ошибку «Обзвон MikoPBX отключён…», а не успех);
  - выбирает один из номеров `MIKO_PBX_FROM_NUMBERS` детерминированно по номеру получателя (разные специалисты могут обзваниваться с разных номеров АТС, состав номеров ограничен настройкой);
  - строит `Originate`:
    - `external` (по умолчанию): `Channel=Local/<MIKO_PBX_DIAL_PREFIX><номер>@<MIKO_PBX_ORIGINATE_CONTEXT>/n`, `Context=<MIKO_PBX_ANSWER_CONTEXT>` (по умолчанию `internal`), `Exten=<MIKO_PBX_ANSWER_EXTEN>` (`hangup`), `CallerID=<номер АТС>`, `Timeout`, `Async=true`, `Priority=1` — как в официальном callback-примере MikoPBX; ведущий `+` в номере убирается, номер передаётся цифрами;
    - `internal`: документированная схема `Channel=Local/<номер АТС>@internal-originate`, `Context=all_peers`, `Exten=<номер специалиста>`, `Variable=pt1c_cid=<номер>` (для АТС, где настроен такой сценарий);
  - выполняет `Originate` по AJAM (`GET /asterisk/rawman?action=login&username=…&secret=…` с cookie, затем `action=originate`) или по AMI (TCP: `Action: Login`, `Action: Originate`), таймауты `MIKO_PBX_TIMEOUT_SECONDS`, дозвон `MIKO_PBX_RING_TIMEOUT_SECONDS` → `Timeout` в миллисекундах;
  - **никогда не выдаёт инициированный вызов за подтверждённый дозвон/ответ:** успехом считается только явный ответ `Response: Success` с сообщением `Originate successfully queued`; такой доставке ставится статус `queued` («вызов инициирован (ответ не подтверждён)»), а не `sent`. Ошибки входа, `Response: Error`, сетевые ошибки, таймауты и неожиданные ответы дают `ok=False` и честное сообщение;
  - секреты (пароль AMI) и логин не попадают в сообщения, логи, аудит и API; длинные последовательности цифр (телефоны) в сообщениях и аудите маскируются (`***1234`).
- **Доставка и повторы.** `attempt_delivery` сохраняет `last_message` (ответ адаптера) и при неуспехе использует общую экспоненциальную задержку (`NOTIFY_MAX_ATTEMPTS=4`, `NOTIFY_RETRY_BASE_SECONDS=30`); e-mail/MAX доставляются `process_due_deliveries` с `FOR UPDATE SKIP LOCKED` (PostgreSQL), чтобы фоновые проходы не дублировали отправку.
- **Аудит.** На каждую попытку звонка пишется `notification.call` (`entity_type=notification_delivery`): канал, замаскированный получатель, `rule_id`, статус, номер попытки, сообщение адаптера (без тела аварии и секретов); на подтверждение ответа — `notification.call_answered`, на завершение без ответа — `notification.call_no_answer`. Смотреть: `GET /api/v1/admin/audit-log?action=notification.call` (и `notification.call_answered`).
- **TTS: фраза из алерта (модуль MikoPBX «Студия фраз» / Piper, `MIKO_PBX_TTS_ENABLED=true`).**
  - Текст фразы собирается из самого алерта: «Объект. Заголовок. Сообщение» (без HTML и дублей заголовка в сообщении, длина ≤ `MIKO_PBX_TTS_MAX_LEN`). Слова «пароль», «секрет», «токен» в тексте алерта **не** заменяются на `***` (для `notification.requested` санитайзер outbox сохраняет `title`/`message`/`house_full` как есть).
  - До `Originate` backend вызывает REST API модуля: `POST {base}/phrases` с `Authorization: Bearer <MIKO_PBX_TTS_TOKEN>` и телом `{"text": "<фраза>", "voice_id": "ru_RU-irina-medium", "sample_rate": "telephony"}` → `{"phrase_id": N, "cached": ...}` (`{base}` = `MIKO_PBX_TTS_API_URL` или `<схема>://<MIKO_PBX_HOST>/pbxcore/api/v3/module-phrase-studio`). Контракт взят из исходников `mikopbx/ModulePhraseStudio` (README.ru и `Lib/RestAPI/Phrases/*`).
  - В `Originate` добавляются: `Context=<MIKO_PBX_TTS_CONTEXT>` (по умолчанию `voice_announce`), `Exten=alarm-tts-answer` (префикс `MIKO_PBX_TTS_PREFIX`), `Priority=1` и `Variable` с `alarm-tts-phrase_id=<N>,alarm-tts-voice=<голос>` (для `internal`-режима — в том же списке после `pt1c_cid=...`). После ответа абонента вызов попадает в `[voice_announce]`, где фраза проигрывается.
  - Ошибки TTS (`ModulePhraseStudio` не установлен → 404, движок/голос не установлен → 409, неверный токен → 401, таймаут/сеть) дают `ok=False` и честное сообщение; звонок без фразы не инициируется (повтор по общей схеме `NOTIFY_MAX_ATTEMPTS`). При `MIKO_PBX_TTS_ENABLED=false` звонок идёт как раньше (без TTS, `Context=internal`, `Exten=hangup`).
  - В `last_message` доставки после успешного цикла есть `TTS phrase #N` (или `(кэш)`), по-прежнему с пометкой «ответ абонента не подтверждён».
- **Наблюдение в UI/API.** `GET /api/v1/notification-deliveries?limit=100` (доступен ролям панели, фильтруется по доступным котельным) возвращает последние доставки (включая `call_state`, `escalation_level`, `call_order`, `call_answered_at`, `alarm_id`, `repeat_index`) и `call_status` (`enabled`, `configured`, `transport`, `tts_enabled`, `tts_voice`, `tts_context`, `sequential`, `repeat_enabled`, `repeat_interval_seconds`, `repeat_max`), а также `quiet_hours`. В серверном `/dashboard` раздел `#/notify` показывает журнал доставки с сервера и статус обзвона в подзаголовке; в автономном демо канал «Обзвон (MikoPBX)» — локальная имитация. В админ-панели (`/admin`, вкладка «Журнал уведомлений») доступны все доставки с колонкой «Подтверждение / круг», `call_status` и журнал обзвона по авариям `GET /api/v1/admin/alarm-calls`.

### 16.3. Настройка MikoPBX и backend

1. В MikoPBX создайте пользователя AMI: **«Система» → «Доступ к AMI»**. Укажите имя и пароль, включите право `Originate` (запись; в `manager.conf` это `write=originate`), сетевой фильтр должен разрешать IP, с которого работает backend (раздел «Сеть и Firewall» → «Сетевой экран»). Не используйте встроенного `phpagi` для удалённых подключений.
2. Убедитесь, что в MikoPBX настроен исходящий маршрут (`[outgoing]`, провайдер/транк) для номеров специалистов и что номер(а) из `MIKO_PBX_FROM_NUMBERS` — это номера АТС, от имени которых разрешено звонить (внутренние номера/номер очереди; для внешнего CallerID учитывайте правила провайдера).
3. Для режима `external` добавьте в **«Система» → «Кастомизация системных файлов» → `extensions.conf`** контекст из официального FAQ MikoPBX (или свой, который передаёт вызов в `[outgoing]`):

```ini
[callback-originate]
exten => _[+0-9].,1,Wait(1)
 same => n,Goto(outgoing,${EXTEN},1)
```

   `Wait(1)` короче, чем 4 с в примере FAQ: он нужен, чтобы Local-канал успел инициализироваться; при необходимости увеличьте. Если в вашем MikoPBX уже есть подходящий контекст (например, из другого модуля), укажите его в `MIKO_PBX_ORIGINATE_CONTEXT`, а если требуется префикс выхода на город (например, `9`), задайте `MIKO_PBX_DIAL_PREFIX=9`.
4. В `backend/.env` задайте:

```dotenv
MIKO_PBX_ENABLED=true
MIKO_PBX_TRANSPORT=ajam            # или ami (TCP 5038)
MIKO_PBX_SCHEME=http               # для AJAM; https + MIKO_PBX_VERIFY_TLS=true в production
MIKO_PBX_HOST=192.168.10.20
MIKO_PBX_PORT=0                    # 0 -> 8088/8089 (AJAM) или 5038 (AMI)
MIKO_PBX_USERNAME=alarm-bot
MIKO_PBX_PASSWORD=ЗаменитеНаДлинныйПароль
MIKO_PBX_FROM_NUMBERS=201,202      # один из указанных номеров АТС; выбирается по получателю
MIKO_PBX_ORIGINATE_MODE=external   # или internal — документированная схема internal-originate -> all_peers
MIKO_PBX_ORIGINATE_CONTEXT=callback-originate
MIKO_PBX_DIAL_PREFIX=
MIKO_PBX_ANSWER_CONTEXT=internal
MIKO_PBX_ANSWER_EXTEN=hangup
MIKO_PBX_TIMEOUT_SECONDS=8.0
MIKO_PBX_RING_TIMEOUT_SECONDS=30
```

5. **TTS (по желанию для голосовой фразы).** В MikoPBX установите и включите модуль **«Студия фраз (TTS)»** (Модули → Маркетплейс → `ModulePhraseStudio`; требуется MikoPBX 2026.1.223+), дождитесь установки движка Piper и скачайте русский голос (например, `ru_RU-irina-medium`) на вкладке «Голоса». Создайте API-ключ MikoPBX (Система → API ключи) либо для AJAM используйте пароль AMI. Добавьте в `extensions.conf` (Кастомизация системных файлов) контекст, который генерирует и проигрывает фразу по `phrase_id` (имя файла — как его создаёт модуль в каталоге звуковых файлов MikoPBX; проверьте на своей АТС, какие скрипты/утилиты доступны из dialplan):

```ini
[voice_announce]
exten => alarm-tts-answer,1,Answer()
 same => n,Wait(0.5)
 same => n,Set(PHRASE_ID=${alarm-tts-phrase_id})
 same => n,Set(VOICE=${alarm-tts-voice})
 ; генерация и проигрывание: вызов REST API ModulePhraseStudio (curl к localhost) + Playback(<файл по phrase_id>)
 ; пример через AGI/System в вашей АТС:
 ; System(curl -s -X POST -H "Authorization: Bearer <TOKEN>" -H "Content-Type: application/json" \
 ;   -d '{"text":"...","voice_id":"${VOICE}","sample_rate":"telephony"}' \
 ;   http://127.0.0.1/pbxcore/api/v3/module-phrase-studio/phrases)
 same => n,Playback(<файл фразы по PHRASE_ID>)
 same => n,Hangup()
```

В `backend/.env` включите:

```dotenv
MIKO_PBX_TTS_ENABLED=true
MIKO_PBX_TTS_API_URL=https://192.168.10.20/pbxcore/api/v3/module-phrase-studio   # или http://...
MIKO_PBX_TTS_TOKEN=<Bearer-токен модуля; для AJAM допускается MIKO_PBX_PASSWORD>
MIKO_PBX_TTS_VOICE_ID=ru_RU-irina-medium
MIKO_PBX_TTS_SAMPLE_RATE=telephony
MIKO_PBX_TTS_CONTEXT=voice_announce
MIKO_PBX_TTS_VERIFY_TLS=true
```

> Важно: `POST .../phrases` принимает `text`, а не `phrase_id` — проигрывание по `phrase_id` требует на стороне dialplan либо curl к API модуля (как показано), либо заранее сгенерированного файла. Автоматическая привязка `phrase_id → файл` зависит от MikoPBX и в backend не зашита; проверьте на своей АТС. Если модуль недоступен, доставка получает ошибку и звонок без фразы не выполняется.

6. Перезапустите backend (`start.bat` / `start.bat --docker` / `uvicorn`/`celery`). В `/admin` заведите специалистов с ролью `SPECIALIST`, телефоном и флагом «Обзвон при аварии». В `/dashboard` (`#/notify`) проверьте, что правило «Обзвон специалистов при аварии» включено и содержит канал «Обзвон (MikoPBX)».
7. Проверка: заведите график смен/дежурств (`/admin` → «График смен» или `POST /api/v1/admin/schedule`), создайте аварию (например, через `scripts.simulate --house KT-001 --scenario KT-001:gas_pressure=alarm_high` или интеграционный пакет телеметрии с аварийным значением). В `GET /api/v1/admin/notification-deliveries?channel=miko_pbx` появится первый звонок со статусом `queued` и `last_message` с пометкой «ответ абонента не подтверждён» — АТС приняла `Originate`; остальные номера остаются `pending` и не набираются, пока первый не завершится или не истечёт `NOTIFY_CALL_STEP_SECONDS`. После ответа абонента AMI-событие переведёт звонок в `answered`, остальные — в `skipped`, а `GET /api/v1/admin/alarm-calls` покажет `state=answered` и кто ответил; без ответа номера перебираются по порядку, затем следующий круг (`backup`), затем `exhausted`. Фактический дозвон/ответ без AMI-событий проверяйте по CDR/журналу MikoPBX. Если АТС вернула ошибку/недоступна, запись перейдёт в `retrying`/`failed` с текстом причины.

### 16.4. Ограничения и что не проверено

- Реальная АТС MikoPBX в среде разработки отсутствовала: проверены только AJAM/AMI-протокол на mock-транспорте (HTTP mock и локальный TCP-сервер в unit-тестах), классификация ответов, фоновый проход с мок-AJAM, хранение статусов и UI/API. **Реальный звонок на телефон специалиста через MikoPBX не выполнялся.**
- Прямой набор внешнего/мобильного номера зависит от исходящих маршрутов MikoPBX и выбранного шаблона `Originate`: в режиме `external` нужен кастомный контекст `[callback-originate]` (шаг 3), в режиме `internal` документированная схема сначала звонит на номер АТС из `MIKO_PBX_FROM_NUMBERS`, а затем набирает номер специалиста; поведение конкретной АТС нужно проверить на тестовом номере.
- Голосовое оповещение (TTS) реализовано через модуль MikoPBX **«Студия фраз» (ModulePhraseStudio, Piper)**: backend синтезирует фразу по REST API модуля (`POST /pbxcore/api/v3/module-phrase-studio/phrases`) и передаёт в `Originate` переменные `alarm-tts-phrase_id`/`alarm-tts-voice` и `Context=voice_announce`; контекст `[voice_announce]` на стороне MikoPBX должен сгенерировать звуковой файл из `phrase_id` через модуль и проиграть его (`Playback`). Конкретный вызов REST API модуля из dialplan (curl к localhost) и проигрывание на реальной АТС не проверялись — проверены только HTTP-контракт модуля (по исходникам `ModulePhraseStudio`), `Originate` на мок-транспорте и тесты backend. Если `MIKO_PBX_TTS_ENABLED=true`, а модуль/движок/голос не готовы — доставка получает ошибку (`retrying`/`failed`) и звонок без фразы не инициируется.
- Подтверждение ответа абонента и последовательная эскалация реализованы в backend (`call_tracking.py`: разбор AMI-событий `OriginateResponse`/`Hangup`/`answer`, `ActionID=alarmcall-<delivery_id>`, `dispatch_sequential_calls`, `finalize_unanswered`) и проверены интеграционными тестами на PostgreSQL с моками AMI/AJAM и `mark_call_answered`; **на реальной MikoPBX поток AMI-событий и соответствие `ActionID`/канала не проверялись** — при недоступности событий звонок по таймауту получает `no_answer`, а не `answered`. Статус `queued` по-прежнему означает только принятие `Originate` АТС; «ответ не подтверждён», пока не пришло событие ответа.
- `ModuleAutoDialer` и REST API v3 для обзвона не используются (REST v3 не содержит вызова; модуль не входит в стандартную поставку).
- В Docker Compose переменные `MIKO_PBX_*` передаются в контейнеры `api`/`worker` через `env_file: backend/.env`; при `MIKO_PBX_TRANSPORT=ami` контейнеру нужен сетевой доступ к порту 5038 АТС.
