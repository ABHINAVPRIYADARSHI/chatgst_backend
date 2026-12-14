"""Meta WhatsApp Cloud API webhook router."""
import logging
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.db import get_db
from app.models import WhatsAppProcessedMessage
from app.services.whatsapp import verify_signature
from app.services.whatsapp_bot import handle_incoming_message

logger = logging.getLogger("chatgst.routers.whatsapp")

router = APIRouter(prefix="/whatsapp", tags=["whatsapp"])


@router.get("/webhook", response_class=PlainTextResponse)
def verify_webhook(
    hub_mode: str = Query(default="", alias="hub.mode"),
    hub_verify_token: str = Query(default="", alias="hub.verify_token"),
    hub_challenge: str = Query(default="", alias="hub.challenge"),
):
    """Meta webhook verification handshake."""
    settings = get_settings()
    if hub_mode == "subscribe" and settings.WHATSAPP_VERIFY_TOKEN and hub_verify_token == settings.WHATSAPP_VERIFY_TOKEN:
        return PlainTextResponse(content=hub_challenge, status_code=200)
    raise HTTPException(status_code=403, detail="Webhook verification failed")


@router.post("/webhook")
async def receive_webhook(
    request: Request,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
):
    """Receive inbound WhatsApp Cloud API events, deduplicate, and process asynchronously."""
    settings = get_settings()
    raw_body = await request.body()
    sig = request.headers.get("X-Hub-Signature-256")

    if not verify_signature(raw_body, sig, settings.WHATSAPP_APP_SECRET):
        raise HTTPException(status_code=403, detail="Invalid webhook signature")

    payload = await request.json()
    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value", {})
            for msg in value.get("messages", []):
                wa_id = msg.get("id")
                if wa_id:
                    if db.get(WhatsAppProcessedMessage, wa_id) is not None:
                        continue
                    db.add(WhatsAppProcessedMessage(wa_message_id=wa_id))
                    db.commit()
                background_tasks.add_task(handle_incoming_message, msg)

    return {"status": "ok"}
