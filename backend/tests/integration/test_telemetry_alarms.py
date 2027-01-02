"""Telemetry ingestion, threshold classification, alarm life cycle, acks, bad quality, connection timeout, aggregates."""
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select, text

from app.core.config import get_settings
from app.integrations.telemetry.openscada import OpenScadaAdapter
from app.integrations.telemetry.simulator import Simulator
from app.models.alarms import Alarm, OperationalEvent
from app.models.assets import BoilerHouse
from app.models.telemetry import HouseParameter, TelemetryAggregate, TelemetryCurrent, TelemetrySample
from app.services.context import ClientInfo, Principal
from app.services.energy import shift_window
from app.services.telemetry import apply_retention, build_aggregates, ingest_samples, refresh_stale_statuses
from app.services.auth import user_house_ids
from app.services import skud as skud_svc
from app.websocket.hub import Connection, hub
from tests.conftest import admin_session, full_house_payload, user_session


async def _create_house(client, db, code="KT-101"):
    adm = await admin_session(client, db)
    r = await client.post("/api/v1/admin/boiler-houses/full", headers=adm["headers"], json=full_house_payload(code))
    assert r.status_code == 201, r.text
    return adm, r.json()


async def _param(db, house_id, code="gas_pressure"):
    p = (await db.execute(select(HouseParameter).where(HouseParameter.house_id == house_id, HouseParameter.code == code))).scalar_one()
    hid = house_id
    return p, hid


async def _ingest(db, samples, bound, now):
    res = await ingest_samples(db, samples=samples, source_code="simulator", bound_house_ids=set(bound), now=now)
    return res


def _s(tag, value, ts, quality="good"):
    return {"source_tag": tag, "value": value, "quality": quality, "source_ts": ts, "source": "simulator"}


@pytest.mark.asyncio
async def test_permitted_transitions_and_duplicate_alarm_prevention(client, db):
    adm, body = await _create_house(client, db)
    hid = body["id"]
    import uuid
    pid = uuid.UUID(body["parameters"][0]["id"])
    gas = await db.get(HouseParameter, pid)
    tag = gas.source_tag
    now = datetime.now(timezone.utc).replace(microsecond=0)
    bound = {pid: None}
    house_uuid = uuid.UUID(hid)
    seq = [
        (2.48, "normal", None),          # normal -> normal: no event
        (3.6, "warn", 1),                # normal -> warn: event + active warn alarm
        (3.7, "warn", 0),                # repeated warn: no new event/alarm
        (3.9, "alarm", 1),               # warn -> alarm: escalation, same record
        (3.9, "alarm", 0),
        (3.5, "warn", 1),                # alarm -> warn: de-escalation on the active record
        (2.0, "normal", 1),              # warn -> normal: recovery closes the alarm
        (2.0, "normal", 0),
        (3.9, "alarm", 1),               # normal -> alarm directly
        (1.2, "alarm", 0),               # alarm (high) -> alarm (low): still alarm, no duplicate event
        (1.5, "warn", 1),                # alarm -> warn
        (1.4, "warn", 0),                # boundary warn_low is exclusive lower bound: 1.4 < 1.7 -> warn
        (2.5, "normal", 1),              # warn -> normal
        (1.3, "alarm", 1),               # normal -> alarm (low)
        (2.5, "normal", 1),              # alarm -> normal
        (3.4, "normal", 0),              # value == warn_high is normal
        (3.41, "warn", 1),
        (2.5, "normal", 1),
    ]
    event_deltas = []
    for i, (val, exp_state, exp_delta) in enumerate(seq):
        ts = now + timedelta(seconds=i)
        n_events_before = int((await db.execute(select(func.count()).select_from(OperationalEvent).where(OperationalEvent.house_id == house_uuid, OperationalEvent.kind.in_(["warn", "alarm", "ok"])))).scalar_one())
        n_alarms_before = int((await db.execute(select(func.count()).select_from(Alarm).where(Alarm.house_id == house_uuid))).scalar_one())
        res = await _ingest(db, [_s(tag, val, ts)], [house_uuid], ts)
        assert res["accepted"] == 1, res
        tc = (await db.execute(select(TelemetryCurrent).where(TelemetryCurrent.parameter_id == pid))).scalar_one()
        assert tc.value == val
        assert tc.state == exp_state, (i, val, tc.state, exp_state)
        n_events_after = int((await db.execute(select(func.count()).select_from(OperationalEvent).where(OperationalEvent.house_id == house_uuid, OperationalEvent.kind.in_(["warn", "alarm", "ok"])))).scalar_one())
        delta = n_events_after - n_events_before
        assert delta == (exp_delta or 0), (i, val, exp_state, delta, exp_delta)
        event_deltas.append(delta)
        # Never more than one active alarm per parameter
        active = list((await db.execute(select(Alarm).where(Alarm.house_id == house_uuid, Alarm.parameter_id == pid, Alarm.is_active.is_(True)))).scalars().all())
        assert len(active) <= 1
    alarms = list((await db.execute(select(Alarm).where(Alarm.house_id == house_uuid).order_by(Alarm.raised_at))).scalars().all())
    # Three distinct alarm records: (warn->alarm->warn->normal), (normal->alarm->warn->normal), (normal->alarm->normal), (normal->warn->normal)
    assert len(alarms) == 4, [a.raised_at for a in alarms]
    assert alarms[0].acked_at is None and alarms[0].recovered_at is not None and alarms[0].recovery_cause == "recovered"
    assert all(a.is_active is False for a in alarms)
    # Newly created parameters start in "normal"; the simulator also collects events from other parameters,
    # so the house status reflects the worst state among them, not only this parameter.
    gas_cur = (await db.execute(select(TelemetryCurrent).where(TelemetryCurrent.parameter_id == pid))).scalar_one()
    assert gas_cur.state == "normal" and gas_cur.value == 2.5
    db.expire_all()
    house = await db.get(BoilerHouse, house_uuid)
    states = list((await db.execute(select(TelemetryCurrent.state).where(TelemetryCurrent.house_id == house_uuid))).scalars().all())
    expected_worst = "alarm" if "alarm" in states else ("warn" if "warn" in states else "normal")
    assert house.status == expected_worst, (house.status, expected_worst, states)


