"""Clean GSTAT / NAA titles in case_law from existing full_text (no PDFs or R2 needed).

Fixes titles truncated by splitting on '/' in 'M/s' (e.g. 'Applicants vs 1. M'),
OCR typos of 'M/s' ('Mls', 'MIs', 'Mis', 'Ws'), 'Pvt; Ltd' splits, and trailing address numbers.

    python -m scripts.clean_gstat_titles --dry-run
    python -m scripts.clean_gstat_titles
"""
import argparse
import re
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from dotenv import load_dotenv
load_dotenv(BACKEND_DIR / ".env")

from sqlalchemy import select, update

from app.db import SessionLocal
from app.models import CaseLaw
from app.services.parsing import cap
from scripts.ingest_pdfs import VS_RX

PARTY_PREFIX_RX = re.compile(
    r"^(?:\d+\s*[._)\-]+\s*)*(?:M\s*[/\\|lI1]?\s*[sl1]\.?|Mls|MIs|Mis|Ms\.?|Ws\.?|MJS)\s+",
    re.I,
)
PVT_SEP_RX = re.compile(r"\b(Pvt|Private|Ltd|Limited)\s*[;,.:_]+\s*(Ltd|Limited)\b", re.I)
POST_CORP_RX = re.compile(r"^(.+?\b(?:Pvt\.?\s*Ltd|Private\s+Limited|Limited|Ltd|LLP)\b)\.?\s+.*$", re.I)
ADDR_SPLIT_RX = re.compile(
    r"[,;|]|"
    r"\b(?:Registered\s+Address|Corporate\s+Office|Plot\s+No|Survey\s+No|Door\s+No|D\.?\s*No|"
    r"Ground\s+Floor|\d+(?:st|nd|rd|th)\s+Floor|Floor\b|Sector\b|Phase\b|C/o\b|Clo\b|GSTIN|hereinafter)\b",
    re.I,
)
TRAILING_ROLE_RX = re.compile(r"\s*\.{2,}\s*(?:Respondent|Appellant|Applicant)s?\b.*$", re.I)
TRAILING_NUM_RX = re.compile(r"(?:\s+\d{1,4}|\s*\(\d+\))+\s*$")


def _clean_ws(s: str) -> str:
    return re.sub(r"\s+", " ", s or "").strip()


def _clean_party(raw: str) -> str:
    s = _clean_ws(raw)
    s = TRAILING_ROLE_RX.sub("", s)
    s = PARTY_PREFIX_RX.sub("", s)
    s = re.sub(r"^[0-9]{2}[A-Z0-9]{10,14}\s+", "", s)
    s = PVT_SEP_RX.sub(r"\1. \2", s)
    s = ADDR_SPLIT_RX.split(s, maxsplit=1)[0]
    s = POST_CORP_RX.sub(r"\1", s)
    s = TRAILING_NUM_RX.sub("", s)
    return s.strip(" .,:;-_/")


def extract_clean_gstat_title(existing_title: str, full_text: str | None) -> str:
    if full_text:
        head = full_text[:4000]
        m = VS_RX.search(head)
        if m:
            left = _clean_party(re.sub(r"\s+[A-Z]$", "", _clean_ws(m.group(1))))
            right = _clean_party(m.group(2))
            if len(left) >= 3 and len(right) >= 3:
                return cap(f"{left} vs {right}", 500)

    if " vs " in (existing_title or ""):
        left_raw, right_raw = existing_title.split(" vs ", 1)
        left, right = _clean_party(left_raw), _clean_party(right_raw)
        if len(left) >= 3 and len(right) >= 3:
            return cap(f"{left} vs {right}", 500)

    cleaned = _clean_party(existing_title or "")
    return cap(cleaned if len(cleaned) >= 4 else (existing_title or ""), 500)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true", help="Preview changes without committing")
    ap.add_argument("--limit", type=int, default=0, help="Max rows to inspect (0 = all)")
    a = ap.parse_args(argv)

    with SessionLocal() as db:
        q = select(CaseLaw.id, CaseLaw.title, CaseLaw.full_text).where(CaseLaw.court_type == "gstat").order_by(CaseLaw.id)
        if a.limit:
            q = q.limit(a.limit)
        rows = db.execute(q).all()

        updates: list[tuple[int, str, str]] = []
        for cid, orig, ft in rows:
            new_title = extract_clean_gstat_title(orig, ft)
            if new_title and new_title != orig:
                updates.append((cid, orig, new_title))

        print(f"Inspected {len(rows)} GSTAT rows; {len(updates)} titles to update (dry_run={a.dry_run}).")
        for cid, orig, new_t in updates[:25]:
            print(f"  [#{cid}] {orig}\n       -> {new_t}")

        if not a.dry_run and updates:
            for cid, _, new_t in updates:
                db.execute(update(CaseLaw).where(CaseLaw.id == cid).values(title=new_t))
            db.commit()
            print(f"Committed {len(updates)} title updates.")


if __name__ == "__main__":
    main()
