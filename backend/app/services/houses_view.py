"""Dashboard query service: boiler-house lists, details, parameters, telemetry series, alarms, events, activity, camera views."""
import uuid
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.alarms import Alarm, OperationalEvent
from app.models.assets import Boiler, BoilerHouse, Turbine
from app.models.cameras import Camera, CameraSnapshot
from app.models.skud import AccessPoint
from app.models.telemetry import HouseParameter, TelemetryAggregate, TelemetryCurrent, TelemetrySample
from app.core.config import get_settings
from app.services.context import normalize_dt, utcnow
from app.services.energy import compute_energy
from app.services.telemetry import house_status_from_rows, is_stale


def _current_house_status(house: BoilerHouse, rows: list[tuple[str, datetime | None]], now: datetime | None = None) -> str:
    """Compute the current status using the configured connection timeout at call time."""
    now = normalize_dt(now or utcnow())
    if not rows:
        return "offline"
    latest = max((normalize_dt(ts) for _, ts in rows if ts is not None), default=None)
    timeout = get_settings().TELEMETRY_CONNECTION_TIMEOUT_SECONDS
    if latest is None or (now - latest).total_seconds() > timeout:
        return "offline"
    return house_status_from_rows(rows, now)


def _iso(dt: datetime | None) -> str | None:
    dt = normalize_dt(dt)
    return dt.isoformat().replace("+00:00", "Z") if dt else None


async def house_counters(db: AsyncSession, house_ids: list[uuid.UUID]) -> dict[uuid.UUID, dict]:
    res: dict[uuid.UUID, dict] = {hid: {"boilers": 0, "parameters": 0, "cameras": 0, "access_points": 0, "active_warn": 0, "active_alarms": 0, "unacked": 0, "has_turbine": False, "boiler_count": 0} for hid in house_ids}
    if not house_ids:
        return res
    for (hid,) in (await db.execute(select(Boiler.house_id).where(Boiler.house_id.in_(house_ids), Boiler.is_active.is_(True)))).all():
        res[hid]["boilers"] += 1
        res[hid]["boiler_count"] += 1
    for (hid,) in (await db.execute(select(Turbine.house_id).where(Turbine.house_id.in_(house_ids)))).all():
        res[hid]["has_turbine"] = True
    for (hid,) in (await db.execute(select(HouseParameter.house_id).where(HouseParameter.house_id.in_(house_ids)))).all():
        res[hid]["parameters"] += 1
    for (hid,) in (await db.execute(select(Camera.house_id).where(Camera.house_id.in_(house_ids)))).all():
        res[hid]["cameras"] += 1
    for (hid,) in (await db.execute(select(AccessPoint.house_id).where(AccessPoint.house_id.in_(house_ids)))).all():
        res[hid]["access_points"] += 1
    for al in (await db.execute(select(Alarm).where(Alarm.house_id.in_(house_ids), Alarm.is_active.is_(True)))).scalars().all():
        if al.level == "alarm":
            res[al.house_id]["active_alarms"] += 1
        elif al.level == "warn":
            res[al.house_id]["active_warn"] += 1
        if al.acked_at is None:
            res[al.house_id]["unacked"] += 1
    return res


async def load_house_bundle(db: AsyncSession, house: BoilerHouse) -> dict:
    boilers = list((await db.execute(select(Boiler).where(Boiler.house_id == house.id).order_by(Boiler.sort_order, Boiler.code))).scalars().all())
    turbine = (await db.execute(select(Turbine).where(Turbine.house_id == house.id).order_by(Turbine.sort_order).limit(1))).scalar_one_or_none()
    params = list((await db.execute(select(HouseParameter).where(HouseParameter.house_id == house.id).order_by(HouseParameter.sort_order, HouseParameter.code))).scalars().all())
    cur = list((await db.execute(select(TelemetryCurrent).where(TelemetryCurrent.house_id == house.id))).scalars().all())
    return {"boilers": boilers, "turbine": turbine, "params": params, "cur": cur}


def house_energy_from_bundle(house: BoilerHouse, bundle: dict) -> dict:
    return compute_energy(house, bundle["boilers"], bundle["turbine"], bundle["params"], bundle["cur"], kwh_by_boiler={}, kwh_total=0.0, source="calculated")


