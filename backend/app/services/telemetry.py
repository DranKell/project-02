"""Telemetry ingestion, classification, alarms lifecycle, snapshots and aggregates."""
import math
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models.alarms import Alarm, OperationalEvent
from app.models.assets import BoilerHouse
from app.models.energy import EnergyAggregate
from app.models.telemetry import HouseParameter, TelemetryAggregate, TelemetryCurrent, TelemetrySample
from app.services.context import normalize_dt, utcnow
from app.services.outbox import enqueue_event

STATE_RANK = {"normal": 0, "warn": 1, "alarm": 2}
TRANSITIONS = {
    ("normal", "warn"), ("warn", "alarm"), ("alarm", "warn"), ("warn", "normal"), ("alarm", "normal"),
    ("normal", "alarm"),  # direct jump to alarm is permitted; a single alarm record is raised
}


def classify_value(p: HouseParameter, value: float | None) -> tuple[str, float | None, str | None]:
    """Return (state, threshold, direction). direction = 'low' | 'high' | None."""
    if value is None:
        return "normal", None, None
    if p.alarm_low is not None and value < p.alarm_low:
        return "alarm", p.alarm_low, "low"
    if p.alarm_high is not None and value > p.alarm_high:
        return "alarm", p.alarm_high, "high"
    if p.warn_low is not None and value < p.warn_low:
        return "warn", p.warn_low, "low"
    if p.warn_high is not None and value > p.warn_high:
        return "warn", p.warn_high, "high"
    return "normal", None, None


def _fmt(v: float | None) -> str:
    if v is None:
        return "—"
    return f"{v:.2f}".rstrip("0").rstrip(".")


def alarm_message(p: HouseParameter, value: float, state: str, threshold: float | None, direction: str | None) -> str:
    word = "аварийного" if state == "alarm" else "предупредительного"
    side = "ниже" if direction == "low" else "выше"
    return f"{p.name} {_fmt(value)} {p.unit} — {side} {word} порога ({_fmt(threshold)} {p.unit})".strip()


def worst_state(states: list[str]) -> str:
    w = "normal"
    for s in states:
        if STATE_RANK.get(s, 0) > STATE_RANK[w]:
            w = s
    return w


def is_stale(ts: datetime | None, now: datetime | None = None) -> bool:
    if ts is None:
        return True
    s = get_settings()
    now = normalize_dt(now or utcnow())
    return (now - normalize_dt(ts)).total_seconds() > s.TELEMETRY_CONNECTION_TIMEOUT_SECONDS


def house_status_from_rows(rows: list[tuple[str, datetime | None]], now: datetime | None = None) -> str:
    if not rows:
        return "offline"
    latest = max((normalize_dt(ts) for _, ts in rows if ts is not None), default=None)
    if latest is None or is_stale(latest, now):
        return "offline"
    return worst_state([st for st, _ in rows])