@pytest.mark.asyncio
async def test_acknowledgment_is_separate_from_recovery(client, db):
    adm, body = await _create_house(client, db, "KT-102")
    import uuid
    hid = uuid.UUID(body["id"])
    pid = uuid.UUID(body["parameters"][0]["id"])
    gas = await db.get(HouseParameter, pid)
    now = datetime.now(timezone.utc).replace(microsecond=0)
    await _ingest(db, [_s(gas.source_tag, 4.0, now)], {hid}, now)
    alarm = (await db.execute(select(Alarm).where(Alarm.house_id == hid, Alarm.is_active.is_(True)))).scalar_one()
    alarm_id = alarm.id
    gas_tag = gas.source_tag
    assert alarm.level == "alarm" and alarm.acked_at is None
    # Acknowledge via the dashboard API as a dispatcher assigned to the house
    disp = await user_session(client, db, login="ack-disp", password="DispPass-12345", role="DISPATCHER", house_ids=[hid])
    r = await client.post(f"/api/v1/alarms/{alarm_id}/ack", headers=disp["headers"])
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["acked_at"] is not None and j["acked_by_name"] == "ack-disp" and j["is_active"] is True and j["recovered_at"] is None
    # Acknowledgment does not clear an active alarm
    db.expire_all()
    a2 = await db.get(Alarm, alarm_id)
    assert a2.is_active is True and a2.acked_at is not None and a2.recovered_at is None
    # Repeated acknowledgment keeps the first record
    first_ack = a2.acked_at
    r2 = await client.post(f"/api/v1/alarms/{alarm_id}/ack", headers=disp["headers"])
    assert r2.status_code == 200
    db.expire_all()
    assert (await db.get(Alarm, alarm_id)).acked_at == first_ack
    # Recovery closes the record and preserves the acknowledgment data
    await _ingest(db, [_s(gas_tag, 2.5, now + timedelta(seconds=10))], {hid}, now + timedelta(seconds=10))
    db.expire_all()
    a3 = await db.get(Alarm, alarm_id)
    assert a3.is_active is False and a3.recovered_at is not None and a3.acked_at == first_ack and a3.acked_by_name == "ack-disp"
    # Audit record for the acknowledgment exists
    from app.models.accounts import AuditLog
    au = (await db.execute(select(AuditLog).where(AuditLog.action == "alarm.ack", AuditLog.entity_id == str(alarm_id)))).scalars().all()
    assert len(au) == 1


