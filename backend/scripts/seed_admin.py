"""Bootstrap the first administrator from environment variables. Safe for repeated execution.

Required variables: ADMIN_LOGIN, ADMIN_PASSWORD (ADMIN_FULL_NAME is optional; ADMIN_PASSWORD must have at least 12 characters).
"""
import asyncio
import os
import sys

from sqlalchemy import select

from app.core import security as sec
from app.db.session import dispose_engine, get_sessionmaker
from app.models.accounts import User


async def seed_admin(login: str | None = None, password: str | None = None, full_name: str | None = None) -> dict:
    login = (login or os.environ.get("ADMIN_LOGIN") or "").strip()
    password = password or os.environ.get("ADMIN_PASSWORD") or ""
    full_name = full_name or os.environ.get("ADMIN_FULL_NAME") or "Администратор"
    if not login or not password:
        raise SystemExit("Задайте ADMIN_LOGIN и ADMIN_PASSWORD в окружении. Встроенного пароля нет.")
    if len(password) < 12:
        raise SystemExit("ADMIN_PASSWORD должен содержать не менее 12 символов")
    maker = get_sessionmaker()
    async with maker() as db:
        user = (await db.execute(select(User).where(User.login == login))).scalar_one_or_none()
        if user is None:
            user = User(login=login, password_hash=sec.hash_password(password), full_name=full_name, role="ADMIN", is_active=True)
            db.add(user)
            await db.commit()
            return {"status": "created", "login": login}
        if user.role != "ADMIN":
            raise SystemExit(f"Логин {login} уже занят пользователем с ролью {user.role}")
        # Idempotent: keep the existing hash; only ensure the administrator is active
        if not user.is_active:
            user.is_active = True
            await db.commit()
        return {"status": "exists", "login": login}


async def _main() -> None:
    try:
        res = await seed_admin()
        print(f"seed-admin: {res['status']} ({res['login']})")
    finally:
        await dispose_engine()


if __name__ == "__main__":
    asyncio.run(_main())
