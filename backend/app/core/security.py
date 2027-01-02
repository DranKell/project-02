"""Password hashing, JWT, refresh-token and connection-secret helpers."""
import base64
import hashlib
import hmac
import os
import secrets
import uuid
from datetime import datetime, timedelta, timezone

import jwt
from argon2 import PasswordHasher, Type
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.core.config import get_settings

_hasher: PasswordHasher | None = None


def _ph() -> PasswordHasher:
    global _hasher
    if _hasher is None:
        s = get_settings()
        _hasher = PasswordHasher(time_cost=s.ARGON2_TIME_COST, memory_cost=s.ARGON2_MEMORY_COST, parallelism=s.ARGON2_PARALLELISM, type=Type.ID)
    return _hasher


def hash_password(password: str) -> str:
    return _ph().hash(password)


def verify_password(password: str, password_hash: str) -> bool:
    try:
        return _ph().verify(password_hash, password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False
    except Exception:
        return False


def password_needs_rehash(password_hash: str) -> bool:
    try:
        return _ph().check_needs_rehash(password_hash)
    except Exception:
        return False


# Dummy hash for constant-time behavior on unknown accounts
_DUMMY_HASH = None


def burn_password_check(password: str) -> None:
    global _DUMMY_HASH
    if _DUMMY_HASH is None:
        _DUMMY_HASH = _ph().hash("dummy-password-for-timing")
    verify_password(password, _DUMMY_HASH)


def new_token_id() -> str:
    return uuid.uuid4().hex


def new_refresh_token() -> str:
    return secrets.token_urlsafe(48)


def hash_refresh_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def create_access_token(*, subject: str, role: str, realm: str, sid: str, ttl_seconds: int | None = None) -> tuple[str, str, datetime]:
    s = get_settings()
    now = datetime.now(timezone.utc)
    ttl = ttl_seconds if ttl_seconds is not None else s.ACCESS_TOKEN_TTL_SECONDS
    exp = now + timedelta(seconds=ttl)
    claims = {
        "sub": str(subject),
        "role": role,
        "realm": realm,
        "sid": sid,
        "exp": exp,
        "iat": now,
        "jti": new_token_id(),
        "aud": f"boiler-house-{realm}",
    }
    token = jwt.encode(claims, s.JWT_SECRET, algorithm=s.JWT_ALGORITHM)
    return token, claims["jti"], exp


def decode_jwt_with_rotation(token: str, *, audience: str | None = None, options: dict | None = None) -> dict:
    """Decode and verify a JWT using the current JWT_SECRET and, on signature mismatch, JWT_PREVIOUS_SECRETS.

    New tokens are always signed with JWT_SECRET only. If a token matches one of the previous secrets but is expired
    or fails claim validation, that exact PyJWT error (e.g. ExpiredSignatureError) is raised immediately."""
    s = get_settings()
    secrets_to_try = s.jwt_verification_secrets
    if not secrets_to_try:
        raise jwt.InvalidTokenError("JWT_SECRET is not configured")
    last_err: Exception | None = None
    for secret in secrets_to_try:
        try:
            return jwt.decode(
                token,
                secret,
                algorithms=[s.JWT_ALGORITHM],
                audience=audience,
                options=options,
            )
        except jwt.InvalidSignatureError as exc:
            last_err = exc
            continue
    raise last_err or jwt.InvalidSignatureError("Signature verification failed")


def decode_access_token(token: str, expected_realm: str | None = None) -> dict:
    claims = decode_jwt_with_rotation(
        token,
        audience=None,
        options={"require": ["sub", "role", "realm", "sid", "exp", "iat", "jti", "aud"], "verify_aud": False},
    )
    # The audience must match the realm claim (boiler-house-admin or boiler-house-user)
    if claims.get("aud") != f"boiler-house-{claims.get('realm')}":
        raise jwt.InvalidTokenError("audience mismatch")
    if expected_realm and claims.get("realm") != expected_realm:
        raise jwt.InvalidTokenError("realm mismatch")
    return claims


# ---------- AES-GCM for connection secrets ----------

def _derive_aes_key(raw: str) -> bytes:
    if not raw:
        raise RuntimeError("CONNECTION_ENCRYPTION_KEY is not configured")
    try:
        key = base64.b64decode(raw)
    except Exception:
        key = raw.encode("utf-8")
    if len(key) != 32:
        key = hashlib.sha256(key).digest()
    return key


def _aes_key() -> bytes:
    s = get_settings()
    return _derive_aes_key(s.CONNECTION_ENCRYPTION_KEY)


def _aes_keys() -> list[bytes]:
    """Current AES-GCM key followed by unique previous keys configured for rotation."""
    s = get_settings()
    primary = _derive_aes_key(s.CONNECTION_ENCRYPTION_KEY)
    keys = [primary]
    for raw in s.connection_encryption_previous_list:
        k = _derive_aes_key(raw)
        if k not in keys:
            keys.append(k)
    return keys


def aes_key_fingerprint(key: bytes | None = None) -> str:
    """Short non-reversible fingerprint of an AES key (for audit and rotation status; never reveals the key)."""
    target = key if key is not None else _aes_key()
    return hashlib.sha256(b"boiler-house-aes-fp:" + target).hexdigest()[:12]


def encrypt_secret(plaintext: str) -> str:
    key = _aes_key()
    nonce = os.urandom(12)
    ct = AESGCM(key).encrypt(nonce, plaintext.encode("utf-8"), b"connection")
    return "v1:" + base64.b64encode(nonce + ct).decode("ascii")


def decrypt_secret(ciphertext: str) -> str:
    if not ciphertext or not ciphertext.startswith("v1:"):
        raise ValueError("unsupported ciphertext format")
    raw = base64.b64decode(ciphertext[3:])
    if len(raw) <= 12:
        raise ValueError("corrupted ciphertext")
    nonce, payload = raw[:12], raw[12:]
    last_err: Exception | None = None
    for key in _aes_keys():
        try:
            pt = AESGCM(key).decrypt(nonce, payload, b"connection")
            return pt.decode("utf-8")
        except Exception as exc:
            last_err = exc
            continue
    raise last_err or ValueError("unable to decrypt secret")


def secret_uses_current_key(ciphertext: str) -> bool:
    """True when the ciphertext is already encrypted with the current primary CONNECTION_ENCRYPTION_KEY."""
    if not ciphertext or not ciphertext.startswith("v1:"):
        return False
    try:
        raw = base64.b64decode(ciphertext[3:])
        if len(raw) <= 12:
            return False
        AESGCM(_aes_key()).decrypt(raw[:12], raw[12:], b"connection")
        return True
    except Exception:
        return False


def mask_value(value: str | None, keep: int = 2) -> str:
    if not value:
        return ""
    if len(value) <= keep:
        return "***"
    return value[:keep] + "***"


def strip_rtsp_credentials(url: str) -> str:
    if not url:
        return ""
    if "://" in url and "@" in url.split("://", 1)[1]:
        scheme, rest = url.split("://", 1)
        return scheme + "://***@" + rest.split("@", 1)[1]
    return url


def redact_connection(data: dict) -> dict:
    out = {}
    for k, v in (data or {}).items():
        if isinstance(v, dict):
            out[k] = redact_connection(v)
        elif isinstance(k, str) and any(x in k.lower() for x in ("password", "passwd", "secret", "token")):
            out[k] = "***"
        elif isinstance(k, str) and k.lower() == "url" and isinstance(v, str):
            out[k] = strip_rtsp_credentials(v)
        else:
            out[k] = v
    return out
