"""Bulk-ingest AAR / AAAR PDFs into Postgres (case_law) + Cloudflare R2 in a single pass.

    python -m scripts.ingest_rulings "data/Case laws/AAR" --court aar --year 2018 --dry-run --limit 10
    python -m scripts.ingest_rulings "data/Case laws/AAR" --court aar --year 2018 --workers 4
    python -m scripts.ingest_rulings "data/Case laws/AAAR" --court aaar --workers 4

Properties
  * Single pass: extracts full_text (pdftotext + Tesseract OCR fallback), title, state/authority,
    order number, date, year, issue, summary, and disposition in one go.
  * Yearwise R2 storage: uploads PDFs to case-law/<court>/<year>/<md5>.pdf.
  * Resumable & idempotent: keyed by MD5 (case_law.source_file_hash, UNIQUE). Already-ingested
    files with a storage key are skipped before OCR runs.
  * Strict verification policy: disposition_verified is always False.
"""
import argparse
import os
import re
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from dotenv import load_dotenv
load_dotenv(BACKEND_DIR / ".env")

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert

from app.db import SessionLocal
from app.models import CaseLaw, Disposition
from app.services import storage
from app.services.parsing import DATE_PATTERNS, cap, md5_file, parse_date
from scripts.backfill_dispositions import classify_disposition, is_revenue_petitioner
from scripts.backfill_summaries import clean_text, summarize_order, trim_clean
from scripts.clean_case_titles import clean_title
from scripts.ingest_pdfs import VS_RX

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

ORDER_NO_RX = re.compile(
    r"(?:ADVANCE\s+RULING\s+NO\.?|AAR\s+No\.?|AAAR\s+No\.?|Order\s+No\.?)\s*[:\-]?\s*([A-Z0-9][A-Z0-9/.\- ]{3,80})",
    re.I,
)
APPLICANT_RX = re.compile(
    r"(?:Name\s+(?:and\s+address\s+)?of\s+(?:the\s+)?Applicant|Name\s+of\s+Appellant)\s*[:\-]?\s*([^\n]{3,120})",
    re.I,
)
IN_RE_RX = re.compile(r"\bIn\s+re\b\s*[:\-]?\s*([^\n]{3,120})", re.I)
MS_RX = re.compile(r"\bM/s\.?\s+([A-Za-z0-9][A-Za-z0-9 &.,'()\-]{2,100})")
DATE_LABEL_RX = re.compile(r"\bDate(?:d)?\s*[:\-]\s*([0-9A-Za-z.,/\- ]{6,25})", re.I)
QUESTION_RX = re.compile(
    r"(?:Question(?:\(s\)|s)?\s+(?:on\s+which\s+advance\s+ruling\s+is\s+sought|raised)|Questions?\s+for\s+Advance\s+Ruling)"
    r"[:\-\s]*\n(.*?)(?:\n\s*(?:2\.|3\.|4\.|Brief\s+Facts|Facts\s+of\s+the\s+case|Submission|Discussion|Findings|RULING|ORDER)\b)",
    re.I | re.S,
)
RULING_TAIL_RX = re.compile(
    r"(?:^|\n)\s*(?:RULING|ORDER)\s*(?:\n|:)\s*(.+?)(?:\n\s*(?:Place\s*:|Date\s*:|Copy\s+to\s*:|Member\s*\(|Note\s*:|$))",
    re.I | re.S,
)

AAR_REJECT_RX = re.compile(
    r"\b(?:application\s+(?:is|stands?)\s+(?:hereby\s+)?(?:rejected|dismissed|not\s+admitted|inadmissible)|"
    r"appeal\s+(?:is|stands?)\s+(?:hereby\s+)?dismissed|"
    r"ruling\s+pronounced\s+by\s+the\s+aar\s+is\s+(?:hereby\s+)?upheld)\b",
    re.I,
)
AAR_FAVOUR_RX = re.compile(
    r"\b(?:in\s+favour\s+of\s+(?:the\s+)?applicant|application\s+is\s+allowed)\b",
    re.I,
)


