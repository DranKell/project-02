from app.api.v1.auth_common import build_auth_router

router = build_auth_router("admin", tag="auth-admin")
