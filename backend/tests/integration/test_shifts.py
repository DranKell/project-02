"""Shift acceptance and handover (приём/передача смены): records, checklist, handover report, RBAC, scope and audit."""
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.models.accounts import AuditLog
from app.models.alarms import Report, ShiftHandover
from app.services.telemetry import ingest_samples
from tests.conftest import admin_session, full_house_payload, user_session


async def _house(client, adm, code):
    r = await client.post("/api/v1/admin/boiler-houses/full", headers=adm["headers"], json=full_house_payload(code))
    assert r.status_code == 201, r.text
    return r.json()


@pytest.mark.asyncio
async def test_shift_accept_and_handover_flow_with_report(client, db):
    adm = await admin_session(client, db)
    body = await _house(client, adm, "KT-901")
    hid = uuid.UUID(body["id"])
    disp = await user_session(client, db, login="shift.disp", password="DispPass-12345", role="DISPATCHER", house_ids=[hid], full_name="Иванов И.И.")
    H = disp["headers"]
    # No token -> 401
    assert (await client.get("/api/v1/shifts/current")).status_code == 401
    assert (await client.post("/api/v1/shifts", json={"kind": "accept"})).status_code == 401

    cur = (await client.get("/api/v1/shifts/current", headers=H)).json()
    assert cur["accept"] is None and cur["handover"] is None
    assert cur["can_accept"] is True and cur["can_handover"] is True and cur["role"] == "DISPATCHER"
    assert cur["shift"]["shift"] in ("day", "night") and cur["shift"]["timezone"] == "Asia/Yekaterinburg"
    ids = [c["id"] for c in cur["checks"]["accept"]]
    assert "telemetry" in ids and "alarms" in ids and len(ids) == 6

    # Accept requires at least one checked item (no silent acceptance)
    r = await client.post("/api/v1/shifts", headers=H, json={"kind": "accept", "house_id": str(hid), "comment": "ничего"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "VALIDATION_ERROR"
    r = await client.post("/api/v1/shifts", headers=H, json={
        "kind": "accept", "house_id": str(hid), "comment": "Смена принята",
        "checklist": [{"id": "telemetry", "checked": True, "comment": "все на связи"}, {"id": "alarms", "checked": True}, {"id": "unknown", "checked": True}],
    })
    assert r.status_code == 201, r.text
    acc = r.json()
    assert acc["kind"] == "accept" and acc["state"] == "accepted" and acc["state_label"] == "смена принята"
    assert acc["kind_label"] == "Приём смены" and acc["user_name"] == "Иванов И.И." and acc["house_id"] == str(hid)
    assert acc["comment"] == "Смена принята"
    checks = {c["id"]: c for c in acc["checklists"]}
    assert checks["telemetry"]["checked"] is True and checks["telemetry"]["comment"] == "все на связи"
    assert checks["alarms"]["checked"] is True and checks["skud"]["checked"] is False
    assert "unknown" not in checks
    assert acc["summary"]["houses_total"] == 1
    acc_id = acc["id"]

    # A second acceptance in the same shift is a conflict with the existing record id in details
    r2 = await client.post("/api/v1/shifts", headers=H, json={"kind": "accept", "house_id": str(hid), "checklist": [{"id": "telemetry", "checked": True}]})
    assert r2.status_code == 409 and r2.json()["error"]["code"] == "CONFLICT"
    assert r2.json()["error"]["details"][0]["entry_id"] == acc_id

    cur = (await client.get(f"/api/v1/shifts/current?house_id={hid}", headers=H)).json()
    assert cur["accept"]["id"] == acc_id and cur["can_accept"] is False and cur["can_handover"] is True

    # Handover must name the recipient
    r = await client.post("/api/v1/shifts", headers=H, json={"kind": "handover", "house_id": str(hid), "checklist": [{"id": "alarms", "checked": True}]})
    assert r.status_code == 422
    # Unknown recipient id is rejected
    r = await client.post("/api/v1/shifts", headers=H, json={"kind": "handover", "house_id": str(hid), "received_by_id": str(uuid.uuid4()), "checklist": [{"id": "alarms", "checked": True}]})
    assert r.status_code == 422

    # Handover by name: report is generated and attached
    r = await client.post("/api/v1/shifts", headers=H, json={
        "kind": "handover", "house_id": str(hid), "received_by_name": "Петров П.П.", "comment": "Авария по давлению газа передана",
        "checklist": [{"id": "alarms", "checked": True, "comment": "передано устно"}, {"id": "unfinished", "checked": False}],
        "notes": ["Проверить давление газа после 18:00"],
    })
    assert r.status_code == 201, r.text
    hd = r.json()
    assert hd["kind"] == "handover" and hd["state"] == "handed_over" and hd["kind_label"] == "Передача смены"
    assert hd["received_by_name"] == "Петров П.П." and hd["received_at"] and hd["report_id"]
    assert hd["notes"] == ["Проверить давление газа после 18:00"]
    rep = hd["report"]
    assert rep["kind"] == "handover" and rep["record_id"] == hd["id"] and rep["user"] == "Иванов И.И."
    assert rep["received_by"] == "Петров П.П." and rep["comment"] == "Авария по давлению газа передана"
    assert rep["summary"]["houses_total"] == 1 and rep["summary"]["houses_on_line"] == 1
    assert rep["handover_notes"] == ["Проверить давление газа после 18:00"]
    assert any(c["id"] == "alarms" and c["checked"] for c in rep["checklist"])
    rep_id = uuid.UUID(hd["report_id"])
    row = await db.get(Report, rep_id)
    assert row is not None and row.kind == "shift" and row.payload["kind"] == "handover" and row.timezone == "Asia/Yekaterinburg"
    sd = await db.get(ShiftHandover, uuid.UUID(hd["id"]))
    assert sd.report_id == rep_id and sd.state == "handed_over" and sd.shift_end > sd.shift_start
    # The report is readable as JSON and CSV (with the recipient and the notes)
    rj = await client.get(f"/api/v1/shifts/{hd['id']}/report", headers=H)
    assert rj.status_code == 200 and rj.json()["received_by"] == "Петров П.П."
    rc = await client.get(f"/api/v1/shifts/{hd['id']}/report/export", headers=H)
    assert rc.status_code == 200 and rc.headers["content-type"].startswith("text/csv")
    text = rc.text
    for marker in ("ОТЧЁТ О ПЕРЕДАЧЕ СМЕНЫ", "1. ИТОГИ СМЕНЫ", "2. ОБЪЕКТЫ", "3. АКТИВНЫЕ АВАРИИ", "4. ЧЕК-ЛИСТ ПЕРЕДАЧИ", "5. ЗАМЕТКИ СМЕНЫ", "6. ЗАМЕТКИ СЛЕДУЮЩЕЙ СМЕНЕ", "KT-901", "Петров П.П.", "Иванов И.И.", "Проверить давление газа"):
        assert marker in text, marker

    # Second handover in the same shift is a conflict; the journal lists both records; fetch by id works
    r3 = await client.post("/api/v1/shifts", headers=H, json={"kind": "handover", "house_id": str(hid), "received_by_name": "Сидоров", "checklist": [{"id": "alarms", "checked": True}]})
    assert r3.status_code == 409
    lst = (await client.get(f"/api/v1/shifts?house_id={hid}", headers=H)).json()
    assert lst["total"] == 2 and {x["kind"] for x in lst["items"]} == {"accept", "handover"}
    g = await client.get(f"/api/v1/shifts/{acc_id}", headers=H)
    assert g.status_code == 200 and g.json()["kind"] == "accept" and "report" not in g.json()
    # A report is only produced for a handover record
    assert (await client.get(f"/api/v1/shifts/{acc_id}/report", headers=H)).status_code == 422
    # Current shift reflects the handover; a new acceptance/handover is not offered until the next shift
    cur = (await client.get(f"/api/v1/shifts/current?house_id={hid}", headers=H)).json()
    assert cur["handover"]["id"] == hd["id"] and cur["can_accept"] is False and cur["can_handover"] is False
    # Unknown record -> 404
    assert (await client.get(f"/api/v1/shifts/{uuid.uuid4()}", headers=H)).status_code == 404

    # Audit records without secrets/phone data
    audits = list((await db.execute(select(AuditLog).where(AuditLog.action.in_(["shift.accept", "shift.handover"])))).scalars().all())
    assert len(audits) == 2
    dump = " ".join(str(a.after_data) for a in audits)
    assert "Петров П.П." in dump and "rece" not in dump.replace("received_by", "")
    assert "password" not in dump.lower() and "secret" not in dump.lower()
    # Activity journal got the entries
    act = (await client.get("/api/v1/activity?limit=50", headers=H)).json()
    assert any("Передача смены" in a["text"] and "Петров П.П." in a["text"] for a in act)
    assert any("Приём смены" in a["text"] for a in act)
    # Admin panel journal: all records, report JSON and CSV; a user token is rejected by the admin realm
    assert (await client.get("/api/v1/admin/shifts")).status_code == 401
    assert (await client.get("/api/v1/admin/shifts", headers=H)).status_code == 403
    ar = await client.get("/api/v1/admin/shifts?kind=handover", headers=adm["headers"])
    assert ar.status_code == 200 and ar.json()["total"] == 1 and ar.json()["items"][0]["received_by_name"] == "Петров П.П."
    arj = await client.get(f"/api/v1/admin/shifts/{hd['id']}/report", headers=adm["headers"])
    assert arj.status_code == 200 and arj.json()["record_id"] == hd["id"]
    arc = await client.get(f"/api/v1/admin/shifts/{hd['id']}/report/export", headers=adm["headers"])
    assert arc.status_code == 200 and "ОТЧЁТ О ПЕРЕДАЧЕ СМЕНЫ" in arc.text
    assert (await client.get(f"/api/v1/admin/shifts/{uuid.uuid4()}/report", headers=adm["headers"])).status_code == 404
    # A dispatcher (no admin realm) cannot read the admin journal
    assert (await client.get("/api/v1/admin/shifts", headers=H)).status_code == 403


@pytest.mark.asyncio
async def test_shift_rbac_scope_and_shift_summary(client, db):
    adm = await admin_session(client, db)
    h1 = await _house(client, adm, "KT-902")
    h2 = await _house(client, adm, "KT-903")
    hid1, hid2 = uuid.UUID(h1["id"]), uuid.UUID(h2["id"])
    obs = await user_session(client, db, login="shift.obs", password="DispPass-12345", role="OBSERVER", house_ids=[hid1])
    d1 = await user_session(client, db, login="shift.d1", password="DispPass-12345", role="DISPATCHER", house_ids=[hid1])
    d2 = await user_session(client, db, login="shift.d2", password="DispPass-12345", role="DISPATCHER", house_ids=[hid2])
    sup = await user_session(client, db, login="shift.sup", password="DispPass-12345", role="SUPERVISOR", house_ids=[hid1, hid2])
    # Observer sees the state but cannot accept/handover
    r = await client.get(f"/api/v1/shifts/current?house_id={hid1}", headers=obs["headers"])
    assert r.status_code == 200 and r.json()["can_accept"] is False and r.json()["can_handover"] is False and r.json()["role"] == "OBSERVER"
    r = await client.post("/api/v1/shifts", headers=obs["headers"], json={"kind": "accept", "house_id": str(hid1), "checklist": [{"id": "telemetry", "checked": True}]})
    assert r.status_code == 403
    # Foreign house -> 403; scope of the journal is limited to own houses
    assert (await client.get(f"/api/v1/shifts/current?house_id={hid2}", headers=d1["headers"])).status_code == 403
    assert (await client.post("/api/v1/shifts", headers=d1["headers"], json={"kind": "accept", "house_id": str(hid2), "checklist": [{"id": "telemetry", "checked": True}]})).status_code == 403
    # Raise an alarm in house 1 and check the shift summary shows it as an active unacknowledged alarm
    from app.models.telemetry import HouseParameter
    gas = (await db.execute(select(HouseParameter).where(HouseParameter.house_id == hid1, HouseParameter.code == "gas_pressure"))).scalar_one()
    now = datetime.now(timezone.utc).replace(microsecond=0)
    res = await ingest_samples(db, samples=[{"source_tag": gas.source_tag, "value": 4.0, "quality": "good", "source_ts": now, "source": "api"}], source_code="test", bound_house_ids={hid1}, now=now)
    assert res["accepted"] == 1
    # Note of the shift appears in the handover report
    assert (await client.post("/api/v1/shift-notes", headers=d1["headers"], json={"house_id": str(hid1), "text": "Заметка дневной смены"})).status_code == 201
    cur = (await client.get(f"/api/v1/shifts/current?house_id={hid1}", headers=d1["headers"])).json()
    assert any("давление" in a["message"].lower() or "давления" in a["message"].lower() or "газа" in a["message"].lower() for a in cur["open_alarms"])
    assert any("Заметка дневной смены" in n["text"] for n in cur["active_notes"])
    # Supervisor hands over all objects at once (house_id omitted -> house_id None)
    r = await client.post("/api/v1/shifts", headers=sup["headers"], json={
        "kind": "handover", "received_by_name": "Следующая смена", "checklist": [{"id": "alarms", "checked": True}], "comment": "Все объекты",
    })
    assert r.status_code == 201, r.text
    hd = r.json()
    assert hd["house_id"] is None and hd["report"]["summary"]["houses_total"] == 2
    assert hd["report"]["summary"]["houses_on_line"] == 2 and any(a["house_id"] == str(hid1) for a in hd["report"]["summary"]["open_alarms"])
    # d1 (only house 1) sees the all-objects handover in the journal and the report; d2 (house 2) too; both can read the report
    assert (await client.get(f"/api/v1/shifts?house_id={hid1}", headers=d1["headers"])).json()["total"] >= 1
    assert (await client.get(f"/api/v1/shifts/{hd['id']}/report", headers=d2["headers"])).status_code == 200
    # An all-objects acceptance is a separate record from the per-house acceptance (house_id is part of the key)
    r = await client.post("/api/v1/shifts", headers=d1["headers"], json={"kind": "accept", "house_id": str(hid1), "checklist": [{"id": "telemetry", "checked": True}]})
    assert r.status_code == 201 and r.json()["house_id"] == str(hid1)
    # No house access at all: journal gives only all-objects rows (none here for a dispatcher without houses)
    none_u = await user_session(client, db, login="shift.none", password="DispPass-12345", role="DISPATCHER", house_ids=[])
    assert (await client.get("/api/v1/shifts/current", headers=none_u["headers"])).status_code == 200
    assert (await client.post("/api/v1/shifts", headers=none_u["headers"], json={"kind": "accept", "house_id": str(hid1), "checklist": [{"id": "telemetry", "checked": True}]})).status_code == 403
