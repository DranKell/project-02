"""MikoPBX alarm calling adapter.

MikoPBX REST API v3 (`/pbxcore/api/v3/...`) is for PBX management and has no endpoint that
originates an outgoing call. The officially documented way to initiate a call is the Asterisk
AMI/AJAM `Originate` action with an AMI user in MikoPBX ("Система -> Доступ к AMI") that has the
`originate` write permission and a network filter allowing this backend host.

Two transports are supported: AJAM (HTTP/HTTPS, `/asterisk/rawman`, ports 8088/8089) and raw AMI
(TCP 5038). Real calls are disabled by default (`MIKO_PBX_ENABLED=false`).

Important honesty rule: an accepted `Originate` only queues a call on the PBX. The adapter never
reports a call as delivered/answered: a successful Originate is returned as `status="queued"`
("вызов инициирован"), and the answer must be confirmed by the PBX/CDR, not by this backend.
"""
from __future__ import annotations

import asyncio
import hashlib
import re

import httpx

from app.core.config import get_settings
from app.core.logging import redact_text
from app.integrations.notifications.base import NotificationChannel, SendResult

_PHONE_CLEAN_RE = re.compile(r"[\s\-()]+")
_PHONE_RE = re.compile(r"^\+?[0-9]{3,20}$")
_FROM_RE = re.compile(r"^[0-9*#+]{2,24}$")
_PREFIX_RE = re.compile(r"^[0-9]{0,8}$")
_CONTEXT_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,64}$")

DEFAULT_AJAM_PORT_HTTP = 8088
DEFAULT_AJAM_PORT_HTTPS = 8089
DEFAULT_AMI_PORT = 5038


def normalize_phone(value: str | None) -> str | None:
    """Normalize a phone/extension value: strip spaces and separators, keep an optional leading +."""
    if value is None:
        return None
    v = _PHONE_CLEAN_RE.sub("", str(value).strip())
    if not v or not _PHONE_RE.match(v):
        return None
    return v


def validate_config(s=None) -> str | None:
    """Return a human-readable configuration problem, or None when calls can be attempted."""
    s = s or get_settings()
    if not s.MIKO_PBX_ENABLED:
        return "Обзвон MikoPBX отключён (MIKO_PBX_ENABLED=false)"
    transport = (s.MIKO_PBX_TRANSPORT or "").strip().lower()
    if transport not in ("ajam", "ami"):
        return "MIKO_PBX_TRANSPORT: допустимо ajam или ami"
    if not (s.MIKO_PBX_HOST or "").strip():
        return "MIKO_PBX_HOST не задан"
    if transport == "ajam" and (s.MIKO_PBX_SCHEME or "").strip().lower() not in ("http", "https"):
        return "MIKO_PBX_SCHEME: допустимо http или https"
    if not (s.MIKO_PBX_USERNAME or "").strip() or not (s.MIKO_PBX_PASSWORD or ""):
        return "Не заданы MIKO_PBX_USERNAME/MIKO_PBX_PASSWORD (пользователь AMI MikoPBX)"
    numbers = s.mikopbx_from_number_list
    if not numbers:
        return "Не задан список номеров АТС MIKO_PBX_FROM_NUMBERS"
    for n in numbers:
        if not _FROM_RE.match(n):
            return "Некорректный номер в MIKO_PBX_FROM_NUMBERS (допустимы цифры, +, *, #)"
    mode = (s.MIKO_PBX_ORIGINATE_MODE or "").strip().lower()
    if mode not in ("external", "internal"):
        return "MIKO_PBX_ORIGINATE_MODE: допустимо external или internal"
    if mode == "external":
        if not _CONTEXT_RE.match(s.MIKO_PBX_ORIGINATE_CONTEXT or ""):
            return "MIKO_PBX_ORIGINATE_CONTEXT: недопустимое имя контекста"
        if not _PREFIX_RE.match(s.MIKO_PBX_DIAL_PREFIX or ""):
            return "MIKO_PBX_DIAL_PREFIX: только цифры (префикс набора, 0-8 цифр)"
    if not _CONTEXT_RE.match(s.MIKO_PBX_ANSWER_CONTEXT or ""):
        return "MIKO_PBX_ANSWER_CONTEXT: недопустимое имя контекста"
    if not _CONTEXT_RE.match(s.MIKO_PBX_ANSWER_EXTEN or ""):
        return "MIKO_PBX_ANSWER_EXTEN: недопустимое значение"
    try:
        if float(s.MIKO_PBX_TIMEOUT_SECONDS) <= 0:
            return "MIKO_PBX_TIMEOUT_SECONDS должен быть больше 0"
        if int(s.MIKO_PBX_RING_TIMEOUT_SECONDS) <= 0:
            return "MIKO_PBX_RING_TIMEOUT_SECONDS должен быть больше 0"
    except Exception:
        return "MIKO_PBX_TIMEOUT_SECONDS/MIKO_PBX_RING_TIMEOUT_SECONDS: некорректное число"
    return None


