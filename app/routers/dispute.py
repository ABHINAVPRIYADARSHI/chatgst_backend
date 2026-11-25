import json
import re

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from sqlalchemy.orm import Session

from app.db import get_db
from app.limiter import limiter
from app.models import User
from app.services import dispute_prompt, knowledge_base
from app.services.ai_providers import ProviderError, complete, get_app_ai
from app.services.auth import current_user

router = APIRouter(prefix="/dispute", tags=["dispute"])
MAX_BYTES = 15 * 1024 * 1024
ALLOWED = {"application/pdf", "image/png", "image/jpeg", "image/webp"}
COURT_LABEL = {"sc": "Supreme Court", "hc": "High Court", "gstat": "GSTAT", "aaar": "AAAR", "aar": "AAR"}


def parse_model_json(text: str) -> dict:
    if not text:
        raise ValueError("Empty response from the model")
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip(), flags=re.I)
    a, b = t.find("{"), t.rfind("}")
    if a != -1 and b != -1:
        t = t[a:b + 1]
    return json.loads(t)


@router.post("/analyze")
@limiter.limit("10/minute")
async def analyze(request: Request, file: UploadFile = File(...), proceeding: str = Form("", max_length=200),
                  doc_type: str = Form("notice", max_length=60), notes: str = Form("", max_length=3000),
                  user: User = Depends(current_user), db: Session = Depends(get_db)):
    if file.content_type not in ALLOWED:
        raise HTTPException(415, "Upload a PDF, PNG, JPG or WEBP file")
    data = await file.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise HTTPException(413, "File larger than 15 MB")
    key, model = get_app_ai()

    # Ground the reply in OUR library of judgments, ordered SC → HC → GSTAT → AAAR → AAR.
    auth = knowledge_base.authorities_for_dispute(db, f"{proceeding} {notes}")
    lib = "\n".join(f"- {COURT_LABEL[a['court_type']]}: {a['title']} | {a['citation']} {a['date_text']} | {a['summary'][:300]}"
                    for a in auth) or "(none matched)"
    prompt = (f"Analyse the attached {doc_type} and draft the taxpayer's reply.\nProceeding: {proceeding or 'not stated'}\n"
              f"Taxpayer's notes: {notes or 'none'}\n\nCANDIDATE AUTHORITIES FROM THE APP LIBRARY (rely on one only if genuinely applicable to the "
              f"allegations; do not invent others or misstate holdings; where you cite from your own knowledge, mark it 'verify before filing'):\n{lib}")
    try:
        raw = await complete(key, model, dispute_prompt.build(proceeding, doc_type),
                             [{"role": "user", "content": prompt}], file=(data, file.content_type), json_mode=True, max_tokens=6000)
    except ProviderError as e:
        raise HTTPException(e.status if e.status in (400, 401, 403, 429) else 502, str(e))
    try:
        result = parse_model_json(raw)
    except ValueError:
        raise HTTPException(502, "The model did not return valid JSON. Try again or switch provider.")
    order = {v: i for i, v in enumerate(COURT_LABEL.values())}
    if isinstance(result.get("caseLaw"), list):
        result["caseLaw"].sort(key=lambda c: order.get(c.get("court"), 99))
    result["libraryAuthorities"] = [dict(court=COURT_LABEL[a["court_type"]], case=a["title"], citation=a["citation"], id=a["id"]) for a in auth]
    result["disclaimer"] = "AI-generated draft. Verify every provision and citation before filing."
    return result
