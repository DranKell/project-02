"""Local Windows launcher helper used by start.bat / stop.bat.

Subcommands:
  prepare  — create/update backend/.env from backend/.env.example (secrets, DB password, demo mode),
             ensure ADMIN_LOGIN/ADMIN_PASSWORD, write backend/var/run_env.bat with env settings.
  check-db — check that PostgreSQL from backend/.env accepts TCP connections (exit 0/1).
  summary  — print safe launch summary (no secrets).
"""
from __future__ import annotations

import argparse
import base64
import os
import re
import secrets
import socket
import sys
import urllib.parse
from pathlib import Path

_ENV_RE = re.compile(r"^([A-Z0-9_]+)=(.*)$")


def read_env_file(path: Path) -> dict[str, str]:
    env: dict[str, str] = {}
    if not path.exists():
        return env
    for line in path.read_text(encoding="utf-8").splitlines():
        m = _ENV_RE.match(line.strip())
        if m:
            env[m.group(1)] = m.group(2).strip()
    return env


def update_env_file(path: Path, updates: dict[str, str], append_missing: bool = True) -> None:
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    lines = text.splitlines()
    seen: set[str] = set()
    out: list[str] = []
    for line in lines:
        m = _ENV_RE.match(line.strip())
        if not m:
            out.append(line)
            continue
        key = m.group(1)
        if key in updates:
            out.append(f"{key}={updates[key]}")
            seen.add(key)
        else:
            out.append(line)
    if append_missing:
        for key, value in updates.items():
            if key not in seen:
                out.append(f"{key}={value}")
    path.write_text("\n".join(out) + "\n", encoding="utf-8")


def _needs_value(value: str | None) -> bool:
    return not value or value.strip() == "" or value.strip().startswith("CHANGE_ME")


def prepare(env_file: Path, example_file: Path, *, demo: bool, out_bat: Path | None) -> int:
    if not env_file.exists():
        if not example_file.exists():
            print(f"[ОШИБКА] Не найден шаблон {example_file}")
            return 1
        env_file.write_text(example_file.read_text(encoding="utf-8"), encoding="utf-8")
        print(f"      Создан {env_file} из {example_file.name}")
    env = read_env_file(env_file)
    updates: dict[str, str] = {}

    if _needs_value(env.get("JWT_SECRET")):
        updates["JWT_SECRET"] = secrets.token_hex(48)
    if _needs_value(env.get("CONNECTION_ENCRYPTION_KEY")):
        updates["CONNECTION_ENCRYPTION_KEY"] = base64.b64encode(os.urandom(32)).decode()
    if _needs_value(env.get("POSTGRES_PASSWORD")):
        # Local Windows PostgreSQL: the built-in superuser is postgres; in Docker Compose the DB credentials
        # are set explicitly in docker-compose.yml and do not depend on this value.
        updates["POSTGRES_PASSWORD"] = "postgres"
    pg_password = updates.get("POSTGRES_PASSWORD", env.get("POSTGRES_PASSWORD", "postgres"))
    db_url = env.get("DATABASE_URL", "")
    if db_url and "CHANGE_ME" in db_url:
        # Local default: postgres superuser on localhost:5432 (edit backend/.env for another user/password/port).
        updates["DATABASE_URL"] = f"postgresql+asyncpg://postgres:{urllib.parse.quote(pg_password, safe='')}@localhost:5432/boiler"
    # Local launch serves plain http://127.0.0.1:8000: Secure cookies would not be sent by browsers.
    if env.get("COOKIE_SECURE", "").lower() == "true":
        updates["COOKIE_SECURE"] = "false"
    if demo and env.get("DEMO_MODE", "").lower() != "true":
        updates["DEMO_MODE"] = "true"
    if demo and env.get("SIMULATOR_ENABLED", "").lower() != "true":
        # --demo starts the telemetry/СКУД simulator (and demo cameras) so /dashboard shows live demo data.
        updates["SIMULATOR_ENABLED"] = "true"
    if _needs_value(env.get("ADMIN_LOGIN")):
        updates["ADMIN_LOGIN"] = "admin"
    if _needs_value(env.get("ADMIN_PASSWORD")):
        updates["ADMIN_PASSWORD"] = "Admin-" + secrets.token_urlsafe(12)
    if updates:
        update_env_file(env_file, updates)
        print(f"      {env_file.name} обновлён: секреты/локальные параметры подготовлены.")
    else:
        print(f"      {env_file.name} уже настроен.")

    env = read_env_file(env_file)
    db_url = env.get("DATABASE_URL", "")
    if "CHANGE_ME" in db_url:
        print("[ОШИБКА] В backend/.env остался CHANGE_ME в DATABASE_URL — укажите реальные параметры PostgreSQL.")
        return 1
    if out_bat is not None:
        out_bat.parent.mkdir(parents=True, exist_ok=True)
        lines = [
            "@echo off",
            f'set "DATABASE_URL={db_url}"',
            f'set "POSTGRES_PASSWORD={env.get("POSTGRES_PASSWORD", "")}"',
            f'set "JOB_RUNNER={env.get("JOB_RUNNER", "inprocess")}"',
            f'set "DEMO_MODE={env.get("DEMO_MODE", "false")}"',
            f'set "SIMULATOR_ENABLED={env.get("SIMULATOR_ENABLED", "false")}"',
            f'set "ADMIN_LOGIN={env.get("ADMIN_LOGIN", "admin")}"',
            f'set "ADMIN_PASSWORD={env.get("ADMIN_PASSWORD", "")}"',
            f'set "ADMIN_FULL_NAME={env.get("ADMIN_FULL_NAME", "Администратор")}"',
            f'set "MIKO_PBX_ENABLED={env.get("MIKO_PBX_ENABLED", "false")}"',
        ]
        out_bat.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return 0


