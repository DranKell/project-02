"""Rotate connection encryption keys (re-encrypt Camera and AccessController secrets) and/or revoke refresh sessions.

Procedure for CONNECTION_ENCRYPTION_KEY rotation:
  1. Set CONNECTION_ENCRYPTION_KEY=<new_base64_32_bytes> and CONNECTION_ENCRYPTION_PREVIOUS_KEYS=<old_key>
  2. Run: python -m scripts.rotate_keys --dry-run
  3. Run: python -m scripts.rotate_keys
  4. Remove CONNECTION_ENCRYPTION_PREVIOUS_KEYS and restart services.

Procedure for emergency JWT_SECRET rotation:
  - Zero-downtime: set JWT_SECRET=<new> and JWT_PREVIOUS_SECRETS=<old>; remove JWT_PREVIOUS_SECRETS after ACCESS_TOKEN_TTL_SECONDS.
  - Immediate revocation (compromise): set JWT_SECRET=<new>, leave JWT_PREVIOUS_SECRETS empty, and run:
      python -m scripts.rotate_keys --revoke-sessions
"""
import argparse
import asyncio
import json
import sys

from app.core.exceptions import AppError
from app.db.session import dispose_engine, get_sessionmaker
from app.services.key_rotation import (
    key_rotation_status,
    reencrypt_connection_secrets,
    revoke_all_sessions,
)


async def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Ротация ключей шифрования подключений и отзыв сессий")
    parser.add_argument("--status", action="store_true", help="Показать статус ключей и зашифрованных записей без изменений")
    parser.add_argument("--dry-run", action="store_true", help="Проверить перешифровку секретов камер и СКУД без записи в БД")
    parser.add_argument("--revoke-sessions", action="store_true", help="Отозвать все активные refresh-сессии пользователей и администраторов")
    parser.add_argument("--reason", default="security_rotation", help="Причина отзыва сессий для журнала аудита")
    args = parser.parse_args(argv)

    try:
        async with get_sessionmaker()() as db:
            if args.status:
                st = await key_rotation_status(db)
                print(json.dumps(st, ensure_ascii=False))
                return 0
            out: dict = {}
            out["reencrypt"] = await reencrypt_connection_secrets(db, dry_run=bool(args.dry_run))
            if args.revoke_sessions and not args.dry_run:
                out["sessions"] = await revoke_all_sessions(db, keep_session_id=None, reason=args.reason)
            print(json.dumps(out, ensure_ascii=False))
            return 0
    except AppError as exc:
        print(json.dumps({"ok": False, "code": exc.code, "message": exc.message, "details": exc.details}, ensure_ascii=False), file=sys.stderr)
        return 1
    finally:
        await dispose_engine()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_main()))
