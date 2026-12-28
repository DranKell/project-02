"""Unit tests: thresholds, permissions, security helpers, shift windows, report CSV, sanitizers."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.core import security as sec
from app.core.logging import redact_text, sanitize
from app.core.permissions import Permission, Role, permissions_for, role_has
from app.services.context import normalize_dt
from app.services.energy import shift_window
from app.services.reports import csv_str
from app.services.skud import scrub_payload
from app.services.telemetry import alarm_message, classify_value, floor_bucket, house_status_from_rows, worst_state


def _p(**kw):
    base = dict(name="Давление газа", unit="кПа", alarm_low=1.4, alarm_high=3.8, warn_low=1.7, warn_high=3.4, min_value=1.0, max_value=4.4)
    base.update(kw)
    return SimpleNamespace(**base)


@pytest.mark.parametrize("value,state,threshold,direction", [
    (1.0, "alarm", 1.4, "low"),
    (1.39, "alarm", 1.4, "low"),
    (1.4, "warn", 1.7, "low"),
    (1.69, "warn", 1.7, "low"),
    (1.7, "normal", None, None),
    (2.48, "normal", None, None),
    (3.4, "normal", None, None),
    (3.4001, "warn", 3.4, "high"),
    (3.8, "warn", 3.4, "high"),
    (3.81, "alarm", 3.8, "high"),
    (4.4, "alarm", 3.8, "high"),
])
def test_threshold_boundaries(value, state, threshold, direction):
    st, th, dr = classify_value(_p(), value)
    assert st == state
    assert th == threshold
    assert dr == direction


def test_thresholds_one_sided_limits():
    p = _p(warn_low=None, alarm_low=None)
    assert classify_value(p, 0.5)[0] == "normal"
    assert classify_value(p, 3.5)[0] == "warn"
    assert classify_value(p, 4.0)[0] == "alarm"
    assert classify_value(p, None)[0] == "normal"


def test_worst_state_and_offline_status():
    assert worst_state(["normal", "warn", "alarm"]) == "alarm"
    assert worst_state(["normal", "warn"]) == "warn"
    assert worst_state([]) == "normal"
    now = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
    assert house_status_from_rows([], now) == "offline"
    assert house_status_from_rows([("normal", now - timedelta(seconds=5))], now) == "normal"
    assert house_status_from_rows([("normal", now - timedelta(seconds=99999))], now) == "offline"
    assert house_status_from_rows([("warn", now - timedelta(seconds=5)), ("normal", now)], now) == "warn"
    # Naive datetimes from SQLite are treated as UTC
    assert house_status_from_rows([("normal", (now - timedelta(seconds=5)).replace(tzinfo=None))], now) == "normal"


def test_permission_matrix():
    assert role_has("ADMIN", Permission.MANAGE_USERS)
    assert role_has("ADMIN", Permission.VIEW_SECURITY_AUDIT)
    assert not role_has("ADMIN", Permission.VIEW_SITES)
    for role in ("SUPERVISOR", "DISPATCHER", "OBSERVER"):
        assert role_has(role, Permission.VIEW_SITES)
        assert not role_has(role, Permission.MANAGE_USERS)
        assert not role_has(role, Permission.MANAGE_HOUSES)
        assert not role_has(role, Permission.VIEW_SECURITY_AUDIT)
    assert role_has("SUPERVISOR", Permission.ACK_ALARMS) and role_has("SUPERVISOR", Permission.ADD_NOTES)
    assert role_has("SUPERVISOR", Permission.OPERATE_ACCESS_POINTS) and role_has("SUPERVISOR", Permission.MANAGE_NOTIFICATION_RULES)
    assert role_has("DISPATCHER", Permission.ACK_ALARMS) and role_has("DISPATCHER", Permission.OPERATE_ACCESS_POINTS)
    assert not role_has("DISPATCHER", Permission.MANAGE_NOTIFICATION_RULES)
    for perm in Permission:
        if perm != Permission.VIEW_SITES:
            assert not role_has("OBSERVER", perm)
    assert "manage_users" in permissions_for(Role.ADMIN)
    assert not role_has("UNKNOWN", Permission.VIEW_SITES)


def test_password_hash_and_tokens():
    h = sec.hash_password("Correct-Horse-1")
    assert h.startswith("$argon2id$")
    assert sec.verify_password("Correct-Horse-1", h)
    assert not sec.verify_password("wrong", h)
    assert not sec.verify_password("x", "not-a-hash")
    tok, jti, exp = sec.create_access_token(subject="00000000-0000-0000-0000-000000000001", role="DISPATCHER", realm="user", sid="sid-1", ttl_seconds=60)
    claims = sec.decode_access_token(tok, expected_realm="user")
    for k in ("sub", "role", "realm", "sid", "exp", "iat", "jti", "aud"):
        assert k in claims
    assert claims["jti"] == jti and claims["realm"] == "user" and claims["aud"] == "boiler-house-user"
    import jwt
    with pytest.raises(jwt.InvalidTokenError):
        sec.decode_access_token(tok, expected_realm="admin")


def test_aes_gcm_roundtrip_and_redaction():
    ct = sec.encrypt_secret('{"password":"p@ss","url":"rtsp://u:p@10.0.0.1/stream"}')
    assert ct.startswith("v1:") and "p@ss" not in ct
    assert sec.decrypt_secret(ct) == '{"password":"p@ss","url":"rtsp://u:p@10.0.0.1/stream"}'
    assert sec.decrypt_secret(sec.encrypt_secret("x")) == "x"
    assert sec.strip_rtsp_credentials("rtsp://u:p@10.0.0.1/stream") == "rtsp://***@10.0.0.1/stream"
    red = sec.redact_connection({"url": "rtsp://u:p@h/s", "password": "secret", "username": "bob", "nested": {"token": "abc"}})
    assert red["password"] == "***" and red["nested"]["token"] == "***" and "u:p" not in red["url"] and red["username"] == "bob"


def test_log_redaction():
    s = sanitize({"password": "secret", "Authorization": "Bearer abc", "nested": {"card_number": "1234", "ok": "value"}, "text": "password=hunter2&x=1"})
    assert s["password"] == "***" and s["Authorization"] == "***" and s["nested"]["card_number"] == "***"
    assert "hunter2" not in s["text"]
    assert "secret" not in redact_text("rtsp://admin:topsecret@10.1.1.1/live")
    assert scrub_payload({"card_number": "123", "password": "x", "direction": "in", "nested": {"card": "999", "token": "t", "ok": 1}}) == {"direction": "in", "nested": {"ok": 1}}


def test_shift_windows_and_midnight():
    tz = "Asia/Yekaterinburg"  # UTC+5
    # 04:00 UTC = 09:00 local -> day shift
    d = shift_window(datetime(2026, 1, 10, 4, 0, tzinfo=timezone.utc), tz)
    assert d["shift"] == "day" and d["start"] == datetime(2026, 1, 10, 3, 0, tzinfo=timezone.utc) and d["end"] == datetime(2026, 1, 10, 15, 0, tzinfo=timezone.utc)
    assert 0.08 < d["progress"] < 0.09  # one hour into a twelve-hour shift
    d2 = shift_window(datetime(2026, 1, 10, 14, 0, tzinfo=timezone.utc), tz)
    assert d2["shift"] == "day" and 0.9 < d2["progress"] < 1.0
    # 17:00 UTC = 22:00 local -> night shift spanning midnight in UTC
    n = shift_window(datetime(2026, 1, 10, 17, 0, tzinfo=timezone.utc), tz)
    assert n["shift"] == "night"
    assert n["start"] == datetime(2026, 1, 10, 15, 0, tzinfo=timezone.utc)
    assert n["end"] == datetime(2026, 1, 11, 3, 0, tzinfo=timezone.utc)
    # 01:00 UTC = 06:00 local -> night shift started the previous local day
    n2 = shift_window(datetime(2026, 1, 11, 1, 0, tzinfo=timezone.utc), tz)
    assert n2["shift"] == "night" and n2["start"] == datetime(2026, 1, 10, 15, 0, tzinfo=timezone.utc) and n2["end"] == datetime(2026, 1, 11, 3, 0, tzinfo=timezone.utc)
    # 20:00 local exactly starts the night shift
    n3 = shift_window(datetime(2026, 1, 10, 15, 0, tzinfo=timezone.utc), tz)
    assert n3["shift"] == "night"


def test_bucket_floor_and_csv():
    ts = datetime(2026, 1, 10, 12, 7, 45, 123456, tzinfo=timezone.utc)
    assert floor_bucket(ts, 600) == datetime(2026, 1, 10, 12, 0, tzinfo=timezone.utc)
    assert floor_bucket(ts - timedelta(minutes=7), 600) == datetime(2026, 1, 10, 12, 0, tzinfo=timezone.utc)
    assert floor_bucket(ts - timedelta(minutes=8), 600) == datetime(2026, 1, 10, 11, 50, tzinfo=timezone.utc)
    assert normalize_dt(ts.replace(tzinfo=None)) == ts
    out = csv_str([["a;b", "line\nbreak", "кавычки \"x\""]])
    assert out.startswith("\ufeff") and "a;b" in out
