"""Scheduled and manual PostgreSQL backups (local or UNC share) and verified restore helpers.

Key invariants:
- Target directory is configured via ``BACKUP_DIR`` (local path such as ``/app/var/backups`` or Windows/SMB UNC path
  such as ``\\\\xxx.xxx.xxx.xxx\\каталог_резервного_копирования``).
- Database credentials are never passed on the command line and never written to logs, audit records or API responses;
  ``PGPASSWORD`` is passed only in the child process environment.
- Backups use PostgreSQL custom format (``pg_dump -Fc``), write to a ``.part`` temporary file, verify the ``PGDMP``
  header, compute SHA-256, atomically write ``<file>.dump.sha256`` and rename ``.part`` -> ``.dump``.
- Rotation only touches files matching ``boiler_*Z*.dump`` (and their ``.sha256`` sidecars), never foreign files in
  the shared backup directory, and never removes the backup just created.
- Restore verifies file existence, ``PGDMP`` magic, SHA-256 checksum and ``pg_restore --list`` archive TOC before
  touching the target database.
"""
from __future__ import annotations

import asyncio
import hashlib
import os
import re
import shutil
import subprocess
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import desc, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.exceptions import AppError, ConflictError, ValidationError
from app.core.logging import redact_text
from app.models.infrastructure import BackupRun
from app.services.audit import write_audit
from app.services.context import ClientInfo, Principal, normalize_dt, utcnow

BACKUP_FILENAME_RE = re.compile(r"^boiler_\d{8}T\d{6,9}Z(?:_[0-9a-f]{6,12})?\.dump$")
DB_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")
PG_CUSTOM_MAGIC = b"PGDMP"
ADVISORY_LOCK_KEY = 784512010

_INPROC_BACKUP_LOCK = asyncio.Lock()


class BackupError(AppError):
    status_code = 500
    code = "BACKUP_FAILED"

    def __init__(self, code: str, message: str, *, status_code: int = 500, details: list | None = None):
        super().__init__(message, details=details or [], status_code=status_code, code=code)


def sanitize_target_dir(raw: str | None) -> str:
    """Return a display-safe directory path (strip accidental URL credentials, preserve UNC paths)."""
    val = str(raw or "").strip()
    if not val:
        return ""
    return redact_text(val)[:512]


def is_unc_path(raw: str | None) -> bool:
    val = str(raw or "").strip()
    return val.startswith("\\\\") or (val.startswith("//") and not val.startswith("///"))


def _validate_target_dir_syntax(raw: str | None) -> str:
    val = str(raw or "").strip()
    if not val:
        raise BackupError(
            "BACKUP_DIR_NOT_CONFIGURED",
            "Каталог резервного копирования (BACKUP_DIR) не задан. Укажите локальный путь или сетевой каталог вида \\\\xxx.xxx.xxx.xxx\\каталог_резервного_копирования.",
            status_code=422,
        )
    if any(ch in val for ch in ("\x00", "\r", "\n")):
        raise BackupError("BACKUP_DIR_INVALID", "Некорректный путь каталога резервного копирования.", status_code=422)
    if is_unc_path(val):
        norm = val.replace("/", "\\").lstrip("\\")
        parts = [p for p in norm.split("\\") if p]
        if len(parts) < 2:
            raise BackupError(
                "BACKUP_DIR_INVALID",
                "Некорректный сетевой UNC-путь: укажите сервер и сетевой каталог в формате \\\\xxx.xxx.xxx.xxx\\каталог_резервного_копирования.",
                status_code=422,
            )
    return val


def _ensure_writable_dir_sync(raw_dir: str) -> Path:
    """Ensure the target directory exists and accepts writes (runs in a worker thread so SMB/IO cannot block asyncio)."""
    val = _validate_target_dir_syntax(raw_dir)
    target = Path(val)
    safe = sanitize_target_dir(val)
    try:
        target.mkdir(parents=True, exist_ok=True)
        if not target.is_dir():
            raise BackupError(
                "BACKUP_DIR_UNAVAILABLE",
                f"Путь резервного копирования не является каталогом: {safe}",
                status_code=503,
            )
        probe = target / f".bh_write_probe_{uuid.uuid4().hex[:10]}.tmp"
        try:
            probe.write_bytes(b"ok")
        finally:
            try:
                probe.unlink(missing_ok=True)
            except Exception:
                pass
    except BackupError:
        raise
    except PermissionError as exc:
        raise BackupError(
            "BACKUP_DIR_PERMISSION_DENIED",
            f"Нет прав записи в каталог резервного копирования «{safe}» ({type(exc).__name__}). Проверьте права службы/контейнера или доступ к сетевой шаре.",
            status_code=503,
        ) from exc
    except OSError as exc:
        hint = " Проверьте доступность сетевого ресурса и права SMB." if is_unc_path(val) else ""
        raise BackupError(
            "BACKUP_DIR_UNAVAILABLE",
            f"Каталог резервного копирования «{safe}» недоступен ({type(exc).__name__}).{hint}",
            status_code=503,
        ) from exc
    return target


