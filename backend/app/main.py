"""FastAPI application factory: middleware, error envelope, routers, web entry points."""
import logging
import time
import uuid

from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.api.v1 import alarms, auth_admin, auth_user, cameras, dashboard, demo, energy, integrations, reports, shifts, skud, sources as api_sources, telemetry, ws
from app.api.v1.admin import boiler_houses as admin_houses
from app.api.v1.admin import misc as admin_misc
from app.api.v1.admin import schedule as admin_schedule
from app.api.v1.admin import sources as admin_sources
from app.api.v1.admin import users as admin_users
from app.core.config import get_settings
from app.core.exceptions import AppError, error_envelope, error_response
from app.core.logging import configure_logging
from app.web.routes import BASE_DIR as WEB_BASE_DIR
from app.web.routes import router as web_router

logger = logging.getLogger("boiler_house.api")


def _security_headers(https: bool, s) -> list[tuple[bytes, bytes]]:
    """HTTP response security headers applied to every response (API, docs and web pages).

    HSTS is sent only for HTTPS requests (direct TLS or X-Forwarded-Proto: https from a trusted reverse proxy)
    so that local http:// development is not pinned in browsers."""
    headers = [
        (b"x-content-type-options", b"nosniff"),
        (b"x-frame-options", b"DENY"),
        (b"referrer-policy", b"strict-origin-when-cross-origin"),
        (b"permissions-policy", b"camera=(), microphone=(), geolocation=()"),
        (b"cross-origin-opener-policy", b"same-origin"),
        (b"content-security-policy", b"default-src 'self'; img-src 'self' data: blob:; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; connect-src 'self' ws: wss:; frame-ancestors 'none'; base-uri 'self'; form-action 'self'"),
    ]
    if https:
        headers.append((b"strict-transport-security", f"max-age={int(s.HSTS_MAX_AGE_SECONDS)}; includeSubDomains".encode("latin-1")))
    return headers


