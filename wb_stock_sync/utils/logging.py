import json
import logging
import re
from contextvars import ContextVar
from datetime import UTC, datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any
from urllib.parse import quote, quote_plus

cycle_id: ContextVar[int | None] = ContextVar("cycle_id", default=None)
MASK = "***"
_SECRET_FIELD = (
    r"(?:[\w-]*(?:token|secret|password|credential|(?:api|access|private)[ _-]?key|session[_-]?id)s?"
    r"|(?:proxy[_-]?)?authorization|(?:set[_-]?)?cookies?|signature|session|pwd)"
)
_QUOTED = re.compile(
    rf'(["\']{_SECRET_FIELD}["\']\s*:\s*)(?:"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\')',
    re.IGNORECASE,
)
_COMPOSITE = re.compile(rf'(["\']{_SECRET_FIELD}["\']\s*:\s*)[{{\[].*', re.IGNORECASE | re.DOTALL)
_HEADER = re.compile(
    r"(\b(?:[-\w]*authorization|[-\w]*cookie)[ \t]*[:=][ \t]*)[^\r\n]*",
    re.IGNORECASE,
)
_ASSIGNMENT = re.compile(
    rf"(\b{_SECRET_FIELD}\b\s*[=:]\s*)(?:\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'|[^\s&,;}}\]]+)",
    re.IGNORECASE,
)
_BEARER = re.compile(r"(\bBearer\s+)[^\s,;]+", re.IGNORECASE)
_USERINFO = re.compile(r"(https?://)[^\s/@]+@", re.IGNORECASE)
_KEY = re.compile(_SECRET_FIELD, re.IGNORECASE)


def redact(value: Any, secrets: tuple[str, ...] = ()) -> Any:
    if isinstance(value, dict):
        return {
            redact(str(key), secrets): MASK if _KEY.fullmatch(str(key)) else redact(item, secrets)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [redact(item, secrets) for item in value]
    if value is None or isinstance(value, (int, float, bool)):
        return value
    text = str(value)
    for secret in secrets:
        if secret:
            for variant in {secret, quote(secret, safe=""), quote_plus(secret)}:
                text = text.replace(variant, MASK)
    text = _QUOTED.sub(r'\1"***"', text)
    text = _COMPOSITE.sub(r'\1"***"', text)
    text = _HEADER.sub(r"\1***", text)
    text = _ASSIGNMENT.sub(r"\1***", text)
    text = _BEARER.sub(r"\1***", text)
    return _USERINFO.sub(r"\1***@", text)


class TokenMaskingFormatter(logging.Formatter):
    """Redact labelled secrets and configured secret values, including tracebacks."""

    def __init__(self, fmt: str | None = None, *, secrets: tuple[str, ...] = ()):
        super().__init__(fmt)
        self.secrets = secrets

    def format(self, record: logging.LogRecord) -> str:
        # Don't dump source lines of an exception (they may contain literals not in the message).
        message = redact(record.getMessage(), self.secrets)
        clean = logging.makeLogRecord(
            {
                **record.__dict__,
                "msg": message,
                "args": (),
                "exc_info": None,
                "exc_text": None,
                "stack_info": None,
            }
        )
        if record.exc_info and record.exc_info[1] is not None:
            error = record.exc_info[1]
            clean.msg += f"\n{type(error).__name__}: {redact(str(error), self.secrets)}"
        return redact(super().format(clean), self.secrets)


class JSONLinesFormatter(TokenMaskingFormatter):
    """JSON-lines formatter with token masking."""

    def format(self, record: logging.LogRecord) -> str:
        # First get the masked message from parent
        masked_message = super().format(record)
        log_obj = {
            "timestamp": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            "level": record.levelname,
            "logger": record.name,
            "message": masked_message,
            "cycle_id": cycle_id.get(),
        }
        # Add extra fields
        for key, value in record.__dict__.items():
            if key not in {
                "name",
                "msg",
                "args",
                "levelname",
                "levelno",
                "pathname",
                "filename",
                "module",
                "lineno",
                "funcName",
                "created",
                "msecs",
                "relativeCreated",
                "thread",
                "threadName",
                "processName",
                "process",
                "message",
                "exc_info",
                "exc_text",
                "stack_info",
            }:
                log_obj[redact(key, self.secrets)] = (
                    MASK if _KEY.fullmatch(key) else redact(value, self.secrets)
                )
        return json.dumps(log_obj, ensure_ascii=False)


def setup_logging(
    log_path: Path,
    level: str = "INFO",
    *,
    secrets: tuple[str, ...] = (),
) -> logging.Logger:
    """Configure application logging."""
    log_path.parent.mkdir(parents=True, exist_ok=True)

    logger = logging.getLogger("wb_stock_sync")
    logger.setLevel(getattr(logging, level.upper()))
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()
    logger.propagate = False

    # File handler - JSON lines
    file_handler = RotatingFileHandler(
        log_path, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8"
    )
    file_handler.setFormatter(JSONLinesFormatter(secrets=secrets))
    logger.addHandler(file_handler)

    # Console handler - human readable
    console_handler = logging.StreamHandler()
    console_handler.setFormatter(
        TokenMaskingFormatter(
            "%(asctime)s | %(levelname)-8s | %(name)s | %(message)s", secrets=secrets
        )
    )
    logger.addHandler(console_handler)

    # Silence noisy loggers
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)

    return logger


def get_logger(name: str) -> logging.Logger:
    """Get logger instance."""
    return logging.getLogger(name if name.startswith("wb_stock_sync.") else f"wb_stock_sync.{name}")


def _http_fields(fields: dict, secrets: tuple[str, ...]) -> dict:
    """Prepare HTTP log extras: redact secrets, keep full request/response bodies."""
    return redact(fields, secrets)


def log_http_request(
    logger: logging.Logger,
    method: str,
    url: str,
    *,
    secrets: tuple[str, ...] = (),
    **kwargs: Any,
) -> None:
    """Log HTTP request with masked sensitive data."""
    if logger.isEnabledFor(logging.INFO):
        logger.info(
            "HTTP Request", extra=_http_fields({"method": method, "url": url, **kwargs}, secrets)
        )


def log_http_response(
    logger: logging.Logger,
    status: int | None,
    *,
    secrets: tuple[str, ...] = (),
    **kwargs: Any,
) -> None:
    """Log HTTP response."""
    level = logging.WARNING if status is None or status >= 300 else logging.INFO
    if logger.isEnabledFor(level):
        logger.log(
            level, "HTTP Response", extra=_http_fields({"status": status, **kwargs}, secrets)
        )
