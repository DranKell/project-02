"""Create an on-demand PostgreSQL backup into BACKUP_DIR (or --dir, including UNC shares).

Usage:
  python -m scripts.run_backup
  python -m scripts.run_backup --dir "\\\\192.168.1.50\\boiler_backups"
"""
import argparse
import asyncio
import json
import sys

from app.core.exceptions import AppError
from app.db.session import dispose_engine, get_sessionmaker
from app.services.backup import run_backup


async def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Резервное копирование PostgreSQL (pg_dump -Fc + SHA-256)")
    parser.add_argument("--dir", dest="target_dir", default=None, help="Каталог резервного копирования (по умолчанию BACKUP_DIR)")
    args = parser.parse_args(argv)

    try:
        async with get_sessionmaker()() as db:
            res = await run_backup(db, trigger="cli", target_dir=args.target_dir)
        print(json.dumps(res, ensure_ascii=False, default=str))
        return 0
    except AppError as exc:
        print(json.dumps({"ok": False, "code": exc.code, "message": exc.message}, ensure_ascii=False), file=sys.stderr)
        return 1
    finally:
        await dispose_engine()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_main()))
