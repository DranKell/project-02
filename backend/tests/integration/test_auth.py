"""Authentication, token realms, refresh rotation/reuse, rate limits, cookies, inactive accounts."""
import uuid

import pytest
from sqlalchemy import select

from tests.conftest import admin_session, full_house_payload, seed_user, user_session


@pytest.mark.asyncio
async def test_admin_login_accepts_only_admin(client, db):
    await seed_user(db, login="disp1", password="DispPass-12345", role="DISPATCHER")
    # Wrong realm: a dispatcher cannot use the admin login endpoint and gets the same error as a wrong password
    r1 = await client.post("/api/v1/auth/admin/login", json={"login": "disp1", "password": "DispPass-12345"})
    r2 = await client.post("/api/v1/auth/admin/login", json={"login": "disp1", "password": "wrong-password"})
    r3 = await client.post("/api/v1/auth/admin/login", json={"login": "no-such-user", "password": "wrong-password"})
    assert r1.status_code == 401 and r2.status_code == 401 and r3.status_code == 401
    assert r1.json()["error"]["message"] == r2.json()["error"]["message"] == r3.json()["error"]["message"]
    assert r1.json()["error"]["code"] == "UNAUTHORIZED"
    # Admin login works for the administrator
    adm = await admin_session(client, db)
    r = await client.post("/api/v1/auth/admin/login", json={"login": "admin", "password": "AdminPass-12345"})
    assert r.status_code == 200
    body = r.json()
    assert body["user"]["realm"] == "admin" and body["user"]["role"] == "ADMIN"
    assert "manage_users" in body["user"]["permissions"]
    # Unknown account and wrong password are indistinguishable for the admin too
    r4 = await client.post("/api/v1/auth/admin/login", json={"login": "admin", "password": "nope"})
    assert r4.status_code == 401 and r4.json()["error"]["message"] == r3.json()["error"]["message"]


@pytest.mark.asyncio
async def test_user_login_rejects_admin(client, db):
    await seed_user(db, login="admin", password="AdminPass-12345", role="ADMIN")
    r = await client.post("/api/v1/auth/user/login", json={"login": "admin", "password": "AdminPass-12345"})
    assert r.status_code == 401
    assert r.json()["error"]["message"] == "Неверный логин или пароль"


@pytest.mark.asyncio
async def test_realm_separation_on_endpoints(client, db):
    adm = await admin_session(client, db)
    usr = await user_session(client, db, login="disp", password="DispPass-12345", role="DISPATCHER")
    # User token on admin endpoints -> 403
    for method, path in [("get", "/api/v1/admin/users"), ("get", "/api/v1/admin/boiler-houses"), ("get", "/api/v1/admin/audit-log"), ("post", "/api/v1/admin/boiler-houses/full")]:
        r = await getattr(client, method)(path, headers=usr["headers"], **({"json": full_house_payload()} if method == "post" else {}))
        assert r.status_code == 403, (path, r.status_code, r.text)
        assert r.json()["error"]["code"] == "FORBIDDEN"
    # Admin token on dashboard endpoints -> rejected (403 or 401 because the audience does not match)
    for path in ["/api/v1/houses", "/api/v1/dashboard/summary", "/api/v1/alarms", "/api/v1/skud/summary", "/api/v1/energy/summary", "/api/v1/reports/shift"]:
        r = await client.get(path, headers=adm["headers"])
        assert r.status_code in (401, 403), (path, r.status_code)
        assert r.json()["error"]["code"] in ("UNAUTHORIZED", "FORBIDDEN")
    # Forged token: user token with admin realm claim
    import jwt
    from app.core.config import get_settings
    claims = jwt.decode(usr["token"], options={"verify_signature": False})
    forged = dict(claims, realm="admin", aud="boiler-house-admin", role="ADMIN")
    tok = jwt.encode(forged, get_settings().JWT_SECRET, algorithm=get_settings().JWT_ALGORITHM)
    r = await client.get("/api/v1/admin/users", headers={"Authorization": "Bearer " + tok})
    assert r.status_code in (401, 403)
    # No token at all
    r = await client.get("/api/v1/houses")
    assert r.status_code == 401
    r = await client.get("/api/v1/admin/users")
    assert r.status_code == 401


