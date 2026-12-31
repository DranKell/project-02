"""Repeats for unacknowledged active alarms, stopping on ack/recovery/downgrade and the quiet (night) window."""
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select

from app.core.config import get_settings
from app.models.accounts import AuditLog
from app.models.alarms import Alarm
from app.models.notifications import AlarmCall, NotificationDelivery
from app.models.telemetry import HouseParameter
from app.services import notifications as notif
from app.services.alarm_repeats import process_alarm_repeats
from app.services.quiet_hours import quiet_hours_public_status, quiet_window
from app.services.telemetry import ingest_samples
from app.workers.outbox_publisher import publish_outbox
from tests.conftest import admin_session, full_house_payload, user_session


async def _house(client, db, code="KT-801", specialists=True):
    adm = await admin_session(client, db)
    r = await client.post("/api/v1/admin/boiler-houses/full", headers=adm["headers"], json=full_house_payload(code))
    assert r.status_code == 201, r.text
    body = r.json()
    hid = uuid.UUID(body["id"])
    if specialists:
        rs = await client.post("/api/v1/admin/users", headers=adm["headers"], json={
            "login": f"rep.spec.{code}", "full_name": "Специалист Повторов", "role": "SPECIALIST",
            "phone": "+7 900 123-45-67", "alarm_call_enabled": True,
        })
        assert rs.status_code == 201, rs.text
    await notif.ensure_default_rules(db)
    gas = (await db.execute(select(HouseParameter).where(HouseParameter.house_id == hid, HouseParameter.code == "gas_pressure"))).scalar_one()
    return adm, body, hid, gas


async def _ingest(db, hid, samples, now):
    res = await ingest_samples(
        db,
        samples=[{"source_tag": tag, "value": value, "quality": "good", "source_ts": now, "source": "api"} for tag, value in samples],
        source_code="test",
        bound_house_ids={hid},
        now=now,
    )
    assert res["accepted"] == len(samples), res
    return res


def _repeat_env(monkeypatch, *, interval=600, max_repeats=3):
    s = get_settings()
    monkeypatch.setattr(s, "NOTIFY_ALARM_REPEAT_ENABLED", True)
    monkeypatch.setattr(s, "NOTIFY_ALARM_REPEAT_INTERVAL_SECONDS", interval)
    monkeypatch.setattr(s, "NOTIFY_ALARM_REPEAT_MAX", max_repeats)
    return s


