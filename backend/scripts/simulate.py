"""Simulator command: generates telemetry, equipment states and access events for demonstrations without equipment.

Usage: python -m scripts.simulate [--ticks N] [--interval SECONDS] [--scenario code=warn_high] [--house CODE]
"""
import argparse
import asyncio
import random
import secrets
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from app.core.config import get_settings
from app.db.session import dispose_engine, get_sessionmaker
from app.integrations.telemetry.simulator import simulator
from app.models.assets import BoilerHouse
from app.models.skud import AccessController, AccessPoint, Person
from app.services.context import utcnow
from app.services.skud import ingest_access_events
from app.workers.outbox_publisher import run_background_once


async def simulate_skud_tick(db, now: datetime, rng: random.Random) -> int:
    """Generate a few simulated access events: valid entries/exits, a denied event and occasional anomalies."""
    houses = list((await db.execute(select(BoilerHouse).where(BoilerHouse.is_deleted.is_(False)))).scalars().all())
    people = list((await db.execute(select(Person).where(Person.is_active.is_(True)))).scalars().all())
    if not houses or not people:
        return 0
    total = 0
    for h in houses:
        ctrl = (await db.execute(select(AccessController).where(AccessController.house_id == h.id, AccessController.adapter_type == "simulator").limit(1))).scalar_one_or_none()
        if ctrl is None:
            continue
        points = list((await db.execute(select(AccessPoint).where(AccessPoint.house_id == h.id, AccessPoint.is_simulated.is_(True)))).scalars().all())
        if not points:
            continue
        events = []
        for _ in range(rng.randint(0, 2)):
            p = rng.choice(people)
            ap = rng.choice(points)
            r = rng.random()
            if r < 0.80:
                direction, result = rng.choice([("in", "granted"), ("in", "granted"), ("out", "granted")])
            elif r < 0.92:
                direction, result = rng.choice([("in", "denied"), ("out", "denied")])
            else:
                direction, result = "out", "granted"  # may become an anomaly when there is no open visit
            events.append({"external_event_id": "SIM-" + secrets.token_hex(8), "access_point_id": ap.id, "event_ts": now - timedelta(seconds=rng.randint(0, 30)), "direction": direction, "result": result, "method": rng.choice(["card", "button", "qr"]), "person_id": p.id, "simulated": True})
        if events:
            res = await ingest_access_events(db, source_code="simulator", house_id=h.id, controller=ctrl, events=events, now=now)
            total += res["accepted"]
    return total


async def run_simulation(*, ticks: int | None = None, interval: float = 2.0, house_codes: list[str] | None = None, scenarios: dict | None = None, with_skud: bool = True, seed: int = 42) -> dict:
    s = get_settings()
    rng = random.Random(seed)
    maker = get_sessionmaker()
    stats = {"telemetry_ticks": 0, "accepted": 0, "skud_events": 0, "house_ids": []}
    allowed_codes = house_codes if house_codes is not None else s.simulator_house_list
    async with maker() as db:
        houses = list((await db.execute(select(BoilerHouse).where(BoilerHouse.is_deleted.is_(False)))).scalars().all())
        by_code = {h.code: h for h in houses}
        allowed_ids = [str(by_code[c].id) for c in allowed_codes if c in by_code] if allowed_codes else None
    n = 0
    while True:
        if ticks is not None and n >= ticks:
            break
        now = utcnow()
        async with maker() as db:
            if scenarios:
                for (code, param), scen in scenarios.items():
                    h = (await db.execute(select(BoilerHouse).where(BoilerHouse.code == code))).scalar_one_or_none()
                    if h is not None:
                        simulator.inject(h.id, param, scen, now)
            res = await simulator.process_tick(db, now=now, house_ids=allowed_ids)
            stats["accepted"] += res["accepted"]
            stats["telemetry_ticks"] += 1
            stats["house_ids"] = res.get("house_ids", [])
            if with_skud:
                stats["skud_events"] += await simulate_skud_tick(db, now, rng)
            await run_background_once(db)
        n += 1
        if ticks is not None and n >= ticks:
            break
        await asyncio.sleep(interval)
    return stats


def main() -> None:
    ap = argparse.ArgumentParser(description="Симулятор телеметрии, оборудования и событий доступа")
    ap.add_argument("--ticks", type=int, default=None)
    ap.add_argument("--interval", type=float, default=None)
    ap.add_argument("--house", action="append", default=None)
    ap.add_argument("--scenario", action="append", default=None, help="код объекта:параметр=сценарий, например KT-001:gas_pressure=warn_high")
    ap.add_argument("--no-skud", action="store_true")
    args = ap.parse_args()
    scen: dict = {}
    for sc in args.scenario or []:
        # format: HOUSE:param=scenario
        try:
            left, val = sc.split("=", 1)
            code, param = left.split(":", 1)
            scen[(code, param)] = val
        except Exception:
            raise SystemExit(f"Некорректный сценарий: {sc}. Ожидается HOUSE:param=scenario")
    s = get_settings()
    interval = args.interval if args.interval is not None else s.SIMULATOR_INTERVAL_SECONDS

    async def _go():
        try:
            stats = await run_simulation(ticks=args.ticks, interval=interval, house_codes=args.house, scenarios=scen, with_skud=not args.no_skud)
            print("simulate:", stats)
        finally:
            await dispose_engine()
    asyncio.run(_go())


if __name__ == "__main__":
    main()