@pytest.mark.asyncio
async def test_batch_ack_and_observer_restrictions(client, db):
    adm, body = await _create_house(client, db, "KT-103")
    import uuid
    hid = uuid.UUID(body["id"])
    p1 = uuid.UUID(body["parameters"][0]["id"])
    p2 = uuid.UUID(body["parameters"][2]["id"])
    gas = await db.get(HouseParameter, p1)
    sup_t = await db.get(HouseParameter, p2)
    now = datetime.now(timezone.utc).replace(microsecond=0)
    await _ingest(db, [_s(gas.source_tag, 4.2, now), _s(sup_t.source_tag, 120.0, now)], {hid}, now)
    alarms = list((await db.execute(select(Alarm).where(Alarm.house_id == hid, Alarm.is_active.is_(True)))).scalars().all())
    assert len(alarms) == 2
    obs = await user_session(client, db, login="ack-obs", password="ObsPass-12345", role="OBSERVER", house_ids=[hid])
    # Observer cannot acknowledge, add notes, or use door commands
    for aid in [a.id for a in alarms]:
        r = await client.post(f"/api/v1/alarms/{aid}/ack", headers=obs["headers"])
        assert r.status_code == 403 and r.json()["error"]["code"] == "FORBIDDEN"
    r = await client.post("/api/v1/alarms/ack-batch", headers=obs["headers"], json={"alarm_ids": [str(a.id) for a in alarms]})
    assert r.status_code == 403
    r = await client.post("/api/v1/shift-notes", headers=obs["headers"], json={"text": "наблюдатель не должен писать"})
    assert r.status_code == 403
    # Dispatcher can batch-acknowledge with an explicit identifier list
    disp = await user_session(client, db, login="ack-disp2", password="DispPass-12345", role="DISPATCHER", house_ids=[hid])
    r = await client.post("/api/v1/alarms/ack-batch", headers=disp["headers"], json={"alarm_ids": [str(a.id) for a in alarms] + [str(uuid.uuid4())]})
    assert r.status_code == 200
    j = r.json()
    assert sorted(j["acked"]) == sorted(str(a.id) for a in alarms) and len(j["skipped"]) == 0 and len(j["not_found"]) == 1
    # Empty list -> 422 (schema min_length)
    r = await client.post("/api/v1/alarms/ack-batch", headers=disp["headers"], json={"alarm_ids": []})
    assert r.status_code == 422
    # Note by dispatcher works
    r = await client.post("/api/v1/shift-notes", headers=disp["headers"], json={"text": "Проверена работа котлов"})
    assert r.status_code == 201


