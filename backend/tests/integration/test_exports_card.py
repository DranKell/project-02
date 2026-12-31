"""Exports of audit log, alarms and activity (CSV with filters and export audit) and the incident card."""
import uuid
from datetime import datetime, timezone

import pytest
from sqlalchemy import select

from app.models.accounts import AuditLog
from app.models.alarms import Alarm
from app.models.telemetry import HouseParameter
from app.services.telemetry import ingest_samples
from tests.conftest import admin_session, full_house_payload, user_session


async def _house(client, adm, code):
    r = await client.post("/api/v1/admin/boiler-houses/full", headers=adm["headers"], json=full_house_payload(code))
    assert r.status_code == 201, r.text
    return r.json()


async def _raise(db, hid, *, gas_value=4.0):
    gas = (await db.execute(select(HouseParameter).where(HouseParameter.house_id == hid, HouseParameter.code == "gas_pressure"))).scalar_one()
    now = datetime.now(timezone.utc).replace(microsecond=0)
    res = await ingest_samples(db, samples=[{"source_tag": gas.source_tag, "value": gas_value, "quality": "good", "source_ts": now, "source": "api"}], source_code="test", bound_house_ids={hid}, now=now)
    assert res["accepted"] == 1
    return gas


@pytest.mark.asyncio
async def test_audit_export_with_filters_and_export_audit(client, db):
    adm = await admin_session(client, db)
    H = adm["headers"]
    h1 = await _house(client, adm, "KT-921")
    h2 = await _house(client, adm, "KT-922")
    # Audit records exist (house creation, user creation)
    aud = await client.get("/api/v1/admin/audit-log/export", headers=H)
    assert aud.status_code == 200 and aud.headers["content-type"].startswith("text/csv")
    assert "audit-log.csv" in aud.headers["content-disposition"] and aud.headers.get("cache-control") == "no-store"
    text = aud.text
    assert text.startswith("\ufeff") and "ЖУРНАЛ АУДИТА ДИСПЕТЧЕРСКОЙ КОТЕЛЬНЫХ" in text
    assert "boiler_house.full_create" in text or "boiler_house.create" in text
    assert "Пользователь;Роль;Действие;Сущность" in text
    # No technical fields in the export
    assert "user_agent" not in text and "correlation_id" not in text
    # The export is audited with its filter set and row count
    ex = list((await db.execute(select(AuditLog).where(AuditLog.action == "audit_log.export"))).scalars().all())
    assert ex and ex[0].after_data["rows"] > 0 and ex[0].after_data["filters"]["entity_type"] is None
    # Filters: by entity_type
    r2 = await client.get("/api/v1/admin/audit-log/export?entity_type=boiler_house", headers=H)
    assert r2.status_code == 200 and "KT-921" in r2.text and "audit_log.export" not in r2.text
    # Filter by house_id only returns that house's records
    r3 = await client.get(f"/api/v1/admin/audit-log/export?house_id={h2['id']}", headers=H)
    assert r3.status_code == 200 and "KT-922" in r3.text and "KT-921" not in r3.text
    # Filter by action and q
    r4 = await client.get("/api/v1/admin/audit-log/export?action=login", headers=H)
    assert r4.status_code == 200 and "login" in r4.text
    r5 = await client.get("/api/v1/admin/audit-log/export?q=boiler_house", headers=H)
    assert r5.status_code == 200 and "boiler_house" in r5.text
    # CSV cells with JSON snapshots are not broken by line breaks and the export is authorized like the journal
    assert (await client.get("/api/v1/admin/audit-log/export")).status_code == 401
    disp = await user_session(client, db, login="exp-disp1", password="DispPass-12345", role="DISPATCHER", house_ids=[uuid.UUID(h1["id"])])
    assert (await client.get("/api/v1/admin/audit-log/export", headers=disp["headers"])).status_code == 403
    # The export is visible in the audit journal via the same filter
    r6 = await client.get("/api/v1/admin/audit-log?action=audit_log.export", headers=H)
    assert r6.status_code == 200 and r6.json()["total"] >= 1


