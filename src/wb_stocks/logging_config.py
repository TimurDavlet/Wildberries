from __future__ import annotations

import json
import logging
import logging.handlers
from pathlib import Path
from typing import Any

from .config import Settings

_SENSITIVE_NAMES = ("authorization", "token", "secret", "cookie", "api-key", "api_key")


def redact(value: Any, token: str | None = None) -> Any:
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            if any(name in str(key).lower() for name in _SENSITIVE_NAMES):
                result[key] = "<redacted>"
            else:
                result[key] = redact(item, token)
        return result
    if isinstance(value, list):
        return [redact(item, token) for item in value]
    if isinstance(value, tuple):
        return tuple(redact(item, token) for item in value)
    if isinstance(value, str) and token:
        return value.replace(token, "<redacted>")
    return value


def log_event(logger: logging.Logger, level: int, event: str, **fields: Any) -> None:
    logger.log(level, json.dumps({"event": event, **fields}, ensure_ascii=False, default=str))


class RedactionFilter(logging.Filter):
    def __init__(self, token: str | None) -> None:
        super().__init__()
        self.token = token

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = redact(record.msg, self.token)
        if record.args:
            record.args = redact(record.args, self.token)
        if record.exc_info:
            exception_text = logging.Formatter().formatException(record.exc_info)
            record.exc_text = redact(exception_text, self.token)
            record.exc_info = None
        elif record.exc_text:
            record.exc_text = redact(record.exc_text, self.token)
        return True


def configure_logging(settings: Settings) -> logging.Logger:
    logger = logging.getLogger("wb_stocks")
    logger.setLevel(getattr(logging, settings.log_level.upper(), logging.INFO))
    logger.propagate = False
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()

    formatter = logging.Formatter("%(message)s")
    redaction = RedactionFilter(settings.token)
    stream = logging.StreamHandler()
    stream.setFormatter(formatter)
    stream.addFilter(redaction)
    logger.addHandler(stream)

    log_path = Path(settings.log_file)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    file_handler = logging.handlers.RotatingFileHandler(
        log_path,
        maxBytes=settings.log_max_bytes,
        backupCount=settings.log_backup_count,
        encoding="utf-8",
    )
    file_handler.setFormatter(formatter)
    file_handler.addFilter(redaction)
    logger.addHandler(file_handler)
    logging.raiseExceptions = False
    return logger