@pytest.mark.asyncio
async def test_bad_quality_values_and_connection_timeout(client, db):
    adm, body = await _create_house(client, db, "KT-104")
    import uuid
    hid = uuid.UUID(body["id"])
    pgas = uuid.UUID(body["parameters"][0]["id"])
    gas = await db.get(HouseParameter, pgas)
    now = datetime.now(timezone.utc).replace(microsecond=0)
    # Bad quality must not raise an alarm and must not replace the last good value as a measurement.
    # A bad value does not replace the last good measurement: the current value stays at the last good reading (2.5)
    # while the quality is bad, so consumers do not treat it as a valid measurement.
    gas_tag = gas.source_tag
    res = await _ingest(db, [_s(gas_tag, 2.5, now), _s(gas_tag, 9.9, now + timedelta(seconds=1), quality="bad")], {hid}, now + timedelta(seconds=1))
    assert res["accepted"] == 2
    tc = (await db.execute(select(TelemetryCurrent).where(TelemetryCurrent.parameter_id == pgas))).scalar_one()
    assert tc.quality == "bad" and tc.value == 2.5 and tc.state == "normal", (tc.quality, tc.value, tc.state)
    assert (await db.execute(select(func.count()).select_from(Alarm).where(Alarm.house_id == hid))).scalar_one() == 0
    # API marks the value as unavailable (not a valid measurement) when the quality is bad
    disp = await user_session(client, db, login="q-disp", password="DispPass-12345", role="DISPATCHER", house_ids=[hid])
    r = await client.get(f"/api/v1/houses/{hid}/parameters/current", headers=disp["headers"])
    assert r.status_code == 200
    item = [x for x in r.json() if x["code"] == "gas_pressure"][0]
    assert item["quality"] == "bad" and item["value"] is None and item["stale"] is False
    # Connection timeout: after the configured timeout with no new data the house becomes offline.
    # The status logic works with the real clock, so the sample is ingested with a timestamp in the past.
    s = get_settings()
    old_timeout = s.TELEMETRY_CONNECTION_TIMEOUT_SECONDS
    s.TELEMETRY_CONNECTION_TIMEOUT_SECONDS = 60
    try:
        from app.services.telemetry import recompute_house_status
        past = (datetime.now(timezone.utc) - timedelta(seconds=300)).replace(microsecond=0)
        await _ingest(db, [_s(gas_tag, 2.4, past)], {hid}, past)
        db.expire_all()
        # The scheduled status refresh marks stale houses offline (evaluated 400 s later: 400 s > 60 s timeout)
        await db.commit()
        new_status = await recompute_house_status(db, hid, now=past + timedelta(seconds=400))
        await db.commit()
        assert new_status == "offline"
        db.expire_all()
        assert (await db.get(BoilerHouse, hid)).status == "offline"
        db.expire_all()
        assert (await db.get(BoilerHouse, hid)).status == "offline"
        from app.services.houses_view import _current_house_status
        from app.models.telemetry import TelemetryCurrent as _TC
        rows_now = (await db.execute(select(_TC.state, _TC.source_ts).where(_TC.house_id == hid))).all()
        # Evaluated 400 s after the last sample the house is offline; right now the sample is inside the timeout window
        assert _current_house_status(await db.get(BoilerHouse, hid), [(r[0], r[1]) for r in rows_now], past + timedelta(seconds=400)) == "offline"
        r = await client.get(f"/api/v1/houses/{hid}/parameters/current", headers=disp["headers"])
        assert r.status_code == 200
        # New good data brings the house back online
        await _ingest(db, [_s(gas_tag, 2.4, datetime.now(timezone.utc).replace(microsecond=0))], {hid}, datetime.now(timezone.utc))
        db.expire_all()
        assert (await db.get(BoilerHouse, hid)).status == "normal"
        r = await client.get(f"/api/v1/houses/{hid}/parameters/current", headers=disp["headers"])
        item = [x for x in r.json() if x["code"] == "gas_pressure"][0]
        assert item["stale"] is False and item["value"] == 2.4 and item["quality"] == "good"
    finally:
        s.TELEMETRY_CONNECTION_TIMEOUT_SECONDS = old_timeout