def resolve_pg_binary(tool: str, pg_bin_dir: str | None = None) -> str:
    """Locate ``pg_dump`` or ``pg_restore`` via BACKUP_PG_BIN_DIR, PATH or standard PostgreSQL installations."""
    if tool not in ("pg_dump", "pg_restore"):
        raise ValueError(f"Unsupported PostgreSQL binary: {tool}")
    s = get_settings()
    configured = (pg_bin_dir if pg_bin_dir is not None else (s.BACKUP_PG_BIN_DIR or "")).strip()
    exe_names = [f"{tool}.exe", tool] if os.name == "nt" else [tool]

    if configured:
        base = Path(configured)
        for name in exe_names:
            cand = base / name
            if cand.is_file():
                return str(cand)
        raise BackupError(
            "PG_BINARY_NOT_FOUND",
            f"Утилита {tool} не найдена в указанном каталоге BACKUP_PG_BIN_DIR («{sanitize_target_dir(configured)}»).",
            status_code=500,
        )

    found = shutil.which(tool)
    if found:
        return found

    search_roots: list[Path] = []
    if os.name == "nt":
        for env_key in ("ProgramFiles", "ProgramFiles(x86)"):
            root = os.environ.get(env_key)
            if root:
                pg_root = Path(root) / "PostgreSQL"
                if pg_root.is_dir():
                    for ver_dir in sorted(pg_root.iterdir(), reverse=True):
                        search_roots.append(ver_dir / "bin")
    else:
        deb_pg = Path("/usr/lib/postgresql")
        if deb_pg.is_dir():
            for ver_dir in sorted(deb_pg.iterdir(), reverse=True):
                search_roots.append(ver_dir / "bin")
        for extra in ("/usr/local/pgsql/bin", "/opt/homebrew/opt/libpq/bin", "/usr/local/opt/libpq/bin"):
            search_roots.append(Path(extra))

    for folder in search_roots:
        for name in exe_names:
            cand = folder / name
            if cand.is_file():
                return str(cand)

    raise BackupError(
        "PG_BINARY_NOT_FOUND",
        f"Утилита PostgreSQL «{tool}» не найдена в PATH. Установите postgresql-client или укажите путь в BACKUP_PG_BIN_DIR.",
        status_code=500,
    )


def _parse_pg_url(database_url: str) -> dict:
    if not database_url:
        raise BackupError("DATABASE_URL_INVALID", "Строка подключения к PostgreSQL не задана.", status_code=422)
    try:
        url = make_url(database_url)
    except Exception as exc:
        raise BackupError("DATABASE_URL_INVALID", "Некорректный формат DATABASE_URL.", status_code=422) from exc
    if not (url.drivername or "").startswith("postgres"):
        raise BackupError("DATABASE_NOT_POSTGRES", "Резервное копирование pg_dump поддерживается только для PostgreSQL.", status_code=422)
    dbname = (url.database or "").lstrip("/")
    if not dbname:
        raise BackupError("DATABASE_URL_INVALID", "В DATABASE_URL не указано имя базы данных.", status_code=422)
    return {
        "host": url.host or "localhost",
        "port": int(url.port or 5432),
        "username": url.username or "postgres",
        "password": url.password or "",
        "database": dbname,
    }


def _pg_subprocess_env(password: str) -> dict[str, str]:
    env = os.environ.copy()
    if password:
        env["PGPASSWORD"] = password
    else:
        env.pop("PGPASSWORD", None)
    env.setdefault("PGCONNECT_TIMEOUT", "10")
    env["LC_MESSAGES"] = "C"
    return env


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _read_magic(path: Path, length: int = 5) -> bytes:
    with path.open("rb") as fh:
        return fh.read(length)


