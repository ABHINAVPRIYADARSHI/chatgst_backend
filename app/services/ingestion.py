"""Unified PDF ingestion service for Circulars, Instructions, Notifications, Forms, and Case Laws.

Auto-adapts OCR:
  1. Extracts digital text via PyMuPDF (fitz) — zero OS dependencies.
  2. If extracted text < 200 chars (scanned PDF), automatically falls back to:
     - Local Tesseract OCR if `tesseract` binary is available on PATH.
     - Gemini OCR (`OCR_GEMINI_MODEL`, default `gemini-2.5-flash`) if `AI_API_KEY` is configured.
"""
from __future__ import annotations

import base64
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import pymupdf
import httpx
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from app.core.config import get_settings
from app.db import SessionLocal
from app.models import CaseLaw, Circular, CourtType, Disposition, GSTForm, Instruction, NotifCategory, Notification
from app.services import storage
from app.services.parsing import DATE_PATTERNS, cap, derive_court, md5_file, parse_date

BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from scripts.attach_reference_pdfs import CATS, NOTIF, doc_key, is_corr, pick  # noqa: E402
from scripts.backfill_dispositions import classify_batch_llm, classify_disposition  # noqa: E402
from scripts.backfill_summaries import summarize_order  # noqa: E402
from scripts.clean_case_titles import clean_title  # noqa: E402
from scripts.clean_gstat_titles import extract_clean_gstat_title  # noqa: E402
from scripts.ingest_forms import KNOWN_FORMS_META, RULE_RX, clean_form_code, clean_spaces  # noqa: E402
from scripts.ingest_gstat import analyse_gstat  # noqa: E402
from scripts.ingest_pdfs import analyse as analyse_court_pdf  # noqa: E402
from scripts.ingest_rulings import analyse_ruling  # noqa: E402

log = logging.getLogger("chatgst.ingestion")

DOC_TYPES = {"circulars", "instructions", "notifications", "forms", "sc", "hc", "gstat", "aar", "aaar"}

NOTIF_CAT_LABELS = {
    "ct": "Central Tax",
    "ctr": "Central Tax (Rate)",
    "igst": "Integrated Tax",
    "igstr": "Integrated Tax (Rate)",
    "cess": "Compensation Cess",
    "cessr": "Compensation Cess (Rate)",
    "utgst": "Union Territory Tax",
    "utgstr": "Union Territory Tax (Rate)",
}

_NOTIF_AUTO_RX = [
    (re.compile(r"central\s+tax\s*\(\s*rate\s*\)", re.I), "ctr"),
    (re.compile(r"integrated\s+tax\s*\(\s*rate\s*\)", re.I), "igstr"),
    (re.compile(r"union\s+territory\s+tax\s*\(\s*rate\s*\)", re.I), "utgstr"),
    (re.compile(r"compensation\s+cess\s*\(\s*rate\s*\)", re.I), "cessr"),
    (re.compile(r"central\s+tax", re.I), "ct"),
    (re.compile(r"integrated\s+tax", re.I), "igst"),
    (re.compile(r"union\s+territory\s+tax", re.I), "utgst"),
    (re.compile(r"compensation\s+cess", re.I), "cess"),
]

_FORM_CAT_PREFIXES = [
    ("GSTR", "Return"),
    ("CMP", "Composition Levy"),
    ("REG", "Registration"),
    ("RFD", "Refund"),
    ("DRC", "Demand And Recovery"),
    ("ASMT", "Assessment"),
    ("ADT", "Audit"),
    ("APL", "Appeal"),
    ("ARA", "Advance Ruling"),
    ("INS", "Inspection"),
    ("PMT", "Payment"),
    ("RVN", "Revisional Authority"),
    ("SPL", "Amnesty Scheme"),
    ("CPD", "Compounding Offence"),
]

_SUBJECT_RX = re.compile(r"(?:Subject|Sub\.?)\s*[:\-]\s*(.+?)(?:\n\s*\n|\n\s*(?:Sir|Madam|1\.|Ref)|$)", re.I | re.S)


def _ocr_with_tesseract(png_pages: list[bytes]) -> str:
    env = os.environ.copy()
    env["OMP_THREAD_LIMIT"] = "1"
    out: list[str] = []
    with tempfile.TemporaryDirectory() as td:
        for idx, png in enumerate(png_pages):
            img_path = Path(td) / f"p_{idx:03d}.png"
            img_path.write_bytes(png)
            r = subprocess.run(
                ["tesseract", str(img_path), "-", "-l", "eng"],
                capture_output=True,
                env=env,
                timeout=180,
            )
            out.append(r.stdout.decode("utf-8", "ignore"))
    return "\n".join(out)


