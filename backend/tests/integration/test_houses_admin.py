"""Complete creation through /full: commit, validations, rollback, secrets, audit, CRUD, optimistic lock, soft delete."""
import copy
import uuid

import pytest
from sqlalchemy import func, select

from app.models.accounts import AuditLog
from app.models.assets import Boiler, BoilerHouse, Turbine
from app.models.cameras import Camera
from app.models.skud import AccessController, AccessPoint
from app.models.telemetry import HouseParameter, TelemetryCurrent
from tests.conftest import admin_session, full_house_payload


async def _counts(db):
    db.expire_all()
    out = {}
    for name, model in [("houses", BoilerHouse), ("boilers", Boiler), ("params", HouseParameter), ("current", TelemetryCurrent), ("cameras", Camera), ("controllers", AccessController), ("points", AccessPoint), ("turbines", Turbine)]:
        out[name] = int((await db.execute(select(func.count()).select_from(model))).scalar_one())
    return out


@pytest.mark.asyncio
async def test_full_creation_commits_parent_and_all_children(client, db):
    adm = await admin_session(client, db)
    payload = full_house_payload("KT-013")
    payload["turbine"] = {"code": "GTU-200", "name": "ГТУ-200", "rated_power_kw": 200, "state": "reserve"}
    r = await client.post("/api/v1/admin/boiler-houses/full", headers=adm["headers"], json=payload)
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["code"] == "KT-013" and body["version"] == 1
    assert len(body["boilers"]) == 2 and len(body["parameters"]) == 9 and len(body["cameras"]) == 4
    pcodes = {p["code"] for p in body["parameters"]}
    assert "gas_flow" in pcodes  # глобальный параметр учёта газа заводится вместе с объектом
    assert body["access_controller"]["code"] == "ACS-01" and len(body["access_points"]) == 4
    assert body["turbine"]["code"] == "GTU-200"
    c = await _counts(db)
    assert c == {"houses": 1, "boilers": 2, "params": 9, "current": 9, "cameras": 4, "controllers": 1, "points": 4, "turbines": 1}
    # Boiler references are resolved through the supplied boiler codes
    bp = (await db.execute(select(HouseParameter).where(HouseParameter.code == "boiler_pressure"))).scalar_one()
    b1 = (await db.execute(select(Boiler).where(Boiler.code == "B01"))).scalar_one()
    assert bp.boiler_id == b1.id
    gas = (await db.execute(select(HouseParameter).where(HouseParameter.code == "gas_pressure"))).scalar_one()
    assert gas.boiler_id is None
    # Secrets are encrypted at rest and never returned
    cam = (await db.execute(select(Camera).where(Camera.code == "CAM-B01"))).scalar_one()
    assert cam.connection_encrypted.startswith("v1:") and "CAM-SECRET-51" not in cam.connection_encrypted
    ctrl = (await db.execute(select(AccessController))).scalar_one()
    assert "SKUD-SECRET-01" not in ctrl.connection_encrypted
    text = r.text
    for secret in ("CAM-SECRET-51", "CAM-SECRET-54", "SKUD-SECRET-01", "rtsp://"):
        assert secret not in text
    # Detail view also never exposes connection secrets
    rd = await client.get(f"/api/v1/admin/boiler-houses/{body['id']}", headers=adm["headers"])
    assert rd.status_code == 200
    for secret in ("CAM-SECRET", "SKUD-SECRET", "rtsp://", "CHANGE_ME"):
        assert secret not in rd.text
    # One audit record for the complete creation, written in the same transaction
    audits = list((await db.execute(select(AuditLog).where(AuditLog.action == "boiler_house.full_create"))).scalars().all())
    assert len(audits) == 1
    a = audits[0]
    assert str(a.house_id) == body["id"] and a.after_data["code"] == "KT-013"
    assert "CAM-SECRET" not in str(a.after_data) and "SKUD-SECRET" not in str(a.after_data) and "rtsp://" not in str(a.after_data)


