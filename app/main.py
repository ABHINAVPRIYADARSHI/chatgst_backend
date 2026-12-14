import logging
import time
import uuid
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIMiddleware
from sqlalchemy import text

from app.core.config import get_settings
from app.core.logging import request_id_var, setup_logging, user_id_var
from app.db import engine
from app.limiter import limiter
from app.routers import acts, auth, case_law, chat, dispute, documents, forum, ingest, internal, reference_data, whatsapp

settings = get_settings()
setup_logging(level=settings.LOG_LEVEL, is_prod=settings.is_prod)
log = logging.getLogger("chatgst")


@asynccontextmanager
async def lifespan(app: FastAPI):
    log.info("ChatGST API starting up", extra={"environment": settings.ENVIRONMENT})
    yield
    log.info("ChatGST API shutting down")


app = FastAPI(title="ChatGST API", version="1.0.0", lifespan=lifespan,
              docs_url=None if settings.is_prod else "/docs", redoc_url=None, openapi_url=None if settings.is_prod else "/openapi.json")
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
app.add_middleware(SlowAPIMiddleware)
app.add_middleware(CORSMiddleware, allow_origins=settings.cors_list, allow_credentials=False,
                   allow_methods=["*"], allow_headers=["*"])


@app.middleware("http")
async def request_logging_middleware(request: Request, call_next):
    rid = request.headers.get("X-Request-ID") or uuid.uuid4().hex[:12]
    rid_token = request_id_var.set(rid)
    uid_token = user_id_var.set("-")
    t0 = time.perf_counter()
    client_ip = request.client.host if request.client else "-"
    path = request.url.path
    method = request.method

    try:
        response = await call_next(request)
    except Exception:
        ms = round((time.perf_counter() - t0) * 1000, 2)
        log.exception(
            "Unhandled exception: %s %s",
            method,
            path,
            extra={"method": method, "path": path, "status_code": 500, "duration_ms": ms, "client_ip": client_ip},
        )
        response = JSONResponse(status_code=500, content={"detail": "Internal server error", "request_id": rid})
    else:
        ms = round((time.perf_counter() - t0) * 1000, 2)
        status_code = response.status_code
        level = logging.DEBUG if path == "/healthz" and status_code < 400 else (
            logging.ERROR if status_code >= 500 else (logging.WARNING if status_code >= 400 else logging.INFO)
        )
        log.log(
            level,
            "%s %s -> %s (%.2fms)",
            method,
            path,
            status_code,
            ms,
            extra={"method": method, "path": path, "status_code": status_code, "duration_ms": ms, "client_ip": client_ip},
        )
    finally:
        response.headers["X-Request-ID"] = rid
        user_id_var.reset(uid_token)
        request_id_var.reset(rid_token)

    return response


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    rid = request_id_var.get()
    log.exception(
        "Unhandled route exception: %s %s",
        request.method,
        request.url.path,
        exc_info=exc,
        extra={"method": request.method, "path": request.url.path, "status_code": 500},
    )
    return JSONResponse(status_code=500, content={"detail": "Internal server error", "request_id": rid})

for r in (acts.router, documents.router, case_law.router, reference_data.router, auth.router, chat.router, dispute.router, forum.router, ingest.router, internal.router, whatsapp.router):
    app.include_router(r, prefix="/api/v1")


@app.get("/healthz")
def healthz():
    with engine.connect() as c:
        c.execute(text("select 1"))
    return {"status": "ok"}