async def house_list_items(db: AsyncSession, houses: list[BoilerHouse], *, now: datetime | None = None) -> list[dict]:
    now = normalize_dt(now or utcnow())
    ids = [h.id for h in houses]
    counters = await house_counters(db, ids)
    out = []
    for h in houses:
        b = await load_house_bundle(db, h)
        e = house_energy_from_bundle(h, b)
        rows = [(c.state, c.source_ts) for c in b["cur"]]
        status = _current_house_status(h, rows, now)
        if status != h.status:
            h.status = status
        cnt = counters[h.id]
        cnt.pop("boiler_count", None)
        out.append({
            "id": h.id, "code": h.code, "name": h.name, "short_name": h.short_name, "address": h.address,
            "latitude": h.latitude, "longitude": h.longitude, "map_x": h.map_x, "map_y": h.map_y, "timezone": h.timezone,
            "status": status, "state": h.state, "last_seen_at": h.last_seen_at, "version": h.version,
            "counters": cnt, "electric_power_kw": e["electric_power_kw"], "power_source": e["power_source"],
            "power_mode": e["power_mode"], "kwh_shift": e["electric_kwh_shift"],
            "gas_metered": e.get("gas_metered", False), "gas_flow_m3h": e.get("gas_flow_m3h", 0.0),
            "gas_flow_m3_min": e.get("gas_flow_m3_min", 0.0), "gas_flow_m3_day": e.get("gas_flow_m3_day", 0.0),
            "gas_m3_day_estimated": e.get("gas_m3_day_estimated", 0.0),
            "gas_m3h": e.get("gas_m3h", 0.0),
            "turbine": ({"name": b["turbine"].name, "rated_power_kw": b["turbine"].rated_power_kw, "state": b["turbine"].state, "code": b["turbine"].code} if b["turbine"] else None),
        })
    return out


async def house_detail(db: AsyncSession, house: BoilerHouse, *, now: datetime | None = None, history_points: int = 800) -> dict:
    now = normalize_dt(now or utcnow())
    b = await load_house_bundle(db, house)
    e = compute_energy(house, b["boilers"], b["turbine"], b["params"], b["cur"], source="calculated")
    cur_by_pid = {c.parameter_id: c for c in b["cur"]}
    boiler_by_id = {x.id: x for x in b["boilers"]}
    # Latest 6 hours of history from the archive (falls back to the current value when the archive is empty)
    since = now - timedelta(hours=6)
    samples = (await db.execute(select(TelemetrySample).where(TelemetrySample.house_id == house.id, TelemetrySample.source_ts >= since).order_by(TelemetrySample.source_ts.desc()).limit(history_points))).scalars().all()
    hist: dict[uuid.UUID, list[dict]] = {}
    for s in samples:
        hist.setdefault(s.parameter_id, []).append({"ts": _iso(s.source_ts), "v": s.value})
    params_out = []
    for p in b["params"]:
        c = cur_by_pid.get(p.id)
        stale = is_stale(c.source_ts if c else None, now)
        h_list = list(reversed(hist.get(p.id, [])))
        if not h_list and c is not None:
            h_list = [{"ts": _iso(c.source_ts), "v": c.value}]
        params_out.append({
            "id": p.id, "code": p.code, "name": p.name, "unit": p.unit, "decimals": p.decimals,
            "value": (c.value if c and c.quality != "bad" else None), "quality": c.quality if c else None, "stale": stale,
            "state": c.state if c else "normal", "state_since": house.last_seen_at,
            "source": c.source if c else None, "source_ts": c.source_ts if c else None, "received_at": c.received_at if c else None,
            "base_value": p.base_value, "min": p.min_value, "max": p.max_value, "warn_low": p.warn_low, "warn_high": p.warn_high,
            "alarm_low": p.alarm_low, "alarm_high": p.alarm_high, "boiler_id": p.boiler_id,
            "boiler_code": boiler_by_id[p.boiler_id].code if p.boiler_id in boiler_by_id else None,
            "source_tag": p.source_tag, "sort_order": p.sort_order, "history": h_list,
        })
    cams = list((await db.execute(select(Camera).where(Camera.house_id == house.id).order_by(Camera.sort_order, Camera.code))).scalars().all())
    aps = list((await db.execute(select(AccessPoint).where(AccessPoint.house_id == house.id).order_by(AccessPoint.sort_order, AccessPoint.code))).scalars().all())
    rows = [(c.state, c.source_ts) for c in b["cur"]]
    status = house_status_from_rows(rows, now)
    cnt = (await house_counters(db, [house.id]))[house.id]
    cnt.pop("boiler_count", None)
    return {
        "id": house.id, "code": house.code, "name": house.name, "short_name": house.short_name, "address": house.address,
        "latitude": house.latitude, "longitude": house.longitude, "map_x": house.map_x, "map_y": house.map_y, "timezone": house.timezone,
        "status": status, "state": house.state, "last_seen_at": house.last_seen_at, "version": house.version, "description": house.description,
        "counters": cnt, "electric_power_kw": e["electric_power_kw"], "power_source": e["power_source"], "power_mode": e["power_mode"], "kwh_shift": e["electric_kwh_shift"],
        "gas_metered": e.get("gas_metered", False), "gas_flow_m3h": e.get("gas_flow_m3h", 0.0),
        "gas_flow_m3_min": e.get("gas_flow_m3_min", 0.0), "gas_flow_m3_day": e.get("gas_flow_m3_day", 0.0),
        "gas_m3_day_estimated": e.get("gas_m3_day_estimated", 0.0),
        "turbine": b["turbine"], "boilers": b["boilers"], "parameters": params_out,
        "cameras": [{"id": c.id, "house_id": c.house_id, "code": c.code, "name": c.name, "location": c.location, "protocol": c.protocol, "state": c.state, "last_seen_at": c.last_seen_at, "sort_order": c.sort_order, "simulated": c.is_simulated, "last_check_error": c.last_check_error} for c in cams],
        "access_points": [{"id": a.id, "house_id": a.house_id, "controller_id": a.controller_id, "code": a.code, "name": a.name, "kind": a.kind, "location": a.location, "remote_open_enabled": a.remote_open_enabled, "default_open_seconds": a.default_open_seconds, "connection_state": a.connection_state, "lock_state": a.lock_state, "door_state": a.door_state, "lock_until": a.lock_until, "simulated": a.is_simulated} for a in aps],
    }


