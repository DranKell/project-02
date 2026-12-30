@echo off
chcp 65001 >nul
setlocal EnableExtensions

rem ============================================================================
rem  Диспетчерская котельных — запуск всего проекта на Windows одним файлом.
rem
rem  Варианты:
rem    start.bat                  — локальный запуск: Python 3.12+ (backend + фоновые задачи в процессе API)
rem    start.bat --demo           — то же + DEMO_MODE=true и демо-данные (12 котельных, демо-пользователи)
rem    start.bat --no-open        — не открывать браузер
rem    start.bat --migrate-only   — только подготовить .env, применить миграции и создать администратора
rem    start.bat --docker         — запуск всего стека через Docker Compose (PostgreSQL, Redis, API, worker, beat, simulator)
rem    start.bat --docker --demo  — Docker Compose + демо-данные
rem
rem  Что делает локальный запуск:
rem    1) проверяет Python 3.12+ и ставит зависимости backend (pip install -e .[dev]) при необходимости;
rem    2) готовит backend\.env из backend\.env.example (генерирует JWT_SECRET, CONNECTION_ENCRYPTION_KEY,
rem       ADMIN_PASSWORD; для локального http ставит COOKIE_SECURE=false);
rem    3) проверяет PostgreSQL (пробует запустить службу Windows PostgreSQL, если она остановлена);
rem    4) применяет миграции Alembic (включая 0002_specialists_call);
rem    5) создаёт первого администратора (scripts.seed_admin) и при DEMO_MODE=true — демо-данные (scripts.seed_demo);
rem    6) запускает API (uvicorn) на http://127.0.0.1:8000 с фоновыми задачами и симулятором (JOB_RUNNER=inprocess);
rem    7) открывает в браузере /admin/login и /dashboard (если не указан --no-open).
rem  Остановка: Ctrl+C в этом окне (или stop.bat / stop.bat --docker).
rem ============================================================================

set "ROOT=%~dp0"
if "%ROOT:~-1%"=="\" set "ROOT=%ROOT:~0,-1%"
set "BACKEND=%ROOT%\backend"
set "ENV_FILE=%BACKEND%\.env"
set "RUN_ENV=%BACKEND%\var\run_env.bat"
set "APP_HOST=127.0.0.1"
set "APP_PORT=8000"
set "OPEN_BROWSER=1"
set "MIGRATE_ONLY=0"
set "USE_DOCKER=0"
set "DEMO_ARG="

:parse_args
if "%~1"=="" goto args_done
if /I "%~1"=="--demo" set "DEMO_ARG=--demo"
if /I "%~1"=="--no-open" set "OPEN_BROWSER=0"
if /I "%~1"=="--migrate-only" set "MIGRATE_ONLY=1"
if /I "%~1"=="--docker" set "USE_DOCKER=1"
shift
goto parse_args
:args_done

if not exist "%BACKEND%\app\main.py" (
  echo [ОШИБКА] Не найден каталог backend рядом со start.bat: %BACKEND%
  if not defined NO_PAUSE pause
  exit /b 1
)
if defined PYTHON_EXE if exist "%PYTHON_EXE%" set "PY=%PYTHON_EXE%"
if not defined PY (
  set "PY="
  where py >nul 2>&1 && (
    py -3.12 -c "import sys; sys.exit(0 if sys.version_info >= (3, 12) else 1)" >nul 2>&1 && set "PY=py -3.12"
  )
  if not defined PY (
    where python >nul 2>&1 && (
      python -c "import sys; sys.exit(0 if sys.version_info >= (3, 12) else 1)" >nul 2>&1 && set "PY=python"
    )
  )
)
set "PYTHONUTF8=1"
set "PYTHONDONTWRITEBYTECODE=1"

if "%USE_DOCKER%"=="1" goto docker_mode

echo [1/8] Проверка Python...
if not defined PY (
  echo [ОШИБКА] Нужен Python 3.12+. Установите Python с python.org и добавьте в PATH
  echo          или задайте переменную окружения PYTHON_EXE=полный\путь\к\python.exe.
  if not defined NO_PAUSE pause
  exit /b 1
)
%PY% --version
pushd "%BACKEND%" >nul
%PY% -X utf8 -c "import fastapi, uvicorn, sqlalchemy, asyncpg, alembic, pydantic_settings, httpx, jwt, argon2, celery, redis" >nul 2>&1
if errorlevel 1 (
  echo [2/8] Установка зависимостей backend ^(pip install -e .[dev]^)...
  %PY% -X utf8 -m pip install --upgrade pip >nul
  %PY% -X utf8 -m pip install -e ".[dev]"
  if errorlevel 1 (
    echo [ОШИБКА] Не удалось установить зависимости. Проверьте доступ к PyPI и повторите запуск.
    popd >nul
    if not defined NO_PAUSE pause
    exit /b 1
  )
) else (
  echo [2/8] Зависимости backend уже установлены.
)

