@echo off
chcp 65001 >nul
setlocal EnableExtensions

rem Остановка «Диспетчерской котельных»:
rem   stop.bat            — остановить локальный uvicorn на порту 8000 (запущенный start.bat)
rem   stop.bat --docker   — остановить контейнеры Docker Compose
set "APP_PORT=8000"

if /I "%~1"=="--docker" (
  docker compose version >nul 2>&1
  if errorlevel 1 (
    echo Docker Compose не найден.
    exit /b 1
  )
  pushd "%~dp0" >nul
  docker compose down
  popd >nul
  exit /b 0
)

echo Поиск процесса, слушающего порт %APP_PORT%...
set "FOUND="
for /f "tokens=5" %%P in ('netstat -ano ^| findstr /R /C:":%APP_PORT% .*LISTENING"') do (
  set "FOUND=1"
  echo Остановка PID %%P...
  taskkill /PID %%P /T /F >nul 2>&1
)
if not defined FOUND (
  echo Процесс на порту %APP_PORT% не найден.
) else (
  echo Сервер остановлен.
)
endlocal