def _ocr_with_gemini(png_pages: list[bytes], api_key: str, model: str) -> str:
    parts: list[dict[str, Any]] = [
        {"text": "Extract all text verbatim from these document pages in reading order. Return only the extracted text."}
    ]
    for png in png_pages:
        parts.append({"inlineData": {"mimeType": "image/png", "data": base64.b64encode(png).decode("ascii")}})
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    r = httpx.post(
        url,
        params={"key": api_key},
        json={"contents": [{"parts": parts}], "generationConfig": {"temperature": 0.0, "maxOutputTokens": 8192}},
        timeout=120,
    )
    r.raise_for_status()
    candidates = r.json().get("candidates") or []
    if not candidates:
        return ""
    resp_parts = candidates[0].get("content", {}).get("parts") or []
    return "\n".join(p.get("text", "") for p in resp_parts).strip()


def extract_pdf_text(path: Path, max_ocr_pages: int = 10) -> tuple[str, bool, str]:
    """Return (text, used_ocr, ocr_engine)."""
    doc = pymupdf.open(path)
    try:
        pages_text = [page.get_text("text") or "" for page in doc]
        text = "\n".join(pages_text)
        if len(text.strip()) >= 200:
            return text, False, "pymupdf"

        png_pages: list[bytes] = []
        for page in doc[:max_ocr_pages]:
            pix = page.get_pixmap(dpi=150)
            png_pages.append(pix.tobytes("png"))
    finally:
        doc.close()

    if not png_pages:
        return text, False, "pymupdf"

    if shutil.which("tesseract"):
        try:
            ocr_text = _ocr_with_tesseract(png_pages)
            if ocr_text.strip():
                return ocr_text, True, "tesseract"
        except Exception as exc:
            log.warning("Local tesseract OCR failed, falling back if configured: %s", exc)

    settings = get_settings()
    if settings.AI_API_KEY:
        try:
            ocr_text = _ocr_with_gemini(png_pages, settings.AI_API_KEY, settings.OCR_GEMINI_MODEL)
            if ocr_text.strip():
                return ocr_text, True, f"gemini:{settings.OCR_GEMINI_MODEL}"
        except Exception as exc:
            log.warning("Gemini OCR failed: %s", exc)

    return text, False, "pymupdf"


def _extract_date_from_text(text: str):
    flat = re.sub(r"\s+", " ", (text or "")[:3000])
    for rx in DATE_PATTERNS:
        m = rx.search(flat)
        if m:
            ds = m.group(1)
            d = parse_date(ds)
            if d:
                return ds, d
    return "", None


def _detect_notif_category(text: str, explicit: str | None) -> str:
    if explicit and explicit != "auto" and explicit in NOTIF_CAT_LABELS:
        return explicit
    head = (text or "")[:2000]
    for rx, code in _NOTIF_AUTO_RX:
        if rx.search(head):
            return code
    return "ct"


def _infer_form_category(form_code: str, explicit: str | None) -> str:
    if explicit and explicit.lower() not in {"auto", ""}:
        return explicit.strip()[:80]
    upper = (form_code or "").upper()
    for prefix, cat in _FORM_CAT_PREFIXES:
        if prefix in upper:
            return cat
    return "General"


def _ingest_case_law(path: Path, original_name: str, court: str) -> dict[str, Any]:
    md5 = md5_file(path)
    with SessionLocal() as db:
        existing_row = db.scalar(select(CaseLaw).where(CaseLaw.source_file_hash == md5))
        if existing_row and existing_row.pdf_storage_key:
            return {"file": original_name, "status": "skipped_duplicate", "detail": f"Already ingested (id={existing_row.id})"}

    text, used_ocr, engine = extract_pdf_text(path)
    fake_path = path.with_name(original_name)

    if court == "gstat":
        row_data = analyse_gstat(text, fake_path, None)
        row_data["title"] = extract_clean_gstat_title(row_data["title"], text)
        row_data["court_type"] = CourtType.gstat
    elif court in {"aar", "aaar"}:
        row_data = analyse_ruling(text, fake_path, court, None)
        row_data["court_type"] = CourtType(court)
    else:
        meta = analyse_court_pdf(text, fake_path, court, None)
        # Re-run derive_court with wider header window for multi-word High Courts
        cname, cline = derive_court(court, meta["title"], text[:2000])
        meta["court_name"] = cap(cname, 200)
        meta["court_line"] = cap(cline, 200)
        meta["title"] = cap(clean_title(meta["title"]) or meta["title"], 500)
        summary = summarize_order(text, meta["title"]) if text.strip() else ""
        disp = classify_disposition(meta["title"], text, court)
        row_data = {
            **meta,
            "court_type": CourtType(court),
            "summary": summary,
            "issue": "",
            "full_text": text or None,
            "disposition": disp,
            "disposition_verified": False,
            "tag": "CATALOGUED",
        }

    # Optional Gemini LLM fallback when regex leaves disposition unknown
    settings = get_settings()
    if row_data.get("disposition") == Disposition.unknown and settings.AI_API_KEY and text.strip():
        try:
            llm_res = classify_batch_llm([(0, court, row_data["title"], text)], settings.AI_API_KEY, settings.OCR_GEMINI_MODEL)
            if 0 in llm_res:
                row_data["disposition"] = llm_res[0]
        except Exception as exc:
            log.warning("LLM disposition fallback failed for %s: %s", original_name, exc)

    row_data["disposition_verified"] = False
    year = row_data.get("year")
    storage_key = f"case-law/{court}/{year}/{md5}.pdf" if year else f"case-law/{court}/{md5[:2]}/{md5}.pdf"
    if not storage.exists(storage_key):
        storage.upload_file(str(path), storage_key)

    row_data["pdf_storage_key"] = storage_key
    row_data["source_file_hash"] = md5

    with SessionLocal() as db:
        stmt = insert(CaseLaw).values(**row_data).on_conflict_do_nothing(index_elements=["source_file_hash"])
        res = db.execute(stmt)
        db.commit()
        status = "uploaded" if res.rowcount else "skipped_duplicate"

    return {
        "file": original_name,
        "status": status,
        "detail": f"{row_data['title'][:80]} (ocr={engine if used_ocr else 'none'}, disp={row_data['disposition'].value})",
    }