def _clean_proc_error(stderr: str | None, password: str = "") -> str:
    msg = (stderr or "").strip()
    if password:
        msg = msg.replace(password, "***")
    msg = redact_text(msg)
    lines = [ln.strip() for ln in msg.splitlines() if ln.strip()]
    summary = "; ".join(lines[:3]) if lines else "процесс завершился с ошибкой"
    return summary[:360]


def _dump_database_sync(
    *,
    pg_dump_bin: str,
    conn_info: dict,
    target_dir: str,
    filename: str,
    timeout_seconds: int,
) -> dict:
    folder = _ensure_writable_dir_sync(target_dir)
    final_path = folder / filename
    part_path = folder / f"{filename}.part"
    sha_part_path = folder / f"{filename}.sha256.part"
    sha_path = folder / f"{filename}.sha256"

    cmd = [
        pg_dump_bin,
        "--format=custom",
        "--no-owner",
        "--no-privileges",
        "--encoding=UTF8",
        "--host", conn_info["host"],
        "--port", str(conn_info["port"]),
        "--username", conn_info["username"],
        "--file", str(part_path),
        conn_info["database"],
    ]
    env = _pg_subprocess_env(conn_info["password"])
    t0 = time.perf_counter()
    try:
        try:
            proc = subprocess.run(
                cmd,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=max(10, int(timeout_seconds)),
            )
        except subprocess.TimeoutExpired as exc:
            raise BackupError(
                "BACKUP_TIMEOUT",
                f"Превышен таймаут резервного копирования ({int(timeout_seconds)} с).",
                status_code=504,
            ) from exc
        if proc.returncode != 0:
            detail = _clean_proc_error(proc.stderr or proc.stdout, conn_info["password"])
            raise BackupError("BACKUP_PG_DUMP_FAILED", f"Ошибка pg_dump: {detail}", status_code=500)
        if not part_path.is_file():
            raise BackupError("BACKUP_EMPTY_OUTPUT", "Файл дампа не был создан утилитой pg_dump.", status_code=500)
        size_bytes = part_path.stat().st_size
        if size_bytes <= len(PG_CUSTOM_MAGIC) or _read_magic(part_path) != PG_CUSTOM_MAGIC:
            raise BackupError("BACKUP_INVALID_FORMAT", "Созданный файл дампа повреждён или не соответствует формату pg_dump -Fc.", status_code=500)
        digest = _sha256_file(part_path)
        sha_part_path.write_text(f"{digest}  {filename}\n", encoding="utf-8")
        os.replace(part_path, final_path)
        os.replace(sha_part_path, sha_path)
        dur_ms = max(1, int(round((time.perf_counter() - t0) * 1000)))
        return {
            "path": str(final_path),
            "checksum_path": str(sha_path),
            "filename": filename,
            "size_bytes": int(size_bytes),
            "sha256": digest,
            "duration_ms": dur_ms,
        }
    finally:
        for tmp in (part_path, sha_part_path):
            try:
                tmp.unlink(missing_ok=True)
            except Exception:
                pass


def prune_old_backups_sync(
    target_dir: str,
    *,
    keep_count: int,
    keep_days: int,
    protect_filename: str | None = None,
    now: datetime | None = None,
) -> list[str]:
    """Delete expired ``boiler_*Z*.dump`` files (and ``.sha256`` sidecars) according to retention settings."""
    if (keep_count is None or int(keep_count) <= 0) and (keep_days is None or int(keep_days) <= 0):
        return []
    folder = Path(target_dir)
    if not folder.is_dir():
        return []
    now_utc = normalize_dt(now or utcnow())
    entries: list[tuple[float, str, Path]] = []
    for item in folder.iterdir():
        if not item.is_file():
            continue
        if not BACKUP_FILENAME_RE.match(item.name):
            continue
        try:
            mtime = item.stat().st_mtime
        except OSError:
            continue
        entries.append((mtime, item.name, item))
    # Newest first (by mtime + filename UTC millisecond timestamp)
    entries.sort(key=lambda x: (x[0], x[1]), reverse=True)
    to_remove: list[Path] = []
    cutoff_ts = (now_utc - timedelta(days=int(keep_days))).timestamp() if keep_days and int(keep_days) > 0 else None
    for idx, (mtime, name, path) in enumerate(entries):
        if protect_filename and name == protect_filename:
            continue
        over_count = bool(keep_count and int(keep_count) > 0 and idx >= int(keep_count))
        over_age = bool(cutoff_ts is not None and mtime < cutoff_ts)
        if over_count or over_age:
            to_remove.append(path)
    removed: list[str] = []
    for dump_file in to_remove:
        sidecar = Path(str(dump_file) + ".sha256")
        try:
            dump_file.unlink(missing_ok=True)
            sidecar.unlink(missing_ok=True)
            removed.append(dump_file.name)
        except OSError:
            continue
    return removed


