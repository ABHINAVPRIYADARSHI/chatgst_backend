"""Bulk-ingest GSTAT / NAA PDFs into Postgres (case_law) + Cloudflare R2.

    python -m scripts.ingest_gstat "data/GSTAT" --minimal --dry-run --limit 10
    python -m scripts.ingest_gstat "data/GSTAT" --minimal --workers 6
    python -m scripts.ingest_gstat "data/GSTAT" --workers 4

Properties
  * --minimal: uploads PDFs to R2 and inserts minimal rows (full_text=NULL) in seconds
    so GPU OCR + metadata extraction can run later in colab_aar_ocr.ipynb (COURT_TYPE='gstat').
  * Full mode: extracts full_text (pdftotext + Tesseract OCR fallback), title, bench/court_line,
    case/order number, date, year, summary, and disposition in one pass.
  * R2 storage: uploads PDFs to case-law/gstat/<year>/<md5>.pdf.
  * Resumable & idempotent: keyed by MD5 (case_law.source_file_hash, UNIQUE). Already-ingested
    files with a storage key are skipped before any PDF parsing or OCR runs.
  * Strict verification policy: disposition_verified is always False.
"""
import argparse
import os
import re
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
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
from app.services.parsing import DATE_PATTERNS, cap, derive_court, md5_file, parse_date
from scripts.backfill_dispositions import classify_disposition
from scripts.backfill_summaries import summarize_order, trim_clean
from scripts.clean_case_titles import clean_title
from scripts.ingest_pdfs import VS_RX

UNIX_TS_PREFIX_RX = re.compile(r"^(1[5-8]\d{8})[-_ ]*")
FILENAME_DATE_RX = re.compile(r"\bdt\.?\s*(\d{1,2}[./-]\d{1,2}[./-]\d{4})\b", re.I)