@pytest.mark.asyncio
@pytest.mark.parametrize("mutator,loc_part", [
    (lambda p: p["skud"]["access_points"][-1].update({"default_open_seconds": 99}), "access_points"),
    (lambda p: p["skud"]["access_points"][-1].update({"code": "BAD CODE!"}), "access_points"),
    (lambda p: p["cameras"][1].update({"connection": {"url": ""}}), "cameras"),
    (lambda p: p["cameras"][1].update({"protocol": "ftp"}), "cameras"),
    (lambda p: p["boilers"][1].update({"load_share": 0.30}), "boilers"),
    (lambda p: p["parameters"][0].update({"warn_low": 3.9}), "parameters"),
    (lambda p: p["parameters"][1].update({"alarm_high": 5.0}), "parameters"),
    (lambda p: p["parameters"][2].update({"source_tag": p["parameters"][0]["source_tag"]}), "parameters"),
    (lambda p: p["parameters"][2].update({"code": p["parameters"][0]["code"]}), "parameters"),
    (lambda p: p["boilers"][1].update({"code": "B01"}), "boilers"),
    (lambda p: p["cameras"][1].update({"code": p["cameras"][0]["code"]}), "cameras"),
    (lambda p: p["skud"]["access_points"][1].update({"code": p["skud"]["access_points"][0]["code"]}), "access_points"),
    (lambda p: p["parameters"][2].update({"boiler_code": "NOPE"}), "parameters"),
    (lambda p: p.update({"extra_field": 1}), "extra_field"),
])
async def test_full_creation_rolls_back_on_invalid_child(client, db, mutator, loc_part):
    adm = await admin_session(client, db)
    payload = full_house_payload("KT-099")
    mutator(payload)
    r = await client.post("/api/v1/admin/boiler-houses/full", headers=adm["headers"], json=payload)
    assert r.status_code == 422, (r.status_code, r.text)
    err = r.json()["error"]
    assert err["code"] == "VALIDATION_ERROR" and err["request_id"]
    assert isinstance(err["details"], list)
    c = await _counts(db)
    assert all(v == 0 for v in c.values()), c
    # Only the admin login audit record exists; no boiler_house.full_create record was written
    audits = list((await db.execute(select(AuditLog).where(AuditLog.action == "boiler_house.full_create"))).scalars().all())
    assert audits == []


@pytest.mark.asyncio
async def test_duplicate_house_code_conflict_and_rbac(client, db):
    adm = await admin_session(client, db)
    r = await client.post("/api/v1/admin/boiler-houses/full", headers=adm["headers"], json=full_house_payload("KT-013"))
    assert r.status_code == 201
    r2 = await client.post("/api/v1/admin/boiler-houses/full", headers=adm["headers"], json=full_house_payload("KT-013"))
    assert r2.status_code == 422 or r2.status_code == 409
    assert r2.json()["error"]["code"] in ("CONFLICT", "VALIDATION_ERROR")
    r3 = await client.post("/api/v1/admin/boiler-houses/full", headers=adm["headers"], json=full_house_payload("KT-014", skud=None, cameras=[]))
    assert r3.status_code == 201 and r3.json()["access_controller"] is None and any("Контроллер СКУД не указан" in w for w in r3.json()["warnings"])
    # Non-admin cannot call /full
    from tests.conftest import user_session
    sup = await user_session(client, db, login="sup-full", password="SupPass-12345", role="SUPERVISOR")
    r4 = await client.post("/api/v1/admin/boiler-houses/full", headers=sup["headers"], json=full_house_payload("KT-015"))
    assert r4.status_code == 403


@pytest.mark.asyncio
async def test_full_creation_reports_duplicate_code_as_conflict(client, db):
    adm = await admin_session(client, db)
    ok = await client.post("/api/v1/admin/boiler-houses/full", headers=adm["headers"], json=full_house_payload("KT-020"))
    assert ok.status_code == 201
    dup = await client.post("/api/v1/admin/boiler-houses/full", headers=adm["headers"], json=full_house_payload("KT-020"))
    # The duplicate house code must roll back as well (no extra rows from the second request)
    assert dup.status_code == 409
    assert dup.json()["error"]["code"] == "CONFLICT"
    c = await _counts(db)
    assert c == {"houses": 1, "boilers": 2, "params": 9, "current": 9, "cameras": 4, "controllers": 1, "points": 4, "turbines": 0}