async def telemetry_series(db: AsyncSession, house_id: uuid.UUID, *, parameter_code: str | None, parameter_id: uuid.UUID | None, from_ts: datetime, to_ts: datetime, interval_seconds: int | None) -> list[dict]:
    stmt = select(HouseParameter).where(HouseParameter.house_id == house_id)
    if parameter_code:
        stmt = stmt.where(HouseParameter.code == parameter_code)
    if parameter_id:
        stmt = stmt.where(HouseParameter.id == parameter_id)
    params = list((await db.execute(stmt.order_by(HouseParameter.sort_order))).scalars().all())
    out = []
    for p in params:
        points: list[dict] = []
        if interval_seconds and interval_seconds > 60:
            rows = list((await db.execute(select(TelemetryAggregate).where(TelemetryAggregate.parameter_id == p.id, TelemetryAggregate.bucket_start >= from_ts, TelemetryAggregate.bucket_start < to_ts).order_by(TelemetryAggregate.bucket_start))).scalars().all())
            for r in rows:
                points.append({"ts": _iso(r.bucket_start), "value": r.last_value, "min": r.min_value, "max": r.max_value, "avg": r.avg_value, "count": r.sample_count})
            used_interval = interval_seconds
        else:
            rows = list((await db.execute(select(TelemetrySample).where(TelemetrySample.parameter_id == p.id, TelemetrySample.source_ts >= from_ts, TelemetrySample.source_ts < to_ts).order_by(TelemetrySample.source_ts).limit(20000))).scalars().all())
            for r in rows:
                points.append({"ts": _iso(r.source_ts), "value": r.value, "quality": r.quality, "state": r.state, "source": r.source})
            if not rows:
                c = (await db.execute(select(TelemetryCurrent).where(TelemetryCurrent.parameter_id == p.id).limit(1))).scalar_one_or_none()
                if c is not None and c.value is not None:
                    points.append({"ts": _iso(c.source_ts), "value": c.value, "quality": c.quality, "state": c.state, "source": c.source})
            used_interval = 0
        out.append({"parameter_id": p.id, "code": p.code, "name": p.name, "unit": p.unit, "interval_seconds": used_interval, "from_ts": from_ts, "to_ts": to_ts, "points": points})
    return out


