"""Admin-only PDF ingestion endpoints for the ChatGST-Ingestor desktop client."""
from __future__ import annotations

import json
import logging
import tempfile
import time
import uuid
from pathlib import Path

from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, HTTPException, UploadFile

from app.models import User
from app.services.auth import admin_user
from app.services.ingestion import DOC_TYPES, ingest_single_pdf

router = APIRouter(prefix="/ingest", tags=["ingest"])
log = logging.getLogger("chatgst.ingest")

_JOB_DIR = Path(tempfile.gettempdir()) / "chatgst_ingest_jobs"
_JOB_TTL_SECONDS = 3600


def _job_path(job_id: str) -> Path:
    safe_id = "".join(c for c in job_id if c.isalnum())
    return _JOB_DIR / f"{safe_id}.json"


def _write_job(job_id: str, payload: dict) -> None:
    _JOB_DIR.mkdir(parents=True, exist_ok=True)
    _job_path(job_id).write_text(json.dumps(payload), encoding="utf-8")


def _prune_old_jobs() -> None:
    if not _JOB_DIR.exists():
        return
    cutoff = time.time() - _JOB_TTL_SECONDS
    for p in _JOB_DIR.glob("*.json"):
        try:
            if p.stat().st_mtime < cutoff:
                p.unlink(missing_ok=True)
        except OSError:
            pass


def _run_ingest_job(
    job_id: str,
    tmp_path: Path,
    original_name: str,
    doc_type: str,
    notif_category: str | None,
    form_category: str | None,
) -> None:
    try:
        result = ingest_single_pdf(
            path=tmp_path,
            original_name=original_name,
            doc_type=doc_type,
            notif_category=notif_category,
            form_category=form_category,
        )
        _write_job(job_id, {"job_id": job_id, "status": "done", "result": result, "error": None})
    except Exception as exc:
        log.exception("Ingestion failed for %s (%s)", original_name, doc_type)
        _write_job(
            job_id,
            {
                "job_id": job_id,
                "status": "error",
                "result": {"file": original_name, "status": "failed", "detail": str(exc)},
                "error": str(exc),
            },
        )
    finally:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass


@router.get("/verify-admin")
def verify_admin(user: User = Depends(admin_user)):
    """Confirms the authenticated user has is_admin=True."""
    return {"ok": True, "email": user.email, "phone_number": user.phone_number, "full_name": user.full_name}


@router.post("/upload", status_code=202)
async def upload_pdf(
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    doc_type: str = Form(...),
    notif_category: str | None = Form(None),
    form_category: str | None = Form(None),
    user: User = Depends(admin_user),
):
    """Accepts one PDF, queues background extraction + R2 upload + Supabase upsert, returns job_id."""
    if doc_type not in DOC_TYPES:
        raise HTTPException(status_code=400, detail=f"Invalid doc_type '{doc_type}'. Must be one of: {sorted(DOC_TYPES)}")

    filename = Path(file.filename or "document.pdf").name
    if not filename.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Only .pdf files are supported")

    data = await file.read()
    if not data.startswith(b"%PDF"):
        raise HTTPException(status_code=400, detail="Uploaded file is not a valid PDF")

    _prune_old_jobs()
    with tempfile.NamedTemporaryFile(delete=False, suffix=".pdf") as tmp:
        tmp.write(data)
        tmp_path = Path(tmp.name)

    job_id = uuid.uuid4().hex
    _write_job(job_id, {"job_id": job_id, "status": "processing", "result": None, "error": None})

    background_tasks.add_task(
        _run_ingest_job,
        job_id,
        tmp_path,
        filename,
        doc_type,
        notif_category,
        form_category,
    )
    return {"job_id": job_id, "status": "processing"}


@router.get("/status/{job_id}")
def get_ingest_status(job_id: str, user: User = Depends(admin_user)):
    """Poll status of a single-PDF ingestion job."""
    p = _job_path(job_id)
    if not p.exists():
        raise HTTPException(status_code=404, detail="Ingestion job not found")
    return json.loads(p.read_text(encoding="utf-8"))
