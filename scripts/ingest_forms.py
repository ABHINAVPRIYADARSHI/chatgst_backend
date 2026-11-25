"""Idempotent ingestion of GST statutory forms into Cloudflare R2 + Supabase.

Usage:
    cd chatgst-system/backend
    .\\venv\\Scripts\\python.exe -m scripts.ingest_forms [--dry-run] [--workers 4]

Properties:
  * Human-readable storage keys: forms/<Category>/<FileName>.pdf
  * Lean metadata footprint in Supabase: form_code, category, title, rule_reference, short description snippet, content_hash
  * Zero full-text dump in DB, keeping Supabase free tier (<300 KB total for all 227 forms)
  * Idempotent & resumable: checks storage.exists() and uses ON CONFLICT DO NOTHING on content_hash.
"""
import argparse
import hashlib
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from sqlalchemy.dialects.postgresql import insert

from app.db import SessionLocal
from app.models import GSTForm
from app.services import storage

# Standard canonical metadata for notices / orders where PDF header only contains "Reference No:" or blank
KNOWN_FORMS_META = {
    # GST Amnesty Scheme 2024
    "download(1).pdf": ("FORM GST SPL-01", "See rule 164(4)", "Application for waiver of interest or penalty or both under section 128A"),
    "download (02).pdf": ("FORM GST SPL-02", "See rule 164(11)", "Order for waiver of interest or penalty or both under section 128A"),
    "download (03).pdf": ("FORM GST SPL-03", "See rule 164(13)", "Summary of order for waiver of interest or penalty or both under section 128A"),
    "download (04).pdf": ("FORM GST SPL-04", "See rule 164(9)", "Notice for rejection of application under section 128A"),
    "download (05).pdf": ("FORM GST SPL-05", "See rule 164(10)", "Reply to notice for rejection of application under section 128A"),
    "download (06).pdf": ("FORM GST SPL-06", "See rule 164(11)", "Order of rejection of application under section 128A"),
    "download (7).pdf": ("FORM GST SPL-07", "See rule 164(15)", "Application for withdrawal of appeal under section 128A"),
    "download (8).pdf": ("FORM GST SPL-08", "See rule 164(16)", "Intimation of withdrawal of appeal under section 128A"),
    # Assessment
    "FORM GST ASMT - 02.pdf": ("FORM GST ASMT-02", "See rule 98(2)", "Notice for seeking additional information / clarification for provisional assessment"),
    "FORM GST ASMT -04.pdf": ("FORM GST ASMT-04", "See rule 98(3)", "Order for provisional assessment"),
    "FORM GST ASMT - 06.pdf": ("FORM GST ASMT-06", "See rule 98(4)", "Notice for seeking additional information / clarification for final assessment"),
    "FORM GST ASMT -07.pdf": ("FORM GST ASMT-07", "See rule 98(5)", "Final assessment order"),
    "FORM GST ASMT - 09.pdf": ("FORM GST ASMT-09", "See rule 98(7)", "Order for release of security"),
    "FORM GST ASMT -10.pdf": ("FORM GST ASMT-10", "See rule 99(1)", "Notice for intimating discrepancies in the return after scrutiny"),
    "FORM GST ASMT-12.pdf": ("FORM GST ASMT-12", "See rule 99(3)", "Order of acceptance of discrepancies / intimation"),
    "FORM GST ASMT - 13.pdf": ("FORM GST ASMT-13", "See rule 100(1)", "Assessment order under section 62 (Best judgment assessment)"),
    "FORM GST ASMT - 14.pdf": ("FORM GST ASMT-14", "See rule 100(2)", "Show cause notice for assessment under section 63"),
    "FORM GST ASMT - 15.pdf": ("FORM GST ASMT-15", "See rule 100(2)", "Assessment order under section 63"),
    "FORM GST ASMT - 16.pdf": ("FORM GST ASMT-16", "See rule 100(3)", "Assessment order under section 64 (Summary assessment)"),
    "FORM GST ASMT - 18.pdf": ("FORM GST ASMT-18", "See rule 100(5)", "Order on application for withdrawal of summary assessment"),
    # Audit
    "FORM GST ADT-01.pdf": ("FORM GST ADT-01", "See rule 101(2)", "Notice for conducting audit under section 65"),
    "FORM GST ADT - 02.pdf": ("FORM GST ADT-02", "See rule 101(5)", "Audit report under section 65(6)"),
    "FORM GST ADT- 03.pdf": ("FORM GST ADT-03", "See rule 102(1)", "Communication to conduct special audit under section 66"),
    "FORM GST ADT- 04.pdf": ("FORM GST ADT-04", "See rule 102(2)", "Information of findings on special audit under section 66(5)"),
    # Composition Levy
    "FORM GST CMP-05.pdf": ("FORM GST CMP-05", "See rule 6(4)", "Notice to show cause why opt for composition levy should not be denied"),
    "FORM GST CMP-07.pdf": ("FORM GST CMP-07", "See rule 6(5)", "Order for accepting / rejecting application or denial of composition levy"),
    # Compounding Offence
    "FORM GST CPD-02.pdf": ("FORM GST CPD-02", "See rule 162(3)", "Order on application for compounding of offence"),
    # Demand and Recovery
    "FORM GST DRC - 01.pdf": ("FORM GST DRC-01", "See rule 100(2) & 142(1)(a)", "Summary of show cause notice"),
    "FORM GST DRC-01A.pdf": ("FORM GST DRC-01A", "See rule 142(1A)", "Intimation of tax ascertained through DRC-01A"),
    "GST DRC_01B.pdf": ("FORM GST DRC-01B", "See rule 88C", "Intimation of difference in liability in GSTR-1 and GSTR-3B"),
    "FORM GST DRC -02.pdf": ("FORM GST DRC-02", "See rule 142(1)(b)", "Summary of statement"),
    "FORM GST DRC-04.pdf": ("FORM GST DRC-04", "See rule 142(2)", "Acknowledgment of acceptance of payment"),
    "FORM GST DRC- 05 .pdf": ("FORM GST DRC-05", "See rule 142(3)", "Intimation of conclusion of proceedings"),
    "FORM GST DRC - 07.pdf": ("FORM GST DRC-07", "See rule 142(5)", "Summary of the order creating demand"),
    "FORM GST DRC - 08.pdf": ("FORM GST DRC-08", "See rule 142(7)", "Rectification of order"),
    "FORM GST DRC - 09.pdf": ("FORM GST DRC-09", "See rule 143", "Order for recovery through specified officer"),
    "FORM GST DRC -10.pdf": ("FORM GST DRC-10", "See rule 144(1)", "Notice for recovery through execution of decree"),
    "FORM GST DRC - 16.pdf": ("FORM GST DRC-16", "See rule 151(1)", "Notice for attachment and sale of immovable property"),
    "FORM GST DRC - 19.pdf": ("FORM GST DRC-19", "See rule 154(1)", "Application to magistrate for recovery of tax as fine"),
    "FORM GST DRC - 21.pdf": ("FORM GST DRC-21", "See rule 158(2)", "Order for payment of tax in installments"),
    "FORM GST DRC - 22.pdf": ("FORM GST DRC-22", "See rule 159(1)", "Provisional attachment of property under section 83"),
    "FORM GST DRC - 23.pdf": ("FORM GST DRC-23", "See rule 159(3)", "Order for restoration of provisionally attached property"),
    "FORM GST DRC - 24.pdf": ("FORM GST DRC-24", "See rule 160", "Intimation to court or liquidator of pending proceedings"),
    "FORM GST DRC - 25.pdf": ("FORM GST DRC-25", "See rule 161", "Intimation of continuation of recovery proceedings"),
    # Inspection
    "FORM GST INS - 01.pdf": ("FORM GST INS-01", "See rule 139(1)", "Authorisation for inspection, search and seizure"),
    "FORM GST INS-02.pdf": ("FORM GST INS-02", "See rule 139(2)", "Order of seizure"),
    "FORM GST INS-03.pdf": ("FORM GST INS-03", "See rule 139(4)", "Order of prohibition"),
    "FORM GST INS-04.pdf": ("FORM GST INS-04", "See rule 140(1)", "Bond for release of seized goods"),
    "FORM GST INS-05.pdf": ("FORM GST INS-05", "See rule 141(1)", "Order of release of goods / things"),
    # Payment
    "Form GST PMT-01.pdf": ("FORM GST PMT-01", "See rule 85(1)", "Electronic Liability Register"),
    "FORM GST PMT -02.pdf": ("FORM GST PMT-02", "See rule 86(1)", "Electronic Credit Ledger"),
    "FORM GST PMT -03.pdf": ("FORM GST PMT-03", "See rule 86(4)", "Order for re-credit of amount to cash/credit ledger"),
    "FORM GST PMT-04.pdf": ("FORM GST PMT-04", "See rule 87(1)", "Application for intimation of discrepancy in Electronic Credit Ledger"),
    "FORM GST PMT-05.pdf": ("FORM GST PMT-05", "See rule 87(1)", "Electronic Cash Ledger"),
    "FORM GST PMT-06.pdf": ("FORM GST PMT-06", "See rule 87(2)", "Challan for deposit of goods and services tax"),
    "FORM GST PMT -07.pdf": ("FORM GST PMT-07", "See rule 87(8)", "Application for intimating discrepancy in Electronic Cash Ledger"),
    # Revisional Authority
    "FORM GST RVN - 01.pdf": ("FORM GST RVN-01", "See rule 109B", "Notice under section 108 by Revisional Authority"),
    # Return
    "FORM GSTR-3A.pdf": ("FORM GSTR-3A", "See rule 68", "Notice to return defaulter under section 46 for not filing return"),
}