def _parse_hhmm_strict(raw: str | None) -> tuple[int, int] | None:
    txt = str(raw or "").strip()
    if not txt or ":" not in txt:
        return None
    try:
        hh, mm = txt.split(":", 1)
        h, m = int(hh), int(mm)
        if 0 <= h <= 23 and 0 <= m <= 59:
            return h, m
    except Exception:
        return None
    return None


async def is_backup_due(db: AsyncSession, *, now: datetime | None = None, s=None) -> tuple[bool, datetime | None]:
    """Return ``(due, next_due_at_utc)`` for the scheduled backup policy."""
    s = s or get_settings()
    now_utc = normalize_dt(now or utcnow())
    if not bool(getattr(s, "BACKUP_ENABLED", False)) or not str(getattr(s, "BACKUP_DIR", "") or "").strip():
        return False, None

    last_ok = (
        await db.execute(
            select(BackupRun)
            .where(BackupRun.status == "ok")
            .order_by(desc(BackupRun.started_at))
            .limit(1)
        )
    ).scalar_one_or_none()
    # Avoid retry storms when the backup share/binary fails: wait at least min(300s, interval) after a failed scheduled attempt.
    last_failed_sched = (
        await db.execute(
            select(BackupRun)
            .where(BackupRun.status == "failed", BackupRun.trigger == "scheduled")
            .order_by(desc(BackupRun.started_at))
            .limit(1)
        )
    ).scalar_one_or_none()
    interval = max(1, int(getattr(s, "BACKUP_INTERVAL_SECONDS", 86400) or 86400))
    cooldown = min(300, interval)
    if last_failed_sched is not None and last_failed_sched.started_at is not None:
        if (now_utc - normalize_dt(last_failed_sched.started_at)) < timedelta(seconds=cooldown):
            retry_at = normalize_dt(last_failed_sched.started_at) + timedelta(seconds=cooldown)
            return False, retry_at

    hhmm = _parse_hhmm_strict(getattr(s, "BACKUP_SCHEDULE_TIME", ""))
    if hhmm is not None:
        from app.services.schedule import schedule_tz

        tz, _ = schedule_tz()
        local_now = now_utc.astimezone(tz)
        today_slot_local = local_now.replace(hour=hhmm[0], minute=hhmm[1], second=0, microsecond=0)
        today_slot_utc = normalize_dt(today_slot_local)
        if local_now < today_slot_local:
            return False, today_slot_utc
        if last_ok is not None and last_ok.started_at is not None and normalize_dt(last_ok.started_at) >= today_slot_utc:
            tomorrow_local = (local_now + timedelta(days=1)).replace(hour=hhmm[0], minute=hhmm[1], second=0, microsecond=0)
            return False, normalize_dt(tomorrow_local)
        return True, now_utc

    if last_ok is None or last_ok.started_at is None:
        return True, now_utc
    next_due = normalize_dt(last_ok.started_at) + timedelta(seconds=interval)
    return now_utc >= next_due, next_due


def backup_run_out(run: BackupRun) -> dict:
    return {
        "id": str(run.id),
        "trigger": run.trigger,
        "status": run.status,
        "target_dir": run.target_dir,
        "filename": run.filename,
        "size_bytes": int(run.size_bytes) if run.size_bytes is not None else None,
        "sha256": run.sha256,
        "duration_ms": run.duration_ms,
        "pruned_count": int(run.pruned_count or 0),
        "error_code": run.error_code,
        "error_message": run.error_message,
        "triggered_by": str(run.triggered_by) if run.triggered_by else None,
        "triggered_by_login": run.triggered_by_login,
        "started_at": normalize_dt(run.started_at) if run.started_at else None,
        "finished_at": normalize_dt(run.finished_at) if run.finished_at else None,
    }


