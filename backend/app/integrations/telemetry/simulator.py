"""Telemetry simulator for demonstrations without equipment."""
import math
import random
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models.assets import BoilerHouse
from app.models.telemetry import HouseParameter, TelemetryCurrent
from app.services.context import normalize_dt, utcnow

SCENARIOS = ("normal", "warn_high", "alarm_high", "warn_low", "alarm_low", "recover")
# Active threshold-violation scenarios are short-lived and then recover.
SCENARIO_DURATION_SECONDS = 20


class Simulator:
    def __init__(self, seed: int | None = None):
        self._rng = random.Random(seed)
        self.tick = 0
        self._scenario: dict[tuple[str, str], tuple[str, datetime]] = {}
        self._tick_done_at: datetime | None = None

    def scenario_value(self, p: HouseParameter, scenario: str) -> float:
        if scenario == "warn_high" and p.warn_high is not None:
            hi = p.alarm_high if p.alarm_high is not None else p.max_value
            top = min(hi, p.max_value) if p.max_value is not None else p.warn_high + 1
            return (p.warn_high + top) / 2 if top > p.warn_high else p.warn_high + 0.5
        if scenario == "alarm_high" and p.alarm_high is not None:
            if p.max_value is not None and p.max_value > p.alarm_high:
                return (p.alarm_high + p.max_value) / 2
            return p.alarm_high + 0.05 * max(abs(p.alarm_high), 1.0)
        if scenario == "warn_low" and p.warn_low is not None:
            lo = p.alarm_low if p.alarm_low is not None else p.min_value
            bot = max(lo, p.min_value) if (lo is not None and p.min_value is not None) else (lo if lo is not None else (p.min_value if p.min_value is not None else p.warn_low - 1))
            return (p.warn_low + bot) / 2 if bot < p.warn_low else p.warn_low - 0.5
        if scenario == "alarm_low" and p.alarm_low is not None:
            if p.min_value is not None and p.min_value < p.alarm_low:
                return (p.alarm_low + p.min_value) / 2
            return p.alarm_low - 0.05 * max(abs(p.alarm_low), 1.0)
        return p.base_value

    def value_for(self, p: HouseParameter, now: datetime) -> tuple[float, str]:
        """Return (value, scenario). Active parameters alternate between normal drift and short scenarios."""
        key = (str(p.house_id), p.code)
        entry = self._scenario.get(key)
        now = normalize_dt(now)
        if entry is not None:
            scen, until = entry
            if now < until and scen != "recover":
                if scen == "recover":
                    return p.base_value, "normal"
                return self.scenario_value(p, scen), scen
            self._scenario.pop(key, None)
        base = p.base_value
        amp = max(0.004, abs(base) * 0.006)
        phase = (self.tick + (sum(ord(c) for c in p.code) % 17)) / 9.0
        value = base + math.sin(phase) * amp + self._rng.uniform(-amp, amp) * 0.4
        if p.min_value is not None and value < p.min_value:
            value = p.min_value
        if p.max_value is not None and value > p.max_value:
            value = p.max_value
        return round(value, 4), "normal"

    def inject(self, house_id: str, code: str, scenario: str, now: datetime, duration: int = SCENARIO_DURATION_SECONDS) -> None:
        self._scenario[(str(house_id), code)] = (scenario, normalize_dt(now) + timedelta(seconds=duration))

    def clear(self, house_id: str, code: str) -> None:
        """Drop a pinned scenario value (the parameter returns to the normal base drift)."""
        self._scenario.pop((str(house_id), code), None)

    async def generate_batch(self, db: AsyncSession, *, now: datetime | None = None, house_ids: list[str] | None = None, scenarios: dict | None = None) -> list[dict]:
        now = normalize_dt(now or utcnow())
        q = select(HouseParameter, TelemetryCurrent).join(TelemetryCurrent, TelemetryCurrent.parameter_id == HouseParameter.id).where(HouseParameter.simulator_mode == "simulated")
        rows = (await db.execute(q)).all()
        s = get_settings()
        allowed = set(house_ids or s.simulator_house_list)
        samples = []
        for p, tc in rows:
            if allowed and str(p.house_id) not in allowed:
                continue
            if scenarios and p.code in scenarios:
                self.inject(p.house_id, p.code, scenarios[p.code], now)
            value, _ = self.value_for(p, now)
            samples.append({"source_tag": p.source_tag, "value": value, "quality": "good", "source_ts": now, "source": "simulator"})
        self.tick += 1
        return samples

    async def process_tick(self, db: AsyncSession, *, now: datetime | None = None, house_ids: list[str] | None = None) -> dict:
        from app.services.telemetry import ingest_samples
        now = normalize_dt(now or utcnow())
        samples = await self.generate_batch(db, now=now, house_ids=house_ids)
        # Simulator output is bound to every simulated house it generated data for
        tags = {s["source_tag"] for s in samples}
        bound: set = set()
        if tags:
            r = (await db.execute(select(HouseParameter.house_id).where(HouseParameter.source_tag.in_(tags)))).scalars().all()
            bound = set(r)
        res = await ingest_samples(db, samples=samples, source_code="simulator", bound_house_ids=bound, now=now)
        res["tick"] = self.tick
        res["house_ids"] = sorted({str(h) for h in bound})
        return res

    async def run_forever(self, sessionmaker, stop_event=None, interval: float | None = None, ticks: int | None = None, now_fn=None) -> int:
        """Run simulator ticks. Used by the worker and by tests (ticks limits the run)."""
        s = get_settings()
        interval = interval if interval is not None else s.SIMULATOR_INTERVAL_SECONDS
        import asyncio
        count = 0
        while True:
            if stop_event is not None and stop_event.is_set():
                break
            if ticks is not None and count >= ticks:
                break
            async with sessionmaker() as db:
                try:
                    await self.process_tick(db, now=now_fn() if now_fn else None)
                    await db.commit()
                except Exception:
                    await db.rollback()
                    raise
            count += 1
            if ticks is not None and count >= ticks:
                break
            await asyncio.sleep(interval)
        return count


simulator = Simulator()