RULE_RX = re.compile(r"\[\s*(?:See\s+)?rule\s+([^\]]+)\]", re.I)


def md5_file(path: Path) -> str:
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def clean_form_code(stem: str) -> str:
    s = re.sub(r"[\s_]+", " ", stem.strip())
    s = re.sub(r"\s*-\s*", "-", s)
    s = re.sub(r"(?i)^form\s+gst\s+", "FORM GST ", s)
    s = re.sub(r"(?i)^form-gst-", "FORM GST ", s)
    s = re.sub(r"(?i)^form\s*gstr[- ]*", "FORM GSTR-", s)
    s = re.sub(r"(?i)^form\s+gst\s*rfd[- ]*", "FORM GST RFD-", s)
    s = re.sub(r"(?i)^report_gst_stl-", "Report GST STL-", s)
    s = re.sub(r"-+", "-", s)
    return s.strip()


def clean_spaces(s: str) -> str:
    return re.sub(r"\s+", " ", s or "").strip()


def extract_pdf_head(path: Path) -> str:
    try:
        r = subprocess.run(["pdftotext", "-l", "2", "-enc", "UTF-8", str(path), "-"], capture_output=True, timeout=30)
        return r.stdout.decode("utf-8", "ignore")
    except Exception:
        return ""


def parse_form_metadata(pdf_path: Path) -> dict:
    cat = pdf_path.parent.name
    fname = pdf_path.name

    # Check known metadata dictionary first
    if fname in KNOWN_FORMS_META:
        code, rule, title = KNOWN_FORMS_META[fname]
        desc = f"{title}. Statutory form under the Goods and Services Tax Rules."
        return {
            "form_code": code,
            "category": cat,
            "title": title,
            "rule_reference": rule,
            "description": desc,
        }

    txt = extract_pdf_head(pdf_path)

    rm = RULE_RX.search(txt[:1500])
    rule = f"See rule {clean_spaces(rm.group(1))}" if rm else ""

    code = clean_form_code(pdf_path.stem)

    lines = [clean_spaces(l) for l in txt[:2000].split("\n") if clean_spaces(l)]
    title = ""
    for i, l in enumerate(lines[:8]):
        if "see rule" in l.lower() and i + 1 < len(lines):
            cand = lines[i + 1]
            if len(cand) > 3 and not cand.startswith(("1.", "Part", "Year", "Table", "Period", "Reference", "Date:", "To,", "GSTIN")):
                title = cand
                if i + 2 < len(lines) and not lines[i + 2].startswith(("1.", "Part", "Year", "Table", "Period", "Reference", "To")):
                    if len(cand) < 60 and not cand.endswith("."):
                        title += " " + lines[i + 2]
            break

    if not title:
        for l in lines[:6]:
            if not any(k in l.lower() for k in ["form gst", "government of india", "see rule", "page", "reference no", "date:", "to,"]):
                if len(l) > 10:
                    title = l
                    break

    if not title:
        title = code

    # Extract a lean description snippet (max 350 chars)
    body_snippet = ""
    for l in lines[2:]:
        if len(body_snippet) > 300:
            break
        if l and l != title and "see rule" not in l.lower():
            body_snippet += (" " if body_snippet else "") + l

    desc = clean_spaces(body_snippet)[:350]

    return {
        "form_code": clean_spaces(code)[:80],
        "category": cat[:80],
        "title": clean_spaces(title)[:500],
        "rule_reference": rule[:150],
        "description": desc,
    }