@pytest.mark.asyncio
async def test_unacknowledged_alarm_repeats_until_limit_without_duplicates(client, db, monkeypatch):
    _repeat_env(monkeypatch, interval=600, max_repeats=3)
    adm, body, hid, gas = await _house(client, db, "KT-801")
    now = datetime.now(timezone.utc).replace(microsecond=0)
    await _ingest(db, hid, [(gas.source_tag, 4.0)], now)
    alarm = (await db.execute(select(Alarm).where(Alarm.house_id == hid, Alarm.is_active.is_(True)))).scalar_one()
    aid = alarm.id
    assert alarm.level == "alarm" and alarm.repeat_count == 0
    assert alarm.next_repeat_at is not None
    assert abs((alarm.next_repeat_at - alarm.raised_at).total_seconds() - 600) < 2
    # The initial fan-out creates e-mail deliveries and one call delivery linked to the alarm.
    await publish_outbox(db, use_hub=False)
    initial_calls = list((await db.execute(select(NotificationDelivery).where(
        NotificationDelivery.alarm_id == aid, NotificationDelivery.channel == "miko_pbx",
    ))).scalars().all())
    assert len(initial_calls) == 1 and initial_calls[0].repeat_index == 0 and initial_calls[0].recipient == "+79001234567"

    db.expire_all()
    alarm = await db.get(Alarm, aid)
    t = alarm.next_repeat_at
    for k in range(1, 4):
        # A repeat is performed once when due; a second pass at the same time must not duplicate the request.
        res = await process_alarm_repeats(db, now=t)
        assert res == {"repeated": 1, "stopped": 0}, (k, res)
        dup = await process_alarm_repeats(db, now=t)
        assert dup == {"repeated": 0, "stopped": 0}, (k, dup)
        await publish_outbox(db, use_hub=False)
        db.expire_all()
        alarm = await db.get(Alarm, aid)
        assert alarm.repeat_count == k and alarm.last_repeat_at == t
        rows = list((await db.execute(select(NotificationDelivery).where(
            NotificationDelivery.alarm_id == aid, NotificationDelivery.repeat_index == k,
        ))).scalars().all())
        assert len(rows) == 3, (k, [(d.channel, d.recipient) for d in rows])
        assert sum(1 for d in rows if d.channel == "miko_pbx") == 1
        assert sum(1 for d in rows if d.channel == "email") == 2
        if k < 3:
            assert alarm.repeat_stopped_at is None and alarm.next_repeat_at == t + timedelta(seconds=600)
            t = alarm.next_repeat_at
        else:
            assert alarm.repeat_stopped_at is not None and alarm.repeat_stop_reason == "max_repeats"
            assert alarm.next_repeat_at is None
    # After the repeat limit the still active unacknowledged alarm is not repeated any more.
    assert alarm.is_active is True and alarm.acked_at is None
    assert await process_alarm_repeats(db, now=t + timedelta(hours=5)) == {"repeated": 0, "stopped": 0}
    await publish_outbox(db, use_hub=False)
    total = int((await db.execute(select(func.count()).select_from(NotificationDelivery).where(NotificationDelivery.alarm_id == aid))).scalar_one())
    assert total == 12  # initial (2 e-mail + 1 call) + 3 repeats of 3 deliveries
    # Audit records for repeats/stop contain no phone numbers or secrets.
    audits = list((await db.execute(select(AuditLog).where(AuditLog.action.in_(["alarm.repeat", "alarm.repeat_stopped"])))).scalars().all())
    assert len([a for a in audits if a.action == "alarm.repeat"]) == 3
    assert len([a for a in audits if a.action == "alarm.repeat_stopped"]) == 1
    dump = " ".join(str(a.after_data) for a in audits)
    assert "79001234567" not in dump and "123-45-67" not in dump
    assert "secret" not in dump.lower() and "password" not in dump.lower()
    # The public API exposes the repeat state without secrets.
    disp = await user_session(client, db, login="rep.disp", password="DispPass-12345", role="DISPATCHER", house_ids=[hid])
    r_alarms = await client.get("/api/v1/alarms", headers=disp["headers"])
    assert r_alarms.status_code == 200
    item = next(x for x in r_alarms.json()["items"] if x["id"] == str(aid))
    assert item["repeat_count"] == 3 and item["repeat_stop_reason"] == "max_repeats" and item["next_repeat_at"] is None
    adm2 = await admin_session(client, db)
    r_calls = await client.get("/api/v1/admin/alarm-calls", headers=adm2["headers"])
    assert r_calls.status_code == 200
    ac_item = next(x for x in r_calls.json()["items"] if x["alarm_id"] == str(aid))
    assert ac_item["repeat_count"] == 3 and ac_item["repeat_stop_reason"] == "max_repeats"


