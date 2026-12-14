"""Unit tests for centralized logging, @log_service decorator, and request middleware."""
import asyncio
import json
import logging
import unittest

from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.core.logging import (
    ContextFilter,
    DevFormatter,
    JsonFormatter,
    log_service,
    request_id_var,
    setup_logging,
    user_id_var,
)


class _MemoryHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


class LoggingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.handler = _MemoryHandler()
        self.handler.addFilter(ContextFilter())
        self.logger = logging.getLogger("chatgst.services.test_unit")
        self.logger.setLevel(logging.DEBUG)
        self.logger.propagate = False
        self.logger.handlers = [self.handler]

    def tearDown(self) -> None:
        self.logger.handlers.clear()

    def test_json_and_dev_formatters_include_context_and_extras(self) -> None:
        rid_tok = request_id_var.set("req-abc123")
        uid_tok = user_id_var.set(42)
        try:
            self.logger.info("hello world", extra={"duration_ms": 12.5, "status_code": 200})
        finally:
            user_id_var.reset(uid_tok)
            request_id_var.reset(rid_tok)

        self.assertEqual(len(self.handler.records), 1)
        rec = self.handler.records[0]

        parsed = json.loads(JsonFormatter().format(rec))
        self.assertEqual(parsed["level"], "INFO")
        self.assertEqual(parsed["message"], "hello world")
        self.assertEqual(parsed["request_id"], "req-abc123")
        self.assertEqual(parsed["user_id"], 42)
        self.assertEqual(parsed["duration_ms"], 12.5)
        self.assertEqual(parsed["status_code"], 200)

        dev_line = DevFormatter().format(rec)
        self.assertIn("rid=req-abc123", dev_line)
        self.assertIn("uid=42", dev_line)
        self.assertIn("duration_ms=12.5", dev_line)

    def test_log_service_sync_success_http_error_and_crash(self) -> None:
        @log_service("chatgst.services.test_unit", log_args=True)
        def ok_fn(name: str, api_key: str) -> str:
            return f"hi {name}"

        @log_service("chatgst.services.test_unit")
        def http_err_fn() -> None:
            raise HTTPException(status_code=404, detail="Not found")

        @log_service("chatgst.services.test_unit")
        def crash_fn() -> None:
            raise RuntimeError("boom")

        self.assertEqual(ok_fn("alice", api_key="supersecret"), "hi alice")
        with self.assertRaises(HTTPException):
            http_err_fn()
        with self.assertRaises(RuntimeError):
            crash_fn()

        msgs = [(r.levelname, r.getMessage(), getattr(r, "args", None)) for r in self.handler.records]
        # Debug start + Info completion for ok_fn
        self.assertEqual(msgs[0][0], "DEBUG")
        self.assertEqual(self.handler.records[0].__dict__["call_args"], {"name": "'alice'", "api_key": "***"})
        self.assertEqual(msgs[1][0], "INFO")
        self.assertIn("completed: ok_fn", msgs[1][1])
        self.assertGreaterEqual(self.handler.records[1].__dict__["duration_ms"], 0)

        # HTTPException -> WARNING
        warn_rec = next(r for r in self.handler.records if r.levelname == "WARNING")
        self.assertIn("HTTP 404: http_err_fn", warn_rec.getMessage())
        self.assertIsNone(warn_rec.exc_info)

        # Unexpected exception -> ERROR with exc_info
        err_rec = next(r for r in self.handler.records if r.levelname == "ERROR")
        self.assertIn("failed: crash_fn", err_rec.getMessage())
        self.assertIsNotNone(err_rec.exc_info)

    def test_log_service_async_success_and_error(self) -> None:
        @log_service("chatgst.services.test_unit")
        async def async_ok(x: int) -> int:
            return x * 2

        @log_service("chatgst.services.test_unit")
        async def async_fail() -> None:
            raise ValueError("bad value")

        res = asyncio.run(async_ok(5))
        self.assertEqual(res, 10)
        with self.assertRaises(ValueError):
            asyncio.run(async_fail())

        levels = [r.levelname for r in self.handler.records]
        self.assertIn("INFO", levels)
        self.assertIn("ERROR", levels)

    def test_middleware_sets_request_id_and_logs_request(self) -> None:
        from app.main import app

        setup_logging(level="INFO", is_prod=False)
        client = TestClient(app, raise_server_exceptions=False)

        # Verify incoming X-Request-ID is echoed back
        resp = client.get("/docs", headers={"X-Request-ID": "custom-rid-99"})
        self.assertEqual(resp.headers.get("X-Request-ID"), "custom-rid-99")

        # Verify generated X-Request-ID when omitted
        resp2 = client.get("/nonexistent-route-for-logging-test")
        self.assertEqual(resp2.status_code, 404)
        self.assertTrue(resp2.headers.get("X-Request-ID"))


if __name__ == "__main__":
    unittest.main()