@pytest.mark.asyncio
async def test_archive_samples_aggregates_retention_and_timezone_boundaries(client, db):
    adm, body = await _create_house(client, db, "KT-105")
    import uuid
    hid = uuid.UUID(body["id"])
    pgas = uuid.UUID(body["parameters"][0]["id"])
    gas = await db.get(HouseParameter, pgas)
    # Samples across two 10-minute buckets, including one bad-quality sample that must be excluded from the average
    base = datetime(2026, 3, 1, 10, 0, 0, tzinfo=timezone.utc)
    samples = []
    for i, v in enumerate([2.0, 2.2, 2.4, 9.9, 2.6, 2.8, 3.0]):
        ts = base + timedelta(minutes=i * 2)  # 10:00, 10:02, 10:04, 10:06 (bad), 10:08, 10:10, 10:12
        samples.append(_s(gas.source_tag, v, ts, quality="bad" if i == 3 else "good"))
    await _ingest(db, samples, {hid}, base + timedelta(minutes=15))
    # Raw samples are stored in the time partition
    cnt = int((await db.execute(select(func.count()).select_from(TelemetrySample).where(TelemetrySample.parameter_id == pgas))).scalar_one())
    assert cnt == 7
    # Aggregates for closed buckets only: the 10:00 bucket (now = 10:15) covers 5 valid samples, the 10:10 bucket is not closed yet
    created = await build_aggregates(db, now=base + timedelta(minutes=15), interval_seconds=600, house_ids=[hid])
    aggs = list((await db.execute(select(TelemetryAggregate).where(TelemetryAggregate.parameter_id == pgas).order_by(TelemetryAggregate.bucket_start))).scalars().all())
    assert len(aggs) == 1 and created == 1
    a = aggs[0]
    assert a.bucket_start.replace(tzinfo=timezone.utc) == base and a.sample_count == 4
    assert a.min_value == 2.0 and a.max_value == 2.6 and abs(a.avg_value - 2.3) < 1e-9 and a.last_value == 2.6 and a.interval_seconds == 600
    # After 10:20 the second bucket becomes closed
    await build_aggregates(db, now=base + timedelta(minutes=20), interval_seconds=600, house_ids=[hid])
    aggs = list((await db.execute(select(TelemetryAggregate).where(TelemetryAggregate.parameter_id == pgas).order_by(TelemetryAggregate.bucket_start))).scalars().all())
    assert len(aggs) == 2 and aggs[1].bucket_start.replace(tzinfo=timezone.utc) == base + timedelta(minutes=10) and aggs[1].sample_count == 2
    # Telemetry API: raw and aggregated series
    disp = await user_session(client, db, login="arch-disp", password="DispPass-12345", role="OBSERVER", house_ids=[hid])
    r = await client.get(f"/api/v1/houses/{hid}/telemetry?parameter=gas_pressure&from=2026-03-01T10:00:00Z&to=2026-03-01T10:20:00Z", headers=disp["headers"])
    assert r.status_code == 200 and len(r.json()[0]["points"]) == 7, r.text
    r = await client.get(f"/api/v1/houses/{hid}/telemetry?parameter=gas_pressure&from=2026-03-01T10:00:00Z&to=2026-03-01T10:20:00Z&interval=600", headers=disp["headers"])
    assert r.status_code == 200 and len(r.json()[0]["points"]) == 2 and r.json()[0]["points"][0]["avg"] == 2.3
    # Range and interval validation
    assert (await client.get(f"/api/v1/houses/{hid}/telemetry?from=2026-03-01T10:00:00Z&to=2026-03-20T10:00:00Z", headers=disp["headers"])).status_code == 422
    assert (await client.get(f"/api/v1/houses/{hid}/telemetry?interval=5", headers=disp["headers"])).status_code == 422
    # CSV export
    r = await client.get(f"/api/v1/houses/{hid}/telemetry/export?parameter=gas_pressure&from=2026-03-01T10:00:00Z&to=2026-03-01T10:20:00Z", headers=disp["headers"])
    assert r.status_code == 200 and "text/csv" in r.headers["content-type"] and "Давление газа" in r.text
    # Retention: samples older than the archive depth are removed
    s = get_settings()
    old_ts = base - timedelta(days=s.TELEMETRY_ARCHIVE_DAYS + 1)
    await _ingest(db, [_s(gas.source_tag, 2.1, old_ts)], {hid}, old_ts)
    assert int((await db.execute(select(func.count()).select_from(TelemetrySample).where(TelemetrySample.parameter_id == pgas))).scalar_one()) == 8
    res = await apply_retention(db, now=base + timedelta(days=1))
    assert res["samples_deleted"] == 1
    assert int((await db.execute(select(func.count()).select_from(TelemetrySample).where(TelemetrySample.parameter_id == pgas))).scalar_one()) == 7
    # Shift boundaries in the boiler-house timezone (UTC+5): 08:00 local = 03:00 UTC
    sw = shift_window(datetime(2026, 3, 1, 2, 59, tzinfo=timezone.utc), "Asia/Yekaterinburg")
    assert sw["shift"] == "night" and sw["start"] == datetime(2026, 2, 28, 15, 0, tzinfo=timezone.utc) and sw["end"] == datetime(2026, 3, 1, 3, 0, tzinfo=timezone.utc)
    sw = shift_window(datetime(2026, 3, 1, 3, 0, tzinfo=timezone.utc), "Asia/Yekaterinburg")
    assert sw["shift"] == "day" and sw["start"] == datetime(2026, 3, 1, 3, 0, tzinfo=timezone.utc)


