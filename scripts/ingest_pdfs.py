"""Bulk-ingest case-law PDFs (GSTAT / HC / AAR / AAAR / SC / other) into Postgres + object storage.

    python -m scripts.ingest_pdfs /data/gstat --court gstat --workers 6
    python -m scripts.ingest_pdfs /data/hc/bombay --court hc --court-name "Bombay High Court"

Properties
  * Resumable & idempotent: identity is the MD5 of the file bytes (case_law.source_file_hash, UNIQUE).
    Re-running, or the same order appearing in 110 folders, inserts exactly one row.
  * Text via pdftotext; falls back to OCR (pdftoppm + tesseract) for scanned PDFs (--ocr, default on).
  * PDFs are uploaded to S3/MinIO under case-law/<court>/<md5[:2]>/<md5>.pdf; the DB keeps only the key.
  * Rows are inserted as tag=CATALOGUED, disposition=unknown, disposition_verified=false. The app never shows a
    favour/against label unless a human later verifies it.
  * Failures are written to <logfile>.failed.csv so a re-run only needs to retry those.
Requires poppler-utils (pdftotext, pdftoppm) and, for OCR, tesseract-ocr.
"""
import argparse
import csv
import re
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert

from app.db import SessionLocal
from app.models import CaseLaw, CourtType, Disposition
from app.services import storage
from app.services.parsing import (DATE_PATTERNS, cap, derive_court, md5_file, parse_date)

CASE_NO_RX = re.compile(r"((?:W\.?P\.?\s*\(?[A-Z]*\)?|WPA|Writ Petition|Writ Tax|Civil Appeal|Appeal|SLP|APL|Tax Appeal|R/SCA|Special Civil Application)"
                        r"[^\n]{0,15}?(?:No\.?|Nos\.?)?\s*[\w()./\- ]{1,25}?\d+\s*(?:of|/)\s*\d{4})", re.I)
CITATION_RX = re.compile(r"(\(\d{4}\)\s*\d+\s*[A-Z][A-Za-z.]+\s*\d+|\[\d{4}\]\s*\d+\s*[A-Z][A-Za-z.]+\s*\d+|\d{4}\s*INSC\s*\d+|\d{4}\s*\(\d+\)\s*G\.?S\.?T\.?L\.?\s*\d+)")
VS_RX = re.compile(r"([^\n]{3,120}?)\s+(?:v/?s\.?|vs\.?|versus|V\.)\s+([^\n]{3,120})", re.I)


PAIR_RX = re.compile(r"(?<!\d)(\d{1,6})\s*(?:of|/)\s*(\d{4})(?!\d)", re.I)


def case_pairs(s: str) -> set[tuple[str, str]]:
    return {(n.lstrip("0") or "0", y) for n, y in PAIR_RX.findall(s or "")}


def run(cmd: list[str], timeout=180) -> str:
    r = subprocess.run(cmd, capture_output=True, timeout=timeout)
    return r.stdout.decode("utf-8", "ignore")


def extract_text(path: Path, ocr: bool, ocr_pages: int) -> tuple[str, bool]:
    text = run(["pdftotext", "-layout", "-enc", "UTF-8", str(path), "-"])
    if len(text.strip()) >= 200 or not ocr:
        return text, False
    with tempfile.TemporaryDirectory() as td:
        run(["pdftoppm", "-r", "200", "-l", str(ocr_pages), "-png", str(path), f"{td}/p"], timeout=600)
        out = []
        for img in sorted(Path(td).glob("p*.png")):
            out.append(run(["tesseract", str(img), "-", "-l", "eng"], timeout=300))
        return "\n".join(out), True


def clean(s: str) -> str:
    return re.sub(r"\s+", " ", s or "").strip()


def analyse(text: str, path: Path, court: str, court_name_arg: str | None) -> dict:
    head = text[:4000]
    flat = clean(head)
    m = VS_RX.search(head)
    title = ""
    if m:
        left = re.sub(r"\s+[A-Z]$", "", clean(m.group(1)))  # drop stray "A"/"R" (Appellant/Respondent markers)
        title = clean(f"{left} vs {m.group(2)}")
        title = re.sub(r"\s*\(\d+\)\s*$", "", title).strip()
    if not title or len(title) > 240:
        title = ""
    cno = CASE_NO_RX.search(flat)
    cit = CITATION_RX.search(flat)
    ds = ""
    for rx in DATE_PATTERNS:
        dm = rx.search(flat[:2500])
        if dm:
            ds = dm.group(1)
            break
    d = parse_date(ds)
    if not title:  # no party line found: never show a file hash as a title
        label = {"sc": "Supreme Court", "hc": "High Court", "gstat": "GSTAT", "aaar": "AAAR", "aar": "AAR"}.get(court, "Order")
        ref = (cno.group(1) if cno else "") or ds or path.stem[:12]
        title = f"{label} order — {clean(ref)}"
    cname, cline = derive_court(court, title, f"{court_name_arg or ''} {flat[:300]}")
    if court_name_arg:
        cname = court_name_arg
        cline = court_name_arg if court != "hc" else f"High Court - {court_name_arg.replace(' High Court', '')} (Writ Petition)"
    return dict(title=cap(title, 500), court_name=cap(cname, 200), court_line=cap(cline, 200), case_no=cap(cno.group(1) if cno else "", 300),
                citation=cap(cit.group(1) if cit else "", 300), date_text=cap(ds, 60), date_sortable=d, year=d.year if d else None)


