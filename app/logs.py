"""Application event logging: JSON-lines file with rotation."""
from __future__ import annotations
import json
import logging
import logging.handlers
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from .config import settings
from .security import sanitize_sensitive_text
_configured = False
_EVENT_FIELDS = (
    "task_id", "rank", "movie", "site", "candidate_id", "status", "total", "completed", "matched", "results",
    "kept", "excluded", "reason", "detail", "count", "error", "duration_ms", "hash", "submitted", "skipped", "stage", "trigger",
)
TRACEBACK_HEAD, TRACEBACK_TAIL = 300, 1700
_TOKEN_QUERY = re.compile(r"([?&]token=)[^&\s\"]+")
_HEALTH_ACCESS = re.compile(r'"GET /api/health(?:\?[^"]*)? HTTP/[^"]+" 200\b')
def _traceback_text(text: str) -> str:
    return text if len(text) <= TRACEBACK_HEAD + TRACEBACK_TAIL else f"{text[:TRACEBACK_HEAD]}\n  ...（中间省略）...\n{text[-TRACEBACK_TAIL:]}"
class JsonLineFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {"ts": datetime.now(timezone.utc).isoformat(), "level": record.levelname, "event": sanitize_sensitive_text(record.getMessage(), 1000)}
        for key in _EVENT_FIELDS:
            if (value := getattr(record, key, None)) is not None:
                payload[key] = sanitize_sensitive_text(value, 1000) if isinstance(value, str) else value
        if record.exc_info:
            payload["error"] = sanitize_sensitive_text(_traceback_text(self.formatException(record.exc_info)), 2100)
        return json.dumps(payload, ensure_ascii=False)
class RedactTokenFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(_TOKEN_QUERY.sub(r"\1***", a) if isinstance(a, str) else a for a in record.args)
        return True
class HealthCheckFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple) and len(record.args) >= 5:
            _, method, full_path, _, status_code = record.args[:5]
            try:
                return not (method == "GET" and str(full_path).split("?", 1)[0] == "/api/health" and int(status_code) == 200)
            except (TypeError, ValueError):
                return True
        return not _HEALTH_ACCESS.search(record.getMessage())
def _install_access_log_filters() -> None:
    access = logging.getLogger("uvicorn.access")
    for cls in (RedactTokenFilter, HealthCheckFilter):
        if not any(isinstance(item, cls) for item in access.filters):
            access.addFilter(cls())
def configure_logging() -> None:
    global _configured
    _install_access_log_filters()
    logs_dir = Path(settings.data_dir) / "logs"
    try:
        logs_dir.mkdir(parents=True, exist_ok=True)
        handler = logging.handlers.RotatingFileHandler(logs_dir / "autolist.log", maxBytes=10 * 1024 * 1024, backupCount=5, encoding="utf-8")
    except OSError:
        return
    handler.setFormatter(JsonLineFormatter())
    logger = logging.getLogger("autolist")
    logger.setLevel(logging.INFO)
    for old in logger.handlers[:]:
        logger.removeHandler(old)
        old.close()
    logger.addHandler(handler)
    logger.propagate = False
    _configured = True
def event_logger() -> logging.Logger:
    if not _configured:
        configure_logging()
    return logging.getLogger("autolist")