@pytest.mark.asyncio
async def test_refresh_rotation_reuse_revokes_family_and_cookie_attributes(client, db):
    await seed_user(db, login="sup", password="SupPass-12345", role="SUPERVISOR")
    r = await client.post("/api/v1/auth/user/login", json={"login": "sup", "password": "SupPass-12345"})
    assert r.status_code == 200
    set_cookie = r.headers.get("set-cookie", "")
    assert "bh_user_refresh=" in set_cookie
    low = set_cookie.lower()
    assert "httponly" in low and "path=/api/v1/auth/user" in low and "samesite=strict" in low
    old_cookie = r.cookies.get("bh_user_refresh")
    assert old_cookie
    # Rotation: refresh returns a new cookie and a new access token
    r2 = await client.post("/api/v1/auth/user/refresh", cookies={"bh_user_refresh": old_cookie})
    assert r2.status_code == 200, r2.text
    new_cookie = r2.cookies.get("bh_user_refresh")
    assert new_cookie and new_cookie != old_cookie
    r3 = await client.get("/api/v1/auth/user/me", headers={"Authorization": "Bearer " + r2.json()["access_token"]})
    assert r3.status_code == 200 and r3.json()["realm"] == "user"
    # Reuse of the rotated token: rejected and the whole family is revoked
    r4 = await client.post("/api/v1/auth/user/refresh", cookies={"bh_user_refresh": old_cookie})
    assert r4.status_code == 401
    r5 = await client.post("/api/v1/auth/user/refresh", cookies={"bh_user_refresh": new_cookie})
    assert r5.status_code == 401
    # The access token of the revoked session no longer works, and neither does a new login with the old refresh cookie
    r6 = await client.get("/api/v1/houses", headers={"Authorization": "Bearer " + r2.json()["access_token"]})
    assert r6.status_code == 401
    # Admin and user cookies use different names and paths
    await admin_session(client, db)
    r_adm = await client.post("/api/v1/auth/admin/login", json={"login": "admin", "password": "AdminPass-12345"})
    sc = r_adm.headers.get("set-cookie", "").lower()
    assert "bh_admin_refresh=" in sc and "path=/api/v1/auth/admin" in sc and "httponly" in sc and "samesite=strict" in sc


@pytest.mark.asyncio
async def test_origin_check_on_cookie_endpoints(client, db):
    await seed_user(db, login="sup2", password="SupPass-12345", role="SUPERVISOR")
    r = await client.post("/api/v1/auth/user/login", json={"login": "sup2", "password": "SupPass-12345"}, headers={"Origin": "http://evil.example"})
    assert r.status_code == 403
    r = await client.post("/api/v1/auth/user/login", json={"login": "sup2", "password": "SupPass-12345"}, headers={"Origin": "http://testserver"})
    assert r.status_code == 200
    cookie = r.cookies.get("bh_user_refresh")
    r2 = await client.post("/api/v1/auth/user/refresh", cookies={"bh_user_refresh": cookie}, headers={"Origin": "http://evil.example"})
    assert r2.status_code == 403
    r3 = await client.post("/api/v1/auth/user/refresh", cookies={"bh_user_refresh": cookie}, headers={"Origin": "http://testserver"})
    assert r3.status_code == 200