async def ingest_samples(db: AsyncSession, *, samples: list[dict], source_code: str, bound_house_ids: set[uuid.UUID], now: datetime | None = None) -> dict:
    """Ingest a telemetry batch in one transaction. Use set-based queries to avoid N+1."""
    if not samples:
        return {"accepted": 0, "rejected": 0, "errors": [], "house_ids": []}
    now = normalize_dt(now or utcnow())
    tags = sorted({s["source_tag"] for s in samples})
    join_rows = (await db.execute(
        select(HouseParameter, BoilerHouse)
        .join(BoilerHouse, BoilerHouse.id == HouseParameter.house_id)
        .where(HouseParameter.source_tag.in_(tags), BoilerHouse.is_deleted.is_(False))
    )).all()
    params_by_tag: dict[str, tuple[HouseParameter, BoilerHouse]] = {p.source_tag: (p, h) for p, h in join_rows}
    params_by_id: dict[uuid.UUID, tuple[HouseParameter, BoilerHouse]] = {p.id: (p, h) for p, h in join_rows}
    pids = list(params_by_id.keys())
    cur_rows = (await db.execute(select(TelemetryCurrent).where(TelemetryCurrent.parameter_id.in_(pids)))).scalars().all() if pids else []
    current_by_pid: dict[uuid.UUID, TelemetryCurrent] = {c.parameter_id: c for c in cur_rows}
    active_rows = (await db.execute(select(Alarm).where(Alarm.parameter_id.in_(pids), Alarm.is_active.is_(True)))).scalars().all() if pids else []
    active_by_pid: dict[uuid.UUID, Alarm] = {a.parameter_id: a for a in active_rows}

    accepted = 0
    rejected = 0
    errors: list[dict] = []
    touched_houses: set[uuid.UUID] = set()
    per_param: dict[uuid.UUID, list[tuple[int, dict]]] = {}

    for idx, s in enumerate(samples):
        entry = params_by_tag.get(s["source_tag"])
        if entry is None:
            rejected += 1
            errors.append({"index": idx, "source_tag": s["source_tag"], "error": "SOURCE_TAG_NOT_FOUND"})
            continue
        p, house = entry
        if house.id not in bound_house_ids:
            rejected += 1
            errors.append({"index": idx, "source_tag": s["source_tag"], "error": "HOUSE_NOT_BOUND"})
            continue
        per_param.setdefault(p.id, []).append((idx, s))

    sample_rows: list[dict] = []
    transition_queue: list[dict] = []
    pending_current: dict[uuid.UUID, tuple[TelemetryCurrent, dict]] = {}
    for pid, items in per_param.items():
        p, house = params_by_id[pid]
        items.sort(key=lambda it: normalize_dt(it[1]["source_ts"]))
        start_len = len(transition_queue)
        tc = current_by_pid.get(pid)
        if tc is None:
            tc = TelemetryCurrent(parameter_id=pid, house_id=house.id, value=p.base_value, quality="good", state="normal", source="simulator", source_ts=None, received_at=None)
            db.add(tc)
            current_by_pid[pid] = tc
        for seq, (idx, s) in enumerate(items):
            ts = normalize_dt(s["source_ts"])
            quality = s.get("quality", "good")
            value = s.get("value")
            if quality not in ("good", "uncertain", "bad"):
                rejected += 1
                errors.append({"index": idx, "source_tag": s["source_tag"], "error": "INVALID_QUALITY"})
                continue
            if value is not None and (isinstance(value, float) and (math.isnan(value) or math.isinf(value))):
                rejected += 1
                errors.append({"index": idx, "source_tag": s["source_tag"], "error": "INVALID_VALUE"})
                continue
            val_for_store = None if quality == "bad" else value
            state, threshold, direction = classify_value(p, val_for_store) if quality != "bad" else ("normal", None, None)
            sample_rows.append({
                "parameter_id": pid, "source_ts": ts, "house_id": house.id, "value": val_for_store, "quality": quality,
                "state": state, "source": s.get("source") or "api", "received_at": now, "seq": seq,
            })
            transition_queue.append({"p": p, "house": house, "tc": tc, "value": val_for_store, "quality": quality, "state": state, "threshold": threshold, "direction": direction, "ts": ts})
            accepted += 1
        # Update the current row from the last accepted sample in this batch. Transitions are applied later
        # against the previous state, so the new state is stored after the transition pass to keep the old value.
        if items and len(transition_queue) > start_len:
            last_idx, last_s = items[-1]
            last = transition_queue[-1]
            tc.quality = last["quality"]
            tc.source = last_s.get("source") or "api"
            tc.source_ts = normalize_dt(last_s["source_ts"])
            tc.received_at = now
            if last["quality"] == "bad" and len(transition_queue) - start_len > 1:
                # A bad value does not replace the last good measurement in current telemetry
                prev_good = next((q for q in reversed(transition_queue[start_len:-1]) if q["quality"] != "bad"), None)
                if prev_good is not None:
                    tc.value = prev_good["value"]
            pending_current[pid] = (tc, last)
            touched_houses.add(house.id)

    for q in transition_queue:
        await _apply_transition(db, active_by_pid=active_by_pid, **q)

    # Store the final value and state on the current row after all transitions have been evaluated
    for pid, (tc, last) in pending_current.items():
        if last["quality"] != "bad":
            tc.value = last["value"]
            tc.state = last["state"]
        # For a bad-quality tail the value stays at the last good measurement

    if sample_rows:
        await _insert_samples(db, sample_rows)

    # One telemetry.updated event per house and batch, written to the outbox in the same transaction.
    by_house: dict[uuid.UUID, list[dict]] = {}
    for pid, (tc, _last) in pending_current.items():
        p, house = params_by_id[pid]
        by_house.setdefault(house.id, []).append({
            "parameter_code": p.code,
            "name": p.name,
            "unit": p.unit,
            "value": tc.value,
            "state": tc.state,
            "quality": tc.quality,
            "source": tc.source,
            "source_ts": normalize_dt(tc.source_ts).isoformat().replace("+00:00", "Z") if tc.source_ts is not None else None,
            "stale": is_stale(tc.source_ts, now),
        })

    for hid in touched_houses:
        status = await recompute_house_status(db, hid, now=now)
        enqueue_event(db, "telemetry.updated", hid, {"status": status, "parameters": sorted(by_house.get(hid, []), key=lambda x: x["parameter_code"])}, now)
    await db.commit()
    return {"accepted": accepted, "rejected": rejected, "errors": errors, "house_ids": sorted(str(h) for h in touched_houses)}


