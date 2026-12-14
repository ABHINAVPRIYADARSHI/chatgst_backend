import hashlib
import hmac
import json
import os
import sys

sys.path.insert(0, os.path.abspath("."))

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.config import get_settings
from app.db import get_db
from app.main import app
from app.models import User, WhatsAppProcessedMessage, WhatsAppSession
from app.services import whatsapp as wa
from app.services import whatsapp_bot

client = TestClient(app)
V1 = "/api/v1"


def _make_sqlite_session_factory():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    User.__table__.create(engine)
    WhatsAppSession.__table__.create(engine)
    WhatsAppProcessedMessage.__table__.create(engine)
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def test_normalize_wa_phone_and_split():
    assert wa.normalize_wa_phone("919876543210") == "+919876543210"
    assert wa.normalize_wa_phone("9876543210") == "+919876543210"
    assert wa.normalize_wa_phone("15551234567") == "+15551234567"

    long_text = ("Paragraph one.\n\n" * 400).strip()
    chunks = wa.split_message(long_text, limit=1000)
    assert len(chunks) > 1
    assert all(len(c) <= 1000 for c in chunks)


def test_verify_signature():
    secret = "test-app-secret"
    body = b'{"entry":[]}'
    sig = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    assert wa.verify_signature(body, sig, secret) is True
    assert wa.verify_signature(body, "sha256=deadbeef", secret) is False
    assert wa.verify_signature(body, None, secret) is False


def test_webhook_verification_handshake(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "WHATSAPP_VERIFY_TOKEN", "my-verify-token")

    ok = client.get(
        f"{V1}/whatsapp/webhook",
        params={"hub.mode": "subscribe", "hub.verify_token": "my-verify-token", "hub.challenge": "123456"},
    )
    assert ok.status_code == 200
    assert ok.text == "123456"

    bad = client.get(
        f"{V1}/whatsapp/webhook",
        params={"hub.mode": "subscribe", "hub.verify_token": "wrong", "hub.challenge": "123456"},
    )
    assert bad.status_code == 403


def test_webhook_menu_mode_and_free_quota(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "WHATSAPP_APP_SECRET", "")
    monkeypatch.setattr(settings, "WHATSAPP_FREE_QUOTA", 2)

    TestSessionLocal = _make_sqlite_session_factory()

    def override_get_db():
        db = TestSessionLocal()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    monkeypatch.setattr(whatsapp_bot, "SessionLocal", TestSessionLocal)

    sent_calls: list[tuple[str, dict]] = []

    async def fake_mark_read(wa_id: str) -> bool:
        return True

    async def fake_send_list(to, header, body, button_text, sections, footer=""):
        sent_calls.append(("list", {"to": to, "header": header, "sections": sections}))
        return True

    async def fake_send_buttons(to, body, buttons, footer=""):
        sent_calls.append(("buttons", {"to": to, "body": body, "buttons": buttons}))
        return True

    async def fake_send_text(to, body, preview_url=False):
        sent_calls.append(("text", {"to": to, "body": body}))
        return True

    async def fake_search_officers(db, session, query):
        await wa.send_text(session.phone_number, f"Officer results for {query}")

    monkeypatch.setattr(wa, "mark_as_read", fake_mark_read)
    monkeypatch.setattr(wa, "send_interactive_list", fake_send_list)
    monkeypatch.setattr(wa, "send_buttons", fake_send_buttons)
    monkeypatch.setattr(wa, "send_text", fake_send_text)
    monkeypatch.setattr(whatsapp_bot, "_search_officers", fake_search_officers)

    test_phone_digits = "919111222333"

    def post_msg(wa_id: str, msg_payload: dict):
        payload = {
            "entry": [
                {
                    "changes": [
                        {
                            "value": {
                                "messages": [{"id": wa_id, "from": test_phone_digits, **msg_payload}]
                            }
                        }
                    ]
                }
            ]
        }
        return client.post(f"{V1}/whatsapp/webhook", content=json.dumps(payload))

    try:
        # 1. Greeting opens interactive menu (does not consume quota)
        r1 = post_msg("wamid.1", {"type": "text", "text": {"body": "hi"}})
        assert r1.status_code == 200
        assert sent_calls[-1][0] == "list"
        assert sent_calls[-1][1]["header"] == "ChatGST on WhatsApp"

        # Duplicate message ID is ignored
        count_before = len(sent_calls)
        r_dup = post_msg("wamid.1", {"type": "text", "text": {"body": "hi"}})
        assert r_dup.status_code == 200
        assert len(sent_calls) == count_before

        # 2. Selecting Officer Contacts mode
        r2 = post_msg(
            "wamid.2",
            {"type": "interactive", "interactive": {"type": "list_reply", "list_reply": {"id": "mode:officers", "title": "Officer Contacts"}}},
        )
        assert r2.status_code == 200
        assert sent_calls[-1][0] == "buttons"

        # 3. Query 1 & Query 2 consume the 2 free quota slots
        r3 = post_msg("wamid.3", {"type": "text", "text": {"body": "Mumbai"}})
        assert r3.status_code == 200
        assert sent_calls[-1][0] == "text"

        r4 = post_msg("wamid.4", {"type": "text", "text": {"body": "Delhi"}})
        assert r4.status_code == 200
        assert sent_calls[-1][0] == "text"

        # 4. Query 3 hits quota limit and prompts registration
        r5 = post_msg("wamid.5", {"type": "text", "text": {"body": "Chennai"}})
        assert r5.status_code == 200
        assert sent_calls[-1][0] == "buttons"
        assert "used all 2 free WhatsApp queries" in sent_calls[-1][1]["body"]
    finally:
        app.dependency_overrides.pop(get_db, None)