@pytest.mark.asyncio
async def test_alarms_export_and_incident_card(client, db):
    adm = await admin_session(client, db)
    H = adm["headers"]
    h1 = await _house(client, adm, "KT-923")
    h2 = await _house(client, adm, "KT-924")
    hid1, hid2 = uuid.UUID(h1["id"]), uuid.UUID(h2["id"])
    await _raise(db, hid1, gas_value=4.0)
    await _raise(db, hid2, gas_value=4.0)
    alarm1 = (await db.execute(select(Alarm).where(Alarm.house_id == hid1, Alarm.is_active.is_(True)))).scalar_one()
    alarm2 = (await db.execute(select(Alarm).where(Alarm.house_id == hid2, Alarm.is_active.is_(True)))).scalar_one()
    d1 = await user_session(client, db, login="exp-disp", password="DispPass-12345", role="DISPATCHER", house_ids=[hid1])
    # Acknowledge alarm1 and add a note to have a full timeline
    assert (await client.post(f"/api/v1/alarms/{alarm1.id}/ack", headers=d1["headers"])).status_code == 200
    assert (await client.post("/api/v1/shift-notes", headers=d1["headers"], json={"house_id": str(hid1), "text": "Проверен датчик давления газа"})).status_code == 201
    # User export: only accessible houses; filters state/level/house_id; audited
    r = await client.get("/api/v1/alarms/export", headers=d1["headers"])
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")
    assert "ЖУРНАЛ АВАРИЙ, ПРЕДУПРЕЖДЕНИЙ И КВИТИРОВАНИЯ" in r.text
    assert "KT-923" in r.text and "KT-924" not in r.text and str(alarm1.id) in r.text
    assert "Поднято (UTC)" in r.text and "Повторов" in r.text and "Обзвон: состояние" in r.text
    assert (await client.get(f"/api/v1/alarms/export?house_id={hid2}", headers=d1["headers"])).status_code == 403
    r_ack = await client.get("/api/v1/alarms/export?state=acked", headers=d1["headers"])
    assert r_ack.status_code == 200 and str(alarm1.id) in r_ack.text
    r_act = await client.get("/api/v1/alarms/export?state=active", headers=d1["headers"])
    # alarm1 is acknowledged but still active (ack does not clear the alarm); it is present as active with acked date
    assert str(alarm1.id) in r_act.text
    r_warn = await client.get("/api/v1/alarms/export?level=warn", headers=d1["headers"])
    assert str(alarm1.id) not in r_warn.text
    ex = list((await db.execute(select(AuditLog).where(AuditLog.action == "alarm.export", AuditLog.actor_login == "exp-disp"))).scalars().all())
    assert len(ex) >= 1 and ex[0].after_data["rows"] >= 1 and ex[0].after_data["filters"]["state"] is None
    # Export of another user's house is written to their own audit? No: 403 before the audit
    assert (await client.get("/api/v1/alarms/export")).status_code == 401
    # Admin export: all houses, filters work, audited as admin
    ra = await client.get("/api/v1/admin/alarms/export", headers=H)
    assert ra.status_code == 200 and "KT-923" in ra.text and "KT-924" in ra.text and str(alarm2.id) in ra.text
    ra2 = await client.get(f"/api/v1/admin/alarms/export?house_id={hid2}&state=active", headers=H)
    assert ra2.status_code == 200 and str(alarm2.id) in ra2.text and str(alarm1.id) not in ra2.text
    assert (await client.get("/api/v1/admin/alarms/export")).status_code == 401
    assert (await client.get("/api/v1/admin/alarms/export", headers=d1["headers"])).status_code == 403
    # Incident card: full lifecycle for alarm1 (ack, note, timeline) and access control for alarm2
    rc = await client.get(f"/api/v1/alarms/{alarm1.id}/card", headers=d1["headers"])
    assert rc.status_code == 200, rc.text
    card = rc.json()
    assert card["id"] == str(alarm1.id) and card["house_id"] == str(hid1) and card["house_code"] == "KT-923"
    assert card["parameter_code"] == "gas_pressure" and card["parameter_name"] == "Давление газа" and card["unit"] == "кПа"
    assert card["level"] == "alarm" and card["is_active"] is True and card["acked_at"] and card["acked_by_name"]
    assert card["repeat_count"] == 0 and card["has_snapshot"] in (True, False)
    kinds = [t["kind"] for t in card["timeline"]]
    assert "raised" in kinds and "ack" in kinds and "note" in kinds
    assert any("Проверен датчик" in (t["text"] or "") for t in card["timeline"])
    assert card["call"] is None or card["call"]["state"] in ("pending", "waiting", "answered", "closed", "exhausted", "dialing")
    assert card["events"] and any(e["kind"] in ("alarm", "warn") for e in card["events"])
    # Foreign house card -> 403, unknown -> 404, no token -> 401
    assert (await client.get(f"/api/v1/alarms/{alarm2.id}/card", headers=d1["headers"])).status_code == 403
    assert (await client.get(f"/api/v1/alarms/{uuid.uuid4()}/card", headers=d1["headers"])).status_code == 404
    assert (await client.get(f"/api/v1/alarms/{alarm1.id}/card")).status_code == 401
    # Activity export with filters and audit
    re = await client.get("/api/v1/activity/export", headers=d1["headers"])
    assert re.status_code == 200 and re.headers["content-type"].startswith("text/csv")
    assert "ЖУРНАЛ ДЕЙСТВИЙ ДИСПЕТЧЕРА" in re.text and "Квитировано" in re.text
    assert (await client.get("/api/v1/activity/export?house_id=" + str(hid2), headers=d1["headers"])).status_code == 403
    re2 = await client.get(f"/api/v1/activity/export?house_id={hid1}&type=note", headers=d1["headers"])
    assert re2.status_code == 200 and "Проверен датчик" in re2.text and "Квитировано" not in re2.text
    re3 = await client.get(f"/api/v1/activity/export?house_id={hid1}&q=" + "%D0%B4%D0%B0%D1%82%D1%87%D0%B8%D0%BA", headers=d1["headers"])
    assert re3.status_code == 200 and "Проверен датчик" in re3.text
    exa = list((await db.execute(select(AuditLog).where(AuditLog.action == "activity.export"))).scalars().all())
    assert len(exa) >= 3 and exa[0].after_data["rows"] >= 1