def process_file(pdf_path: Path, root_dir: Path, dry_run: bool = False) -> dict:
    rel_path = pdf_path.relative_to(root_dir)
    cat = pdf_path.parent.name
    # Human-readable R2 key: forms/<Category>/<FileName>
    storage_key = f"forms/{cat}/{pdf_path.name}"
    h = md5_file(pdf_path)
    meta = parse_form_metadata(pdf_path)

    uploaded = False
    if not dry_run and storage.enabled():
        if not storage.exists(storage_key):
            storage.upload_file(str(pdf_path), storage_key)
            uploaded = True

    return {
        **meta,
        "pdf_storage_key": storage_key,
        "content_hash": h,
        "_uploaded": uploaded,
        "_rel_path": str(rel_path),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--forms-dir", type=Path, default=Path(__file__).resolve().parent.parent.parent / "data" / "Forms")
    parser.add_argument("--dry-run", action="store_true", help="Inspect and parse without DB or S3 changes")
    parser.add_argument("--workers", type=int, default=4, help="Concurrent upload threads")
    args = parser.parse_args()

    if not args.forms_dir.exists():
        print(f"Error: forms directory not found at {args.forms_dir}", file=sys.stderr)
        sys.exit(1)

    files = sorted(args.forms_dir.rglob("*.pdf"))
    print(f"Found {len(files)} form PDFs in {args.forms_dir}")
    print(f"Dry-run: {args.dry_run}, Workers: {args.workers}")

    results = []
    print("Processing files...")
    with ThreadPoolExecutor(max_workers=args.workers) as executor:
        futures = {executor.submit(process_file, f, args.forms_dir, args.dry_run): f for f in files}
        for future in as_completed(futures):
            res = future.result()
            results.append(res)
            status = "UPLOADED" if res["_uploaded"] else "EXISTS/SKIP"
            if args.dry_run:
                status = "DRY-RUN"
            print(f"  [{status}] {res['category']} -> {res['form_code']} ({res['title'][:40]}...)")

    if args.dry_run:
        print(f"\nDry run complete. Parsed {len(results)} forms successfully. No DB or R2 changes made.")
        return

    # Bulk insert into Supabase
    print("\nInserting records into Supabase `gst_forms`...")
    db_rows = [
        {
            "form_code": r["form_code"],
            "category": r["category"],
            "title": r["title"],
            "rule_reference": r["rule_reference"],
            "description": r["description"],
            "pdf_storage_key": r["pdf_storage_key"],
            "content_hash": r["content_hash"],
        }
        for r in results
    ]

    with SessionLocal() as db:
        stmt = insert(GSTForm).values(db_rows).on_conflict_do_nothing(index_elements=["content_hash"])
        res = db.execute(stmt)
        db.commit()
        print(f"Supabase upsert complete: {res.rowcount} new rows inserted (out of {len(db_rows)} total).")


if __name__ == "__main__":
    main()