def choose_from_number(recipient: str, numbers: list[str]) -> str:
    """Pick one of the configured PBX numbers deterministically (stable per recipient, spreads load)."""
    digest = hashlib.sha256((recipient or "").encode("utf-8")).digest()
    return numbers[digest[0] % len(numbers)]


def build_originate_params(s, to: str, from_num: str, *, tts_phrase_id: int | None = None) -> dict[str, str]:
    """Build Asterisk Originate parameters (AMI header names, canonical casing).

    Dial strings use digits only (the leading + is stripped, like the MikoPBX callback FAQ does):
    MikoPBX outbound routes and the official callback context pattern work with plain digits.

    When tts_phrase_id is given, the answered channel goes to the MIKO_PBX_TTS_CONTEXT dialplan context
    (default voice_announce) which generates the phrase from the alarm-tts-* variables and plays it;
    otherwise the legacy behaviour: switch to MIKO_PBX_ANSWER_CONTEXT (internal/hangup)."""
    mode = (s.MIKO_PBX_ORIGINATE_MODE or "external").strip().lower()
    dial_to = to.lstrip("+")
    params: dict[str, str] = {
        "CallerID": from_num,
        "Timeout": str(int(float(s.MIKO_PBX_RING_TIMEOUT_SECONDS) * 1000)),
        "Async": "true",
        "Priority": "1",
    }
    if mode == "internal":
        # Documented MikoPBX example: first calls the PBX number from_num, then Exten in all_peers.
        params.update({
            "Channel": f"Local/{from_num}@internal-originate",
            "Context": "all_peers",
            "Exten": dial_to,
            "Variable": f"pt1c_cid={dial_to}",
        })
    else:
        # Direct call to the specialist number via a custom context that forwards to [outgoing]
        # (same Originate scheme as the official MikoPBX callback FAQ).
        prefix = s.MIKO_PBX_DIAL_PREFIX or ""
        params.update({
            "Channel": f"Local/{prefix}{dial_to}@{s.MIKO_PBX_ORIGINATE_CONTEXT}/n",
            "Context": s.MIKO_PBX_ANSWER_CONTEXT or "internal",
            "Exten": s.MIKO_PBX_ANSWER_EXTEN or "hangup",
        })
    if tts_phrase_id is not None:
        # After the callee answers, execute the TTS context (Label + Application/Data) instead of hanging up.
        ctx = (s.MIKO_PBX_TTS_CONTEXT or "voice_announce").strip()
        params["Context"] = ctx
        params["Exten"] = (s.MIKO_PBX_TTS_PREFIX or "alarm-tts-") + "answer"
        params["Priority"] = "1"
        vars_tts = build_tts_variables(s, phrase_id=tts_phrase_id)
        if params.get("Variable"):
            params["Variable"] = params["Variable"] + "," + vars_tts
        else:
            params["Variable"] = vars_tts
    return params


