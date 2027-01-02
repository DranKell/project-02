"""Create demonstration data. Refuses to run when DEMO_MODE is not true.

Creates 12 demonstration boiler houses, 8 parameters, 2 or 3 boilers, 4 cameras and 4 access points per house,
users for each dashboard role and assigns boiler houses to the demonstration users.
"""
import asyncio
import os
import secrets
import sys

from sqlalchemy import func, select

from app.core import security as sec
from app.core.config import get_settings
from app.db.session import dispose_engine, get_sessionmaker
from app.models.accounts import User, UserHouseAccess
from app.models.assets import Boiler, BoilerHouse, Turbine
from app.models.cameras import Camera
from app.models.skud import AccessController, AccessPoint
from app.models.telemetry import HouseParameter, TelemetryCurrent
from app.services.notifications import ensure_default_rules

DEMO_HOUSES = [
    {"code": "KT-001", "num": "01", "short_name": "Северная", "name": "Котельная №1 «Северная»", "address": "промзона Северная, 12", "lat": 56.905, "lon": 60.412, "map_x": 210, "map_y": 210, "boilers": 2, "turbine": ("GTU-200", "ГТУ-200", 200)},
    {"code": "KT-002", "num": "02", "short_name": "Центральная", "name": "Котельная №2 «Центральная»", "address": "ул. Заводская, 3", "lat": 56.842, "lon": 60.598, "map_x": 380, "map_y": 370, "boilers": 3, "turbine": None},
    {"code": "KT-003", "num": "03", "short_name": "Южная", "name": "Котельная №3 «Южная»", "address": "мкр. Южный, 27", "lat": 56.760, "lon": 60.660, "map_x": 760, "map_y": 560, "boilers": 2, "turbine": None},
    {"code": "KT-004", "num": "04", "short_name": "Восточная", "name": "Котельная №4 «Восточная»", "address": "ул. Энергетиков, 8", "lat": 56.870, "lon": 60.780, "map_x": 830, "map_y": 290, "boilers": 2, "turbine": None},
    {"code": "KT-005", "num": "05", "short_name": "Школьная", "name": "Котельная №5 «Школьная»", "address": "ул. Школьная, 14", "lat": 56.900, "lon": 60.640, "map_x": 640, "map_y": 240, "boilers": 2, "turbine": None},
    {"code": "KT-006", "num": "06", "short_name": "Вокзальная", "name": "Котельная №6 «Вокзальная»", "address": "Привокзальная пл., 2", "lat": 56.840, "lon": 60.680, "map_x": 700, "map_y": 370, "boilers": 3, "turbine": ("GTU-800", "ГТУ-800", 800)},
    {"code": "KT-007", "num": "07", "short_name": "Больничная", "name": "Котельная №7 «Больничный городок»", "address": "ул. Медиков, 5", "lat": 56.822, "lon": 60.580, "map_x": 520, "map_y": 400, "boilers": 3, "turbine": None},
    {"code": "KT-008", "num": "08", "short_name": "Заречная", "name": "Котельная №8 «Заречная»", "address": "ул. Заречная, 41", "lat": 56.895, "lon": 60.540, "map_x": 390, "map_y": 250, "boilers": 2, "turbine": None},
    {"code": "KT-009", "num": "09", "short_name": "Строителей", "name": "Котельная №9 «Строителей»", "address": "пр-т Строителей, 19", "lat": 56.770, "lon": 60.500, "map_x": 290, "map_y": 560, "boilers": 2, "turbine": None},
    {"code": "KT-010", "num": "10", "short_name": "Текстильная", "name": "Котельная №10 «Текстильщиков»", "address": "ул. Фабричная, 7", "lat": 56.770, "lon": 60.640, "map_x": 520, "map_y": 590, "boilers": 2, "turbine": None},
    {"code": "KT-011", "num": "11", "short_name": "Солнечная", "name": "Котельная №11 «Солнечная»", "address": "мкр. Солнечный, 3", "lat": 56.860, "lon": 60.470, "map_x": 160, "map_y": 400, "boilers": 3, "turbine": None},
    {"code": "KT-012", "num": "12", "short_name": "Луговая", "name": "Котельная №12 «Луговая»", "address": "ул. Луговая, 22", "lat": 56.790, "lon": 60.730, "map_x": 850, "map_y": 470, "boilers": 2, "turbine": None},
]

# Демо-базы расхода газа по счётчику (м³/ч), согласованы с оценкой газа по КПД котлов.
DEMO_GAS_FLOW_BASES = {
    "KT-001": 1960, "KT-002": 2330, "KT-003": 1310, "KT-004": 1650, "KT-005": 1420, "KT-006": 2420,
    "KT-007": 2080, "KT-008": 1380, "KT-009": 1770, "KT-010": 1550, "KT-011": 2240, "KT-012": 1470,
}