async def run_backup(
    db: AsyncSession,
    *,
    trigger: str = "manual",
    target_dir: str | None = None,
    actor: Principal | None = None,
    info: ClientInfo | None = None,
    now: datetime | None = None,
) -> dict:
    """Execute a PostgreSQL backup into ``BACKUP_DIR`` (or explicit ``target_dir``), record ``BackupRun`` and audit."""
    s = get_settings()
    started = normalize_dt(now or utcnow())
    raw_dir = (target_dir if target_dir is not None else (s.BACKUP_DIR or "")).strip()
    safe_dir = sanitize_target_dir(raw_dir)
    actor_login = actor.login if actor is not None else ("system" if trigger == "scheduled" else "cli")
    actor_role = actor.role if actor is not None else "SYSTEM"

    if _INPROC_BACKUP_LOCK.locked():
        raise ConflictError("Резервное копирование уже выполняется", [{"code": "BACKUP_ALREADY_RUNNING"}])

    async with _INPROC_BACKUP_LOCK:
        # Cross-process protection: check for an active BackupRun that has not timed out yet.
        timeout_sec = max(10, int(getattr(s, "BACKUP_TIMEOUT_SECONDS", 600) or 600))
        stale_cutoff = started - timedelta(seconds=timeout_sec + 30)
        running = (
            await db.execute(
                select(BackupRun)
                .where(BackupRun.status == "running", BackupRun.started_at >= stale_cutoff)
                .limit(1)
            )
        ).scalar_one_or_none()
        if running is not None:
            raise ConflictError("Резервное копирование уже выполняется другим процессом", [{"run_id": str(running.id)}])

        rec = BackupRun(
            trigger=trigger[:16],
            status="running",
            target_dir=safe_dir,
            triggered_by=actor.id if actor is not None else None,
            triggered_by_login=actor_login,
            started_at=started,
        )
        db.add(rec)
        await db.commit()
        await db.refresh(rec)

        ms = started.microsecond // 1000
        stamp = f"{started.strftime('%Y%m%dT%H%M%S')}{ms:03d}Z"
        filename = f"boiler_{stamp}_{rec.id.hex[:8]}.dump"
        try:
            _validate_target_dir_syntax(raw_dir)
            pg_dump_bin = resolve_pg_binary("pg_dump")
            conn_info = _parse_pg_url(s.DATABASE_URL)
            dump_res = await asyncio.to_thread(
                _dump_database_sync,
                pg_dump_bin=pg_dump_bin,
                conn_info=conn_info,
                target_dir=raw_dir,
                filename=filename,
                timeout_seconds=timeout_sec,
            )
            pruned = await asyncio.to_thread(
                prune_old_backups_sync,
                raw_dir,
                keep_count=int(getattr(s, "BACKUP_KEEP_COUNT", 14) or 0),
                keep_days=int(getattr(s, "BACKUP_KEEP_DAYS", 30) or 0),
                protect_filename=filename,
                now=started,
            )
            finished = utcnow()
            rec.status = "ok"
            rec.filename = dump_res["filename"]
            rec.size_bytes = dump_res["size_bytes"]
            rec.sha256 = dump_res["sha256"]
            rec.duration_ms = dump_res["duration_ms"]
            rec.pruned_count = len(pruned)
            rec.error_code = None
            rec.error_message = None
            rec.finished_at = finished
            await write_audit(
                db,
                action="backup.created",
                entity_type="backup",
                entity_id=rec.id,
                after={
                    "trigger": trigger,
                    "target_dir": safe_dir,
                    "filename": rec.filename,
                    "size_bytes": rec.size_bytes,
                    "sha256": rec.sha256,
                    "duration_ms": rec.duration_ms,
                    "pruned_count": rec.pruned_count,
                },
                actor=actor,
                actor_login=None if actor else actor_login,
                actor_role=None if actor else actor_role,
                info=info,
                created_at=finished,
            )
            await db.commit()
            return backup_run_out(rec)
        except Exception as exc:
            finished = utcnow()
            code = exc.code if isinstance(exc, AppError) else type(exc).__name__
            message = exc.message if isinstance(exc, AppError) else f"Ошибка резервного копирования ({type(exc).__name__})"
            rec.status = "failed"
            rec.error_code = str(code)[:64]
            rec.error_message = redact_text(str(message))[:500]
            rec.finished_at = finished
            await write_audit(
                db,
                action="backup.failed",
                entity_type="backup",
                entity_id=rec.id,
                after={
                    "trigger": trigger,
                    "target_dir": safe_dir,
                    "error_code": rec.error_code,
                    "error_message": rec.error_message,
                },
                actor=actor,
                actor_login=None if actor else actor_login,
                actor_role=None if actor else actor_role,
                info=info,
                created_at=finished,
            )
            await db.commit()
            if isinstance(exc, AppError):
                raise
            raise BackupError("BACKUP_FAILED", rec.error_message or "Ошибка резервного копирования") from exc