class RequestContextMiddleware:
    """Pure ASGI middleware: request id, body size limit, security headers, access log with sanitized path."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        s = get_settings()
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
        rid = headers.get("x-request-id") or str(uuid.uuid4())
        scope.setdefault("state", {})
        scope["state"]["request_id"] = rid
        cl = headers.get("content-length")
        if cl and cl.isdigit() and int(cl) > s.MAX_BODY_BYTES:
            resp = JSONResponse(status_code=413, content=error_envelope("PAYLOAD_TOO_LARGE", f"Тело запроса больше {s.MAX_BODY_BYTES} байт", [], rid))
            resp.headers["X-Request-ID"] = rid
            return await resp(scope, receive, send)
        https = scope.get("scheme") == "https" or headers.get("x-forwarded-proto", "").split(",")[0].strip().lower() == "https"
        sec_headers = _security_headers(https, s)
        start = time.perf_counter()
        status_holder = {"status": 500}

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                status_holder["status"] = message["status"]
                hdrs = list(message.get("headers", []))
                existing = {k.lower() for k, _ in hdrs}
                hdrs.append((b"x-request-id", rid.encode("latin-1")))
                for k, v in sec_headers:
                    if k not in existing:
                        hdrs.append((k, v))
                message["headers"] = hdrs
            await send(message)

        await self.app(scope, receive, send_wrapper)
        dur = (time.perf_counter() - start) * 1000
        logger.info("request", extra={"request_id": rid, "method": scope.get("method"), "path": scope.get("path"), "status": status_holder["status"], "duration_ms": round(dur, 1)})


class _AmiEventBridge:
    """Wires MikoPBX AMI call events (OriginateResponse/Hangup) into call_tracking.apply_call_event.

    Works in both runners: in-process scheduler (this module) and Celery worker (tasks.run_ami_events /
    beat schedule). Events only arrive over raw AMI (MIKO_PBX_TRANSPORT=ami); AJAM is request/response only."""

    def __init__(self, settings):
        from app.integrations.notifications.mikopbx import AmiEventClient

        self._log = logging.getLogger("boiler_house.ami")
        self.client = AmiEventClient(
            host=(settings.MIKO_PBX_HOST or "").strip(), port=int(settings.MIKO_PBX_PORT or 5038),
            username=settings.MIKO_PBX_USERNAME or "", password=settings.MIKO_PBX_PASSWORD or "",
            timeout=max(1.0, float(settings.MIKO_PBX_TIMEOUT_SECONDS)), on_call_event=self.on_event, on_log=self.on_log,
        )

    def on_log(self, message: str, **fields) -> None:
        self._log.info(message, extra={"details": str(fields)[:300]})

    async def on_event(self, ce) -> None:
        from app.db.session import get_sessionmaker
        from app.services.call_tracking import apply_call_event

        args = ce.to_apply()
        if not args.get("event_type"):
            return
        async with get_sessionmaker()() as db:
            await apply_call_event(db, **args)

    def start(self) -> None:
        self.client.start()

    async def stop(self) -> None:
        await self.client.stop()


@asynccontextmanager
async def lifespan(app: FastAPI):
    s = get_settings()
    scheduler = sim_task = ami_bridge = None
    from app.websocket.hub import hub
    await hub.start_pubsub()
    if s.MIKO_PBX_ENABLED and (s.MIKO_PBX_TRANSPORT or "").strip().lower() == "ami" and s.MIKO_PBX_HOST:
        # AMI events carry the answer/hangup of alarm calls (call confirmation); AJAM cannot stream events.
        ami_bridge = _AmiEventBridge(s)
        ami_bridge.start()
    if s.JOB_RUNNER == "inprocess":
        from app.workers.scheduler import scheduler as _sched
        scheduler = _sched
        scheduler.start()
        if s.SIMULATOR_ENABLED:
            import asyncio
            from app.db.session import get_sessionmaker
            from app.integrations.telemetry.simulator import simulator

            async def _run_sim():
                await simulator.run_forever(get_sessionmaker(), interval=s.SIMULATOR_INTERVAL_SECONDS, now_fn=None)
            sim_task = asyncio.create_task(_run_sim())
    try:
        yield
    finally:
        if ami_bridge is not None:
            await ami_bridge.stop()
        if sim_task is not None:
            sim_task.cancel()
            try:
                await sim_task
            except BaseException:
                pass
        if scheduler is not None:
            await scheduler.stop()
        await hub.stop()
        from app.db.session import dispose_engine
        await dispose_engine()


def build_app() -> FastAPI:
    s = get_settings()
    configure_logging()
    app = FastAPI(
        title=s.APP_NAME,
        version="0.1.0",
        description="Backend диспетчерской котельных: телеметрия, аварии, СКУД, энергетика, отчёты, админ-панель. Все ответы — JSON; ошибки в едином формате {error:{code,message,details,request_id}}.",
        docs_url="/docs",
        redoc_url="/redoc",
        openapi_url="/openapi.json",
        lifespan=lifespan,
    )
    app.add_middleware(RequestContextMiddleware)
    app.add_middleware(CORSMiddleware, allow_origins=s.cors_origins_list, allow_credentials=True, allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"], allow_headers=["Authorization", "Content-Type", "Idempotency-Key", "If-Match", "X-Integration-Token", "X-Request-ID", "X-Correlation-ID"], expose_headers=["X-Request-ID", "Content-Disposition", "X-Simulated"])
    if s.TRUSTED_HOSTS:
        app.add_middleware(TrustedHostMiddleware, allowed_hosts=s.trusted_hosts_list)

    # -------- Error handlers (common envelope) --------
    @app.exception_handler(AppError)
    async def app_error_handler(request: Request, exc: AppError):
        return error_response(request, exc.status_code, exc.code, exc.message, exc.details)

    @app.exception_handler(RequestValidationError)
    async def validation_handler(request: Request, exc: RequestValidationError):
        details = []
        for e in exc.errors():
            details.append({"loc": list(e.get("loc", [])), "msg": e.get("msg", ""), "type": e.get("type", "")})
        return error_response(request, 422, "VALIDATION_ERROR", "Ошибка валидации запроса", details)

    @app.exception_handler(StarletteHTTPException)
    async def http_handler(request: Request, exc: StarletteHTTPException):
        code = {404: "NOT_FOUND", 405: "METHOD_NOT_ALLOWED", 401: "UNAUTHORIZED", 403: "FORBIDDEN"}.get(exc.status_code, "HTTP_ERROR")
        return error_response(request, exc.status_code, code, str(exc.detail) if exc.detail else code)

    @app.exception_handler(Exception)
    async def unhandled_handler(request: Request, exc: Exception):
        rid = getattr(request.state, "request_id", None)
        logger.error("unhandled error", extra={"request_id": rid}, exc_info=True)
        return error_response(request, 500, "INTERNAL_ERROR", "Внутренняя ошибка сервера", None)

    # -------- Routers --------
    from app.core.exceptions import standard_error_responses
    p = s.API_PREFIX
    api_routers = (
        auth_admin.router, auth_user.router,
        admin_users.router, admin_houses.router, admin_misc.router, admin_schedule.router, admin_sources.router,
        dashboard.router, telemetry.router, alarms.router, cameras.router, energy.router, skud.router, reports.router, shifts.router,
        demo.router, api_sources.router, integrations.router, ws.router,
    )
    errs = standard_error_responses(400, 401, 403, 404, 409, 413, 422, 429)
    for r in api_routers:
        # Admin routers already carry the /admin prefix segment; the global prefix completes /api/v1
        app.include_router(r, prefix=p, responses=errs)
    from app.web.routes import api_router as api_fallback_router
    app.include_router(api_fallback_router)
    app.include_router(web_router)
    static_dir = WEB_BASE_DIR / "static"
    if static_dir.exists():
        app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")
    # Mount order: health and API routes are matched first by the router; the catch-all method check stays last.
    _ = p

    # -------- Health --------
    @app.get("/health/live", tags=["health"], summary="Проверка жизни процесса")
    async def health_live():
        return {"status": "ok"}

    @app.get("/health/ready", tags=["health"], summary="Готовность: PostgreSQL и Redis")
    async def health_ready():
        from sqlalchemy import text
        from app.db.session import get_sessionmaker
        result = {"status": "ok", "postgres": "ok", "redis": "ok"}
        try:
            async with get_sessionmaker()() as db:
                await db.execute(text("SELECT 1"))
        except Exception as exc:
            result["postgres"] = "error"; result["status"] = "degraded"; result["postgres_error"] = type(exc).__name__
        try:
            import redis.asyncio as aioredis
            r = aioredis.from_url(s.REDIS_URL, socket_connect_timeout=0.5, socket_timeout=0.5)
            await r.ping()
            await r.aclose()
        except Exception as exc:
            result["redis"] = "error"; result["status"] = "degraded"; result["redis_error"] = type(exc).__name__
        return JSONResponse(status_code=(200 if result["status"] == "ok" else 503), content=result)

    return app


app = build_app()