# code, name, unit, decimals, min, warn_low, warn_high, alarm_low, alarm_high, max, base, boiler index (None = house)
PARAM_TYPES = [
    ("gas_pressure", "Давление газа", "кПа", 2, 1.0, 1.7, 3.4, 1.4, 3.8, 4.4, 2.48, None),
    ("boiler_pressure", "Давление в котле", "МПа", 2, 0.25, 0.40, 0.85, 0.30, 0.95, 1.05, 0.62, 0),
    ("supply_temp", "Температура подачи", "°C", 1, 65, 80, 110, 70, 115, 125, 94.2, None),
    ("return_temp", "Температура обратки", "°C", 1, 35, 48, 72, 42, 76, 85, 60.8, None),
    ("flow", "Расход воды", "т/ч", 1, 60, 95, 180, 80, 190, 210, 142, None),
    ("water_level", "Уровень воды в котле", "%", 0, 15, 33, 76, 25, 82, 95, 56, 0),
    ("draft", "Разрежение в топке", "Па", 0, -90, -68, -20, -76, -12, 0, -42, 0),
    ("flue_temp", "Температура уходящих газов", "°C", 0, 90, 110, 180, 95, 195, 215, 148, 0),
    # Глобальный параметр учёта: расход газа по счётчику ПЛК (м³/ч). Пороги: нет аварийных (учётная величина) —
    # warn/alarm совпадают с границами шкалы; используется в разделе «Энергия» (день/час/минуту).
    ("gas_flow", "Расход газа", "м³/ч", 1, 0, 0, 5000, 0, 5000, 5000, 1960, None),
]

DEMO_USERS = [
    ("demo.supervisor", "Начальник смены (демо)", "SUPERVISOR", ["KT-001", "KT-002", "KT-003", "KT-004", "KT-005", "KT-006"]),
    ("demo.dispatcher", "Диспетчер (демо)", "DISPATCHER", ["KT-001", "KT-002", "KT-003", "KT-004", "KT-005", "KT-006"]),
    ("demo.observer", "Наблюдатель (демо)", "OBSERVER", ["KT-001", "KT-006"]),
    ("demo.dispatcher.south", "Диспетчер Южного района (демо)", "DISPATCHER", ["KT-007", "KT-008", "KT-009", "KT-010", "KT-011", "KT-012"]),
]


