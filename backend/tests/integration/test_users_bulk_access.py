"""п.9: фильтр пользователей по котельной («Мои объекты») и массовое назначение котельных (add/remove/replace)."""
import uuid

import pytest
from sqlalchemy import select

from app.models.accounts import AuditLog, UserHouseAccess
from tests.conftest import admin_session, full_house_payload


async def _house(client, adm, code):
    r = await client.post("/api/v1/admin/boiler-houses/full", headers=adm["headers"], json=full_house_payload(code))
    assert r.status_code == 201, r.text
    return r.json()["id"]


async def _user(client, adm, login, role="DISPATCHER"):
    body = {"login": login, "full_name": f"Пользователь {login}", "role": role}
    if role in ("DISPATCHER", "OBSERVER", "SUPERVISOR"):
        body["password"] = "UserPass-12345"
    r = await client.post("/api/v1/admin/users", headers=adm["headers"], json=body)
    assert r.status_code == 201, r.text
    return r.json()["id"]


async def _bulk(client, adm, user_ids, house_ids, mode="add"):
    return await client.post(
        "/api/v1/admin/users/bulk-house-access",
        headers=adm["headers"],
        json={"user_ids": user_ids, "house_ids": house_ids, "mode": mode},
    )


async def _house_ids(client, adm, uid):
    r = await client.get(f"/api/v1/admin/users/{uid}", headers=adm["headers"])
    assert r.status_code == 200, r.text
    return r.json()["house_ids"]


@pytest.mark.asyncio
async def test_filter_users_by_house_and_bulk_modes(client, db):
    adm = await admin_session(client, db)
    H = adm["headers"]
    h1 = await _house(client, adm, "KT-950")
    h2 = await _house(client, adm, "KT-951")
    h3 = await _house(client, adm, "KT-952")
    disp1 = await _user(client, adm, "bulk.disp1", "DISPATCHER")
    disp2 = await _user(client, adm, "bulk.disp2", "DISPATCHER")
    obs = await _user(client, adm, "bulk.obs", "OBSERVER")
    spec = await _user(client, adm, "bulk.spec", "SPECIALIST")
    admin_id = adm["user"]["id"]

    # add: one transaction, duplicates are de-duplicated, ADMIN/SPECIALIST are skipped with a reason
    r = await _bulk(client, adm, [disp1, disp2, disp1, spec, admin_id], [h1, h1], "add")
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["mode"] == "add" and data["updated"] == 2
    assert [u["login"] for u in data["users"]] == ["bulk.disp1", "bulk.disp2"]
    assert all(u["house_ids"] == [h1] and u["changed"] is True for u in data["users"])
    assert {(s["login"], s["role"], s["reason"]) for s in data["skipped"]} == {
        ("bulk.spec", "SPECIALIST", "role_has_no_house_access"),
        ("admin", "ADMIN", "role_has_no_house_access"),
    }
    assert await _house_ids(client, adm, disp1) == [h1]
    assert await _house_ids(client, adm, disp2) == [h1]
    assert await _house_ids(client, adm, spec) == []
    assert await _house_ids(client, adm, obs) == []

    # add is idempotent for already assigned users: changed=False, updated=0, but result is present
    r = await _bulk(client, adm, [disp1], [h1], "add")
    assert r.status_code == 200
    d = r.json()
    assert d["updated"] == 0 and d["users"][0]["changed"] is False and d["users"][0]["house_ids"] == [h1]

    # add one more house only to disp2, then filter users by house
    assert (await _bulk(client, adm, [disp2], [h2], "add")).status_code == 200
    rf = await client.get(f"/api/v1/admin/users?house_id={h1}&page_size=200", headers=H)
    assert rf.status_code == 200
    assert rf.json()["total"] == 2
    assert sorted(u["login"] for u in rf.json()["items"]) == ["bulk.disp1", "bulk.disp2"]
    rf2 = await client.get(f"/api/v1/admin/users?house_id={h2}&page_size=200", headers=H)
    assert [u["login"] for u in rf2.json()["items"]] == ["bulk.disp2"]
    rf3 = await client.get(f"/api/v1/admin/users?house_id={h1}&q=disp2", headers=H)
    assert rf3.json()["total"] == 1 and rf3.json()["items"][0]["login"] == "bulk.disp2"
    rf_none = await client.get(f"/api/v1/admin/users?house_id={uuid.uuid4()}", headers=H)
    assert rf_none.status_code == 200 and rf_none.json()["total"] == 0
    assert (await client.get("/api/v1/admin/users?house_id=not-a-uuid", headers=H)).status_code == 422

    # remove: only the listed houses are removed, the rest is kept
    r = await _bulk(client, adm, [disp2], [h1], "remove")
    assert r.status_code == 200
    assert r.json()["updated"] == 1 and r.json()["users"][0]["house_ids"] == [h2]
    # removing a house that is not assigned changes nothing
    r = await _bulk(client, adm, [disp1], [h2], "remove")
    assert r.json()["updated"] == 0 and r.json()["users"][0]["house_ids"] == [h1]

    # replace: the whole list of houses is replaced for all selected users
    r = await _bulk(client, adm, [disp1, disp2], [h3], "replace")
    assert r.status_code == 200
    assert r.json()["updated"] == 2
    assert await _house_ids(client, adm, disp1) == [h3]
    assert await _house_ids(client, adm, disp2) == [h3]
    # replace with an empty list clears access (explicit confirmation expected in UI)
    r = await _bulk(client, adm, [disp1], [], "replace")
    assert r.status_code == 200
    assert r.json()["users"][0]["house_ids"] == [] and r.json()["updated"] == 1
    assert await _house_ids(client, adm, disp1) == []
    assert await _house_ids(client, adm, disp2) == [h3]

    # Audit: per-user record with source=bulk + one summary record; skipped users have no update records
    db.expire_all()
    updates = list((await db.execute(select(AuditLog).where(AuditLog.action == "user.house_access.update"))).scalars().all())
    assert len(updates) == 7  # add disp1, add disp2, add h2 to disp2, remove h1 from disp2, replace both, clear disp1
    assert all(u.after_data.get("source") == "bulk" for u in updates)
    assert all(u.actor_id == uuid.UUID(admin_id) for u in updates)
    assert not any(u.entity_id == spec for u in updates)
    bulk_rows = list((await db.execute(select(AuditLog).where(AuditLog.action == "user.house_access.bulk"))).scalars().all())
    assert len(bulk_rows) == 7
    assert bulk_rows[0].after_data["mode"] == "add" and bulk_rows[0].after_data["users"] == 2
    assert bulk_rows[0].after_data["skipped"] == 2 and bulk_rows[0].after_data["changed"] == 2
    assert bulk_rows[-1].after_data["mode"] == "replace" and bulk_rows[-1].after_data["house_ids"] == []
    dump = str([(u.before_data, u.after_data) for u in updates + bulk_rows])
    assert "UserPass" not in dump and "password" not in dump.lower()

    # Access rows really exist only for eligible users
    db.expire_all()
    rows = list((await db.execute(select(UserHouseAccess).where(UserHouseAccess.user_id.in_([uuid.UUID(disp1), uuid.UUID(disp2), uuid.UUID(spec)])))).scalars().all())
    assert [(str(x.user_id), str(x.house_id)) for x in rows] == [(disp2, h3)]