async def run_scheduled_backup_if_due(db: AsyncSession, *, now: datetime | None = None) -> dict:
    """Background hook: run a scheduled backup when ``BACKUP_ENABLED=true`` and the next window is due."""
    s = get_settings()
    if not bool(getattr(s, "BACKUP_ENABLED", False)):
        return {"ran": False, "reason": "disabled"}
    if not str(getattr(s, "BACKUP_DIR", "") or "").strip():
        return {"ran": False, "reason": "no_backup_dir"}
    due, next_due = await is_backup_due(db, now=now, s=s)
    if not due:
        return {"ran": False, "reason": "not_due", "next_due_at": next_due}
    try:
        res = await run_backup(db, trigger="scheduled", now=now)
        return {"ran": True, "status": "ok", "run": res}
    except ConflictError:
        return {"ran": False, "reason": "already_running"}
    except BackupError as exc:
        return {"ran": True, "status": "failed", "error_code": exc.code, "error_message": exc.message}


def parse_checksum_file(sha_path: Path) -> str:
    if not sha_path.is_file():
        raise BackupError(
            "BACKUP_CHECKSUM_MISSING",
            f"Файл контрольной суммы не найден: {sanitize_target_dir(str(sha_path))}",
            status_code=422,
        )
    text_val = sha_path.read_text(encoding="utf-8", errors="replace").strip()
    first = text_val.split()[0].strip().lower() if text_val else ""
    if not re.fullmatch(r"[0-9a-f]{64}", first):
        raise BackupError("BACKUP_CHECKSUM_INVALID", "Некорректный формат файла контрольной суммы SHA-256.", status_code=422)
    return first


def find_latest_backup_file(backup_dir: str) -> Path:
    val = _validate_target_dir_syntax(backup_dir)
    folder = Path(val)
    if not folder.is_dir():
        raise BackupError(
            "BACKUP_DIR_UNAVAILABLE",
            f"Каталог резервного копирования недоступен: {sanitize_target_dir(val)}",
            status_code=503,
        )
    candidates = [p for p in folder.iterdir() if p.is_file() and BACKUP_FILENAME_RE.match(p.name)]
    if not candidates:
        raise BackupError(
            "BACKUP_FILE_NOT_FOUND",
            f"В каталоге «{sanitize_target_dir(val)}» нет файлов резервных копий boiler_*.dump.",
            status_code=404,
        )
    candidates.sort(key=lambda p: (p.stat().st_mtime, p.name), reverse=True)
    return candidates[0]


