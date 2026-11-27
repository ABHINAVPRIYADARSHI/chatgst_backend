import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIMiddleware
from sqlalchemy import text

from app.core.config import get_settings
from app.db import engine
from app.limiter import limiter
from app.routers import acts, auth, case_law, chat, dispute, documents, forum, reference_data

log = logging.getLogger("chatgst")
settings = get_settings()


@asynccontextmanager
async def lifespan(app: FastAPI):
    poller = None
    if settings.ENABLE_NEWS_POLLER:
        from app.services.news_poller import start_poller
        poller = start_poller()
    yield
    if poller:
        poller.shutdown(wait=False)


app = FastAPI(title="ChatGST API", version="1.0.0", lifespan=lifespan,
              docs_url=None if settings.is_prod else "/docs", redoc_url=None, openapi_url=None if settings.is_prod else "/openapi.json")
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
app.add_middleware(SlowAPIMiddleware)
app.add_middleware(CORSMiddleware, allow_origins=settings.cors_list, allow_credentials=False,
                   allow_methods=["*"], allow_headers=["*"])

for r in (acts.router, documents.router, case_law.router, reference_data.router, auth.router, chat.router, dispute.router, forum.router):
    app.include_router(r, prefix="/api/v1")


@app.get("/healthz")
def healthz():
    with engine.connect() as c:
        c.execute(text("select 1"))
    return {"status": "ok"}