async def _insert_samples(db: AsyncSession, rows: list[dict]) -> None:
    try:
        dialect = db.get_bind().dialect.name
    except Exception:
        dialect = None
    if dialect == "postgresql":
        await ensure_partition(db, min(r["source_ts"] for r in rows))
        stmt = text(
            "INSERT INTO telemetry_samples (parameter_id, source_ts, house_id, value, quality, state, source, received_at, seq) "
            "VALUES (:parameter_id, :source_ts, :house_id, :value, :quality, :state, :source, :received_at, :seq) "
            "ON CONFLICT (parameter_id, source_ts, seq) DO NOTHING"
        )
        await db.execute(stmt, rows)
    else:
        for r in rows:
            db.add(TelemetrySample(**r))
        await db.flush()


_PARTITION_CACHE: set[str] = set()


async def ensure_partition(db: AsyncSession, ts: datetime) -> str:
    """Create a monthly partition for telemetry_samples if absent. Returns the partition name.

    PostgreSQL cannot create a partition inside the batch transaction when the ingest later rolls back
    (and cannot run concurrently with another transaction that touches the parent), so the DDL runs on a
    short-lived autocommit connection when the engine URL is available. Otherwise it runs in the session.
    """
    ts = normalize_dt(ts)
    month_start = ts.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    next_month = (month_start + timedelta(days=32)).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    name = f"telemetry_samples_{month_start.strftime('%Y_%m')}"
    ddl = f"CREATE TABLE IF NOT EXISTS {name} PARTITION OF telemetry_samples FOR VALUES FROM ('{month_start.isoformat()}') TO ('{next_month.isoformat()}')"
    from app.db.session import get_engine
    bind_name = None
    try:
        from sqlalchemy import inspect as _sa_inspect
        bind_name = db.get_bind().dialect.name
    except Exception:
        bind_name = None
    engine = None
    if bind_name == "postgresql":
        engine = get_engine()
    if engine is not None and bind_name == "postgresql":
        from sqlalchemy import text as _text
        async with engine.connect() as conn:
            conn = await conn.execution_options(isolation_level="AUTOCOMMIT")
            await conn.execute(_text(ddl))
        _PARTITION_CACHE.add(name)
        return name
    await db.execute(text(ddl))
    return name