def _ingest_form(path: Path, original_name: str, form_category: str | None) -> dict[str, Any]:
    md5 = md5_file(path)
    with SessionLocal() as db:
        existing = db.scalar(select(GSTForm).where(GSTForm.content_hash == md5))
        if existing and existing.pdf_storage_key:
            return {"file": original_name, "status": "skipped_duplicate", "detail": f"Already ingested ({existing.form_code})"}

    if original_name in KNOWN_FORMS_META:
        code, rule, title = KNOWN_FORMS_META[original_name]
        cat = _infer_form_category(code, form_category)
        desc = f"{title}. Statutory form under the Goods and Services Tax Rules."
    else:
        txt, _, _ = extract_pdf_text(path, max_ocr_pages=2)
        rm = RULE_RX.search(txt[:1500])
        rule = f"See rule {clean_spaces(rm.group(1))}" if rm else ""
        code = clean_form_code(Path(original_name).stem)
        cat = _infer_form_category(code, form_category)
        lines = [clean_spaces(l) for l in txt[:2000].split("\n") if clean_spaces(l)]
        title = next(
            (l for l in lines[:8] if len(l) > 10 and not any(k in l.lower() for k in ("form gst", "government of india", "see rule", "page", "reference no"))),
            code,
        )
        desc = clean_spaces(" ".join(l for l in lines[2:8] if l != title and "see rule" not in l.lower()))[:350]

    safe_name = Path(original_name).name
    storage_key = f"forms/{cat}/{safe_name}"
    if not storage.exists(storage_key):
        storage.upload_file(str(path), storage_key)

    with SessionLocal() as db:
        stmt = (
            insert(GSTForm)
            .values(
                form_code=clean_spaces(code)[:80],
                category=cat[:80],
                title=clean_spaces(title)[:500],
                rule_reference=rule[:150],
                description=desc,
                pdf_storage_key=storage_key,
                content_hash=md5,
            )
            .on_conflict_do_nothing(constraint="uq_gst_form_content")
        )
        res = db.execute(stmt)
        db.commit()
        status = "uploaded" if res.rowcount else "skipped_duplicate"

    return {"file": original_name, "status": status, "detail": f"{code} ({cat})"}


