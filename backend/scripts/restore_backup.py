"""Verify and restore a PostgreSQL backup archive (.dump + .sha256) via pg_restore.

Usage examples:
  # Verify archive integrity and SHA-256 checksum without restoring:
  python -m scripts.restore_backup --file "\\\\192.168.1.50\\boiler_backups\\boiler_20270102T030000Z_a1b2c3d4.dump" --verify-only

  # Restore the latest backup from BACKUP_DIR into a separate verification database:
  python -m scripts.restore_backup --latest --target-url "postgresql://boiler:pass@localhost:5432/boiler_verify" --create-db

  # Restore into the working DATABASE_URL (stop api/worker/beat/simulator first!):
  python -m scripts.restore_backup --file ./boiler.dump --target-url "$DATABASE_URL" --allow-overwrite
"""
import argparse
import json
import sys
from pathlib import Path

from app.core.config import get_settings
from app.core.exceptions import AppError
from app.services.backup import (
    find_latest_backup_file,
    restore_backup_to_database,
    verify_backup_file,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Проверка SHA-256 и восстановление дампа PostgreSQL (pg_restore)")
    src_group = parser.add_mutually_exclusive_group(required=True)
    src_group.add_argument("--file", dest="dump_file", help="Путь к файлу резервной копии (.dump)")
    src_group.add_argument("--latest", action="store_true", help="Взять самый свежий файл boiler_*.dump из --dir или BACKUP_DIR")
    parser.add_argument("--dir", dest="backup_dir", default=None, help="Каталог резервных копий для --latest (по умолчанию BACKUP_DIR)")
    parser.add_argument("--target-url", dest="target_url", default=None, help="Целевой DATABASE_URL для восстановления")
    parser.add_argument("--sha256", dest="expected_sha256", default=None, help="Ожидаемый SHA-256 (по умолчанию читается из <file>.sha256)")
    parser.add_argument("--no-checksum", action="store_true", help="Разрешить восстановление без .sha256 файла (не рекомендуется)")
    parser.add_argument("--create-db", action="store_true", help="Создать целевую БД, если она ещё не существует")
    parser.add_argument("--no-clean", action="store_true", help="Не очищать схему public перед восстановлением (требует пустой БД)")
    parser.add_argument("--allow-overwrite", action="store_true", help="Разрешить перезапись рабочей БД из DATABASE_URL")
    parser.add_argument("--verify-only", action="store_true", help="Только проверить целостность файла, SHA-256 и оглавление pg_restore --list")
    parser.add_argument("--pg-bin-dir", dest="pg_bin_dir", default=None, help="Каталог с pg_restore (по умолчанию BACKUP_PG_BIN_DIR / PATH)")
    args = parser.parse_args(argv)

    s = get_settings()
    try:
        if args.latest:
            folder = args.backup_dir if args.backup_dir is not None else s.BACKUP_DIR
            dump_path = find_latest_backup_file(folder)
        else:
            dump_path = Path(args.dump_file)

        if args.verify_only:
            res = verify_backup_file(
                dump_path,
                expected_sha256=args.expected_sha256,
                require_checksum=not args.no_checksum,
                verify_archive=True,
                pg_bin_dir=args.pg_bin_dir,
            )
            print(json.dumps({"ok": True, **res}, ensure_ascii=False))
            return 0

        if not args.target_url:
            parser.error("Укажите --target-url для восстановления (или --verify-only для проверки архива)")

        res = restore_backup_to_database(
            dump_path,
            target_database_url=args.target_url,
            source_database_url=s.DATABASE_URL,
            allow_same_as_source=bool(args.allow_overwrite),
            create_db=bool(args.create_db),
            clean=not args.no_clean,
            expected_sha256=args.expected_sha256,
            require_checksum=not args.no_checksum,
            pg_bin_dir=args.pg_bin_dir,
        )
        print(json.dumps(res, ensure_ascii=False))
        return 0
    except AppError as exc:
        print(json.dumps({"ok": False, "code": exc.code, "message": exc.message, "details": exc.details}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
