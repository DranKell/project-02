"""Shared handlers for the admin and dashboard authentication realms. Cookies and origin checks live here."""
from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import principal_from_token
from app.core.config import get_settings
from app.core.exceptions import ForbiddenError, UnauthorizedError
from app.db.session import get_db
from app.models.accounts import User
from app.schemas.auth import ChangePasswordRequest, LoginRequest, TokenResponse, UserMe
from app.services import auth as auth_svc
from app.services.context import Principal, client_info
from app.services.rate_limit import limiter


def _origin_ok(request: Request) -> bool:
    """Check the Origin header on cookie-authenticated endpoints. Non-browser clients without Origin are allowed."""
    origin = request.headers.get("origin")
    if origin is None:
        return True
    if origin == "null":
        return False
    s = get_settings()
    allowed = set(s.cors_origins_list) | {s.PUBLIC_BASE_URL.rstrip("/")}
    host = request.headers.get("host", "")
    if host:
        allowed.update({f"{request.url.scheme}://{host}", f"http://{host}", f"https://{host}"})
    return origin.rstrip("/") in allowed


def _cookie_name(realm: str) -> str:
    s = get_settings()
    return s.REFRESH_COOKIE_ADMIN if realm == auth_svc.REALM_ADMIN else s.REFRESH_COOKIE_USER


def _cookie_path(realm: str) -> str:
    s = get_settings()
    return s.REFRESH_PATH_ADMIN if realm == auth_svc.REALM_ADMIN else s.REFRESH_PATH_USER


def _set_refresh_cookie(response: Response, realm: str, token: str) -> None:
    s = get_settings()
    response.set_cookie(key=_cookie_name(realm), value=token, max_age=s.REFRESH_TOKEN_TTL_SECONDS, path=_cookie_path(realm), httponly=True, secure=s.COOKIE_SECURE, samesite="strict")


def _clear_refresh_cookie(response: Response, realm: str) -> None:
    s = get_settings()
    response.delete_cookie(key=_cookie_name(realm), path=_cookie_path(realm), httponly=True, secure=s.COOKIE_SECURE, samesite="strict")


def _refresh_from_cookie(request: Request, realm: str) -> str | None:
    return request.cookies.get(_cookie_name(realm))


def _client(request: Request):
    if not _origin_ok(request):
        raise ForbiddenError("Origin не разрешён")
    return client_info(request)


def _rate_key(request: Request, realm: str, bucket: str) -> str:
    ip = request.client.host if request.client else "unknown"
    return f"{realm}:{bucket}:{ip}"


async def _optional_principal(request: Request, db: AsyncSession, realm: str) -> Principal | None:
    auth = request.headers.get("authorization", "")
    if not auth.lower().startswith("bearer "):
        return None
    try:
        return await principal_from_token(db, auth[7:].strip(), realm)
    except Exception:
        return None


def build_auth_router(realm: str, *, tag: str) -> APIRouter:
    r = APIRouter(prefix=f"/auth/{realm}", tags=[tag])
    role_label = "администратор" if realm == "admin" else "пользователь панели"

    @r.post("/login", response_model=TokenResponse, summary=f"Вход: {role_label}")
    async def login(payload: LoginRequest, request: Request, response: Response, db: AsyncSession = Depends(get_db)):
        s = get_settings()
        info = _client(request)
        await limiter.hit(_rate_key(request, realm, "login"), s.LOGIN_RATE_LIMIT, s.LOGIN_RATE_WINDOW_SECONDS)
        pair = await auth_svc.login(db, login_name=payload.login.strip(), password=payload.password, realm=realm, info=info)
        await db.commit()
        _set_refresh_cookie(response, realm, pair.refresh_token)
        me = await auth_svc.build_me(db, pair.user, realm)
        response.headers["Cache-Control"] = "no-store"
        return {"access_token": pair.access_token, "token_type": "bearer", "expires_in": pair.expires_in, "user": me}

    @r.post("/refresh", response_model=TokenResponse, summary="Обновить access-токен и ротировать refresh-токен")
    async def refresh(request: Request, response: Response, db: AsyncSession = Depends(get_db)):
        s = get_settings()
        info = _client(request)
        await limiter.hit(_rate_key(request, realm, "refresh"), s.REFRESH_RATE_LIMIT, s.REFRESH_RATE_WINDOW_SECONDS)
        token = _refresh_from_cookie(request, realm)
        if not token:
            raise UnauthorizedError("Refresh-токен отсутствует")
        try:
            pair = await auth_svc.refresh(db, refresh_token=token, realm=realm, info=info)
        except UnauthorizedError:
            await db.commit()
            _clear_refresh_cookie(response, realm)
            raise
        await db.commit()
        _set_refresh_cookie(response, realm, pair.refresh_token)
        me = await auth_svc.build_me(db, pair.user, realm)
        response.headers["Cache-Control"] = "no-store"
        return {"access_token": pair.access_token, "token_type": "bearer", "expires_in": pair.expires_in, "user": me}

    @r.post("/logout", summary="Выйти и отозвать сессию")
    async def logout(request: Request, response: Response, db: AsyncSession = Depends(get_db)):
        info = _client(request)
        token = _refresh_from_cookie(request, realm)
        principal = await _optional_principal(request, db, realm)
        if token or principal is not None:
            await auth_svc.logout(db, refresh_token=token, realm=realm, info=info, actor=principal)
            await db.commit()
        _clear_refresh_cookie(response, realm)
        return {"ok": True}

    @r.get("/me", response_model=UserMe, summary="Текущий пользователь")
    async def me(request: Request, db: AsyncSession = Depends(get_db)):
        auth = request.headers.get("authorization", "")
        if not auth.lower().startswith("bearer "):
            raise UnauthorizedError("Требуется токен")
        principal = await principal_from_token(db, auth[7:].strip(), realm)
        user = await db.get(User, principal.id)
        if user is None:
            raise UnauthorizedError("Пользователь не найден")
        return await auth_svc.build_me(db, user, realm)

    @r.post("/change-password", summary="Сменить пароль и отозвать все сессии")
    async def change_password(payload: ChangePasswordRequest, request: Request, response: Response, db: AsyncSession = Depends(get_db)):
        auth = request.headers.get("authorization", "")
        if not auth.lower().startswith("bearer "):
            raise UnauthorizedError("Требуется токен")
        principal = await principal_from_token(db, auth[7:].strip(), realm)
        user = await db.get(User, principal.id)
        if user is None:
            raise UnauthorizedError("Пользователь не найден")
        info = client_info(request)
        await auth_svc.change_password(db, user=user, current_password=payload.current_password, new_password=payload.new_password, info=info, actor=principal)
        await db.commit()
        _clear_refresh_cookie(response, realm)
        return {"ok": True, "message": "Пароль изменён. Войдите повторно."}

    return r