@pytest.mark.asyncio
async def test_ack_stops_repeats_and_cancels_ringing_calls_without_phones_in_audit(client, db, monkeypatch):
    _repeat_env(monkeypatch, interval=600, max_repeats=3)
    adm, body, hid, gas = await _house(client, db, "KT-802")
    now = datetime.now(timezone.utc).replace(microsecond=0)
    await _ingest(db, hid, [(gas.source_tag, 4.0)], now)
    alarm = (await db.execute(select(Alarm).where(Alarm.house_id == hid, Alarm.is_active.is_(True)))).scalar_one()
    aid = alarm.id
    await publish_outbox(db, use_hub=False)
    call = (await db.execute(select(NotificationDelivery).where(
        NotificationDelivery.alarm_id == aid, NotificationDelivery.channel == "miko_pbx",
    ))).scalar_one()
    call_id = call.id
    call.status = "queued"
    call.call_state = "pending"
    call.attempts = 1
    call.sent_at = now
    call.next_attempt_at = now
    ac = (await db.execute(select(AlarmCall).where(AlarmCall.alarm_id == aid))).scalar_one()
    ac.state = "waiting"
    await db.commit()

    disp = await user_session(client, db, login="rep.ack.disp", password="DispPass-12345", role="DISPATCHER", house_ids=[hid])
    r = await client.post(f"/api/v1/alarms/{aid}/ack", headers=disp["headers"])
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["acked_at"] is not None
    assert j["repeat_stopped_at"] is not None and j["repeat_stop_reason"] == "acked" and j["next_repeat_at"] is None
    db.expire_all()
    alarm = await db.get(Alarm, aid)
    assert alarm.acked_at is not None and alarm.next_repeat_at is None and alarm.repeat_stop_reason == "acked"
    ac = (await db.execute(select(AlarmCall).where(AlarmCall.alarm_id == aid))).scalar_one()
    assert ac.state == "closed" and ac.close_reason == "acked" and ac.closed_at is not None and ac.next_attempt_at is None
    call = await db.get(NotificationDelivery, call_id)
    assert call.status == "failed" and call.call_state == "skipped"
    assert "подтверждена" in (call.last_error or "")
    # No further repeat for the acknowledged alarm.
    res = await process_alarm_repeats(db, now=now + timedelta(hours=2))
    assert res == {"repeated": 0, "stopped": 0}
    await publish_outbox(db, use_hub=False)
    repeats = int((await db.execute(select(func.count()).select_from(NotificationDelivery).where(
        NotificationDelivery.alarm_id == aid, NotificationDelivery.repeat_index > 0,
    ))).scalar_one())
    assert repeats == 0
    # The call closure is audited without the phone number.
    closed = list((await db.execute(select(AuditLog).where(AuditLog.action == "notification.call_closed"))).scalars().all())
    assert len(closed) == 1 and closed[0].after_data["reason"] == "acked"
    assert "79001234567" not in str(closed[0].after_data)


@pytest.mark.asyncio
async def test_batch_ack_stops_repeats_of_every_alarm_and_per_alarm_throttle_does_not_silence_second(client, db, monkeypatch):
    _repeat_env(monkeypatch, interval=600, max_repeats=3)
    adm, body, hid, gas = await _house(client, db, "KT-803")
    supply = (await db.execute(select(HouseParameter).where(HouseParameter.house_id == hid, HouseParameter.code == "supply_temp"))).scalar_one()
    now = datetime.now(timezone.utc).replace(microsecond=0)
    # Two alarms of the same house in one batch: the call rule (throttle 120 s) must not silence the second alarm.
    await _ingest(db, hid, [(gas.source_tag, 4.0), (supply.source_tag, 120.0)], now)
    alarms = list((await db.execute(select(Alarm).where(Alarm.house_id == hid, Alarm.is_active.is_(True)).order_by(Alarm.parameter_code))).scalars().all())
    assert len(alarms) == 2
    ids = [a.id for a in alarms]
    await publish_outbox(db, use_hub=False)
    calls = list((await db.execute(select(NotificationDelivery).where(
        NotificationDelivery.channel == "miko_pbx", NotificationDelivery.house_id == hid, NotificationDelivery.alarm_id.in_(ids),
    ))).scalars().all())
    assert len(calls) == 2 and {c.alarm_id for c in calls} == set(ids)
    for c in calls:
        c.status = "queued"
        c.call_state = "pending"
        c.attempts = 1
    await db.commit()
    disp = await user_session(client, db, login="rep.batch.disp", password="DispPass-12345", role="DISPATCHER", house_ids=[hid])
    r = await client.post("/api/v1/alarms/ack-batch", headers=disp["headers"], json={"alarm_ids": [str(x) for x in ids]})
    assert r.status_code == 200, r.text
    j = r.json()
    assert sorted(j["acked"]) == sorted(str(x) for x in ids) and j["calls_cancelled"] == 2
    db.expire_all()
    for aid in ids:
        a = await db.get(Alarm, aid)
        assert a.acked_at is not None and a.repeat_stop_reason == "acked" and a.next_repeat_at is None
        ac = (await db.execute(select(AlarmCall).where(AlarmCall.alarm_id == aid))).scalar_one()
        assert ac.state == "closed" and ac.close_reason == "acked"
        c = (await db.execute(select(NotificationDelivery).where(
            NotificationDelivery.alarm_id == aid, NotificationDelivery.channel == "miko_pbx",
        ))).scalar_one()
        assert c.status == "failed" and c.call_state == "skipped"
    assert await process_alarm_repeats(db, now=now + timedelta(hours=3)) == {"repeated": 0, "stopped": 0}
    await publish_outbox(db, use_hub=False)
    assert int((await db.execute(select(func.count()).select_from(NotificationDelivery).where(
        NotificationDelivery.alarm_id.in_(ids), NotificationDelivery.repeat_index > 0,
    ))).scalar_one()) == 0