def extract_text_fast(path: Path, ocr: bool, ocr_pages: int) -> tuple[str, bool]:
    r = subprocess.run(["pdftotext", "-layout", "-enc", "UTF-8", str(path), "-"], capture_output=True, timeout=180)
    txt = r.stdout.decode("utf-8", "ignore")
    if len(txt.strip()) >= 200 or not ocr:
        return txt, False
    env = os.environ.copy()
    env["OMP_THREAD_LIMIT"] = "1"
    with tempfile.TemporaryDirectory() as td:
        subprocess.run(["pdftoppm", "-r", "150", "-l", str(ocr_pages), "-png", str(path), f"{td}/p"], capture_output=True, timeout=300)
        out = []
        for img in sorted(Path(td).glob("p*.png")):
            tr = subprocess.run(["tesseract", str(img), "-", "-l", "eng"], capture_output=True, env=env, timeout=180)
            out.append(tr.stdout.decode("utf-8", "ignore"))
        return "\n".join(out), True


def _clean_ws(s: str) -> str:
    return re.sub(r"\s+", " ", s or "").strip()


def _folder_year(path: Path, root: Path) -> int | None:
    try:
        rel_parts = path.relative_to(root).parts
    except ValueError:
        rel_parts = path.parts
    for part in rel_parts:
        if re.fullmatch(r"20\d{2}", part):
            return int(part)
    return None


def _title_from_filename(path: Path) -> str:
    stem = path.stem
    stem = re.sub(r"^\d+[-_]", "", stem)
    stem = re.sub(r"(?i)^(aar|aaar)[-_ ]*(no\.?\s*[\d.\-]+[-_ ]*)?", "", stem)
    stem = re.sub(r"(?i)(_compressed|_0001|_order|_\d+)$", "", stem)
    stem = re.sub(r"[_]+", " ", stem)
    stem = re.sub(r"\s+", " ", stem).strip(" -_")
    return stem.title() if stem else path.stem


def _derive_state(head: str, path: Path) -> str:
    hay = f"{head[:2500].lower()} {path.name.lower()}"
    for state, aliases in STATES:
        for alias in aliases:
            if re.search(rf"(?<![a-z]){re.escape(alias)}(?![a-z])", hay):
                return state
    return ""


def _extract_date(text_: str):
    head = text_[:3000]
    tail = text_[-1200:]
    for chunk in (head, tail):
        for m in DATE_LABEL_RX.finditer(chunk):
            cand = _clean_ws(m.group(1))
            for rx in DATE_PATTERNS:
                dm = rx.search(cand)
                if dm:
                    d = parse_date(dm.group(1))
                    if d and 2017 <= d.year <= 2027:
                        return dm.group(1), d
        for rx in DATE_PATTERNS:
            dm = rx.search(chunk)
            if dm:
                d = parse_date(dm.group(1))
                if d and 2017 <= d.year <= 2027:
                    return dm.group(1), d
    return "", None


def _extract_issue(text_: str) -> str:
    m = QUESTION_RX.search(text_[:12000])
    if not m:
        return ""
    raw = _clean_ws(m.group(1))
    if len(raw) < 25:
        return ""
    return trim_clean(raw, 600)


def _extract_summary(text_: str) -> str:
    s = summarize_order(text_)
    if s:
        return s
    m = RULING_TAIL_RX.search(text_[-4500:])
    if m:
        ruling = _clean_ws(m.group(1))
        if len(ruling) >= 40:
            return trim_clean(ruling, 350)
    return ""


def _classify_ruling_disposition(title: str, text_: str) -> Disposition:
    d = classify_disposition(title, text_)
    if d != Disposition.unknown:
        return d
    tail = _clean_ws(text_[-3000:])
    if not tail:
        return Disposition.unknown
    if AAR_FAVOUR_RX.search(tail):
        return Disposition.favour
    if AAR_REJECT_RX.search(tail):
        rev_pet = is_revenue_petitioner(title or "", text_)
        return Disposition.favour if rev_pet else Disposition.against
    return Disposition.unknown