async def _apply_transition(db: AsyncSession, *, p: HouseParameter, house: BoilerHouse, tc: TelemetryCurrent, value: float | None, quality: str, state: str, threshold: float | None, direction: str | None, ts: datetime, active_by_pid: dict[uuid.UUID, Alarm]) -> None:
    if quality == "bad" or value is None:
        return
    prev_state = tc.state
    if state == prev_state:
        return
    if (prev_state, state) not in TRANSITIONS:
        return
    now = utcnow()
    active = active_by_pid.get(p.id)
    if active is not None and not active.is_active:
        active = None
    if state in ("warn", "alarm") and STATE_RANK[state] > STATE_RANK[prev_state]:
        msg = alarm_message(p, value, state, threshold, direction)
        if active is None:
            alarm = Alarm(house_id=house.id, parameter_id=p.id, parameter_code=p.code, level=state, value=value, threshold=threshold, message=msg, raised_at=now, is_active=True)
            db.add(alarm)
            try:
                async with db.begin_nested():
                    await db.flush()
            except Exception:
                alarm = (await db.execute(select(Alarm).where(Alarm.parameter_id == p.id, Alarm.is_active.is_(True)))).scalar_one_or_none()
                if alarm is not None:
                    active_by_pid[p.id] = alarm
            if alarm is not None and alarm.snapshot_id is None and alarm.snapshot_error is None:
                await capture_snapshot_safe(db, alarm, house)
            if alarm is not None:
                from app.services.alarm_repeats import schedule_initial_repeat

                schedule_initial_repeat(alarm, now=now)
            db.add(OperationalEvent(house_id=house.id, parameter_id=p.id, kind="alarm" if state == "alarm" else "warn", severity=state, title=f"{p.name}: {state}", message=msg, created_at=now))
            if alarm is not None:
                await record_energy_at_alarm(db, house, parameter=p)
            enqueue_event(db, "alarm.raised", house.id, {"alarm_id": str(alarm.id) if alarm else None, "parameter_code": p.code, "level": state, "value": value, "threshold": threshold, "message": msg}, now)
            enqueue_event(db, "event.created", house.id, {"kind": state, "parameter_code": p.code, "message": msg}, now)
            enqueue_event(db, "notification.requested", house.id, {"event_type": "alarm" if state == "alarm" else "warn", "house_id": str(house.id), "house_full": house.short_name or house.name, "title": f"{p.name}: {state}", "message": msg, "alarm_id": str(alarm.id) if alarm is not None else None}, now)
            if alarm is not None:
                active_by_pid[p.id] = alarm
        else:
            active.level = state
            active.value = value
            active.threshold = threshold
            active.message = msg
            from app.services.alarm_repeats import schedule_initial_repeat

            if active.repeat_stop_reason == "downgraded":
                # The alarm has escalated to "alarm" again: resume repeat reminders until acknowledged.
                active.repeat_stopped_at = None
                active.repeat_stop_reason = None
                active.next_repeat_at = None
            schedule_initial_repeat(active, now=now)
            if active.acked_at is None:
                from app.services.call_tracking import reset_alarm_call

                await reset_alarm_call(db, active.id, now=now)
            db.add(OperationalEvent(house_id=house.id, parameter_id=p.id, kind="alarm", severity="alarm", title=f"{p.name}: alarm", message=msg, created_at=now))
            enqueue_event(db, "alarm.raised", house.id, {"alarm_id": str(active.id), "parameter_code": p.code, "level": state, "value": value, "threshold": threshold, "message": msg, "escalated": True}, now)
            enqueue_event(db, "notification.requested", house.id, {"event_type": "alarm", "house_id": str(house.id), "house_full": house.short_name or house.name, "title": f"{p.name}: alarm", "message": msg, "alarm_id": str(active.id) if active is not None else None}, now)
    elif state == "normal":
        if active is not None:
            active.is_active = False
            active.recovered_at = now
            active.recovery_cause = "recovered"
            from app.services.alarm_repeats import stop_alarm_notifications

            await stop_alarm_notifications(db, active, reason="recovered", now=now)
            msg = f"{p.name} {_fmt(value)} {p.unit} — параметр вернулся в норму".strip()
            db.add(OperationalEvent(house_id=house.id, parameter_id=p.id, kind="ok", severity="ok", title=f"{p.name}: норма", message=msg, created_at=now))
            enqueue_event(db, "alarm.cleared", house.id, {"alarm_id": str(active.id), "parameter_code": p.code, "value": value, "message": msg}, now)
            enqueue_event(db, "event.created", house.id, {"kind": "ok", "parameter_code": p.code, "message": msg}, now)
            active_by_pid.pop(p.id, None)
    else:
        # alarm -> warn: the active record stays open with its acknowledgment data
        if active is not None:
            msg = alarm_message(p, value, "warn", threshold, direction)
            active.level = "warn"
            active.value = value
            active.threshold = threshold
            active.message = msg
            from app.services.alarm_repeats import stop_alarm_notifications

            await stop_alarm_notifications(db, active, reason="downgraded", now=now)
            db.add(OperationalEvent(house_id=house.id, parameter_id=p.id, kind="warn", severity="warn", title=f"{p.name}: warn", message=msg, created_at=now))
            enqueue_event(db, "event.created", house.id, {"kind": "warn", "parameter_code": p.code, "message": msg}, now)