def _parse_db_url(env_file: Path) -> tuple[str, str, int, str] | None:
    """Return (user, host, port, dbname) from DATABASE_URL."""
    env = read_env_file(env_file)
    url = env.get("DATABASE_URL", "")
    m = re.match(r"^[^:]+://([^:@/]+)(?::[^@]*)?@([^:/]+)(?::(\d+))?/([^?]+)", url)
    if not m:
        return None
    return urllib.parse.unquote(m.group(1)), m.group(2), int(m.group(3) or 5432), m.group(4)


def ensure_db(env_file: Path) -> int:
    """Create the target database from DATABASE_URL when it does not exist (local startup convenience)."""
    env = read_env_file(env_file)
    url = env.get("DATABASE_URL", "")
    target = _parse_db_url(env_file)
    if target is None:
        print("[ОШИБКА] Не удалось разобрать DATABASE_URL в backend/.env")
        return 1
    user, host, port, dbname = target
    if not re.match(r"^[A-Za-z0-9_]+$", dbname):
        print(f"[ОШИБКА] Недопустимое имя БД в DATABASE_URL: {dbname!r}")
        return 1
    try:
        import psycopg
    except Exception as exc:  # noqa: BLE001
        print(f"[ОШИБКА] Нет psycopg для проверки БД: {type(exc).__name__}")
        return 1
    dsn = url.replace("postgresql+asyncpg://", "postgresql://").replace("postgresql+psycopg://", "postgresql://")
    try:
        with psycopg.connect(dsn, connect_timeout=3) as conn:
            conn.close()
        print(f"      База данных «{dbname}» уже существует.")
        return 0
    except Exception as exc:  # noqa: BLE001
        first_err = exc
    # Try creating it via the maintenance database «postgres» with the same credentials.
    try:
        admin_url = re.sub(r"/([^/?]+)(\?.*)?$", r"/postgres\2", url).replace("postgresql+asyncpg://", "postgresql://").replace("postgresql+psycopg://", "postgresql://")
        with psycopg.connect(admin_url, connect_timeout=3, autocommit=True) as conn:
            exists = conn.execute("SELECT 1 FROM pg_database WHERE datname = %s", (dbname,)).fetchone()
            if not exists:
                conn.execute(f'CREATE DATABASE "{dbname}"')
                print(f"      Создана база данных «{dbname}».")
            else:
                print(f"      База данных «{dbname}» уже существует.")
        return 0
    except Exception as exc:  # noqa: BLE001
        print(f"[ОШИБКА] Не удалось подключиться к PostgreSQL ({host}:{port}, пользователь {user}): {type(first_err).__name__}/{type(exc).__name__}.")
        print("          Проверьте DATABASE_URL (пользователь, пароль, порт) в backend\\.env или создайте БД вручную:")
        print(f"          CREATE DATABASE {dbname};")
        return 1


def _db_target(env_file: Path) -> tuple[str, int] | None:
    env = read_env_file(env_file)
    url = env.get("DATABASE_URL", "")
    m = re.match(r"^[^:]+://(?:[^@/]+@)?(\[[^\]]+\]|[^:/]+)(?::(\d+))?/", url)
    if not m:
        return None
    host = m.group(1).strip("[]")
    port = int(m.group(2) or 5432)
    return host, port


def check_db(env_file: Path, timeout: float = 1.5) -> int:
    target = _db_target(env_file)
    if target is None:
        print("[ОШИБКА] Не удалось разобрать DATABASE_URL в backend/.env")
        return 1
    host, port = target
    s = socket.socket()
    s.settimeout(timeout)
    try:
        rc = s.connect_ex((host, port))
    finally:
        s.close()
    return 0 if rc == 0 else 1


def summary(env_file: Path) -> int:
    env = read_env_file(env_file)
    target = _db_target(env_file)
    print(f"PG_TARGET={target[0] + ':' + str(target[1]) if target else '?'}")
    print(f"JOB_RUNNER={env.get('JOB_RUNNER', 'inprocess')}")
    print(f"DEMO_MODE={env.get('DEMO_MODE', 'false')}")
    print(f"SIMULATOR_ENABLED={env.get('SIMULATOR_ENABLED', 'false')}")
    print(f"MIKO_PBX_ENABLED={env.get('MIKO_PBX_ENABLED', 'false')}")
    print(f"APP_PG_HOST={env.get('APP_PG_HOST', '')}")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Bootstrap helper for local Windows launch")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("prepare")
    p.add_argument("--env-file", required=True)
    p.add_argument("--example-file", required=True)
    p.add_argument("--demo", action="store_true")
    p.add_argument("--out-bat", default="")
    c = sub.add_parser("check-db")
    c.add_argument("--env-file", required=True)
    e = sub.add_parser("ensure-db")
    e.add_argument("--env-file", required=True)
    s = sub.add_parser("summary")
    s.add_argument("--env-file", required=True)
    a = ap.parse_args(argv)
    env_file = Path(a.env_file)
    if a.cmd == "prepare":
        return prepare(env_file, Path(a.example_file), demo=bool(a.demo), out_bat=Path(a.out_bat) if a.out_bat else None)
    if a.cmd == "check-db":
        return check_db(env_file)
    if a.cmd == "ensure-db":
        return ensure_db(env_file)
    if a.cmd == "summary":
        return summary(env_file)
    return 2


if __name__ == "__main__":
    sys.exit(main())