@pytest.mark.asyncio
async def test_bulk_validation_is_atomic(client, db):
    adm = await admin_session(client, db)
    H = adm["headers"]
    h1 = await _house(client, adm, "KT-960")
    h_deleted = await _house(client, adm, "KT-961")
    disp = await _user(client, adm, "bulk.atomic", "DISPATCHER")
    assert (await _bulk(client, adm, [disp], [h1], "add")).status_code == 200

    # Unknown house -> 422 before any change (even for the valid house in the same request)
    r = await _bulk(client, adm, [disp], [h1, str(uuid.uuid4())], "replace")
    assert r.status_code == 422
    assert await _house_ids(client, adm, disp) == [h1]

    # Soft-deleted house -> 422 before any change
    assert (await client.delete(f"/api/v1/admin/boiler-houses/{h_deleted}", headers=H)).status_code == 200
    r = await _bulk(client, adm, [disp], [h_deleted], "add")
    assert r.status_code == 422
    assert await _house_ids(client, adm, disp) == [h1]

    # Unknown user -> 404 before any change
    r = await _bulk(client, adm, [disp, str(uuid.uuid4())], [h1], "replace")
    assert r.status_code == 404
    assert await _house_ids(client, adm, disp) == [h1]

    # Schema validation: empty users, bad mode, bad uuid
    assert (await _bulk(client, adm, [], [h1], "add")).status_code == 422
    assert (await _bulk(client, adm, [disp], [h1], "merge")).status_code == 422
    assert (await _bulk(client, adm, ["nope"], [h1], "add")).status_code == 422

    # Non-admin users cannot call the bulk endpoint
    r_login = await client.post("/api/v1/auth/user/login", json={"login": "bulk.atomic", "password": "UserPass-12345"})
    assert r_login.status_code == 200, r_login.text
    uh = {"Authorization": "Bearer " + r_login.json()["access_token"]}
    r = await client.post("/api/v1/admin/users/bulk-house-access", headers=uh, json={"user_ids": [disp], "house_ids": [], "mode": "replace"})
    assert r.status_code in (401, 403)
    assert await _house_ids(client, adm, disp) == [h1]