def analyse_ruling(text_: str, path: Path, court: str, folder_yr: int | None) -> dict:
    head = text_[:4000]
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
                if 3 <= len(cand) <= 150 and not re.search(r"^(gstin|date|address|jurisdiction)\b", cand, re.I):
                    title = cand
                    break

    if not title or len(title) > 200:
        title = _title_from_filename(path)
    title = clean_title(title)
    title = re.sub(r"^(?:M\s*/?\s*[sl1]s\.?|Mis\.?|MJS)\s+", "", title, flags=re.I)
    title = re.sub(r"^[0-9]{2}[A-Z0-9]{10,14}\s+", "", title)
    title = re.split(
        r"[,;|/]|\((?!(?:India|P|I)\))|\b(?:Registered\s+Address|Plot\s+No|Survey\s+No|Door\s+No|D\.?\s*No|Ground\s+Floor|VPO|GSTIN|hereinafter)\b",
        title,
        maxsplit=1,
        flags=re.I,
    )[0].strip(" .:-_")
    if len(title) < 4:
        title = _title_from_filename(path)

    cno = ORDER_NO_RX.search(flat)
    ds, d = _extract_date(text_)
    year = d.year if d else folder_yr

    state = _derive_state(head, path)
    label = "AAAR" if court == "aaar" else "AAR"
    court_name = f"{state} {label}".strip() if state else label
    court_line = f"{label} - {state}" if state else label

    issue = _extract_issue(text_)
    summary = _extract_summary(text_)
    disposition = _classify_ruling_disposition(title, text_)

    return dict(
        title=cap(title, 500),
        court_name=cap(court_name, 200),
        court_line=cap(court_line, 200),
        case_no=cap(_clean_ws(cno.group(1)) if cno else "", 300),
        citation="",
        date_text=cap(ds, 60),
        date_sortable=d,
        year=year,
        issue=issue,
        summary=summary,
        disposition=disposition,
    )


def process(path: Path, a) -> tuple[str, dict | None, str]:
    try:
        h = md5_file(str(path))
        folder_yr = _folder_year(path, a.root)
        ex = a.existing_hashes.get(h)
        if ex and (ex[1] or a.no_upload or a.dry_run):
            return "dup", None, path.name

        yr_seg = str(folder_yr or "unknown")
        label = "AAAR" if a.court == "aaar" else "AAR"

        if a.minimal:
            key = f"case-law/{a.court}/{yr_seg}/{h}.pdf"
            title = cap(clean_title(_title_from_filename(path)), 500)
            if ex and not a.dry_run:
                storage.upload_file(str(path), key)
                with SessionLocal() as db:
                    db.execute(text("UPDATE case_law SET pdf_storage_key=:k WHERE id=:i"), {"k": key, "i": ex[0]})
                    db.commit()
                return "backfilled", None, path.name
            if a.dry_run:
                return "new", None, f"[MINIMAL] {path.name} -> {label} | {folder_yr} | {title[:55]} | key={key}"
            if not a.no_upload:
                storage.upload_file(str(path), key)
            row = dict(
                court_type=a.court,
                title=title,
                court_name=label,
                court_line=label,
                case_no="",
                citation="",
                date_text="",
                date_sortable=None,
                year=folder_yr,
                issue="",
                summary="",
                full_text=None,
                disposition=Disposition.unknown,
                disposition_verified=False,
                tag="CATALOGUED",
                pdf_storage_key=None if a.no_upload else key,
                source_file_hash=h,
            )
            return "new", row, f"{path.name} -> {title[:60]}"

        text_, used_ocr = extract_text_fast(path, a.ocr, a.ocr_pages)
        text_ = text_.replace("\x00", "")
        meta = analyse_ruling(text_, path, a.court, folder_yr)

        yr_seg = str(folder_yr or meta["year"] or "unknown")
        key = f"case-law/{a.court}/{yr_seg}/{h}.pdf"

        if ex and not a.dry_run:
            storage.upload_file(str(path), key)
            with SessionLocal() as db:
                db.execute(text("UPDATE case_law SET pdf_storage_key=:k WHERE id=:i"), {"k": key, "i": ex[0]})
                db.commit()
            return "backfilled", None, path.name

        if a.dry_run:
            tag = "[OCR] " if used_ocr else ""
            return (
                "new",
                None,
                f"{tag}{path.name} -> {meta['court_line']} | {meta['year']} | {meta['title'][:55]} | disp={meta['disposition'].value} | sum={len(meta['summary'])}c | iss={len(meta['issue'])}c | key={key}",
            )

        if not a.no_upload:
            storage.upload_file(str(path), key)

        row = dict(
            court_type=a.court,
            **meta,
            full_text=text_[: a.max_chars] or None,
            disposition_verified=False,
            tag="CATALOGUED",
            pdf_storage_key=None if a.no_upload else key,
            source_file_hash=h,
        )
        return "new", row, ("ocr " if used_ocr else "") + f"{path.name} -> {meta['title'][:60]}"
    except Exception as e:
        return "failed", None, f"{path.name}: {type(e).__name__}: {e}"