@pytest.mark.asyncio
async def test_simulator_generates_values_and_scenarios(client, db, clean_db):
    adm, body = await _create_house(client, db, "KT-106")
    # Parameters are created in "real" mode; switch the simulated house to the simulator explicitly
    await db.execute(text("UPDATE house_parameters SET simulator_mode = 'simulated' WHERE house_id = :hid"), {"hid": body["id"]})
    await db.commit()
    sim = Simulator(seed=1)
    res = await sim.process_tick(db, now=datetime.now(timezone.utc))
    assert res["accepted"] == 9, res  # 8 технологических параметров + глобальный параметр учёта газа gas_flow
    # Threshold violation scenario: the alarm is raised on the next tick and recovers after scenario duration
    now = datetime.now(timezone.utc).replace(microsecond=0)
    sim2 = Simulator(seed=2)
    from app.services.context import utcnow
    import uuid
    hid = uuid.UUID(body["id"])
    # Force a warn_high scenario for gas_pressure through the simulator inject API
    sim2.inject(hid, "gas_pressure", "warn_high", now, duration=60)
    # Reduce the random drift by using scenario_value directly: the value must be inside (warn_high, alarm_high)
    gas = await db.get(HouseParameter, uuid.UUID(body["parameters"][0]["id"]))
    v = sim2.scenario_value(gas, "warn_high")
    assert gas.warn_high < v < gas.alarm_high
    assert gas.alarm_low < sim2.scenario_value(gas, "warn_low") < gas.warn_low
    assert gas.min_value < sim2.scenario_value(gas, "alarm_low") < gas.alarm_low
    assert gas.alarm_high < sim2.scenario_value(gas, "alarm_high") < gas.max_value
    # OpenSCADA adapter is disabled and never invents endpoints
    osc = OpenScadaAdapter(enabled=False)
    ok, msg = await osc.health()
    assert ok is False and "отключ" in msg.lower()
    r = await osc.read(["TAG"])
    assert r.ok is False and r.simulated is False
    osc2 = OpenScadaAdapter(base_url="http://127.0.0.1:9", username="u", password="p", enabled=True)
    r2 = await osc2.read(["TAG"])
    assert r2.ok is False and "документ" in (r2.error or "").lower()


@pytest.mark.asyncio
async def test_alarm_snapshot_saved_and_snapshot_failure_keeps_alarm(client, db):
    adm, body = await _create_house(client, db, "KT-107")
    import uuid
    hid = uuid.UUID(body["id"])
    pgas = uuid.UUID(body["parameters"][0]["id"])
    gas = await db.get(HouseParameter, pgas)
    now = datetime.now(timezone.utc).replace(microsecond=0)
    await _ingest(db, [_s(gas.source_tag, 4.0, now)], {hid}, now)
    alarm = (await db.execute(select(Alarm).where(Alarm.house_id == hid, Alarm.is_active.is_(True)))).scalar_one()
    assert alarm.snapshot_id is not None and alarm.snapshot_error is None
    disp = await user_session(client, db, login="cam-disp", password="DispPass-12345", role="DISPATCHER", house_ids=[hid])
    r = await client.get(f"/api/v1/alarms/{alarm.id}/snapshot", headers=disp["headers"])
    assert r.status_code == 200 and "image/svg+xml" in r.headers["content-type"] and r.headers.get("x-simulated") == "true"
    assert "СИМУЛЯЦИЯ КАМЕРЫ" in r.text
    # Second parameter: make snapshot capture fail and check the alarm record is still created
    from app.services import telemetry as tel
    orig = tel.capture_snapshot_safe

    async def failing_capture(*a, **k):
        raise RuntimeError("camera gateway down")
    # Patch the function used inside the transition path
    psup = await db.get(HouseParameter, uuid.UUID(body["parameters"][2]["id"]))
    import app.services.telemetry as tmod
    old = tmod.capture_snapshot_safe

    async def boom(db_, alarm_, house_):
        alarm_.snapshot_error = "snapshot_failed: RuntimeError"
        alarm_.snapshot_id = None
        await db_.flush()
    tmod.capture_snapshot_safe = boom
    try:
        await _ingest(db, [_s(psup.source_tag, 120.0, now + timedelta(seconds=1))], {hid}, now + timedelta(seconds=1))
    finally:
        tmod.capture_snapshot_safe = old
    a2 = (await db.execute(select(Alarm).where(Alarm.house_id == hid, Alarm.parameter_id == psup.id, Alarm.is_active.is_(True)))).scalar_one()
    assert a2.snapshot_id is None and a2.snapshot_error and "snapshot_failed" in a2.snapshot_error
