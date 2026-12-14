"""Centralized logging configuration, request context propagation, and @log_service decorator."""
from __future__ import annotations

import functools
import inspect
import json
import logging
import logging.config
import sys
import time
from contextvars import ContextVar
from datetime import datetime, timezone
from typing import Any, Callable

from fastapi import HTTPException

request_id_var: ContextVar[str] = ContextVar("request_id", default="-")
user_id_var: ContextVar[int | str] = ContextVar("user_id", default="-")

_SENSITIVE_KEYS = ("password", "passwd", "secret", "token", "api_key", "apikey", "otp", "authorization", "key")
_STANDARD_ATTRS = frozenset(logging.LogRecord("", 0, "", 0, "", (), None).__dict__.keys()) | {
    "message",
    "asctime",
    "request_id",
    "user_id",
}


class ContextFilter(logging.Filter):
    """Injects request_id and user_id from ContextVars onto every LogRecord."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = request_id_var.get()
        record.user_id = user_id_var.get()
        return True


def _extract_extras(record: logging.LogRecord) -> dict[str, Any]:
    extras: dict[str, Any] = {}
    for k, v in record.__dict__.items():
        if k not in _STANDARD_ATTRS and not k.startswith("_"):
            extras[k] = v
    return extras


class JsonFormatter(logging.Formatter):
    """Single-line JSON formatter for production container logs (Coolify/Docker)."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "request_id": getattr(record, "request_id", "-"),
            "user_id": getattr(record, "user_id", "-"),
        }
        extras = _extract_extras(record)
        if extras:
            payload.update(extras)
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str, ensure_ascii=False)


class DevFormatter(logging.Formatter):
    """Human-readable formatter for local development."""

    def format(self, record: logging.LogRecord) -> str:
        ts = datetime.fromtimestamp(record.created).strftime("%H:%M:%S")
        rid = getattr(record, "request_id", "-")
        uid = getattr(record, "user_id", "-")
        base = f"{ts} | {record.levelname:<7} | rid={rid} uid={uid} | {record.name} | {record.getMessage()}"
        extras = _extract_extras(record)
        if extras:
            extra_str = " ".join(f"{k}={v}" for k, v in extras.items())
            base = f"{base} | {extra_str}"
        if record.exc_info:
            base = f"{base}\n{self.formatException(record.exc_info)}"
        return base


def setup_logging(level: str = "INFO", is_prod: bool = False) -> None:
    """Configure root and application loggers once at startup."""
    normalized_level = (level or "INFO").upper()
    formatter_name = "json" if is_prod else "dev"

    logging.config.dictConfig(
        {
            "version": 1,
            "disable_existing_loggers": False,
            "filters": {
                "context": {"()": "app.core.logging.ContextFilter"},
            },
            "formatters": {
                "json": {"()": "app.core.logging.JsonFormatter"},
                "dev": {"()": "app.core.logging.DevFormatter"},
            },
            "handlers": {
                "stdout": {
                    "class": "logging.StreamHandler",
                    "stream": sys.stdout,
                    "formatter": formatter_name,
                    "filters": ["context"],
                },
            },
            "root": {
                "level": normalized_level,
                "handlers": ["stdout"],
            },
            "loggers": {
                "chatgst": {"level": normalized_level, "propagate": True},
                "app": {"level": normalized_level, "propagate": True},
                "uvicorn": {"level": "INFO", "propagate": True},
                "uvicorn.error": {"level": "INFO", "propagate": True},
                # Request middleware logs every HTTP call with request_id & duration_ms
                "uvicorn.access": {"level": "WARNING", "propagate": True},
                "httpx": {"level": "WARNING", "propagate": True},
                "httpcore": {"level": "WARNING", "propagate": True},
                "botocore": {"level": "WARNING", "propagate": True},
                "boto3": {"level": "WARNING", "propagate": True},
                "sqlalchemy.engine": {"level": "WARNING", "propagate": True},
            },
        }
    )