async def record_energy_at_alarm(db: AsyncSession, house: BoilerHouse, *, parameter: HouseParameter | None = None) -> None:
    """Store an energy snapshot with the alarm time, so the report has the energy context of the event."""
    try:
        async with db.begin_nested():
            from app.services.energy import record_house_energy_reading
            await record_house_energy_reading(db, house, source="calculated")
    except Exception:
        pass


async def capture_snapshot_safe(db: AsyncSession, alarm: Alarm, house: BoilerHouse) -> None:
    """Capture a camera snapshot for an alarm. A failure must not lose the alarm record."""
    s = get_settings()
    if not s.ALARM_SNAPSHOT_ENABLED:
        return
    try:
        async with db.begin_nested():
            from app.integrations.cameras.capture import capture_alarm_snapshot
            snap = await capture_alarm_snapshot(db, house_id=house.id, caption=alarm.message)
            if snap is not None:
                alarm.snapshot_id = snap.id
            else:
                alarm.snapshot_error = "no_camera_available"
            await db.flush()
    except Exception as exc:
        alarm.snapshot_id = None
        alarm.snapshot_error = f"snapshot_failed: {type(exc).__name__}"


async def recompute_house_status(db: AsyncSession, house_id: uuid.UUID, now: datetime | None = None) -> str | None:
    # Autoflush pending state changes first, so the status reflects the current batch.
    # Then read the current persistent status without a lazy refresh of a possibly expired instance.
    await db.flush()
    house = (await db.execute(select(BoilerHouse).where(BoilerHouse.id == house_id).execution_options(populate_existing=True))).scalar_one_or_none()
    if house is None:
        return None
    old = house.status
    rows = (await db.execute(select(TelemetryCurrent.state, TelemetryCurrent.source_ts).where(TelemetryCurrent.house_id == house_id))).all()
    new_status = house_status_from_rows([(r[0], r[1]) for r in rows], now)
    latest = max((normalize_dt(r[1]) for r in rows if r[1] is not None), default=None)
    if latest is not None:
        house.last_seen_at = latest
    house.status = new_status
    if new_status != old:
        from app.models.integrations import OutboxEvent

        db.add(OperationalEvent(house_id=house_id, kind="status", severity="info", title="Статус объекта", message=f"Статус объекта изменён: {old} → {new_status}", created_at=utcnow()))
        db.add(OutboxEvent(event_type="house.status_changed", house_id=house_id, payload={"status": new_status, "previous": old}, occurred_at=utcnow()))
    return new_status


async def refresh_stale_statuses(db: AsyncSession, now: datetime | None = None) -> list[uuid.UUID]:
    """Mark online boiler houses with stale data as offline. Returns the changed house identifiers."""
    changed: list[uuid.UUID] = []
    ids = (await db.execute(select(BoilerHouse.id).where(BoilerHouse.is_deleted.is_(False), BoilerHouse.status != "offline"))).scalars().all()
    for hid in ids:
        before = (await db.get(BoilerHouse, hid)).status
        after = await recompute_house_status(db, hid, now=now)
        if after != before:
            changed.append(hid)
    await db.commit()
    return changed


async def ack_alarm(alarm: Alarm, *, by_id: uuid.UUID, by_name: str, now: datetime | None = None) -> bool:
    """Acknowledge an alarm without clearing it. Return True if this call changed the record."""
    if alarm.acked_at is not None:
        return False
    alarm.acked_at = now or utcnow()
    alarm.acked_by = by_id
    alarm.acked_by_name = by_name
    return True


# ---------------- Aggregates and retention ----------------