def flush(rows: list[dict]) -> None:
    if not rows:
        return
    with SessionLocal() as db:
        db.execute(insert(CaseLaw).values(rows).on_conflict_do_nothing(index_elements=["source_file_hash"]))
        db.commit()
    rows.clear()


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("root", type=Path)
    ap.add_argument("--court", required=True, choices=["aar", "aaar"])
    ap.add_argument("--year", type=int, help="Process only PDFs under this year subfolder (e.g. 2018)")
    ap.add_argument("--offset", type=int, default=0, help="Skip first N files")
    ap.add_argument("--limit", type=int, default=0, help="Max files to process")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--batch", type=int, default=50)
    ap.add_argument("--ocr-pages", type=int, default=20)
    ap.add_argument("--max-chars", type=int, default=75_000)
    ap.add_argument("--no-ocr", dest="ocr", action="store_false")
    ap.add_argument("--minimal", action="store_true", help="Upload PDF + insert minimal row (full_text=NULL) for later Colab OCR")
    ap.add_argument("--no-upload", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)

    scan_root = (a.root / str(a.year)) if a.year else a.root
    files = sorted(p for p in scan_root.rglob("*") if p.suffix.lower() == ".pdf" and p.is_file())
    if a.offset:
        files = files[a.offset :]
    if a.limit:
        files = files[: a.limit]
    if not files:
        sys.exit(f"No PDFs found under {scan_root}")

    if not a.no_upload and not a.dry_run:
        storage.ensure_bucket()

    with SessionLocal() as db:
        rows = db.execute(
            select(CaseLaw.source_file_hash, CaseLaw.id, CaseLaw.pdf_storage_key).where(
                CaseLaw.court_type == a.court,
                CaseLaw.source_file_hash.is_not(None),
            )
        ).all()
        a.existing_hashes = {r.source_file_hash: (r.id, r.pdf_storage_key) for r in rows}

    print(f"{len(files)} {a.court.upper()} PDFs queued (root={scan_root}, existing={len(a.existing_hashes)}, minimal={a.minimal}, dry_run={a.dry_run}, workers={a.workers}, ocr={a.ocr})")
    stats = dict(new=0, dup=0, backfilled=0, failed=0)
    batch: list[dict] = []
    seen_in_run: set[str] = set()
    samples: list[str] = []
    failed_samples: list[str] = []

    with ThreadPoolExecutor(a.workers) as ex:
        for i, fut in enumerate(as_completed([ex.submit(process, p, a) for p in files]), 1):
            status, row, msg = fut.result()
            if status == "new":
                h = row["source_file_hash"] if row else msg
                if h in seen_in_run:
                    stats["dup"] += 1
                else:
                    seen_in_run.add(h)
                    stats["new"] += 1
                    if len(samples) < 20:
                        samples.append(msg)
                    if row and not a.dry_run:
                        batch.append(row)
                if len(batch) >= a.batch and not a.dry_run:
                    flush(batch)
            else:
                stats[status] += 1
                if status == "failed":
                    failed_samples.append(msg)

            if i % 50 == 0 or i == len(files):
                print(f"  [{i}/{len(files)}] {stats}", flush=True)

        if not a.dry_run:
            flush(batch)

    print("\n" + "=" * 60)
    print(f"RULINGS INGESTION: {a.court.upper()} ({'DRY RUN' if a.dry_run else 'COMPLETED'})")
    print("=" * 60)
    for k, v in stats.items():
        print(f"  {k:12s}: {v}")
    if samples:
        print("\nSamples:")
        for s in samples:
            print(f"  + {s}")
    if failed_samples:
        print(f"\nFailures ({len(failed_samples)}):")
        for s in failed_samples[:15]:
            print(f"  x {s}")
    return stats


if __name__ == "__main__":
    main()
