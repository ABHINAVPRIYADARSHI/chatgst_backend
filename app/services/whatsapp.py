"""Meta WhatsApp Cloud API client and message formatting helpers."""
import hashlib
import hmac
import logging
import re
import httpx

from app.core.config import get_settings
from app.core.logging import log_service
from app.services.notifier import normalize_phone

logger = logging.getLogger("chatgst.services.whatsapp")

MAX_TEXT_LEN = 4000  # Meta hard limit is 4096


def verify_signature(raw_body: bytes, signature_header: str | None, app_secret: str) -> bool:
    """Verify Meta X-Hub-Signature-256 header against raw request body."""
    if not app_secret:
        return True
    if not signature_header or not signature_header.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(app_secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature_header.strip())


def normalize_wa_phone(raw_from: str) -> str:
    """Normalize WhatsApp sender ID (digits) to E.164 (+91XXXXXXXXXX for Indian numbers)."""
    digits = re.sub(r"\D", "", raw_from or "")
    if not digits:
        raise ValueError("Empty WhatsApp phone number")
    try:
        return normalize_phone(digits)
    except ValueError:
        return f"+{digits}"


def to_wa_recipient(phone_number: str) -> str:
    """Convert stored E.164 phone number (+91...) to digits-only format expected by Meta Graph API."""
    return re.sub(r"\D", "", phone_number)


def split_message(text: str, limit: int = MAX_TEXT_LEN) -> list[str]:
    """Split long text into WhatsApp-safe chunks at paragraph or line boundaries."""
    text = (text or "").strip()
    if not text:
        return []
    if len(text) <= limit:
        return [text]

    chunks: list[str] = []
    remaining = text
    while len(remaining) > limit:
        window = remaining[:limit]
        split_at = window.rfind("\n\n")
        if split_at < limit // 3:
            split_at = window.rfind("\n")
        if split_at < limit // 3:
            split_at = window.rfind(" ")
        if split_at <= 0:
            split_at = limit
        chunks.append(remaining[:split_at].rstrip())
        remaining = remaining[split_at:].lstrip()
    if remaining:
        chunks.append(remaining)
    return chunks


async def _post_graph(payload: dict) -> bool:
    """Send a message payload to Meta WhatsApp Cloud API."""
    settings = get_settings()
    if not settings.WHATSAPP_TOKEN or not settings.WHATSAPP_PHONE_NUMBER_ID:
        if not settings.is_prod:
            logger.info("[DEV WHATSAPP OUTBOUND] %s", payload)
            return True
        logger.error("WhatsApp credentials not configured in production")
        return False

    url = f"https://graph.facebook.com/{settings.WHATSAPP_GRAPH_VERSION}/{settings.WHATSAPP_PHONE_NUMBER_ID}/messages"
    headers = {
        "Authorization": f"Bearer {settings.WHATSAPP_TOKEN}",
        "Content-Type": "application/json",
    }
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(url, headers=headers, json=payload)
            if resp.status_code in (200, 201):
                return True
            logger.error("WhatsApp Graph API error %s: %s", resp.status_code, resp.text[:500])
            return False
    except Exception as exc:
        logger.exception("WhatsApp Graph API request failed: %s", exc)
        return False


@log_service("chatgst.services.whatsapp")
async def mark_as_read(wa_message_id: str) -> bool:
    """Mark an incoming WhatsApp message as read."""
    return await _post_graph({
        "messaging_product": "whatsapp",
        "status": "read",
        "message_id": wa_message_id,
    })


@log_service("chatgst.services.whatsapp")
async def send_text(to: str, body: str, preview_url: bool = False) -> bool:
    """Send a text message, automatically chunking if it exceeds 4,000 characters."""
    recipient = to_wa_recipient(to)
    ok = True
    for chunk in split_message(body):
        sent = await _post_graph({
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": recipient,
            "type": "text",
            "text": {"preview_url": preview_url, "body": chunk},
        })
        ok = ok and sent
    return ok


@log_service("chatgst.services.whatsapp")
async def send_interactive_list(
    to: str,
    header: str,
    body: str,
    button_text: str,
    sections: list[dict],
    footer: str = "",
) -> bool:
    """Send an interactive list message (Meta allows max 10 rows total across sections)."""
    trimmed_sections = []
    remaining_rows = 10
    for sec in sections:
        if remaining_rows <= 0:
            break
        rows = []
        for r in sec.get("rows", []):
            if remaining_rows <= 0:
                break
            row_item = {
                "id": str(r["id"])[:200],
                "title": str(r["title"])[:24],
            }
            if r.get("description"):
                row_item["description"] = str(r["description"])[:72]
            rows.append(row_item)
            remaining_rows -= 1
        if rows:
            trimmed_sections.append({"title": str(sec.get("title", "Options"))[:24], "rows": rows})

    interactive: dict = {
        "type": "list",
        "header": {"type": "text", "text": header[:60]},
        "body": {"text": body[:1024]},
        "action": {
            "button": button_text[:20],
            "sections": trimmed_sections,
        },
    }
    if footer:
        interactive["footer"] = {"text": footer[:60]}

    return await _post_graph({
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": to_wa_recipient(to),
        "type": "interactive",
        "interactive": interactive,
    })


@log_service("chatgst.services.whatsapp")
async def send_buttons(
    to: str,
    body: str,
    buttons: list[tuple[str, str]],
    footer: str = "",
) -> bool:
    """Send up to 3 quick-reply buttons: [(id, title), ...]."""
    action_buttons = [
        {"type": "reply", "reply": {"id": str(btn_id)[:256], "title": str(title)[:20]}}
        for btn_id, title in buttons[:3]
    ]
    interactive: dict = {
        "type": "button",
        "body": {"text": body[:1024]},
        "action": {"buttons": action_buttons},
    }
    if footer:
        interactive["footer"] = {"text": footer[:60]}

    return await _post_graph({
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": to_wa_recipient(to),
        "type": "interactive",
        "interactive": interactive,
    })


@log_service("chatgst.services.whatsapp")
async def send_document(to: str, link: str, filename: str, caption: str = "") -> bool:
    """Send a PDF/document via public URL (e.g. presigned S3/R2 URL)."""
    doc_payload: dict = {"link": link, "filename": filename[:240]}
    if caption:
        doc_payload["caption"] = caption[:1024]
    return await _post_graph({
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": to_wa_recipient(to),
        "type": "document",
        "document": doc_payload,
    })
