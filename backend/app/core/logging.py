"""Structured JSON logging with secret redaction."""
import json
import logging
import re
import sys
from datetime import datetime, timezone

SENSITIVE_KEY_RE = re.compile(r"(password|passwd|secret|token|cookie|authorization|api[_-]?key|card|^connection$|^connection_encrypted$|^credentials$|^connection_(state|error|type)$|rtsp)", re.I)
SENSITIVE_VALUE_PATTERNS = [
    re.compile(r"(?i)(password|passwd|secret|token|authorization|cookie|api[_-]?key)=([^\s&;,]+)"),
    re.compile(r"(?i)rtsp://[^\s\"']+"),
    re.compile(r"\b\d{4,}\b(?=\s*$)"),
]


def redact_text(value: str) -> str:
    out = value
    for pattern in SENSITIVE_VALUE_PATTERNS:
        out = pattern.sub(lambda m: (m.group(1) + "=***") if m.lastindex else "***", out)
    return out


def sanitize(obj, depth: int = 0):
    if depth > 8:
        return "..."
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            key = str(k)
            # Whole-object redaction for credential/connection payloads; for row snapshots (state, last_error,
            # connection_state) only credential-like keys are redacted so audit data stays readable and safe.
            out[key] = "***" if SENSITIVE_KEY_RE.search(key) else sanitize(v, depth + 1)
        return out
    if isinstance(obj, (list, tuple)):
        return [sanitize(v, depth + 1) for v in obj]
    if isinstance(obj, str):
        return redact_text(obj)
    return obj


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": redact_text(record.getMessage()),
        }
        for key in ("request_id", "correlation_id", "user_id", "role", "path", "method", "status"):
            val = getattr(record, key, None)
            if val is not None:
                payload[key] = val
        if record.exc_info:
            payload["exc"] = redact_text(self.formatException(record.exc_info))
        return json.dumps(sanitize(payload), ensure_ascii=False)


def configure_logging(level: int = logging.INFO) -> None:
    root = logging.getLogger()
    if any(isinstance(h.formatter, JsonFormatter) for h in root.handlers):
        return
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    root.handlers = [handler]
    root.setLevel(level)
    for noisy in ("uvicorn.access", "sqlalchemy.engine", "httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