async def camera_playback(cam: Camera) -> dict:
    from app.core.config import get_settings
    from app.integrations.cameras.gateway import adapter_for_camera
    from app.integrations.cameras.capture import camera_connection
    s = get_settings()
    adapter = adapter_for_camera(cam)
    conn = camera_connection(cam)
    conn.setdefault("code", cam.code)
    conn.setdefault("name", cam.name)
    token = _sign_playback_token(str(cam.id), s.CAMERA_PLAYBACK_TOKEN_TTL_SECONDS)
    try:
        info = await adapter.playback(conn, ttl_seconds=s.CAMERA_PLAYBACK_TOKEN_TTL_SECONDS, token=token, camera_id=str(cam.id))
        url, protocol, simulated = info.url, info.protocol, info.simulated
    except Exception as exc:
        return {"camera_id": cam.id, "token": "", "url": "", "protocol": "webauth", "expires_in": 0, "simulated": False, "error": str(exc)[:200]}
    # Never return the raw RTSP URL or credentials of the camera, even if an adapter misbehaves.
    if url.lower().startswith("rtsp://"):
        return {"camera_id": cam.id, "token": "", "url": "", "protocol": "webauth", "expires_in": 0, "simulated": False, "error": "Воспроизведение RTSP напрямую недоступно: укажите видеошлюз"}
    return {"camera_id": cam.id, "token": token, "url": url, "protocol": protocol, "expires_in": s.CAMERA_PLAYBACK_TOKEN_TTL_SECONDS, "simulated": simulated}


def _sign_playback_token(camera_id: str, ttl: int) -> str:
    import jwt
    from datetime import timezone
    from app.core.config import get_settings
    s = get_settings()
    now = datetime.now(timezone.utc)
    return jwt.encode({"sub": camera_id, "exp": now + timedelta(seconds=ttl), "iat": now, "aud": "camera-playback", "jti": uuid.uuid4().hex}, s.JWT_SECRET, algorithm=s.JWT_ALGORITHM)


def verify_playback_token(token: str) -> str | None:
    """Return the camera id bound to a valid, unexpired playback token (aud=camera-playback), else None."""
    import jwt
    from app.core.config import get_settings
    s = get_settings()
    try:
        claims = jwt.decode(token, s.JWT_SECRET, algorithms=[s.JWT_ALGORITHM], audience="camera-playback")
        sub = claims.get("sub")
        return str(sub) if sub else None
    except Exception:
        return None


async def get_alarms(db: AsyncSession, house_ids: list[uuid.UUID], *, house_id: uuid.UUID | None = None, level: str | None = None, state: str | None = None, date_from: datetime | None = None, date_to: datetime | None = None, page: int = 1, page_size: int = 100) -> tuple[list[dict], int]:
    stmt = select(Alarm)
    if house_id:
        stmt = stmt.where(Alarm.house_id == house_id)
    else:
        stmt = stmt.where(Alarm.house_id.in_(house_ids))
    if level:
        stmt = stmt.where(Alarm.level == level)
    if state == "active":
        stmt = stmt.where(Alarm.is_active.is_(True))
    elif state == "cleared":
        stmt = stmt.where(Alarm.is_active.is_(False))
    elif state == "unacked":
        stmt = stmt.where(Alarm.acked_at.is_(None))
    elif state == "acked":
        stmt = stmt.where(Alarm.acked_at.is_not(None))
    if date_from:
        stmt = stmt.where(Alarm.raised_at >= date_from)
    if date_to:
        stmt = stmt.where(Alarm.raised_at < date_to)
    total = int((await db.execute(select(func.count()).select_from(stmt.subquery()))).scalar_one())
    rows = list((await db.execute(stmt.order_by(Alarm.raised_at.desc()).offset((page - 1) * page_size).limit(page_size))).scalars().all())
    return [{"id": a.id, "house_id": a.house_id, "parameter_id": a.parameter_id, "parameter_code": a.parameter_code, "level": a.level, "value": a.value, "threshold": a.threshold, "message": a.message, "raised_at": a.raised_at, "acked_at": a.acked_at, "acked_by": a.acked_by, "acked_by_name": a.acked_by_name, "recovered_at": a.recovered_at, "recovery_cause": a.recovery_cause, "is_active": a.is_active, "has_snapshot": bool(a.snapshot_id), "snapshot_error": a.snapshot_error, "repeat_count": int(a.repeat_count or 0), "next_repeat_at": a.next_repeat_at, "last_repeat_at": a.last_repeat_at, "repeat_stopped_at": a.repeat_stopped_at, "repeat_stop_reason": a.repeat_stop_reason} for a in rows], total