def floor_bucket(ts: datetime, interval_seconds: int) -> datetime:
    ts = normalize_dt(ts)
    epoch = int(ts.timestamp())
    return datetime.fromtimestamp(epoch - epoch % interval_seconds, tz=timezone.utc)


async def build_aggregates(db: AsyncSession, *, now: datetime | None = None, interval_seconds: int | None = None, house_ids: list[uuid.UUID] | None = None) -> int:
    """Aggregate raw samples in closed interval buckets. Return the number of new aggregate rows."""
    s = get_settings()
    interval = interval_seconds or s.AGGREGATE_INTERVAL_MINUTES * 60
    now = normalize_dt(now or utcnow())
    created = 0
    q = select(HouseParameter.id, HouseParameter.house_id, func.max(TelemetryCurrent.source_ts)).join(TelemetryCurrent, TelemetryCurrent.parameter_id == HouseParameter.id).group_by(HouseParameter.id, HouseParameter.house_id)
    if house_ids:
        q = q.where(HouseParameter.house_id.in_(house_ids))
    for pid, hid, latest in (await db.execute(q)).all():
        if latest is None:
            continue
        latest = normalize_dt(latest)
        last_bucket = (await db.execute(select(func.max(TelemetryAggregate.bucket_start)).where(TelemetryAggregate.parameter_id == pid))).scalar_one_or_none()
        if last_bucket is not None:
            bucket = normalize_dt(last_bucket) + timedelta(seconds=interval)
        else:
            first_ts = (await db.execute(select(func.min(TelemetrySample.source_ts)).where(TelemetrySample.parameter_id == pid))).scalar_one_or_none()
            if first_ts is None:
                continue
            bucket = floor_bucket(first_ts, interval)
        while bucket + timedelta(seconds=interval) <= now and bucket <= latest:
            b_end = bucket + timedelta(seconds=interval)
            agg = (await db.execute(
                select(func.min(TelemetrySample.value), func.max(TelemetrySample.value), func.avg(TelemetrySample.value), func.count(TelemetrySample.value))
                .where(TelemetrySample.parameter_id == pid, TelemetrySample.source_ts >= bucket, TelemetrySample.source_ts < b_end, TelemetrySample.quality != "bad")
            )).one()
            cnt = int(agg[3] or 0)
            if cnt > 0:
                last_val = (await db.execute(
                    select(TelemetrySample.value).where(TelemetrySample.parameter_id == pid, TelemetrySample.source_ts >= bucket, TelemetrySample.source_ts < b_end, TelemetrySample.quality != "bad").order_by(TelemetrySample.source_ts.desc(), TelemetrySample.seq.desc()).limit(1)
                )).scalar_one_or_none()
                db.add(TelemetryAggregate(parameter_id=pid, bucket_start=bucket, house_id=hid, interval_seconds=interval, min_value=agg[0], max_value=agg[1], avg_value=float(agg[2]) if agg[2] is not None else None, last_value=last_val, sample_count=cnt))
                created += 1
            bucket = b_end
    await db.commit()
    return created


async def apply_retention(db: AsyncSession, *, now: datetime | None = None) -> dict:
    s = get_settings()
    now = normalize_dt(now or utcnow())
    raw_cut = now - timedelta(days=s.TELEMETRY_ARCHIVE_DAYS)
    agg_cut = now - timedelta(days=s.AGGREGATE_RETENTION_DAYS)
    raw = await db.execute(text("DELETE FROM telemetry_samples WHERE source_ts < :cut"), {"cut": raw_cut})
    agg = await db.execute(text("DELETE FROM telemetry_aggregates WHERE bucket_start < :cut"), {"cut": agg_cut})
    energy_cut = now - timedelta(days=max(s.AGGREGATE_RETENTION_DAYS, s.TELEMETRY_ARCHIVE_DAYS))
    nrg = await db.execute(text("DELETE FROM energy_aggregates WHERE bucket_start < :cut"), {"cut": energy_cut})
    await db.commit()
    return {"samples_deleted": raw.rowcount or 0, "aggregates_deleted": agg.rowcount or 0, "energy_deleted": nrg.rowcount or 0}