def _redact_value(name: str, value: Any) -> Any:
    lower = name.lower()
    if any(s in lower for s in _SENSITIVE_KEYS):
        return "***"
    text = repr(value)
    return text if len(text) <= 120 else text[:117] + "..."


def _summarize_call(fn: Callable[..., Any], args: tuple[Any, ...], kwargs: dict[str, Any]) -> dict[str, Any]:
    try:
        bound = inspect.signature(fn).bind_partial(*args, **kwargs)
    except TypeError:
        return {}
    return {
        k: _redact_value(k, v)
        for k, v in bound.arguments.items()
        if k not in ("self", "cls", "db", "session")
    }


def log_service(
    service_name: str | None = None,
    *,
    log_args: bool = False,
    level: int = logging.INFO,
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Decorator that logs service calls with duration_ms and error details.

    Supports both async and sync functions. Raises are logged with duration_ms:
    - HTTPException -> WARNING (status_code + detail, no noisy traceback)
    - Unexpected Exception -> ERROR with full traceback (exc_info=True)
    """

    def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
        logger_name = service_name or f"chatgst.services.{fn.__module__.rsplit('.', 1)[-1]}"
        svc_logger = logging.getLogger(logger_name)
        op_name = fn.__name__

        def _extra(duration_ms: float | None = None, **kw: Any) -> dict[str, Any]:
            data: dict[str, Any] = {"service": logger_name, "operation": op_name}
            if duration_ms is not None:
                data["duration_ms"] = round(duration_ms, 2)
            data.update(kw)
            return data

        if inspect.iscoroutinefunction(fn):

            @functools.wraps(fn)
            async def async_wrapper(*args: Any, **kwargs: Any) -> Any:
                start_extra = _extra(call_args=_summarize_call(fn, args, kwargs)) if log_args else _extra()
                svc_logger.debug("Service call started: %s", op_name, extra=start_extra)
                t0 = time.perf_counter()
                try:
                    result = await fn(*args, **kwargs)
                except HTTPException as exc:
                    ms = (time.perf_counter() - t0) * 1000
                    svc_logger.warning(
                        "Service call HTTP %s: %s (%s)",
                        exc.status_code,
                        op_name,
                        exc.detail,
                        extra=_extra(ms, status_code=exc.status_code),
                    )
                    raise
                except Exception as exc:
                    ms = (time.perf_counter() - t0) * 1000
                    svc_logger.error(
                        "Service call failed: %s (%s: %s)",
                        op_name,
                        type(exc).__name__,
                        exc,
                        exc_info=True,
                        extra=_extra(ms, error_type=type(exc).__name__),
                    )
                    raise
                ms = (time.perf_counter() - t0) * 1000
                svc_logger.log(level, "Service call completed: %s", op_name, extra=_extra(ms))
                return result

            return async_wrapper

        @functools.wraps(fn)
        def sync_wrapper(*args: Any, **kwargs: Any) -> Any:
            start_extra = _extra(call_args=_summarize_call(fn, args, kwargs)) if log_args else _extra()
            svc_logger.debug("Service call started: %s", op_name, extra=start_extra)
            t0 = time.perf_counter()
            try:
                result = fn(*args, **kwargs)
            except HTTPException as exc:
                ms = (time.perf_counter() - t0) * 1000
                svc_logger.warning(
                    "Service call HTTP %s: %s (%s)",
                    exc.status_code,
                    op_name,
                    exc.detail,
                    extra=_extra(ms, status_code=exc.status_code),
                )
                raise
            except Exception as exc:
                ms = (time.perf_counter() - t0) * 1000
                svc_logger.error(
                    "Service call failed: %s (%s: %s)",
                    op_name,
                    type(exc).__name__,
                    exc,
                    exc_info=True,
                    extra=_extra(ms, error_type=type(exc).__name__),
                )
                raise
            ms = (time.perf_counter() - t0) * 1000
            svc_logger.log(level, "Service call completed: %s", op_name, extra=_extra(ms))
            return result

        return sync_wrapper

    return decorator