@pytest.mark.asyncio
async def test_revoked_session_and_inactive_account(client, db):
    u = await seed_user(db, login="obs1", password="ObsPass-12345", role="OBSERVER")
    r = await client.post("/api/v1/auth/user/login", json={"login": "obs1", "password": "ObsPass-12345"})
    token = r.json()["access_token"]
    cookie = r.cookies.get("bh_user_refresh")
    assert (await client.get("/api/v1/houses", headers={"Authorization": "Bearer " + token})).status_code == 200
    # Logout revokes the session
    rl = await client.post("/api/v1/auth/user/logout", headers={"Authorization": "Bearer " + token}, cookies={"bh_user_refresh": cookie})
    assert rl.status_code == 200
    assert (await client.get("/api/v1/houses", headers={"Authorization": "Bearer " + token})).status_code == 401
    assert (await client.post("/api/v1/auth/user/refresh", cookies={"bh_user_refresh": cookie})).status_code == 401
    # Inactive account cannot log in and its existing token stops working
    r2 = await client.post("/api/v1/auth/user/login", json={"login": "obs1", "password": "ObsPass-12345"})
    token2 = r2.json()["access_token"]
    u.is_active = False
    await db.commit()
    r3 = await client.post("/api/v1/auth/user/login", json={"login": "obs1", "password": "ObsPass-12345"})
    assert r3.status_code == 403
    assert (await client.get("/api/v1/houses", headers={"Authorization": "Bearer " + token2})).status_code == 401


@pytest.mark.asyncio
async def test_login_rate_limit(client, db):
    from app.core.config import get_settings
    s = get_settings()
    await seed_user(db, login="rl", password="RlPass-12345", role="DISPATCHER")
    # Use a tiny window through a temporary settings override
    old_limit = s.LOGIN_RATE_LIMIT
    s.LOGIN_RATE_LIMIT = 3
    try:
        codes = []
        for _ in range(4):
            r = await client.post("/api/v1/auth/user/login", json={"login": "rl", "password": "wrong"})
            codes.append(r.status_code)
        assert codes[:3] == [401, 401, 401] and codes[3] == 429, codes
        assert (await client.post("/api/v1/auth/user/login", json={"login": "rl", "password": "wrong"})).json()["error"]["code"] == "RATE_LIMITED"
    finally:
        s.LOGIN_RATE_LIMIT = old_limit
        from app.services.rate_limit import limiter
        limiter.reset()


@pytest.mark.asyncio
async def test_change_password_and_role_change_invalidates_tokens(client, db):
    await user_session(client, db, login="disp2", password="OldPass-12345", role="DISPATCHER")
    r = await client.post("/api/v1/auth/user/login", json={"login": "disp2", "password": "OldPass-12345"})
    tok = r.json()["access_token"]
    r_bad = await client.post("/api/v1/auth/user/change-password", headers={"Authorization": "Bearer " + tok}, json={"current_password": "nope", "new_password": "NewPass-12345"})
    assert r_bad.status_code == 401
    r_ok = await client.post("/api/v1/auth/user/change-password", headers={"Authorization": "Bearer " + tok}, json={"current_password": "OldPass-12345", "new_password": "NewPass-12345"})
    assert r_ok.status_code == 200
    assert (await client.get("/api/v1/houses", headers={"Authorization": "Bearer " + tok})).status_code == 401
    assert (await client.post("/api/v1/auth/user/login", json={"login": "disp2", "password": "OldPass-12345"})).status_code == 401
    assert (await client.post("/api/v1/auth/user/login", json={"login": "disp2", "password": "NewPass-12345"})).status_code == 200
    # Role change by the admin invalidates the session
    adm = await admin_session(client, db)
    r2 = await client.post("/api/v1/auth/user/login", json={"login": "disp2", "password": "NewPass-12345"})
    tok2 = r2.json()["access_token"]
    me = r2.json()["user"]
    rp = await client.patch(f"/api/v1/admin/users/{me['id']}", headers=adm["headers"], json={"role": "OBSERVER"})
    assert rp.status_code == 200 and rp.json()["role"] == "OBSERVER"
    assert (await client.get("/api/v1/houses", headers={"Authorization": "Bearer " + tok2})).status_code == 401