@pytest.mark.asyncio
async def test_children_crud_bulk_optimistic_lock_and_soft_delete(client, db):
    adm = await admin_session(client, db)
    hid = (await client.post("/api/v1/admin/boiler-houses/full", headers=adm["headers"], json=full_house_payload("KT-030"))).json()["id"]
    H = adm["headers"]
    # Optimistic lock: wrong If-Match -> 409
    r_bad = await client.patch(f"/api/v1/admin/boiler-houses/{hid}", headers={**H, "If-Match": '"99"'}, json={"name": "Другое имя"})
    assert r_bad.status_code == 409
    r_ok = await client.patch(f"/api/v1/admin/boiler-houses/{hid}", headers={**H, "If-Match": '"1"'}, json={"name": "Котельная KT-030 «Обновлённая»"})
    assert r_ok.status_code == 200 and r_ok.json()["version"] == 2
    # Add and edit a boiler
    rb = await client.post(f"/api/v1/admin/boiler-houses/{hid}/boilers", headers=H, json={"code": "B03", "name": "Котёл №3", "nominal_thermal_power_mw": 1.5, "nominal_electric_power_kw": 30, "load_share": 0.0})
    assert rb.status_code == 201
    rb2 = await client.post(f"/api/v1/admin/boiler-houses/{hid}/boilers", headers=H, json={"code": "B03", "name": "Дубль"})
    assert rb2.status_code == 422
    rp = await client.patch(f"/api/v1/admin/boiler-houses/{hid}/boilers/B03", headers=H, json={"load_share": 0.2})
    assert rp.status_code == 200 and rp.json()["load_share"] == 0.2
    # Parameter validation: invalid threshold order -> 422
    rpar = await client.patch(f"/api/v1/admin/boiler-houses/{hid}/parameters/gas_pressure", headers=H, json={"warn_low": 3.9})
    assert rpar.status_code == 422
    rpar_ok = await client.patch(f"/api/v1/admin/boiler-houses/{hid}/parameters/gas_pressure", headers=H, json={"warn_high": 3.5})
    assert rpar_ok.status_code == 200 and rpar_ok.json()["warn_high"] == 3.5
    # Duplicate source tag -> 409
    rtag = await client.post(f"/api/v1/admin/boiler-houses/{hid}/parameters", headers=H, json={"code": "dup_tag", "name": "Дубль тега", "source_tag": "KT-030.FLOW"})
    assert rtag.status_code == 409
    # Camera edit and access point edit
    rc = await client.patch(f"/api/v1/admin/boiler-houses/{hid}/cameras/CAM-B01", headers=H, json={"location": "Новый зал", "connection": {"url": "rtsp://10.0.0.1/s", "username": "u", "password": "NEW-CAM-SECRET"}})
    assert rc.status_code == 200 and rc.json()["location"] == "Новый зал" and "NEW-CAM-SECRET" not in rc.text
    ra = await client.patch(f"/api/v1/admin/boiler-houses/{hid}/access-points/KP1", headers=H, json={"remote_open_enabled": False})
    assert ra.status_code == 200 and ra.json()["remote_open_enabled"] is False
    ra_bad = await client.patch(f"/api/v1/admin/boiler-houses/{hid}/access-points/KP1", headers=H, json={"default_open_seconds": 0})
    assert ra_bad.status_code == 422
    # Atomic bulk edit: one invalid item rolls back the whole request
    rb_bad = await client.put(f"/api/v1/admin/boiler-houses/{hid}/boilers/bulk", headers=H, json={"boilers": [{"code": "B01", "name": "Изменено"}, {"code": "NOPE", "name": "x"}]})
    assert rb_bad.status_code == 422
    db.expire_all()
    b01 = (await db.execute(select(Boiler).where(Boiler.code == "B01", Boiler.house_id == uuid.UUID(hid)))).scalar_one()
    assert b01.name == "Котёл №1"
    rb_ok = await client.put(f"/api/v1/admin/boiler-houses/{hid}/boilers/bulk", headers=H, json={"boilers": [{"code": "B01", "name": "Котёл №1 (новое)"}]})
    assert rb_ok.status_code == 200
    # Soft delete: telemetry is preserved
    rd = await client.delete(f"/api/v1/admin/boiler-houses/{hid}", headers=H)
    assert rd.status_code == 200 and rd.json()["is_deleted"] is True
    c = await _counts(db)
    assert c["houses"] == 1 and c["params"] == 9 and c["current"] == 9 and c["points"] == 4
    db.expire_all()
    house = await db.get(BoilerHouse, uuid.UUID(hid))
    assert house.is_deleted is True
    rg = await client.get(f"/api/v1/admin/boiler-houses/{hid}", headers=H)
    assert rg.status_code == 404
    # Audit log is read-only: no edit or delete endpoints
    ra_del = await client.delete("/api/v1/admin/audit-log", headers=H)
    assert ra_del.status_code in (404, 405)
    rl = await client.get("/api/v1/admin/audit-log?entity_type=boiler", headers=H)
    assert rl.status_code == 200 and rl.json()["total"] >= 2