def _parse_ami_response(text: str) -> dict[str, str]:
    """Parse a single AMI/AJAM key: value response block into a lowercase-key dict."""
    out: dict[str, str] = {}
    for line in (text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        k = key.strip().lower()
        if k and k not in out:
            out[k] = value.strip()
    return out


def _mask_digits(text: str) -> str:
    """Mask long digit sequences (phone numbers) keeping only the last 4 digits."""
    return re.sub(r"\d{7,}", lambda m: "***" + m.group(0)[-4:], str(text or ""))


def _safe_message(text: str) -> str:
    return _mask_digits(redact_text(str(text or "")))[:280]


# ---------------- TTS (MikoPBX Phrase Studio module, Piper) ----------------

def tts_enabled(s=None) -> bool:
    s = s or get_settings()
    return bool(getattr(s, "MIKO_PBX_ENABLED", False) and getattr(s, "MIKO_PBX_TTS_ENABLED", False))


def tts_api_base(s=None) -> str:
    """Base URL of the MikoPBX Phrase Studio REST API v3 (module-phrase-studio)."""
    s = s or get_settings()
    url = (s.MIKO_PBX_TTS_API_URL or "").strip().rstrip("/")
    if url:
        return url
    host = (s.MIKO_PBX_HOST or "").strip()
    scheme = "https" if (s.MIKO_PBX_SCHEME or "").strip().lower() == "https" else "http"
    return f"{scheme}://{host}/pbxcore/api/v3/module-phrase-studio"


def tts_token(s=None) -> str:
    s = s or get_settings()
    return (s.MIKO_PBX_TTS_TOKEN or s.MIKO_PBX_PASSWORD or "").strip()


def tts_phrase_text(*, title: str = "", message: str = "", house: str = "", max_len: int | None = None) -> str:
    """Build the spoken phrase from the alert: 'Объект. Заголовок. Сообщение' without markup and repetition."""
    s = get_settings()
    limit = int(max_len or s.MIKO_PBX_TTS_MAX_LEN or 400)
    parts: list[str] = []
    seen: set[str] = set()

    def _clean(v: str) -> str:
        v = re.sub(r"<[^>]+>", " ", str(v or ""))
        v = re.sub(r"\s+", " ", v).strip(" .;:—-")
        return v

    for raw in (house, title, message):
        c = _clean(raw)
        if not c:
            continue
        low = c.lower()
        if any(low == x or low in x for x in seen):
            continue
        seen.add(low)
        parts.append(c)
    text = ". ".join(parts)
    if len(text) > limit:
        cut = text[: limit - 1].rsplit(" ", 1)[0].rstrip(" ,.;:-")
        text = (cut or text[: limit - 1]) + "…"
    return text.rstrip(".") + "."


async def synthesize_tts_phrase(text: str, *, s=None, transport: httpx.AsyncBaseTransport | None = None) -> tuple[bool, dict]:
    """Ask the MikoPBX Phrase Studio module (Piper TTS) to synthesize the phrase.

    API: POST {base}/phrases {"text", "voice_id", "sample_rate"} with Authorization: Bearer <token>.
    Returns (ok, info) where info has phrase_id, cached, message. Never raises."""
    s = s or get_settings()
    text = (text or "").strip()
    if not text:
        return False, {"message": "Пустой текст для TTS"}
    base = tts_api_base(s)
    token = tts_token(s)
    voice = (s.MIKO_PBX_TTS_VOICE_ID or "ru_RU-irina-medium").strip()
    payload = {"text": text, "voice_id": voice, "sample_rate": (s.MIKO_PBX_TTS_SAMPLE_RATE or "telephony").strip()}
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    timeout = httpx.Timeout(max(1.0, float(s.MIKO_PBX_TTS_TIMEOUT_SECONDS)))
    try:
        async with httpx.AsyncClient(verify=bool(s.MIKO_PBX_TTS_VERIFY_TLS), timeout=timeout, follow_redirects=False, transport=transport) as client:
            resp = await client.post(f"{base}/phrases", json=payload, headers=headers)
    except httpx.TimeoutException:
        return False, {"message": "MikoPBX TTS: таймаут синтеза"}
    except httpx.HTTPError as exc:
        return False, {"message": f"MikoPBX TTS недоступен: {type(exc).__name__}"}
    if resp.status_code == 401:
        return False, {"message": "MikoPBX TTS: неверный токен (ModulePhraseStudio)"}
    if resp.status_code == 404:
        return False, {"message": "MikoPBX TTS: модуль Студия фраз (ModulePhraseStudio) не установлен"}
    if resp.status_code == 409:
        return False, {"message": "MikoPBX TTS: движок Piper или голос не установлен"}
    if resp.status_code >= 400:
        return False, {"message": f"MikoPBX TTS: HTTP {resp.status_code}"}
    try:
        data = resp.json()
    except Exception:  # noqa: BLE001
        return False, {"message": "MikoPBX TTS: неожиданный ответ"}
    # MikoPBX REST v3 wraps the result either as {...data: {...}} or directly in the body.
    body = data.get("data") if isinstance(data, dict) and isinstance(data.get("data"), dict) else data
    if not isinstance(body, dict) or not body.get("phrase_id"):
        return False, {"message": "MikoPBX TTS: в ответе нет phrase_id"}
    return True, {"phrase_id": int(body["phrase_id"]), "cached": bool(body.get("cached")), "message": str(body.get("message") or "ok")[:200]}


def decode_ami_variables(value: str) -> dict[str, str]:
    """Decode the comma-separated key=value list of an AMI/AJAM 'Variable:' header (['k1=v1,k2=v2', ...]) or a
    single Variable parameter. See encode_variables for the escaping used by build_tts_variables."""
    out: dict[str, str] = {}
    if not value:
        return out
    for seg in str(value).split(","):
        seg = seg.strip()
        if not seg or "=" not in seg:
            continue
        key, val = seg.split("=", 1)
        out[key.strip()] = _unescape_var_value(val)
    return out


def _unescape_var_value(val: str) -> str:
    return val.replace("\\k", ",").replace("\\e", "=").replace("\\b", "\\")


def escape_var_value(val: str) -> str:
    """Make a value safe for a single AMI Variable:'s comma-separated key=value list (no CR/LF)."""
    v = re.sub(r"[\r\n]+", " ", str(val or "")).strip()
    return v.replace("\\", "\\b").replace(",", "\\k").replace("=", "\\e")


def build_tts_variables(s, *, phrase_id: int | None, voice_id: str = "") -> str:
    """Asterisk channel variables produced by Originate Variable: for the voice_announce context."""
    prefix = s.MIKO_PBX_TTS_PREFIX or "alarm-tts-"
    items = [f"{prefix}phrase_id={int(phrase_id or 0)}", f"{prefix}voice={escape_var_value(voice_id or (s.MIKO_PBX_TTS_VOICE_ID or ''))}"]
    return ",".join(items)


class MikoPbxCallChannel(NotificationChannel):
    channel = "miko_pbx"

    def __init__(self, http_transport: httpx.AsyncBaseTransport | None = None):
        # Optional transport injection for tests; None uses the real network.
        self._http_transport = http_transport

    async def send(self, *, recipient: str, subject: str, body: str, phrase_text: str | None = None) -> SendResult:
        s = get_settings()
        problem = validate_config(s)
        if problem:
            return SendResult(ok=False, message=problem)
        to = normalize_phone(recipient)
        if not to:
            return SendResult(ok=False, message="Некорректный номер специалиста для обзвона")
        numbers = s.mikopbx_from_number_list
        from_num = choose_from_number(to, numbers)
        # TTS: synthesize the alert phrase on MikoPBX (Phrase Studio/Piper) and play it after the answer.
        tts_phrase_id: int | None = None
        tts_note = ""
        if tts_enabled(s):
            spoken = (phrase_text or "").strip() or tts_phrase_text(title=subject, message=body)
            ok_tts, info = await synthesize_tts_phrase(spoken, s=s, transport=self._http_transport)
            if not ok_tts:
                # TTS is enabled: never silently call without the phrase — the admin asked for the spoken alert.
                return SendResult(ok=False, message=_safe_message(f"{info.get('message') or 'MikoPBX TTS: ошибка синтеза'}"))
            tts_phrase_id = int(info.get("phrase_id") or 0)
            tts_note = f" TTS phrase #{tts_phrase_id}" + (" (кэш)" if info.get("cached") else "")
        params = build_originate_params(s, to, from_num, tts_phrase_id=tts_phrase_id)
        transport = (s.MIKO_PBX_TRANSPORT or "").strip().lower()
        try:
            if transport == "ajam":
                ok, msg = await self._originate_ajam(s, params)
            else:
                ok, msg = await self._originate_ami(s, params)
        except Exception as exc:  # noqa: BLE001 - never propagate a delivery failure
            return SendResult(ok=False, message=_safe_message(f"MikoPBX: ошибка {type(exc).__name__}"))
        if ok:
            return SendResult(
                ok=True,
                status="queued",
                message=_safe_message(f"MikoPBX: Originate принят (номер АТС {_mask_digits(from_num)} → {_mask_digits(to)}); ответ абонента не подтверждён.{tts_note} {msg}"),
            )
        return SendResult(ok=False, message=_safe_message(msg or "MikoPBX отклонила Originate"))

    # ---------------- AJAM (HTTP/HTTPS rawman) ----------------
    async def _originate_ajam(self, s, params: dict[str, str]) -> tuple[bool, str]:
        scheme = (s.MIKO_PBX_SCHEME or "http").strip().lower()
        port = int(s.MIKO_PBX_PORT or (DEFAULT_AJAM_PORT_HTTPS if scheme == "https" else DEFAULT_AJAM_PORT_HTTP))
        host = (s.MIKO_PBX_HOST or "").strip()
        base_url = f"{scheme}://{host}:{port}/asterisk/rawman"
        timeout = httpx.Timeout(max(0.5, float(s.MIKO_PBX_TIMEOUT_SECONDS)))
        async with httpx.AsyncClient(
            verify=bool(s.MIKO_PBX_VERIFY_TLS),
            timeout=timeout,
            follow_redirects=False,
            transport=self._http_transport,
        ) as client:
            # Step 1: login (official MikoPBX AJAM example: rawman?action=login&username=...&secret=...)
            try:
                resp = await client.get(base_url, params={"action": "login", "username": s.MIKO_PBX_USERNAME, "secret": s.MIKO_PBX_PASSWORD})
            except httpx.TimeoutException:
                return False, "MikoPBX AJAM: таймаут подключения"
            except httpx.HTTPError as exc:
                return False, f"MikoPBX AJAM недоступен: {type(exc).__name__}"
            if resp.status_code != 200:
                return False, f"MikoPBX AJAM: HTTP {resp.status_code}"
            login = _parse_ami_response(resp.text)
            if login.get("response", "").lower() != "success":
                detail = login.get("message") or "аутентификация отклонена"
                return False, f"MikoPBX AJAM: вход отклонён ({detail})"
            # Step 2: originate with the session cookie stored in the client's cookie jar
            query = {"action": "originate"}
            for k, v in params.items():
                query[k.lower()] = v
            try:
                resp2 = await client.get(base_url, params=query)
            except httpx.TimeoutException:
                return False, "MikoPBX AJAM: таймаут Originate (результат неизвестен)"
            except httpx.HTTPError as exc:
                return False, f"MikoPBX AJAM: ошибка Originate ({type(exc).__name__})"
            if resp2.status_code != 200:
                return False, f"MikoPBX AJAM: Originate HTTP {resp2.status_code}"
            return _judge_originate(_parse_ami_response(resp2.text))

    # ---------------- AMI (TCP) ----------------
    async def _originate_ami(self, s, params: dict[str, str]) -> tuple[bool, str]:
        host = (s.MIKO_PBX_HOST or "").strip()
        port = int(s.MIKO_PBX_PORT or DEFAULT_AMI_PORT)
        timeout = max(0.5, float(s.MIKO_PBX_TIMEOUT_SECONDS))
        try:
            reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=timeout)
        except Exception as exc:  # noqa: BLE001
            return False, f"MikoPBX AMI недоступен: {type(exc).__name__}"

        async def read_block() -> str:
            lines: list[str] = []
            total = 0
            while True:
                raw = await asyncio.wait_for(reader.readline(), timeout=timeout)
                if not raw:
                    break
                total += len(raw)
                if len(raw) > 8192 or total > 65536:
                    raise ValueError("AMI response too large")
                line = raw.decode("utf-8", "replace").rstrip("\r\n")
                if line == "":
                    if lines:
                        break
                    continue
                lines.append(line)
            return "\n".join(lines)

        def encode_action(action: str, fields: dict[str, str]) -> bytes:
            parts = [f"Action: {action}"]
            for k, v in fields.items():
                if v is None or v == "":
                    continue
                val = str(v)
                if "\r" in val or "\n" in val:
                    raise ValueError("AMI value contains CR/LF")
                parts.append(f"{k}: {val}")
            return ("\r\n".join(parts) + "\r\n\r\n").encode("utf-8")

        try:
            writer.write(encode_action("Login", {"Username": s.MIKO_PBX_USERNAME, "Secret": s.MIKO_PBX_PASSWORD, "Events": "off"}))
            await asyncio.wait_for(writer.drain(), timeout=timeout)
            login: dict[str, str] = {}
            for _ in range(4):
                login = _parse_ami_response(await read_block())
                if "response" in login:
                    break
            if login.get("response", "").lower() != "success":
                detail = login.get("message") or "нет ответа"
                return False, f"MikoPBX AMI: вход отклонён ({detail})"
            action_id = "alarm-" + hashlib.sha256(f"{params.get('Channel')}:{params.get('Exten')}".encode()).hexdigest()[:12]
            writer.write(encode_action("Originate", {"ActionID": action_id, **params}))
            await asyncio.wait_for(writer.drain(), timeout=timeout)
            response: dict[str, str] = {}
            for _ in range(6):
                block = _parse_ami_response(await read_block())
                if block.get("response"):
                    if not block.get("actionid") or block.get("actionid") == action_id:
                        response = block
                        break
                    continue
                if not block:
                    break
            if not response:
                return False, "MikoPBX AMI: нет ответа на Originate (результат неизвестен)"
            return _judge_originate(response)
        finally:
            try:
                writer.close()
                await asyncio.wait_for(writer.wait_closed(), timeout=1.0)
            except Exception:  # noqa: BLE001
                pass


def _judge_originate(resp: dict[str, str]) -> tuple[bool, str]:
    """Classify an AMI/AJAM Originate response. Only an explicit queued acceptance is ok."""
    status = (resp.get("response") or "").strip().lower()
    message = (resp.get("message") or "").strip()
    low = message.lower()
    if status == "success" and "originate" in low and "fail" not in low and "error" not in low:
        return True, message or "Originate successfully queued"
    if status == "success":
        # Do not treat an unexpected success body as a queued call.
        return False, f"MikoPBX: неожиданный ответ Originate ({message or 'без сообщения'})"
    if status == "error":
        return False, f"MikoPBX отклонила Originate: {message or 'ошибка'}"
    return False, f"MikoPBX: неожиданный ответ ({(message or status or 'пусто')})"


mikopbx_channel = MikoPbxCallChannel()