def _ingest_circular_or_instruction(path: Path, original_name: str, kind: str) -> dict[str, Any]:
    model = Circular if kind == "circulars" else Instruction
    label = "Circular" if kind == "circulars" else "Instruction"
    md5 = md5_file(path)

    with SessionLocal() as db:
        if db.scalar(select(model).where(model.content_hash == md5)):
            return {"file": original_name, "status": "skipped_duplicate", "detail": f"Duplicate {label} (hash match)"}

    text, used_ocr, engine = extract_pdf_text(path, max_ocr_pages=3)
    k = doc_key(text, strict=False)
    ds, parsed_d = _extract_date_from_text(text)
    year = (k[1] if k else None) or (parsed_d.year if parsed_d else None)

    storage_key = f"{kind}/{year or 'misc'}/{md5}.pdf"
    if not storage.exists(storage_key):
        storage.upload_file(str(path), storage_key)

    with SessionLocal() as db:
        # Try attaching to an existing seed row that has no PDF yet
        if k:
            rows = db.scalars(select(model)).all()
            cands = []
            for r in rows:
                rk = doc_key(r.title, strict=False)
                if rk == k:
                    rcorr = "corrigendum" in r.title.lower() or r.subject.lower().startswith("corrigendum")
                    cands.append((r, rcorr))
            match = pick(cands, is_corr(text), Path(original_name))
            if match:
                if match.pdf_storage_key:
                    return {"file": original_name, "status": "skipped_duplicate", "detail": f"Already attached to {match.title}"}
                match.pdf_storage_key = storage_key
                db.commit()
                return {"file": original_name, "status": "uploaded", "detail": f"Attached PDF to existing {match.title}"}

        # Insert new record
        title = f"{label} No. {k[0]}/{k[1]}" if k else cap(clean_spaces(Path(original_name).stem), 280)
        if ds and k:
            title = f"{title} dated {ds}"
        sm = _SUBJECT_RX.search(text[:3000])
        subject = clean_spaces(sm.group(1))[:1500] if sm else clean_spaces(text[:400])

        db.add(
            model(
                title=cap(title, 300),
                subject=subject,
                year=year,
                date_text=cap(ds, 60),
                tag="VERIFIED",
                pdf_storage_key=storage_key,
                content_hash=md5,
            )
        )
        db.commit()

    return {"file": original_name, "status": "uploaded", "detail": f"Inserted {title} (ocr={engine if used_ocr else 'none'})"}


def _ingest_notification(path: Path, original_name: str, notif_category: str | None) -> dict[str, Any]:
    md5 = md5_file(path)
    text, used_ocr, engine = extract_pdf_text(path, max_ocr_pages=3)
    cat_code = _detect_notif_category(text, notif_category)
    cat_enum = NotifCategory(cat_code)

    m_num = NOTIF.search(text[:2000])
    num = m_num.group(1) if m_num else ""
    ds, parsed_d = _extract_date_from_text(text)
    year = (int(m_num.group(2)) if m_num else None) or (parsed_d.year if parsed_d else 2026)
    num_full = f"{num}/{year}" if num else Path(original_name).stem[:40]
    head = f"Notification No. {num_full} - {NOTIF_CAT_LABELS[cat_code]}"

    storage_key = f"notifications/{cat_code}/{year}/{md5}.pdf"

    with SessionLocal() as db:
        # Check if already attached by storage key or existing matching row
        existing = db.scalar(
            select(Notification).where(
                Notification.category == cat_enum,
                Notification.year == year,
                Notification.number == num_full,
            )
        )
        if not existing and num:
            existing = db.scalar(
                select(Notification).where(
                    Notification.category == cat_enum,
                    Notification.year == year,
                    Notification.number == num,
                )
            )
        if existing:
            if existing.pdf_storage_key:
                return {"file": original_name, "status": "skipped_duplicate", "detail": f"Already attached ({existing.head})"}
            if not storage.exists(storage_key):
                storage.upload_file(str(path), storage_key)
            existing.pdf_storage_key = storage_key
            db.commit()
            return {"file": original_name, "status": "uploaded", "detail": f"Attached PDF to existing {existing.head}"}

        if not storage.exists(storage_key):
            storage.upload_file(str(path), storage_key)

        sm = _SUBJECT_RX.search(text[:3000])
        subject = clean_spaces(sm.group(1))[:1500] if sm else clean_spaces(text[:450])

        stmt = (
            insert(Notification)
            .values(
                category=cat_enum,
                year=year,
                number=cap(num_full, 40),
                series=NOTIF_CAT_LABELS[cat_code],
                date_text=cap(ds, 60),
                date_sortable=parsed_d,
                head=cap(head, 300),
                subject=subject,
                summary=[],
                tag="VERIFIED",
                pdf_storage_key=storage_key,
            )
            .on_conflict_do_nothing(constraint="uq_notif_cat_head_date")
        )
        res = db.execute(stmt)
        db.commit()
        status = "uploaded" if res.rowcount else "skipped_duplicate"

    return {"file": original_name, "status": status, "detail": f"{head} (ocr={engine if used_ocr else 'none'})"}


def ingest_single_pdf(
    path: Path,
    original_name: str,
    doc_type: str,
    notif_category: str | None = None,
    form_category: str | None = None,
) -> dict[str, Any]:
    """Ingest one PDF file into Cloudflare R2 and Supabase."""
    if doc_type not in DOC_TYPES:
        raise ValueError(f"Unsupported doc_type: {doc_type}")
    if doc_type in {"sc", "hc", "gstat", "aar", "aaar"}:
        return _ingest_case_law(path, original_name, doc_type)
    if doc_type == "forms":
        return _ingest_form(path, original_name, form_category)
    if doc_type in {"circulars", "instructions"}:
        return _ingest_circular_or_instruction(path, original_name, doc_type)
    return _ingest_notification(path, original_name, notif_category)
