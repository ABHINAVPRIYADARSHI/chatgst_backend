"""Internal endpoints — not for public use. Protected by X-Internal-Secret header.
Called by Supabase pg_cron via net.http_post() on a schedule.
"""
import logging

from fastapi import APIRouter, BackgroundTasks, Header, HTTPException

from app.core.config import get_settings

router = APIRouter(tags=["internal"])
log = logging.getLogger("chatgst.internal")
settings = get_settings()


def _run_poll() -> None:
    """Runs in background after 202 is already returned — avoids pg_net 5s timeout."""
    from app.services.news_poller import poll_once
    stats = poll_once()
    log.info("supabase-cron news poll completed: %s", stats)


@router.post("/internal/poll-news", status_code=202)
def trigger_news_poll(background_tasks: BackgroundTasks, x_internal_secret: str = Header(...)):
    if x_internal_secret != settings.SUPABASE_CRON_INTERNAL_SECRET:
        raise HTTPException(status_code=403, detail="Forbidden")
    background_tasks.add_task(_run_poll)
    return {"ok": True, "message": "poll started"}
