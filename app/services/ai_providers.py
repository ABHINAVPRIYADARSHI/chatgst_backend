"""Server-side calls to Gemini. The API key is a server-side secret and never reaches the browser."""
import base64
import logging
import httpx
from fastapi import HTTPException

from app.core.config import get_settings
from app.core.logging import log_service

log = logging.getLogger("chatgst.services.ai")

IMAGE_MIMES = {"image/png", "image/jpeg", "image/webp"}


def get_app_ai() -> tuple[str, str]:
    """Returns (api_key, model) from server env vars. Raises HTTP 503 if not configured."""
    s = get_settings()
    if not s.AI_API_KEY:
        raise HTTPException(503, "AI is not configured on this server. Set AI_API_KEY in the environment.")
    return s.AI_API_KEY, s.AI_MODEL or "gemini-2.5-pro"


class ProviderError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


async def _post(url: str, headers: dict, body: dict, name: str) -> dict:
    async with httpx.AsyncClient(timeout=httpx.Timeout(180, connect=15)) as c:
        try:
            r = await c.post(url, headers=headers, json=body)
        except httpx.HTTPError as e:
            log.error("%s unreachable: %s", name, type(e).__name__)
            raise ProviderError(502, f"{name} unreachable: {type(e).__name__}")
    if r.status_code >= 400:
        try:
            detail = r.json()
            detail = detail.get("error", detail)
            detail = detail.get("message", detail) if isinstance(detail, dict) else detail
        except ValueError:
            detail = r.text[:300]
        log.error("%s API error %s: %s", name, r.status_code, str(detail)[:400])
        raise ProviderError(r.status_code, f"{name} API error {r.status_code}: {str(detail)[:400]}")
    return r.json()


@log_service("chatgst.services.ai")
async def complete(api_key: str, model: str, system: str, messages: list[dict],
                   file: tuple[bytes, str] | None = None, json_mode: bool = False, max_tokens: int = 4096) -> str:
    """Call Gemini. messages: [{role: user|assistant, content: str}]. file is attached to the LAST user message."""
    b64, mime = (base64.b64encode(file[0]).decode(), file[1]) if file else (None, None)
    contents = [{"role": "model" if m["role"] == "assistant" else "user", "parts": [{"text": m["content"]}]}
                for m in messages]
    if b64:
        contents[-1]["parts"].append({"inline_data": {"mime_type": mime, "data": b64}})
    body = {"systemInstruction": {"parts": [{"text": system}]}, "contents": contents}
    if json_mode:
        body["generationConfig"] = {"responseMimeType": "application/json"}
    d = await _post(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                    {"x-goog-api-key": api_key}, body, "Gemini")
    cand = (d.get("candidates") or [{}])[0]
    return "\n".join(p.get("text", "") for p in cand.get("content", {}).get("parts", []))
