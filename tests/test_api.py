"""Integration tests against a migrated + seeded Postgres (DATABASE_URL)."""
import pytest
from fastapi.testclient import TestClient
from cryptography.fernet import Fernet

import os
os.environ.setdefault("FIELD_ENCRYPTION_KEY", Fernet.generate_key().decode())
from app.main import app  # noqa: E402

client = TestClient(app)
V1 = "/api/v1"


def test_health():
    assert client.get("/healthz").json() == {"status": "ok"}


def test_counts_match_prototype():
    assert client.get(f"{V1}/circulars?page_size=1").json()["total"] == 267
    assert client.get(f"{V1}/instructions?page_size=1").json()["total"] == 43
    assert client.get(f"{V1}/notifications?page_size=1").json()["total"] == 983
    for court, n in dict(sc=41, hc=2033, gstat=23, aaar=15, aar=2).items():
        assert client.get(f"{V1}/cases?court={court}&page_size=1").json()["total"] == n
    assert client.get(f"{V1}/officers?kind=cgst&page_size=1").json()["total"] == 1210
    assert client.get(f"{V1}/officers?kind=sgst&page_size=1").json()["total"] == 7036


def test_year_facets_and_filter():
    ys = client.get(f"{V1}/circulars/years").json()
    assert ys and ys[0]["key"] >= ys[-1]["key"]
    y = ys[0]["key"]
    r = client.get(f"{V1}/circulars?year={y}&page_size=100").json()
    assert r["total"] == ys[0]["count"] and all(i["year"] == int(y) for i in r["items"])


def test_notification_categories():
    cats = {c["key"]: c["count"] for c in client.get(f"{V1}/notifications/categories").json()}
    assert {"ct", "ctr", "igst", "igstr"} <= set(cats)
    r = client.get(f"{V1}/notifications?category=ctr&year=2017").json()
    assert r["total"] > 0 and all(i["category"] == "ctr" and i["year"] == 2017 for i in r["items"])


def test_full_text_search_and_trigram():
    r = client.get(f"{V1}/cases?q=input tax credit&page_size=5").json()
    assert r["total"] > 0
    assert client.get(f"{V1}/circulars?q=refund").json()["total"] > 0


def test_disposition_only_when_verified():
    for court in ("hc", "gstat", "sc"):
        for c in client.get(f"{V1}/cases?court={court}&page_size=100").json()["items"]:
            if not c["disposition_verified"]:
                assert c["disposition"] == "unknown"
    fav = client.get(f"{V1}/cases?disposition=favour&page_size=100").json()
    assert fav["total"] > 0 and all(c["disposition_verified"] and c["disposition"] == "favour" for c in fav["items"])


def test_case_detail_and_404():
    cid = client.get(f"{V1}/cases?court=sc&page_size=1").json()["items"][0]["id"]
    assert client.get(f"{V1}/cases/{cid}").status_code == 200
    assert client.get(f"{V1}/cases/99999999").status_code == 404


def test_rates_and_ref():
    s = client.get(f"{V1}/rates/schedules").json()
    assert len(s) == 8 and sum(x["item_count"] for x in s) == 1368
    assert client.get(f"{V1}/rates/search?q=toys").status_code == 200
    assert len(client.get(f"{V1}/ref/registration").json()) == 4
    assert len(client.get(f"{V1}/ref/refund").json()) == 12


def test_auth_required_then_flow(monkeypatch):
    assert client.get(f"{V1}/ai/providers").status_code == 401
    email = f"t{os.getpid()}@example.com"
    tok = client.post(f"{V1}/auth/register", json={"email": email, "password": "correct-horse-1"}).json()["access_token"]
    h = {"Authorization": f"Bearer {tok}"}
    assert client.post(f"{V1}/auth/login", data={"username": email, "password": "wrong"}).status_code == 401
    assert client.get(f"{V1}/auth/me", headers=h).json()["email"] == email

    # chat without a key -> clear 400
    assert client.post(f"{V1}/chat/ask", json={"message": "hi"}, headers=h).status_code == 400
    p = client.put(f"{V1}/ai/providers/anthropic", json={"api_key": "sk-ant-test-1234567890"}, headers=h).json()
    assert p["key_hint"] == "…7890" and "api_key" not in p

    async def fake(provider, key, model, system, messages, **kw):
        assert key == "sk-ant-test-1234567890"
        if kw.get("file"):
            return '```json\n{"caseLaw":[{"court":"AAR"},{"court":"Supreme Court"}],"draftReply":"x"}\n```'
        assert "SOURCES:" in messages[-1]["content"]
        return "answer [1]"
    import app.routers.chat as chat_mod, app.routers.dispute as disp_mod
    monkeypatch.setattr(chat_mod, "complete", fake)
    monkeypatch.setattr(disp_mod, "complete", fake)
    r = client.post(f"{V1}/chat/ask", json={"message": "What is the rate of GST on plastic toys?"}, headers=h).json()
    assert r["answer"] == "answer [1]" and r["session_id"]
    assert len(client.get(f"{V1}/chat/sessions/{r['session_id']}/messages", headers=h).json()) == 2
    d = client.post(f"{V1}/dispute/analyze", headers=h, data={"proceeding": "Section 73 ITC"},
                    files={"file": ("n.pdf", b"%PDF-1.4 x", "application/pdf")}).json()
    assert [c["court"] for c in d["caseLaw"]] == ["Supreme Court", "AAR"]  # re-ordered by authority
    assert client.post(f"{V1}/dispute/analyze", headers=h, files={"file": ("n.exe", b"x", "application/x-msdownload")}).status_code == 415


def test_acts_and_rules():
    acts = {a["key"]: a for a in client.get(f"{V1}/acts").json()}
    assert acts["cgst"]["count"] == 186 and acts["cgst"]["with_text"] == 186 and acts["cgstr"]["count"] == 183
    st = client.get(f"{V1}/acts/cgst/structure").json()
    assert st["chapters"][0]["items"][0]["num"] == "1"
    sec = client.get(f"{V1}/acts/cgst/sections/16").json()
    assert sec["has_text"] and sec["body"] and "input tax credit" in " ".join(sec["body"]).lower()
    assert client.get(f"{V1}/acts/cgst/sections/99999").status_code == 404
    assert client.get(f"{V1}/acts/search?q=reverse charge").json()["total"] > 0