def verify_backup_file(
    dump_path: str | Path,
    *,
    expected_sha256: str | None = None,
    require_checksum: bool = True,
    verify_archive: bool = True,
    pg_bin_dir: str | None = None,
    timeout_seconds: int = 120,
) -> dict:
    """Verify a ``.dump`` file: existence, ``PGDMP`` magic, SHA-256 sidecar/expected digest and ``pg_restore --list``."""
    path = Path(dump_path)
    safe = sanitize_target_dir(str(path))
    if not path.is_file():
        raise BackupError("BACKUP_FILE_NOT_FOUND", f"Файл резервной копии не найден: {safe}", status_code=404)
    size_bytes = path.stat().st_size
    if size_bytes <= len(PG_CUSTOM_MAGIC) or _read_magic(path) != PG_CUSTOM_MAGIC:
        raise BackupError("BACKUP_INVALID_FORMAT", f"Файл «{path.name}» не является корректным дампом PostgreSQL (-Fc).", status_code=422)

    expected = (expected_sha256 or "").strip().lower() or None
    sha_file = Path(str(path) + ".sha256")
    if expected is None:
        if sha_file.is_file():
            expected = parse_checksum_file(sha_file)
        elif require_checksum:
            raise BackupError(
                "BACKUP_CHECKSUM_MISSING",
                f"Отсутствует файл контрольной суммы «{sha_file.name}» для проверки целостности дампа.",
                status_code=422,
            )

    actual = _sha256_file(path)
    if expected is not None and actual != expected:
        raise BackupError(
            "BACKUP_CHECKSUM_MISMATCH",
            f"Контрольная сумма SHA-256 дампа «{path.name}» не совпадает (файл повреждён или изменён).",
            status_code=422,
            details=[{"expected": expected, "actual": actual}],
        )

    toc_entries = 0
    has_public_schema_entry = False
    if verify_archive:
        pg_restore_bin = resolve_pg_binary("pg_restore", pg_bin_dir=pg_bin_dir)
        proc = subprocess.run(
            [pg_restore_bin, "--list", str(path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=max(10, int(timeout_seconds)),
        )
        if proc.returncode != 0:
            detail = _clean_proc_error(proc.stderr or proc.stdout)
            raise BackupError("BACKUP_ARCHIVE_CORRUPTED", f"Архив дампа не прошёл проверку pg_restore --list: {detail}", status_code=422)
        for line in proc.stdout.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith(";"):
                continue
            toc_entries += 1
            if "SCHEMA - public " in stripped or stripped.endswith("SCHEMA - public"):
                has_public_schema_entry = True

    return {
        "filename": path.name,
        "path": str(path),
        "size_bytes": int(size_bytes),
        "sha256": actual,
        "checksum_verified": expected is not None,
        "toc_entries": toc_entries,
        "has_public_schema_entry": has_public_schema_entry,
    }


def _psycopg_dsn(conn_info: dict, database: str | None = None) -> str:
    dbn = database or conn_info["database"]
    user = conn_info["username"]
    pwd = conn_info["password"]
    host = conn_info["host"]
    port = conn_info["port"]
    from urllib.parse import quote_plus

    auth = f"{quote_plus(user)}:{quote_plus(pwd)}" if pwd else quote_plus(user)
    return f"postgresql://{auth}@{host}:{port}/{quote_plus(dbn)}"


def restore_backup_to_database(
    dump_path: str | Path,
    *,
    target_database_url: str,
    source_database_url: str | None = None,
    allow_same_as_source: bool = False,
    create_db: bool = False,
    clean: bool = True,
    expected_sha256: str | None = None,
    require_checksum: bool = True,
    pg_bin_dir: str | None = None,
    timeout_seconds: int | None = None,
) -> dict:
    """Verify a backup archive and restore it into ``target_database_url`` via ``pg_restore``."""
    import psycopg

    s = get_settings()
    to_sec = max(15, int(timeout_seconds or getattr(s, "BACKUP_TIMEOUT_SECONDS", 600) or 600))
    target = _parse_pg_url(target_database_url)
    if source_database_url:
        src = _parse_pg_url(source_database_url)
        same = (
            src["host"].lower() == target["host"].lower()
            and int(src["port"]) == int(target["port"])
            and src["database"] == target["database"]
        )
        if same and not allow_same_as_source:
            raise BackupError(
                "RESTORE_SAME_DB_FORBIDDEN",
                "Целевая БД совпадает с рабочей DATABASE_URL. Для восстановления в отдельную БД укажите другой URL, либо явно подтвердите перезапись (--allow-overwrite).",
                status_code=409,
            )

    # Always verify integrity & TOC BEFORE touching the target database!
    verified = verify_backup_file(
        dump_path,
        expected_sha256=expected_sha256,
        require_checksum=require_checksum,
        verify_archive=True,
        pg_bin_dir=pg_bin_dir,
        timeout_seconds=min(120, to_sec),
    )
    pg_restore_bin = resolve_pg_binary("pg_restore", pg_bin_dir=pg_bin_dir)

    if create_db:
        dbname = target["database"]
        if not DB_IDENT_RE.fullmatch(dbname):
            raise ValidationError("Недопустимое имя целевой базы данных для автоматического создания")
        maint_dsn = _psycopg_dsn(target, database="postgres")
        with psycopg.connect(maint_dsn, autocommit=True) as conn:
            exists = conn.execute("SELECT 1 FROM pg_database WHERE datname = %s", (dbname,)).fetchone()
            if exists is None:
                conn.execute(f'CREATE DATABASE "{dbname}" ENCODING \'UTF8\'')

    target_dsn = _psycopg_dsn(target)
    with psycopg.connect(target_dsn, autocommit=True) as conn:
        row = conn.execute(
            "SELECT count(*) FROM information_schema.tables WHERE table_schema = 'public' AND table_type = 'BASE TABLE'"
        ).fetchone()
        existing_tables = int(row[0]) if row else 0
        if existing_tables > 0 and not clean:
            raise BackupError(
                "RESTORE_TARGET_NOT_EMPTY",
                f"Целевая БД «{target['database']}» уже содержит таблицы ({existing_tables}); используйте режим очистки (--clean) или пустую БД.",
                status_code=409,
            )
        if existing_tables > 0 and clean:
            conn.execute("DROP SCHEMA IF EXISTS public CASCADE")
            conn.execute("CREATE SCHEMA public")
        else:
            conn.execute("CREATE SCHEMA IF NOT EXISTS public")

    t0 = time.perf_counter()
    cmd = [
        pg_restore_bin,
        "--no-owner",
        "--no-privileges",
        "--exit-on-error",
        "--host", target["host"],
        "--port", str(target["port"]),
        "--username", target["username"],
        "--dbname", target["database"],
        str(Path(dump_path)),
    ]
    env = _pg_subprocess_env(target["password"])
    try:
        proc = subprocess.run(
            cmd,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=to_sec,
        )
    except subprocess.TimeoutExpired as exc:
        raise BackupError("RESTORE_TIMEOUT", f"Превышен таймаут pg_restore ({to_sec} с).", status_code=504) from exc
    if proc.returncode != 0:
        detail = _clean_proc_error(proc.stderr or proc.stdout, target["password"])
        raise BackupError("RESTORE_PG_RESTORE_FAILED", f"Ошибка pg_restore: {detail}", status_code=500)

    dur_ms = max(1, int(round((time.perf_counter() - t0) * 1000)))
    alembic_rev: str | None = None
    table_count = 0
    with psycopg.connect(target_dsn, autocommit=True) as conn:
        row = conn.execute(
            "SELECT count(*) FROM information_schema.tables WHERE table_schema = 'public' AND table_type = 'BASE TABLE'"
        ).fetchone()
        table_count = int(row[0]) if row else 0
        has_alembic = conn.execute(
            "SELECT 1 FROM information_schema.tables WHERE table_schema = 'public' AND table_name = 'alembic_version'"
        ).fetchone()
        if has_alembic:
            ver = conn.execute("SELECT version_num FROM alembic_version LIMIT 1").fetchone()
            alembic_rev = str(ver[0]) if ver else None

    return {
        "ok": True,
        "filename": verified["filename"],
        "sha256": verified["sha256"],
        "size_bytes": verified["size_bytes"],
        "target_database": target["database"],
        "tables_restored": table_count,
        "alembic_version": alembic_rev,
        "duration_ms": dur_ms,
    }


async def backup_public_status(db: AsyncSession, *, limit: int = 20) -> dict:
    """Safe backup configuration and run history for the admin panel (no DSN or passwords)."""
    s = get_settings()
    raw_dir = (s.BACKUP_DIR or "").strip()
    due, next_due = await is_backup_due(db, s=s)
    runs = list(
        (
            await db.execute(
                select(BackupRun)
                .order_by(desc(BackupRun.started_at))
                .limit(max(1, min(100, int(limit))))
            )
        ).scalars().all()
    )
    last_ok = (
        await db.execute(
            select(BackupRun)
            .where(BackupRun.status == "ok")
            .order_by(desc(BackupRun.started_at))
            .limit(1)
        )
    ).scalar_one_or_none()
    pg_dump_found = True
    pg_restore_found = True
    try:
        resolve_pg_binary("pg_dump")
    except BackupError:
        pg_dump_found = False
    try:
        resolve_pg_binary("pg_restore")
    except BackupError:
        pg_restore_found = False
    return {
        "enabled": bool(s.BACKUP_ENABLED),
        "target_dir": sanitize_target_dir(raw_dir),
        "configured": bool(raw_dir),
        "is_unc": is_unc_path(raw_dir),
        "interval_seconds": int(s.BACKUP_INTERVAL_SECONDS),
        "schedule_time": (s.BACKUP_SCHEDULE_TIME or "").strip() or None,
        "timezone": s.SHIFT_TIMEZONE,
        "keep_count": int(s.BACKUP_KEEP_COUNT),
        "keep_days": int(s.BACKUP_KEEP_DAYS),
        "timeout_seconds": int(s.BACKUP_TIMEOUT_SECONDS),
        "pg_dump_available": pg_dump_found,
        "pg_restore_available": pg_restore_found,
        "due_now": due,
        "next_due_at": next_due,
        "last_ok": backup_run_out(last_ok) if last_ok is not None else None,
        "runs": [backup_run_out(r) for r in runs],
    }