GSTAT_CASE_NO_RX = re.compile(
    r"((?:NAPA|APL)/\d+/[A-Z]+/\d{4}|"
    r"(?:Case|Appeal|Order|F\.?\s*Order)\s+No\.?\s*[:\-]?\s*[A-Z0-9][A-Z0-9/.\- ]{1,60})",
    re.I,
)
APPLICANT_RX = re.compile(
    r"(?:Name\s+(?:and\s+address\s+)?of\s+(?:the\s+)?(?:Applicant|Appellant|Respondent)|DGAP\s+vs\.?)\s*[:\-]?\s*([^\n]{3,120})",
    re.I,
)
MS_RX = re.compile(r"\bM/s\.?\s+([A-Za-z0-9][A-Za-z0-9 &.,'()\-]{2,100})")
DATE_LABEL_RX = re.compile(r"\bDate(?:d)?\s*[:\-]\s*([0-9A-Za-z.,/\- ]{6,25})", re.I)
RULING_TAIL_RX = re.compile(
    r"(?:^|\n)\s*(?:ORDER|FINAL\s+ORDER|CONCLUSION)\s*(?:\n|:)\s*(.+?)(?:\n\s*(?:Place\s*:|Date(?:d)?\s*:|Copy\s+to\s*:|Sd/-|$))",
    re.I | re.S,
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


def _year_from_filename(path: Path) -> int | None:
    dm = FILENAME_DATE_RX.search(path.stem)
    if dm:
        d = parse_date(dm.group(1).replace("-", "."))
        if d and 2017 <= d.year <= 2027:
            return d.year
    m = UNIX_TS_PREFIX_RX.match(path.stem)
    if m:
        ts = int(m.group(1))
        yr = datetime.fromtimestamp(ts, tz=timezone.utc).year
        if 2017 <= yr <= 2027:
            return yr
    ym = re.search(r"(?<!\d)(20(?:1[7-9]|2[0-7]))(?!\d)", path.stem)
    return int(ym.group(1)) if ym else None


def _title_from_filename(path: Path) -> str:
    stem = path.stem
    # Strip stacked 10-digit Unix timestamp prefixes (e.g. 15326900121532088973...)
    while UNIX_TS_PREFIX_RX.match(stem):
        stem = UNIX_TS_PREFIX_RX.sub("", stem, count=1)
    stem = re.sub(r"(?i)\b(?:final\s*order|f\.?\s*order|order|scanned|scan|compressed|ilovepdf_merged)\b", " ", stem)
    stem = re.sub(r"(?i)\b(?:no\.?\s*[\d.\-]+|dt\.?\s*[\d.\-]+)\b", " ", stem)
    stem = re.sub(r"[_]+", " ", stem)
    stem = re.sub(r"\s+", " ", stem).strip(" -_.")
    return stem.title() if len(stem) >= 3 else path.stem


def _extract_date(text_: str):
    head = text_[:3000]
    tail = text_[-1500:]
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


def _derive_gstat_court(text_: str, title: str) -> tuple[str, str]:
    head = text_[:3000]
    if re.search(r"\b(?:NAPA/|Anti-?Profiteering|Section\s+171)\b", head, re.I):
        return "GSTAT", "GSTAT (Anti-Profiteering)"
    return derive_court("gstat", title, head)


def analyse_gstat(text_: str, path: Path, fallback_yr: int | None) -> dict:
    head = text_[:4000]
    flat = _clean_ws(head)

    title = ""
    m = VS_RX.search(head)
    if m:
        left = re.sub(r"\s+[A-Z]$", "", _clean_ws(m.group(1)))
        right = re.sub(r"\s*\.{2,}\s*(?:Respondent|Appellant).*$", "", _clean_ws(m.group(2)), flags=re.I)
        title = _clean_ws(f"{left} vs {right}")

    if not title or len(title) > 200:
        for rx in (APPLICANT_RX, MS_RX):
            m = rx.search(head)
            if m:
                cand = _clean_ws(m.group(1)).rstrip(",.;:-")
                if 3 <= len(cand) <= 150 and not re.search(r"^(gstin|date|address|jurisdiction)\b", cand, re.I):
                    title = cand
                    break

    if not title or len(title) > 200:
        title = _title_from_filename(path)
    title = clean_title(title)
    if len(title) < 4:
        title = _title_from_filename(path)

    cno = GSTAT_CASE_NO_RX.search(flat)
    ds, d = _extract_date(text_)
    year = d.year if d else fallback_yr

    court_name, court_line = _derive_gstat_court(text_, title)
    summary = _extract_summary(text_)
    disposition = classify_disposition(title, text_)

    return dict(
        title=cap(title, 500),
        court_name=cap(court_name, 200),
        court_line=cap(court_line, 200),
        case_no=cap(_clean_ws(cno.group(1)) if cno else "", 300),
        citation="",
        date_text=cap(ds, 60),
        date_sortable=d,
        year=year,
        issue="",
        summary=summary,
        disposition=disposition,
    )


def process(path: Path, a) -> tuple[str, dict | None, str]:
    try:
        h = md5_file(str(path))
        file_yr = _year_from_filename(path)
        ex = a.existing_hashes.get(h)
        if ex and (ex[1] or a.no_upload or a.dry_run):
            return "dup", None, path.name

        yr_seg = str(file_yr or "unknown")

        if a.minimal:
            key = f"case-law/gstat/{yr_seg}/{h}.pdf"
            title = cap(clean_title(_title_from_filename(path)), 500)
            if ex and not a.dry_run:
                storage.upload_file(str(path), key)
                with SessionLocal() as db:
                    db.execute(text("UPDATE case_law SET pdf_storage_key=:k WHERE id=:i"), {"k": key, "i": ex[0]})
                    db.commit()
                return "backfilled", None, path.name
            if a.dry_run:
                return "new", None, f"[MINIMAL] {path.name} -> GSTAT | {file_yr} | {title[:55]} | key={key}"
            if not a.no_upload:
                storage.upload_file(str(path), key)
            row = dict(
                court_type="gstat",
                title=title,
                court_name="GSTAT",
                court_line="GSTAT",
                case_no="",
                citation="",
                date_text="",
                date_sortable=None,
                year=file_yr,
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
        meta = analyse_gstat(text_, path, file_yr)

        yr_seg = str(meta["year"] or file_yr or "unknown")
        key = f"case-law/gstat/{yr_seg}/{h}.pdf"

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
                f"{tag}{path.name} -> {meta['court_line']} | {meta['year']} | {meta['title'][:55]} | cno={meta['case_no'][:25]} | disp={meta['disposition'].value} | sum={len(meta['summary'])}c | key={key}",
            )

        if not a.no_upload:
            storage.upload_file(str(path), key)

        row = dict(
            court_type="gstat",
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

    files = sorted(p for p in a.root.rglob("*") if p.suffix.lower() == ".pdf" and p.is_file())
    if a.offset:
        files = files[a.offset :]
    if a.limit:
        files = files[: a.limit]
    if not files:
        sys.exit(f"No PDFs found under {a.root}")

    if not a.no_upload and not a.dry_run:
        storage.ensure_bucket()

    a.existing_hashes = {}
    if not a.dry_run:
        with SessionLocal() as db:
            rows = db.execute(
                select(CaseLaw.source_file_hash, CaseLaw.id, CaseLaw.pdf_storage_key).where(
                    CaseLaw.court_type == "gstat",
                    CaseLaw.source_file_hash.is_not(None),
                )
            ).all()
            a.existing_hashes = {r.source_file_hash: (r.id, r.pdf_storage_key) for r in rows}

    print(f"{len(files)} GSTAT PDFs queued (root={a.root}, existing={len(a.existing_hashes)}, minimal={a.minimal}, dry_run={a.dry_run}, workers={a.workers}, ocr={a.ocr})")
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
    print(f"GSTAT INGESTION ({'DRY RUN' if a.dry_run else 'COMPLETED'})")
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
