"""Internal endpoints — not for public use. Protected by X-Internal-Secret header.
Called by Supabase pg_cron via net.http_post() on a schedule.
"""
import logging

from fastapi import APIRouter, Header, HTTPException

from app.core.config import get_settings

router = APIRouter(tags=["internal"])
log = logging.getLogger("chatgst.internal")
settings = get_settings()


@router.post("/internal/poll-news")
def trigger_news_poll(x_internal_secret: str = Header(...)):
    if x_internal_secret != settings.SUPABASE_CRON_INTERNAL_SECRET:
        raise HTTPException(status_code=403, detail="Forbidden")
    from app.services.news_poller import poll_once
    stats = poll_once()
    log.info("manual news poll triggered: %s", stats)
    return {"ok": True, "stats": stats}