@pytest.mark.asyncio
async def test_recovery_and_downgrade_stop_repeats_and_escalation_rearms(client, db, monkeypatch):
    _repeat_env(monkeypatch, interval=600, max_repeats=3)
    adm, body, hid, gas = await _house(client, db, "KT-804")
    tag = gas.source_tag
    now = datetime.now(timezone.utc).replace(microsecond=0)
    await _ingest(db, hid, [(tag, 4.0)], now)
    alarm = (await db.execute(select(Alarm).where(Alarm.house_id == hid, Alarm.is_active.is_(True)))).scalar_one()
    aid = alarm.id
    await publish_outbox(db, use_hub=False)
    call = (await db.execute(select(NotificationDelivery).where(
        NotificationDelivery.alarm_id == aid, NotificationDelivery.channel == "miko_pbx",
    ))).scalar_one()
    call_id = call.id
    call.status = "queued"
    call.call_state = "pending"
    call.attempts = 1
    await db.commit()

    # alarm -> warn: the active record stays open, repeats and calls stop
    await _ingest(db, hid, [(tag, 3.5)], now + timedelta(seconds=1))
    db.expire_all()
    alarm = await db.get(Alarm, aid)
    assert alarm.level == "warn" and alarm.is_active is True
    assert alarm.repeat_stopped_at is not None and alarm.repeat_stop_reason == "downgraded" and alarm.next_repeat_at is None
    ac = (await db.execute(select(AlarmCall).where(AlarmCall.alarm_id == aid))).scalar_one()
    assert ac.state == "closed" and ac.close_reason == "downgraded"
    call = await db.get(NotificationDelivery, call_id)
    assert call.status == "failed" and call.call_state == "skipped" and "предупреждения" in (call.last_error or "")
    assert await process_alarm_repeats(db, now=now + timedelta(hours=1)) == {"repeated": 0, "stopped": 0}

    # warn -> alarm again: repeats are re-armed and a new call cycle starts from ring 0
    await _ingest(db, hid, [(tag, 3.9)], now + timedelta(seconds=2))
    db.expire_all()
    alarm = await db.get(Alarm, aid)
    assert alarm.level == "alarm" and alarm.is_active is True
    assert alarm.repeat_stopped_at is None and alarm.repeat_stop_reason is None and alarm.next_repeat_at is not None
    ac = (await db.execute(select(AlarmCall).where(AlarmCall.alarm_id == aid))).scalar_one()
    assert ac.state == "dialing" and ac.close_reason is None

    # alarm -> normal: recovery closes the record, stops repeats and calls with reason "recovered"
    await _ingest(db, hid, [(tag, 2.5)], now + timedelta(seconds=3))
    db.expire_all()
    alarm = await db.get(Alarm, aid)
    assert alarm.is_active is False and alarm.recovered_at is not None
    assert alarm.repeat_stop_reason == "recovered" and alarm.next_repeat_at is None
    ac = (await db.execute(select(AlarmCall).where(AlarmCall.alarm_id == aid))).scalar_one()
    assert ac.state == "closed" and ac.close_reason == "recovered"
    assert await process_alarm_repeats(db, now=now + timedelta(hours=2)) == {"repeated": 0, "stopped": 0}


