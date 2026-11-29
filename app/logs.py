"""Application event logging: JSON-lines file with rotation.

日志写入 data/logs/autolist.log（10MB × 5 轮转），每行一条结构化 JSON，
供“日志”页面与后续排查使用；容器 stdout 不受影响。
"""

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

# 允许通过 logger.info(..., extra={...}) 携带的结构化字段白名单。
_EVENT_FIELDS = (
    "task_id", "rank", "movie", "site", "candidate_id", "status",
    "total", "completed", "matched", "results", "kept", "excluded",
    "reason", "detail", "count", "error", "duration_ms", "hash", "submitted", "skipped",
    "stage", "trigger",
)


TRACEBACK_HEAD, TRACEBACK_TAIL = 300, 1700


def _traceback_text(text: str) -> str:
    """异常堆栈过长时保留开头和结尾：真正的原因（异常类型与信息）在最后，只留开头会看不到。"""
    if len(text) <= TRACEBACK_HEAD + TRACEBACK_TAIL:
        return text
    return f"{text[:TRACEBACK_HEAD]}\n  ...（中间省略）...\n{text[-TRACEBACK_TAIL:]}"


class JsonLineFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "event": sanitize_sensitive_text(record.getMessage(), 1000),
        }
        for key in _EVENT_FIELDS:
            value = getattr(record, key, None)
            if value is not None:
                if isinstance(value, str):
                    payload[key] = sanitize_sensitive_text(value, 1000)
                else:
                    payload[key] = value
        if record.exc_info:
            payload["error"] = sanitize_sensitive_text(_traceback_text(self.formatException(record.exc_info)), 2100)
        return json.dumps(payload, ensure_ascii=False)


_TOKEN_QUERY = re.compile(r"([?&]token=)[^&\s\"]+")
_HEALTH_ACCESS = re.compile(r'"GET /api/health(?:\?[^"]*)? HTTP/[^"]+" 200\b')


class RedactTokenFilter(logging.Filter):
    """访问日志里的请求地址可能带事件密钥（?token=…），写出前遮掉。"""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(_TOKEN_QUERY.sub(r"\1***", arg) if isinstance(arg, str) else arg for arg in record.args)
        return True


class HealthCheckFilter(logging.Filter):
    """过滤容器健康探针的常规 GET /api/health 200 访问日志，保留异常响应与其他接口日志。"""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) >= 5:
            _, method, full_path, _, status_code = args[:5]
            path = str(full_path).split("?", 1)[0]
            try:
                is_200 = int(status_code) == 200
            except (TypeError, ValueError):
                is_200 = False
            return not (method == "GET" and path == "/api/health" and is_200)
        return not _HEALTH_ACCESS.search(record.getMessage())


def _install_access_log_filters() -> None:
    access = logging.getLogger("uvicorn.access")
    if not any(isinstance(item, RedactTokenFilter) for item in access.filters):
        access.addFilter(RedactTokenFilter())
    if not any(isinstance(item, HealthCheckFilter) for item in access.filters):
        access.addFilter(HealthCheckFilter())


def configure_logging() -> None:
    """幂等初始化文件日志；data_dir 变更（测试）后重新指向新目录。"""
    global _configured
    _install_access_log_filters()
    logs_dir = Path(settings.data_dir) / "logs"
    try:
        logs_dir.mkdir(parents=True, exist_ok=True)
        handler = logging.handlers.RotatingFileHandler(
            logs_dir / "autolist.log",
            maxBytes=10 * 1024 * 1024,
            backupCount=5,
            encoding="utf-8",
        )
    except OSError:
        # 数据目录不可写时静默降级：应用日志缺文件不影响功能。
        return
    handler.setFormatter(JsonLineFormatter())
    logger = logging.getLogger("autolist")
    logger.setLevel(logging.INFO)
    for old_handler in logger.handlers[:]:
        logger.removeHandler(old_handler)
        old_handler.close()
    logger.addHandler(handler)
    logger.propagate = False
    _configured = True


def event_logger() -> logging.Logger:
    if not _configured:
        configure_logging()
    return logging.getLogger("autolist")
