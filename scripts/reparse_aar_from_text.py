"""One-time script to re-parse metadata/summary/disposition from existing full_text in Supabase.

Does NOT download PDFs from R2 or run OCR. Useful when parsing rules are updated
after OCR has already saved full_text (e.g., 2018 AAR batch).

    python -m scripts.reparse_aar_from_text --year 2018 --dry-run --limit 15
    python -m scripts.reparse_aar_from_text --year 2018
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

from sqlalchemy import text
from app.db import SessionLocal
from app.services.parsing import DATE_PATTERNS, cap, parse_date
from scripts.backfill_dispositions import classify_disposition, is_revenue_petitioner
from scripts.backfill_summaries import summarize_order, trim_clean
from scripts.ingest_pdfs import VS_RX
from scripts.ingest_rulings import (
    AAR_FAVOUR_RX,
    AAR_REJECT_RX,
    APPLICANT_RX,
    DATE_LABEL_RX,
    IN_RE_RX,
    MS_RX,
    ORDER_NO_RX,
    QUESTION_RX,
    RULING_TAIL_RX,
    _clean_ws,
)

STATES = [
    ("Andhra Pradesh", ["andhra pradesh", "apgst", "a.p."]),
    ("Arunachal Pradesh", ["arunachal pradesh"]),
    ("Assam", ["assam"]),
    ("Bihar", ["bihar"]),
    ("Chandigarh", ["chandigarh"]),
    ("Chhattisgarh", ["chhattisgarh", "chattisgarh"]),
    ("Dadra and Nagar Haveli", ["dadra and nagar haveli", "daman and diu"]),
    ("Delhi", ["delhi", "dilli"]),
    ("Goa", ["goa"]),
    ("Gujarat", ["gujarat", "gaar", "gijarat", "gujrat"]),
    ("Haryana", ["haryana", "haaar"]),
    ("Himachal Pradesh", ["himachal pradesh"]),
    ("Jammu and Kashmir", ["jammu and kashmir", "j&k"]),
    ("Jharkhand", ["jharkhand"]),
    ("Karnataka", ["karnataka", "karnatka", "kar adrg", "kar/"]),
    ("Kerala", ["kerala", "ker/"]),
    ("Ladakh", ["ladakh"]),
    ("Madhya Pradesh", ["madhya pradesh", "mp/", "m.p."]),
    ("Maharashtra", ["maharashtra", "maharastra", "mah/"]),
    ("Manipur", ["manipur"]),
    ("Meghalaya", ["meghalaya"]),
    ("Mizoram", ["mizoram"]),
    ("Nagaland", ["nagaland"]),
    ("Odisha", ["odisha", "orissa"]),
    ("Puducherry", ["puducherry", "pondicherry"]),
    ("Punjab", ["punjab"]),
    ("Rajasthan", ["rajasthan", "raj/"]),
    ("Sikkim", ["sikkim"]),
    ("Tamil Nadu", ["tamil nadu", "tamilnadu", "tn/"]),
    ("Telangana", ["telangana"]),
    ("Tripura", ["tripura"]),
    ("Uttar Pradesh", ["uttar pradesh", "up_aar", "up aar"]),
    ("Uttarakhand", ["uttarakhand", "uttrakhand"]),
    ("West Bengal", ["west bengal", "wbaar", "wb/"]),
]

TRAILING_NUM_RX = re.compile(r"\s*\(\d+\)\s*$")
STENO_PREFIX_RX = re.compile(r"^[A-Za-z]+(\s+[A-Za-z]+)?\s+Ct\.?\s*\d+\s+", re.I)


def clean_title(t: str) -> str:
    t = STENO_PREFIX_RX.sub("", t or "")
    t = re.sub(r"^(?:M\s*/?\s*[sl1]s\.?|Mis\.?|MJS)\s+", "", t, flags=re.I)
    t = re.sub(r"^[0-9]{2}[A-Z0-9]{10,14}\s+", "", t)
    t = re.split(
        r"[,;|/]|\((?!(?:India|P|I)\))|\b(?:Registered\s+Address|Plot\s+No|Survey\s+No|Door\s+No|D\.?\s*No|Ground\s+Floor|VPO|GSTIN|hereinafter)\b",
        t,
        maxsplit=1,
        flags=re.I,
    )[0]
    return TRAILING_NUM_RX.sub("", t).strip(" .:-_")


def folder_year_from_key(key: str | None) -> int | None:
    if not key:
        return None
    m = re.search(r"/(20\d{2})/", key)
    return int(m.group(1)) if m else None


def reparse_row(full_text: str, existing_title: str, court: str, fallback_year: int | None) -> dict:
    head = full_text[:4000]
    flat = _clean_ws(head)

    title = ""
    if court == "aaar":
        m = VS_RX.search(head)
        if m:
            left = re.sub(r"\s+[A-Z]$", "", _clean_ws(m.group(1)))
            title = _clean_ws(f"{left} vs {m.group(2)}")

    if not title:
        for rx in (APPLICANT_RX, IN_RE_RX, MS_RX):
            m = rx.search(head)
            if m:
                cand = _clean_ws(m.group(1)).rstrip(",.;:-")
                if (
                    3 <= len(cand) <= 150
                    and not re.search(r"^(gstin|date|address|jurisdiction)\b", cand, re.I)
                    and not re.fullmatch(r"[0-9A-Z]{12,18}", cand)
                ):
                    title = cand
                    break

    cleaned = clean_title(title) if (title and len(title) <= 200) else ""
    final_title = cleaned if len(cleaned) >= 4 else (clean_title(existing_title) or existing_title)

    cno = ORDER_NO_RX.search(flat)
    ds, d = "", None
    for chunk in (full_text[:3000], full_text[-1200:]):
        for m in DATE_LABEL_RX.finditer(chunk):
            for rx in DATE_PATTERNS:
                dm = rx.search(_clean_ws(m.group(1)))
                pd = parse_date(dm.group(1)) if dm else None
                if pd and 2017 <= pd.year <= 2027:
                    ds, d = dm.group(1), pd
                    break
            if d:
                break
        if not d:
            for rx in DATE_PATTERNS:
                dm = rx.search(chunk)
                pd = parse_date(dm.group(1)) if dm else None
                if pd and 2017 <= pd.year <= 2027:
                    ds, d = dm.group(1), pd
                    break
        if d:
            break

    head_lo = head[:2500].lower()
    state = next(
        (st for st, als in STATES if any(re.search(rf"(?<![a-z]){re.escape(a)}(?![a-z])", head_lo) for a in als)),
        "",
    )
    label = "AAAR" if court == "aaar" else "AAR"

    qm = QUESTION_RX.search(full_text[:12000])
    issue = trim_clean(_clean_ws(qm.group(1)), 600) if (qm and len(_clean_ws(qm.group(1))) >= 25) else ""

    summary = summarize_order(full_text)
    if not summary:
        rm = RULING_TAIL_RX.search(full_text[-4500:])
        if rm and len(_clean_ws(rm.group(1))) >= 40:
            summary = trim_clean(_clean_ws(rm.group(1)), 350)

    disp = classify_disposition(final_title, full_text)
    if disp.value == "unknown":
        tail = _clean_ws(full_text[-3000:])
        if AAR_FAVOUR_RX.search(tail):
            disp_val = "favour"
        elif AAR_REJECT_RX.search(tail):
            disp_val = "favour" if is_revenue_petitioner(final_title or "", full_text) else "against"
        else:
            disp_val = "unknown"
    else:
        disp_val = disp.value

    return dict(
        title=cap(final_title, 500),
        court_name=cap(f"{state} {label}".strip() if state else label, 200),
        court_line=cap(f"{label} - {state}" if state else label, 200),
        case_no=cap(_clean_ws(cno.group(1)) if cno else "", 300),
        date_text=cap(ds, 60),
        date_sortable=d,
        year=d.year if d else fallback_year,
        issue=issue,
        summary=summary,
        disposition=disp_val,
    )


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--court", default="aar", choices=["aar", "aaar"])
    ap.add_argument("--year", type=int, required=True, help="Folder year in pdf_storage_key (e.g. 2018)")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    prefix = f"case-law/{a.court}/{a.year}/%"
    sql = """
        SELECT id, title, year, pdf_storage_key, full_text
        FROM case_law
        WHERE court_type = :c
          AND pdf_storage_key LIKE :prefix
          AND full_text IS NOT NULL
          AND length(trim(full_text)) >= 200
        ORDER BY id ASC
    """
    if a.limit:
        sql += f" LIMIT {int(a.limit)}"

    with SessionLocal() as db:
        rows = db.execute(text(sql), {"c": a.court, "prefix": prefix}).mappings().all()

    print(f"Found {len(rows)} {a.court.upper()} {a.year} rows to re-parse (dry_run={a.dry_run}).")
    if not rows:
        return

    updates = []
    for r in rows:
        fb_year = folder_year_from_key(r["pdf_storage_key"]) or (r["year"] if r["year"] and r["year"] >= 2017 else a.year)
        meta = reparse_row(r["full_text"], r["title"], a.court, fb_year)
        updates.append({"id": r["id"], **meta})
        if a.dry_run:
            print(f"  [id={r['id']}] {r['title'][:35]} -> {meta['court_line']} | {meta['year']} | {meta['title'][:45]} | disp={meta['disposition']}")

    if a.dry_run:
        return

    with SessionLocal() as db:
        for i in range(0, len(updates), 50):
            chunk = updates[i : i + 50]
            db.execute(
                text("""
                    UPDATE case_law SET
                        title = :title,
                        court_name = :court_name,
                        court_line = :court_line,
                        case_no = :case_no,
                        date_text = :date_text,
                        date_sortable = :date_sortable,
                        year = :year,
                        issue = :issue,
                        summary = :summary,
                        disposition = :disposition
                    WHERE id = :id
                """),
                chunk,
            )
            db.commit()
            print(f"  Updated {min(i + 50, len(updates))}/{len(updates)}", flush=True)

    print(f"Done! Re-parsed and updated {len(updates)} rows.")


if __name__ == "__main__":
    main()