echo [3/8] Подготовка backend\.env...
%PY% -X utf8 scripts\bootstrap_local.py prepare --env-file "%ENV_FILE%" --example-file "%BACKEND%\.env.example" %DEMO_ARG% --out-bat "%RUN_ENV%"
if errorlevel 1 (
  echo [ОШИБКА] Не удалось подготовить backend\.env.
  popd >nul
  if not defined NO_PAUSE pause
  exit /b 1
)
call "%RUN_ENV%"
if /I "%FORCE_DEMO%"=="1" set "DEMO_MODE=true"
if /I "%DEMO_MODE%"=="true" set "SIMULATOR_ENABLED=true"

echo [4/8] Проверка PostgreSQL...
%PY% -X utf8 scripts\bootstrap_local.py check-db --env-file "%ENV_FILE%"
if not errorlevel 1 goto pg_ready
echo       PostgreSQL не отвечает — пробуем запустить службу Windows...
for %%S in (postgresql-x64-19 postgresql-x64-18 postgresql-x64-17 postgresql-x64-16 postgresql-x64-15 postgresql) do (
  sc query "%%S" >nul 2>&1 && (
    echo       Запуск службы %%S...
    net start "%%S" >nul 2>&1
  )
)
ping -n 3 127.0.0.1 >nul
%PY% -X utf8 scripts\bootstrap_local.py check-db --env-file "%ENV_FILE%"
if errorlevel 1 (
  echo [ОШИБКА] PostgreSQL недоступен.
  echo          Вариант 1: запустите службу PostgreSQL или укажите рабочий DATABASE_URL в backend\.env.
  echo          Вариант 2: запустите всё в Docker: start.bat --docker
  popd >nul
  if not defined NO_PAUSE pause
  exit /b 1
)
:pg_ready
echo       PostgreSQL доступен. Проверка/создание базы данных...
%PY% -X utf8 scripts\bootstrap_local.py ensure-db --env-file "%ENV_FILE%"
if errorlevel 1 (
  popd >nul
  if not defined NO_PAUSE pause
  exit /b 1
)

echo [5/8] Миграции Alembic...
%PY% -X utf8 -m alembic upgrade head
if errorlevel 1 (
  echo [ОШИБКА] Миграции не применились. Проверьте DATABASE_URL, пользователя и пароль PostgreSQL в backend\.env.
  popd >nul
  if not defined NO_PAUSE pause
  exit /b 1
)

echo [6/8] Первый администратор и демо-данные...
if not defined ADMIN_LOGIN set "ADMIN_LOGIN=admin"
if not defined ADMIN_FULL_NAME set "ADMIN_FULL_NAME=Администратор"
%PY% -X utf8 -m scripts.seed_admin
if errorlevel 1 (
  echo [ОШИБКА] Не удалось создать администратора.
  popd >nul
  if not defined NO_PAUSE pause
  exit /b 1
)
if /I "%DEMO_MODE%"=="true" (
  %PY% -X utf8 -m scripts.seed_demo
  if errorlevel 1 echo [ПРЕДУПРЕЖДЕНИЕ] seed_demo завершился с ошибкой — демо-данные могли не создаться.
)

if "%MIGRATE_ONLY%"=="1" (
  echo Готово: .env подготовлен, миграции и seed выполнены. Запуск сервера пропущен ^(--migrate-only^).
  popd >nul
  exit /b 0
)

if /I not "%JOB_RUNNER%"=="inprocess" (
  echo [ПРЕДУПРЕЖДЕНИЕ] В backend\.env JOB_RUNNER=%JOB_RUNNER%. Для локального запуска без Redis/Celery
  echo                установите JOB_RUNNER=inprocess в backend\.env (тогда фоновые задачи идут внутри API),
  echo                либо запускайте через Docker: start.bat --docker.
)

echo.
echo ============================================================================
echo  Диспетчерская котельных: http://%APP_HOST%:%APP_PORT%
echo    Админ-панель:  http://%APP_HOST%:%APP_PORT%/admin/login
echo                   логин: %ADMIN_LOGIN%   пароль: %ADMIN_PASSWORD%
if /I "%DEMO_MODE%"=="true" echo    Демо-вход:     http://%APP_HOST%:%APP_PORT%/login  (demo.dispatcher / demo.observer и др.; пароль — DEMO_USER_PASSWORD в .env)
echo    Серверный UI:  http://%APP_HOST%:%APP_PORT%/dashboard
echo    Swagger:       http://%APP_HOST%:%APP_PORT%/docs
echo    JOB_RUNNER=%JOB_RUNNER%  DEMO_MODE=%DEMO_MODE%  SIMULATOR_ENABLED=%SIMULATOR_ENABLED%
echo    Обзвон MikoPBX: %MIKO_PBX_ENABLED% (настройки MIKO_PBX_* в backend\.env, по умолчанию выключен)
echo  Остановка сервера: Ctrl+C в этом окне или stop.bat
echo ============================================================================
echo.

if "%OPEN_BROWSER%"=="1" (
  start "" "http://%APP_HOST%:%APP_PORT%/admin/login"
  if /I "%DEMO_MODE%"=="true" start "" "http://%APP_HOST%:%APP_PORT%/dashboard"
)