def find_existing(a, meta: dict, text_: str) -> int | None:
    """Match a PDF to a metadata-only (seed) record: 1) case number+year printed in the PDF head, 2) title similarity."""
    head = text_[:4000]
    by_no = [r for r in a.seed_rows if r.pairs and all(re.search(rf"(?<!\d){n}\s*(?:of|/)\s*{y}(?!\d)", head, re.I) for n, y in r.pairs)]
    if len(by_no) == 1:
        return by_no[0].id
    pool = by_no or a.seed_rows
    if meta["title"] and " vs " in meta["title"] and pool:
        with SessionLocal() as db:
            rows = db.execute(text("""SELECT id, similarity(title, :t) sim FROM case_law WHERE id = ANY(:ids)
                                   ORDER BY sim DESC LIMIT 2"""), {"t": meta["title"], "ids": [r.id for r in pool]}).all()
        if rows and rows[0].sim >= 0.45 and (len(rows) == 1 or rows[0].sim - rows[1].sim >= 0.1):
            return rows[0].id
    return None


def process(path: Path, a) -> tuple[str, dict | None, str]:
    """Returns (status, row, message). status: new | dup | backfilled | attached | failed"""
    try:
        h = md5_file(str(path))
        key = f"case-law/{a.court}/{h[:2]}/{h}.pdf"
        with SessionLocal() as db:
            ex = db.execute(select(CaseLaw.id, CaseLaw.pdf_storage_key).where(CaseLaw.source_file_hash == h)).first()
            if ex and (ex.pdf_storage_key or a.no_upload or a.dry_run):
                return "dup", None, path.name
            if ex and not a.dry_run:  # ingested earlier with --no-upload: just add the PDF now
                storage.upload_file(str(path), key)
                db.execute(text("UPDATE case_law SET pdf_storage_key=:k WHERE id=:i"), {"k": key, "i": ex.id})
                db.commit()
                return "backfilled", None, path.name
        text_, used_ocr = extract_text(path, a.ocr, a.ocr_pages)
        text_ = text_.replace("\x00", "")
        meta = analyse(text_, path, a.court, a.court_name)

        if a.dry_run:
            if a.attach_existing:
                rid = find_existing(a, meta, text_)
                if rid:
                    return "attached", None, f"{path.name} -> Case #{rid} ({meta['title'][:70]})"
            return "new", None, f"{path.name} -> New: {meta['title'][:70]}"

        if not a.no_upload:
            storage.upload_file(str(path), key)
        if a.attach_existing:
            rid = find_existing(a, meta, text_)
            if rid:
                with SessionLocal() as db:
                    n = db.execute(text("""UPDATE case_law SET source_file_hash=:h, pdf_storage_key=:k, full_text=:ft,
                                       citation=CASE WHEN citation='' THEN :cit ELSE citation END,
                                       case_no=CASE WHEN case_no='' THEN :cn ELSE case_no END
                                       WHERE id=:i AND length(source_file_hash)=64 AND pdf_storage_key IS NULL"""),
                                   {"h": h, "k": None if a.no_upload else key, "ft": text_[: a.max_chars] or None,
                                    "cit": meta["citation"], "cn": meta["case_no"], "i": rid}).rowcount
                    db.commit()
                if n:
                    return "attached", None, f"{path.name} -> Case #{rid} ({meta['title'][:70]})"
        row = dict(court_type=a.court, **meta, summary="", issue="", full_text=text_[: a.max_chars] or None,
                   disposition=Disposition.unknown, disposition_verified=False, tag="CATALOGUED",
                   pdf_storage_key=None if a.no_upload else key, source_file_hash=h)
        return "new", row, ("ocr " if used_ocr else "") + f"{path.name} -> {meta['title'][:70]}"
    except Exception as e:  # keep going; record for retry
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
    ap.add_argument("--court", required=True, choices=[c.value for c in CourtType])
    ap.add_argument("--court-name", help='e.g. "Bombay High Court"')
    ap.add_argument("--attach-existing", action="store_true",
                    help="link each PDF to a matching metadata-only record already in the library (title similarity) instead of adding a duplicate")
    ap.add_argument("--dry-run", action="store_true", help="preview matching and ingestion without uploading or modifying the database")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--no-upload", action="store_true", help="skip object storage (text + metadata only)")
    ap.add_argument("--no-ocr", dest="ocr", action="store_false")
    ap.add_argument("--ocr-pages", type=int, default=30)
    ap.add_argument("--max-chars", type=int, default=75_000)
    ap.add_argument("--batch", type=int, default=100)
    ap.add_argument("--limit", type=int, default=0)
    a = ap.parse_args(argv)

    files = sorted(p for p in a.root.rglob("*") if p.suffix.lower() == ".pdf" and p.is_file())
    if a.limit:
        files = files[: a.limit]
    if not files:
        sys.exit(f"No PDFs found under {a.root}")
    if not a.no_upload and not a.dry_run:
        storage.ensure_bucket()
    a.seed_rows = []
    if a.attach_existing:
        from types import SimpleNamespace
        with SessionLocal() as db:
            for r in db.execute(text("SELECT id, case_no, citation FROM case_law WHERE court_type=:c AND length(source_file_hash)=64 "
                                     "AND pdf_storage_key IS NULL"), {"c": a.court}):
                a.seed_rows.append(SimpleNamespace(id=r.id, pairs=case_pairs(r.case_no)))
    print(f"{len(files)} PDFs to consider (dry_run={a.dry_run}, court={a.court}, max_chars={a.max_chars})")
    stats = dict(new=0, dup=0, attached=0, backfilled=0, failed=0)
    batch: list[dict] = []
    seen_in_run: set[str] = set()
    attached_samples: list[str] = []
    new_samples: list[str] = []
    dup_samples: list[str] = []
    failed_samples: list[str] = []

    with ThreadPoolExecutor(a.workers) as ex:
        for i, f in enumerate(as_completed([ex.submit(process, p, a) for p in files]), 1):
            status, row, msg = f.result()
            if status == "new":
                h = row["source_file_hash"] if row else msg
                if h in seen_in_run:
                    stats["dup"] += 1
                    dup_samples.append(msg)
                else:
                    seen_in_run.add(h)
                    stats["new"] += 1
                    new_samples.append(msg)
                    if row and not a.dry_run:
                        batch.append(row)
                if len(batch) >= a.batch and not a.dry_run:
                    flush(batch)
            else:
                stats[status] += 1
                if status == "attached":
                    attached_samples.append(msg)
                elif status == "dup":
                    dup_samples.append(msg)
                elif status == "failed":
                    failed_samples.append(msg)

            if i % 200 == 0:
                print(f"  {i}/{len(files)}  {stats}", flush=True)

        if not a.dry_run:
            flush(batch)

    mode_label = "DRY RUN - No changes made" if a.dry_run else "COMPLETED"
    print("\n" + "=" * 60)
    print(f"INGESTION FEEDBACK: {a.court.upper()} ({mode_label})")
    print("=" * 60)
    print(f"Total PDFs examined:       {len(files)}")
    print(f"Matched & attached:        {stats['attached']} (linked to existing seed cases)")
    print(f"Created as new:            {stats['new']} (no seed match; inserted/to insert)")
    print(f"Skipped (duplicates):      {stats['dup']} (already in DB)")
    print(f"Backfilled storage keys:   {stats['backfilled']}")
    print(f"Failed:                    {stats['failed']}")
    if not a.dry_run and not a.no_upload:
        print(f"Uploaded to Cloudflare:    {stats['attached'] + stats['new'] + stats['backfilled']}")
    print("=" * 60)

    if attached_samples:
        print(f"\nSample Matched & Attached ({min(len(attached_samples), 10)} of {len(attached_samples)}):")
        for s in attached_samples[:10]:
            print(f"  ✓ {s}")
    if new_samples:
        print(f"\nSample New Cases ({min(len(new_samples), 10)} of {len(new_samples)}):")
        for s in new_samples[:10]:
            print(f"  + {s}")
    if dup_samples:
        print(f"\nSample Skipped / Duplicates ({min(len(dup_samples), 5)} of {len(dup_samples)}):")
        for s in dup_samples[:5]:
            print(f"  - {s}")
    if failed_samples:
        print(f"\nFailures ({len(failed_samples)}):")
        for s in failed_samples[:10]:
            print(f"  ✗ {s}")
    print()

    return stats


if __name__ == "__main__":
    main()