@pytest.mark.asyncio
async def test_quiet_hours_cross_midnight_defer_non_critical_but_never_alarms_or_test_sends(client, db, monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "NOTIFY_QUIET_HOURS_ENABLED", True)
    monkeypatch.setattr(s, "NOTIFY_QUIET_START", "23:00")
    monkeypatch.setattr(s, "NOTIFY_QUIET_END", "07:00")
    monkeypatch.setattr(s, "SHIFT_TIMEZONE", "Asia/Yekaterinburg")
    # 23:30 local (UTC+5) = 18:30 UTC; the window crosses midnight and ends at 07:00 local = 02:00 UTC.
    night = datetime(2026, 3, 1, 18, 30, tzinfo=timezone.utc)
    until = datetime(2026, 3, 2, 2, 0, tzinfo=timezone.utc)
    w = quiet_window(night, s)
    assert w["enabled"] is True and w["active"] is True and w["timezone"] == "Asia/Yekaterinburg"
    assert w["start"] == "23:00" and w["end"] == "07:00" and w["until"] == until
    assert quiet_window(datetime(2026, 3, 1, 18, 0, tzinfo=timezone.utc), s)["active"] is True  # 23:00 local start
    assert quiet_window(datetime(2026, 3, 2, 2, 0, tzinfo=timezone.utc), s)["active"] is False  # 07:00 local end
    assert quiet_window(datetime(2026, 3, 1, 7, 0, tzinfo=timezone.utc), s)["active"] is False  # 12:00 local daytime
    pub = quiet_hours_public_status(night, s)
    assert pub["active"] is True and pub["deferred_event_types"] == ["warn", "skud", "energy"]
    assert "alarm" in pub["always_delivered"]

    adm, body, hid, gas = await _house(client, db, "KT-805", specialists=False)
    non_critical = {}
    for et in ("warn", "skud", "energy"):
        created = await notif.process_notification_request(db, {"event_type": et, "house_id": str(hid), "title": f"Событие {et}", "message": "Некритичное событие"})
        await db.commit()
        assert len(created) == 1
        non_critical[et] = created[0].id
    # At night all non-critical deliveries are deferred until the end of the window; attempts are not consumed.
    assert await notif.process_due_deliveries(db, now=night) == 3
    db.expire_all()
    for et, did in non_critical.items():
        d = await db.get(NotificationDelivery, did)
        assert d.status == "quiet_hours" and d.attempts == 0, et
        assert d.next_attempt_at == until
        assert "Тихое окно" in (d.last_message or "")
    qa = list((await db.execute(select(AuditLog).where(AuditLog.action == "notification.quiet_deferred"))).scalars().all())
    assert len(qa) == 3
    dump = " ".join(str(a.after_data) for a in qa)
    for secretish in ("dispatcher@example.local", "security@example.local", "energy@example.local", "Некритичное событие", "Событие warn"):
        assert secretish not in dump
    # Still deferred before the end of the window, then attempted after it.
    assert await notif.process_due_deliveries(db, now=until - timedelta(minutes=1)) == 0
    assert await notif.process_due_deliveries(db, now=until) == 3
    db.expire_all()
    for et, did in non_critical.items():
        d = await db.get(NotificationDelivery, did)
        assert d.attempts == 1 and d.status != "quiet_hours", et

    # Alarm notifications and test sends (rule_id IS NULL) are never deferred, even in the quiet window.
    alarm_created = await notif.process_notification_request(db, {"event_type": "alarm", "house_id": str(hid), "title": "Авария ночью", "message": "Давление газа ниже порога"})
    await db.commit()
    alarm_mail = next(d for d in alarm_created if d.channel == "email")
    await notif.attempt_delivery(db, alarm_mail, now=night)
    await db.commit()
    assert alarm_mail.attempts == 1 and alarm_mail.status != "quiet_hours"
    test_d = await notif.create_delivery(db, rule=None, house_id=None, channel="email", recipient="ops@example.local", subject="Тест", body="Проверка")
    await db.commit()
    await notif.attempt_delivery(db, test_d, now=night)
    await db.commit()
    assert test_d.attempts == 1 and test_d.status != "quiet_hours"
    qa2 = list((await db.execute(select(AuditLog).where(AuditLog.action == "notification.quiet_deferred"))).scalars().all())
    assert len(qa2) == 3
    # Admin journal exposes the quiet-window and repeat settings (no secrets).
    adm2 = await admin_session(client, db)
    r_log = await client.get("/api/v1/admin/notification-deliveries", headers=adm2["headers"])
    assert r_log.status_code == 200
    j = r_log.json()
    assert j["quiet_hours"]["enabled"] is True and j["quiet_hours"]["start"] == "23:00" and j["quiet_hours"]["end"] == "07:00"
    assert j["call_status"]["repeat_enabled"] is True and j["call_status"]["repeat_interval_seconds"] == 600
    assert j["items"] and all("repeat_index" in x and "alarm_id" in x for x in j["items"])