echo [7/8] Запуск API на http://%APP_HOST%:%APP_PORT% ...
echo [8/8] Фоновые задачи и симулятор работают внутри процесса API.
%PY% -X utf8 -m uvicorn app.main:app --host %APP_HOST% --port %APP_PORT%
set "EXITCODE=%ERRORLEVEL%"
popd >nul
echo Сервер остановлен ^(код %EXITCODE%^).
if not defined NO_PAUSE pause
exit /b %EXITCODE%

rem ============================================================================
:docker_mode
echo [Docker] Проверка Docker Compose...
docker compose version >nul 2>&1
if errorlevel 1 (
  echo [ОШИБКА] Docker Compose не найден. Установите Docker Desktop или запустите локально: start.bat
  if not defined NO_PAUSE pause
  exit /b 1
)
if not defined PY goto docker_no_py
echo [Docker] Подготовка backend\.env...
pushd "%BACKEND%" >nul
%PY% -X utf8 scripts\bootstrap_local.py prepare --env-file "%ENV_FILE%" --example-file "%BACKEND%\.env.example" %DEMO_ARG% --out-bat "%RUN_ENV%"
if errorlevel 1 (
  echo [ОШИБКА] Не удалось подготовить backend\.env.
  popd >nul
  if not defined NO_PAUSE pause
  exit /b 1
)
call "%RUN_ENV%"
popd >nul
if /I "%DEMO_MODE%"=="true" set "SIMULATOR_ENABLED=true"
goto docker_up
:docker_no_py
if not exist "%ENV_FILE%" (
  copy /Y "%BACKEND%\.env.example" "%ENV_FILE%" >nul
  echo [ОШИБКА] Создан backend\.env из примера, но Python не найден для генерации секретов.
  echo          Заполните JWT_SECRET, CONNECTION_ENCRYPTION_KEY, ADMIN_PASSWORD вручную и повторите.
  if not defined NO_PAUSE pause
  exit /b 1
)
:docker_up
pushd "%ROOT%" >nul
echo [Docker] Сборка и запуск сервисов ^(postgres, redis, api, worker, beat, simulator^)...
docker compose up -d --build
if errorlevel 1 (
  echo [ОШИБКА] docker compose up завершился с ошибкой.
  popd >nul
  if not defined NO_PAUSE pause
  exit /b 1
)
echo [Docker] Ожидание готовности API...
set "READY="
for /L %%I in (1,1,60) do (
  if not defined READY (
    curl -s -o nul http://127.0.0.1:%APP_PORT%/health/live && set "READY=1"
    if not defined READY ping -n 3 127.0.0.1 >nul
  )
)
if not defined READY (
  echo [ОШИБКА] API не ответил на /health/live за 120 с. Смотрите: docker compose logs api
  popd >nul
  if not defined NO_PAUSE pause
  exit /b 1
)
echo [Docker] Миграции Alembic...
docker compose exec -T api python -X utf8 -m alembic upgrade head
if errorlevel 1 (
  echo [ОШИБКА] Миграции в контейнере не применились.
  popd >nul
  if not defined NO_PAUSE pause
  exit /b 1
)
echo [Docker] Первый администратор...
if not defined ADMIN_LOGIN set "ADMIN_LOGIN=admin"
if not defined ADMIN_PASSWORD (
  echo [ОШИБКА] Не задан ADMIN_PASSWORD: заполните его в backend\.env или переменной окружения.
  popd >nul
  if not defined NO_PAUSE pause
  exit /b 1
)
docker compose exec -T -e ADMIN_LOGIN=%ADMIN_LOGIN% -e ADMIN_PASSWORD=%ADMIN_PASSWORD% -e ADMIN_FULL_NAME=%ADMIN_FULL_NAME% api python -X utf8 -m scripts.seed_admin
if errorlevel 1 echo [ПРЕДУПРЕЖДЕНИЕ] seed_admin завершился с ошибкой — проверьте логин/пароль администратора.
if /I "%DEMO_MODE%"=="true" (
  echo [Docker] Демо-данные...
  docker compose exec -T -e DEMO_MODE=true api python -X utf8 -m scripts.seed_demo
)
echo.
echo ============================================================================
echo  Диспетчерская котельных ^(Docker Compose^): http://localhost:%APP_PORT%
echo    Админ-панель: http://localhost:%APP_PORT%/admin/login  логин: %ADMIN_LOGIN%
echo    Серверный UI: http://localhost:%APP_PORT%/dashboard   Swagger: http://localhost:%APP_PORT%/docs
echo  Остановка: stop.bat --docker  ^(или docker compose down^)
echo ============================================================================
if "%OPEN_BROWSER%"=="1" start "" "http://localhost:%APP_PORT%/admin/login"
if "%MIGRATE_ONLY%"=="1" (
  popd >nul
  exit /b 0
)
popd >nul
if not defined NO_PAUSE pause
exit /b 0