async def seed_demo(*, demo_mode: bool | None = None, password: str | None = None) -> dict:
    s = get_settings()
    if demo_mode is None:
        demo_mode = s.DEMO_MODE
    if not demo_mode:
        raise SystemExit("seed-demo выполняется только при DEMO_MODE=true")
    pwd = password or os.environ.get("DEMO_USER_PASSWORD") or "Demo-" + secrets.token_urlsafe(9)
    maker = get_sessionmaker()
    summary = {"houses_created": 0, "houses_existing": 0, "users_created": 0, "users_existing": 0, "password": None}
    async with maker() as db:
        await ensure_default_rules(db)
        for hdef in DEMO_HOUSES:
            existing = (await db.execute(select(BoilerHouse).where(BoilerHouse.code == hdef["code"]))).scalar_one_or_none()
            if existing is not None:
                summary["houses_existing"] += 1
                continue
            house = BoilerHouse(code=hdef["code"], name=hdef["name"], short_name=hdef["short_name"], address=hdef["address"], latitude=hdef["lat"], longitude=hdef["lon"], map_x=hdef["map_x"], map_y=hdef["map_y"], timezone="Asia/Yekaterinburg", state="normal", status="normal", description=f"Демонстрационный объект {hdef['num']}")
            db.add(house)
            await db.flush()
            n = hdef["boilers"]
            shares = [0.56, 0.44] if n == 2 else [0.42, 0.33, 0.25]
            boilers = []
            for i in range(n):
                b = Boiler(house_id=house.id, code=f"B{i + 1:02d}", name=f"Котёл №{i + 1}", model="КВГМ-2,5" if n == 2 else "КВГМ-2,0", serial_number=f"SN-{hdef['num']}{i + 1:02d}", nominal_thermal_power_mw=2.5 if i == 0 else 2.0, nominal_electric_power_kw=45 if i == 0 else 40, load_share=shares[i], sort_order=i + 1, is_active=True)
                db.add(b)
                await db.flush()
                boilers.append(b)
            tag_prefix = hdef["code"].replace("-", "")
            for order, (code, name, unit, decimals, mn, wl, wh, al, ah, mx, base, bidx) in enumerate(PARAM_TYPES):
                target = boilers[bidx] if bidx is not None and bidx < len(boilers) else None
                bp = target.code if target else "H"
                base_v = DEMO_GAS_FLOW_BASES.get(hdef["code"], base) if code == "gas_flow" else base
                p = HouseParameter(house_id=house.id, boiler_id=target.id if target else None, code=code, name=name, unit=unit, data_type="number", decimals=decimals, source_tag=f"{tag_prefix}.{bp}.{code.upper()}",
                                   min_value=mn, max_value=mx, warn_low=wl, warn_high=wh, alarm_low=al, alarm_high=ah, base_value=base_v + (0.0 if code in ("draft", "water_level") else 0.0), sort_order=(order + 1) * 10, simulator_mode="simulated")
                db.add(p)
                await db.flush()
                db.add(TelemetryCurrent(parameter_id=p.id, house_id=house.id, value=p.base_value, quality="good", state="normal", source="simulator", source_ts=None, received_at=None))
            cam_defs = [("CAM-B01", "Котёл №1 · общий план", "Котельный зал"), ("CAM-BURNER", "Горелка · фронтальный вид", "Котёл №1"), ("CAM-PUMPS", "Насосная группа", "Насосная"), ("CAM-YARD", "Территория · въезд", "КПП-1")]
            for i, (code, name, loc) in enumerate(cam_defs):
                conn = {"url": f"rtsp://192.168.10.{51 + i}:554/Streaming/Channels/101", "username": "demo", "password": secrets.token_urlsafe(8), "code": code, "name": name}
                db.add(Camera(house_id=house.id, code=code, name=name, location=loc, protocol="rtsp", connection_encrypted=sec.encrypt_secret(__import__("json").dumps(conn)), state="unknown", sort_order=(i + 1) * 10, is_simulated=True))
            ap_defs = [("KP1", "КПП-1 · центральный вход", "turnstile", "Центральный вход", True), ("KP2", "КПП-2 · служебный вход", "turnstile", "Служебный вход", True), ("BOILER", "Котельная · вход в котельный зал", "door", "Котельный зал", True), ("WAREHOUSE", "Склад · мастерская", "door", "Склад и мастерская", False)]
            for i, (code, name, kind, loc, ro) in enumerate(ap_defs):
                ctrl = (await db.execute(select(AccessController).where(AccessController.house_id == house.id).limit(1))).scalar_one_or_none()
                if ctrl is None:
                    ctrl = AccessController(house_id=house.id, code="ACS-01", name="Контроллер СКУД объекта", vendor="PERCo", adapter_type="simulator", connection_encrypted=sec.encrypt_secret(__import__("json").dumps({"base_url": "https://skud.example.internal", "username": "demo", "password": secrets.token_urlsafe(8)})), connection_state="online", last_seen_at=None)
                    db.add(ctrl)
                    await db.flush()
                db.add(AccessPoint(house_id=house.id, controller_id=ctrl.id, code=code, name=name, kind=kind, location=loc, remote_open_enabled=ro, default_open_seconds=5, connection_state="online", lock_state="locked", door_state="closed", sort_order=(i + 1) * 10, is_simulated=True))
            if hdef["turbine"]:
                tcode, tname, tpower = hdef["turbine"]
                db.add(Turbine(house_id=house.id, code=tcode, name=tname, rated_power_kw=tpower, state="reserve", generation_kw=0, coverage_percent=0, sort_order=1))
            await db.commit()
            summary["houses_created"] += 1

        by_code = {h.code: h for h in (await db.execute(select(BoilerHouse))).scalars().all()}
        for login, full_name, role, codes in DEMO_USERS:
            u = (await db.execute(select(User).where(User.login == login))).scalar_one_or_none()
            if u is None:
                u = User(login=login, password_hash=sec.hash_password(pwd), full_name=full_name, role=role, is_active=True)
                db.add(u)
                await db.flush()
                summary["users_created"] += 1
            else:
                summary["users_existing"] += 1
            for code in codes:
                h = by_code.get(code)
                if h is None:
                    continue
                exists = (await db.execute(select(UserHouseAccess).where(UserHouseAccess.user_id == u.id, UserHouseAccess.house_id == h.id))).scalar_one_or_none()
                if exists is None:
                    db.add(UserHouseAccess(user_id=u.id, house_id=h.id, created_by=None))
        await db.commit()
    if summary["users_created"]:
        summary["password"] = pwd
        users_line = "; ".join(f"{l} / {pwd}" for l, _, _, _ in DEMO_USERS if True)
    else:
        users_line = ""
    return {"summary": summary, "demo_password": summary["password"], "note": "Демо-пароль задаётся DEMO_USER_PASSWORD или генерируется и печатается один раз"}


def demo_password_line(pwd: str) -> str:
    return "; ".join(f"{l} / {pwd}" for l, _, _, _ in DEMO_USERS)


async def _main() -> None:
    try:
        res = await seed_demo()
        sm = res["summary"]
        print(f"seed-demo: houses created={sm['houses_created']} existing={sm['houses_existing']} users created={sm['users_created']} existing={sm['users_existing']}")
        if res["demo_password"]:
            print("DEMO CREDENTIALS (demo only): " + demo_password_line(res["demo_password"]))
    finally:
        await dispose_engine()


if __name__ == "__main__":
    asyncio.run(_main())