@pytest.mark.asyncio
async def test_users_admin_flow(client, db):
    adm = await admin_session(client, db)
    H = adm["headers"]
    r = await client.post("/api/v1/admin/users", headers=H, json={"login": "newdisp", "password": "NewPass-12345", "full_name": "Новый диспетчер", "role": "DISPATCHER"})
    assert r.status_code == 201
    uid = r.json()["id"]
    assert "password" not in r.text.lower() or "password_hash" not in r.text
    rdup = await client.post("/api/v1/admin/users", headers=H, json={"login": "newdisp", "password": "NewPass-12345", "full_name": "x", "role": "DISPATCHER"})
    assert rdup.status_code == 409
    # Bad password length -> 422
    rshort = await client.post("/api/v1/admin/users", headers=H, json={"login": "short", "password": "123", "full_name": "x", "role": "OBSERVER"})
    assert rshort.status_code == 422
    # Create a house and assign it
    hid = (await client.post("/api/v1/admin/boiler-houses/full", headers=H, json=full_house_payload("KT-040"))).json()["id"]
    ra = await client.put(f"/api/v1/admin/users/{uid}/house-access", headers=H, json={"house_ids": [hid]})
    assert ra.status_code == 200 and ra.json() == [hid]
    ra_bad = await client.put(f"/api/v1/admin/users/{uid}/house-access", headers=H, json={"house_ids": [str(uuid.uuid4())]})
    assert ra_bad.status_code == 422
    r_list = await client.get("/api/v1/admin/users?q=newdisp", headers=H)
    assert r_list.json()["total"] == 1 and r_list.json()["items"][0]["house_ids"] == [hid]
    # Deactivation revokes sessions and blocks login
    r_login = await client.post("/api/v1/auth/user/login", json={"login": "newdisp", "password": "NewPass-12345"})
    tok = r_login.json()["access_token"]
    rd = await client.post(f"/api/v1/admin/users/{uid}/deactivate", headers=H)
    assert rd.status_code == 200 and rd.json()["is_active"] is False
    assert (await client.get("/api/v1/houses", headers={"Authorization": "Bearer " + tok})).status_code == 401
    assert (await client.post("/api/v1/auth/user/login", json={"login": "newdisp", "password": "NewPass-12345"})).status_code == 403
    # Admin cannot deactivate or demote self
    self_id = adm["user"]["id"]
    assert (await client.post(f"/api/v1/admin/users/{self_id}/deactivate", headers=H)).status_code == 422
    assert (await client.patch(f"/api/v1/admin/users/{self_id}", headers=H, json={"role": "OBSERVER"})).status_code == 422
