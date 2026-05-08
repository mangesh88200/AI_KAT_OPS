"""
Central logging configuration.

Production defaults:
- Log to stdout (best for container/Grafana Loki scraping)
- JSON formatting (easy querying in Grafana)

Call `setup_logging()` once at process start (API and worker).
Then in modules use: `import logging; logger = logging.getLogger(__name__)`.
"""

import json
import logging
import os
import sys
import traceback
from datetime import datetime, timezone
from typing import Any

_CONFIGURED = False


def _truthy(val: str | None) -> bool:
    if val is None:
        return False
    return val.strip().lower() in {"1", "true", "yes", "y", "on"}


def _level_from_env() -> int:
    raw = (os.getenv("LOG_LEVEL") or "INFO").strip().upper()
    return getattr(logging, raw, logging.INFO)


class JsonFormatter(logging.Formatter):
    def __init__(self, *, service_name: str | None = None):
        super().__init__()
        self._service_name = service_name

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }

        if self._service_name:
            payload["service"] = self._service_name

        payload["pid"] = record.process

        # Include extra fields passed via logger.*(..., extra={...})
        reserved = {
            "name",
            "msg",
            "args",
            "levelname",
            "levelno",
            "pathname",
            "filename",
            "module",
            "exc_info",
            "exc_text",
            "stack_info",
            "lineno",
            "funcName",
            "created",
            "msecs",
            "relativeCreated",
            "thread",
            "threadName",
            "processName",
            "process",
        }
        for k, v in record.__dict__.items():
            if k in reserved or k.startswith("_"):
                continue
            try:
                json.dumps(v)
                payload[k] = v
            except TypeError:
                payload[k] = repr(v)

        if record.exc_info:
            payload["exc_type"] = getattr(record.exc_info[0], "__name__", "Exception")
            payload["exc"] = "".join(traceback.format_exception(*record.exc_info)).strip()

        return json.dumps(payload, ensure_ascii=False)


def setup_logging(*, service_name: str | None = None) -> None:
    """
    Configure root logging once for the current process.

    Env vars:
    - LOG_LEVEL: INFO/DEBUG/WARNING/ERROR (default INFO)
    - LOG_FORMAT: json|text (default json)
    - LOG_TO_FILE: true/false (default false)
    - LOG_FILE_PATH: path (default webhook.log) if LOG_TO_FILE=true
    """
    global _CONFIGURED
    if _CONFIGURED:
        return

    level = _level_from_env()
    fmt = (os.getenv("LOG_FORMAT") or "json").strip().lower()
    service_name = service_name or (os.getenv("SERVICE_NAME") or "").strip() or None

    root = logging.getLogger()
    root.setLevel(level)

    # Avoid duplicate logging if something already configured handlers (e.g., uvicorn).
    for h in list(root.handlers):
        root.removeHandler(h)

    handlers: list[logging.Handler] = []
    stream_handler = logging.StreamHandler(sys.stdout)
    if fmt == "text":
        stream_handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)s %(name)s - %(message)s")
        )
    else:
        stream_handler.setFormatter(JsonFormatter(service_name=service_name))
    handlers.append(stream_handler)

    if _truthy(os.getenv("LOG_TO_FILE")):
        path = (os.getenv("LOG_FILE_PATH") or "webhook.log").strip()
        file_handler = logging.FileHandler(path)
        if fmt == "text":
            file_handler.setFormatter(
                logging.Formatter("%(asctime)s %(levelname)s %(name)s - %(message)s")
            )
        else:
            file_handler.setFormatter(JsonFormatter(service_name=service_name))
        handlers.append(file_handler)

    for h in handlers:
        root.addHandler(h)

    # Make sure common server loggers flow into root.
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        l = logging.getLogger(name)
        l.handlers = []
        l.propagate = True

    _CONFIGURED = True

