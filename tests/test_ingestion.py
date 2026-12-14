"""Unit tests for High Court auto-detection, ingestion helpers, and admin ingest endpoints."""
import os
import time
from pathlib import Path
from types import SimpleNamespace

from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

os.environ.setdefault("FIELD_ENCRYPTION_KEY", Fernet.generate_key().decode())

from app.main import app  # noqa: E402
from app.services.auth import current_user  # noqa: E402
from app.services.ingestion import _detect_notif_category, extract_pdf_text  # noqa: E402
from app.services.parsing import derive_court  # noqa: E402

client = TestClient(app)
V1 = "/api/v1"


def test_high_court_auto_detection():
    cname, cline = derive_court("hc", "ABC vs Union of India", "IN THE HIGH COURT OF JUDICATURE AT BOMBAY Writ Petition No. 123 of 2024")
    assert cname == "Bombay High Court"
    assert cline == "High Court - Bombay (Writ Petition)"

    cname2, _ = derive_court("hc", "XYZ vs State", "IN THE HIGH COURT OF MADHYA PRADESH AT JABALPUR")
    assert cname2 == "Madhya Pradesh High Court"

    cname3, _ = derive_court("hc", "PQR vs Union", "Himachal Pradesh High Court, Shimla")
    assert cname3 == "Himachal Pradesh High Court"

    cname4, _ = derive_court("hc", "LMN vs Commissioner", "IN THE HIGH COURT OF DELHI AT NEW DELHI")
    assert cname4 == "Delhi High Court"


def test_notification_category_auto_detect():
    assert _detect_notif_category("Notification No. 05/2025 - Central Tax (Rate)", "auto") == "ctr"
    assert _detect_notif_category("Notification No. 12/2025 - Central Tax", None) == "ct"
    assert _detect_notif_category("Notification No. 02/2025 - Integrated Tax (Rate)", "auto") == "igstr"
    assert _detect_notif_category("Notification No. 02/2025 - Central Tax", "igst") == "igst"


def test_extract_pdf_text_digital(tmp_path: Path):
    import pymupdf

    pdf_path = tmp_path / "sample.pdf"
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_textbox((72, 72, 500, 700), "Circular No. 230/24/2024-GST dated 10th September 2024. " * 10)
    doc.save(pdf_path)
    doc.close()

    text, used_ocr, engine = extract_pdf_text(pdf_path)
    assert "Circular No. 230/24/2024-GST" in text
    assert used_ocr is False
    assert engine == "pymupdf"


def test_ingest_auth_and_async_upload(monkeypatch):
    # 1. Unauthenticated -> 401
    assert client.get(f"{V1}/ingest/verify-admin").status_code == 401

    # 2. Non-admin -> 403
    app.dependency_overrides[current_user] = lambda: SimpleNamespace(
        id=1, email="user@example.com", phone_number=None, full_name="Regular User", is_admin=False
    )
    try:
        assert client.get(f"{V1}/ingest/verify-admin").status_code == 403
        r_up = client.post(
            f"{V1}/ingest/upload",
            data={"doc_type": "circulars"},
            files={"file": ("test.pdf", b"%PDF-1.4 dummy", "application/pdf")},
        )
        assert r_up.status_code == 403
    finally:
        app.dependency_overrides.clear()

    # 3. Admin -> 200 verify-admin + 202 async upload + polling
    app.dependency_overrides[current_user] = lambda: SimpleNamespace(
        id=2, email="admin@example.com", phone_number=None, full_name="Admin User", is_admin=True
    )
    monkeypatch.setattr(
        "app.routers.ingest.ingest_single_pdf",
        lambda path, original_name, doc_type, notif_category=None, form_category=None: {
            "file": original_name,
            "status": "uploaded",
            "detail": f"Mocked {doc_type}",
        },
    )
    try:
        vr = client.get(f"{V1}/ingest/verify-admin")
        assert vr.status_code == 200
        assert vr.json()["ok"] is True

        # Reject invalid doc_type
        bad_type = client.post(
            f"{V1}/ingest/upload",
            data={"doc_type": "unknown_type"},
            files={"file": ("test.pdf", b"%PDF-1.4 dummy", "application/pdf")},
        )
        assert bad_type.status_code == 400

        # Reject non-PDF bytes
        bad_pdf = client.post(
            f"{V1}/ingest/upload",
            data={"doc_type": "circulars"},
            files={"file": ("test.pdf", b"not a pdf", "application/pdf")},
        )
        assert bad_pdf.status_code == 400

        # Valid upload -> 202 + poll until done
        up = client.post(
            f"{V1}/ingest/upload",
            data={"doc_type": "circulars"},
            files={"file": ("circ_230.pdf", b"%PDF-1.4\n%%EOF", "application/pdf")},
        )
        assert up.status_code == 202
        job_id = up.json()["job_id"]

        for _ in range(10):
            st = client.get(f"{V1}/ingest/status/{job_id}")
            assert st.status_code == 200
            body = st.json()
            if body["status"] == "done":
                assert body["result"]["status"] == "uploaded"
                break
            time.sleep(0.1)
        else:
            raise AssertionError("Ingestion job did not finish in time")
    finally:
        app.dependency_overrides.clear()
