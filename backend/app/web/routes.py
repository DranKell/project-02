"""Web entry points: /admin/login, /login, /admin and the dashboard dashboard-user view."""
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from app.core.config import get_settings

router = APIRouter(include_in_schema=False)
api_router = APIRouter(prefix="/api/v1", include_in_schema=False)
BASE_DIR = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))


DASHBOARD_TEMPLATE = BASE_DIR / "templates" / "dashboard.html"


def _dashboard_file() -> Path | None:
    """The server's own dashboard HTML.

    Order: explicit DASHBOARD_INDEX_HTML override, then the generated backend/app/web/templates/dashboard.html
    (built from the demo index.html by backend/scripts/build_dashboard.py; the demo file itself stays the
    customer GitHub Pages demo), then /app/frontend/index.html in Docker images."""
    configured = get_settings().DASHBOARD_INDEX_HTML.strip()
    candidates = [
        Path(configured) if configured else None,
        DASHBOARD_TEMPLATE,
        BASE_DIR / "frontend" / "index.html",
        Path("/app/frontend/index.html"),
    ]
    for p in candidates:
        if p and p.exists() and p.is_file():
            return p
    return None


@router.get("/", include_in_schema=False)
async def root():
    return RedirectResponse("/login")


@router.get("/admin/login", response_class=HTMLResponse)
async def admin_login_page(request: Request):
    return templates.TemplateResponse(request, "auth/login.html", {"realm": "admin", "title": "Вход в админ-панель", "subtitle": "Доступ только для администратора", "accent": "#34d399"})


@router.get("/login", response_class=HTMLResponse)
async def user_login_page(request: Request):
    return templates.TemplateResponse(request, "auth/login.html", {"realm": "user", "title": "Вход в диспетчерскую", "subtitle": "Пользователь панели: начальник смены, диспетчер или наблюдатель", "accent": "#38bdf8"})


@router.get("/admin", response_class=HTMLResponse)
async def admin_page(request: Request):
    return templates.TemplateResponse(request, "admin/index.html", {})


@router.get("/dashboard", response_class=HTMLResponse)
async def dashboard_page():
    f = _dashboard_file()
    if f is None:
        return HTMLResponse("<h1>Файл дашборда index.html не найден</h1><p>Скопируйте index.html в каталог проекта или задайте DASHBOARD_INDEX_HTML.</p>", status_code=404)
    resp = FileResponse(f, media_type="text/html; charset=utf-8")
    resp.headers["Cache-Control"] = "no-store"
    return resp


@api_router.api_route("/{full_path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"], include_in_schema=False)
async def api_not_found(request: Request, full_path: str):
    from app.core.exceptions import error_envelope
    from fastapi.responses import JSONResponse

    rid = getattr(request.state, "request_id", None)
    return JSONResponse(status_code=404, content=error_envelope("NOT_FOUND", "Метод API не найден", [{"path": request.url.path}], rid))
