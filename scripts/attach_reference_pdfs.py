"""Attach source PDFs to the circulars / instructions / notifications already in the database.

    python -m scripts.attach_reference_pdfs circulars     /data/Circulars      [--dry-run]
    python -m scripts.attach_reference_pdfs instructions  /data/Instructions
    python -m scripts.attach_reference_pdfs notifications /data/Notifications

File names in the source bundles are inconsistent ("download (63).pdf"), so matching is done on the
number printed on the first page. A PDF is attached ONLY when exactly one record matches; ambiguous and
unmatched files are listed so nothing is silently mis-linked.
"""
import argparse
import re
import subprocess
import tempfile
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from sqlalchemy import select

from app.db import SessionLocal
from app.models import Circular, Instruction, Notification
from app.services import storage
from app.services.parsing import md5_file

# Circular/Instruction number: "NN/YYYY", "NN/MM/YYYY" or "NN/YYYY-YY" -> key (NN, YYYY)
NUM_AFTER_LABEL = re.compile(r"(?:Circular|Instruction)s?\s*No\.?\s*:?\s*(\d{1,3})\s*/+\s*(?:\d{1,3}\s*/+\s*)?(20\d\d)", re.I)
NUM_ANY = re.compile(r"(?<!\d)(\d{1,3})\s*/+\s*(?:\d{1,3}\s*/+\s*)?(20\d\d)(?!\d)")


def doc_key(text: str, strict: bool):
    m = NUM_AFTER_LABEL.search(text) or (None if strict else NUM_ANY.search(text[:1500]))
    return (int(m.group(1)), int(m.group(2))) if m else None


def title_words(title: str) -> list[str]:
    return [w for w in re.findall(r"[a-z0-9]{4,}", title.lower())][:8]
NOTIF = re.compile(r"Notification\s*No\.?\s*:?\s*(\d{1,3})\s*/\s*(\d{4})", re.I)
CATS = {"central tax (rate)": "ctr", "central tax": "ct", "integrated tax (rate)": "igstr", "integrated tax": "igst"}
WORDS = re.compile(r"[a-z]{4,}")


def first_page(path: Path) -> str:
    r = subprocess.run(["pdftotext", "-l", "1", "-enc", "UTF-8", str(path), "-"], capture_output=True, timeout=60)
    text = re.sub(r"\s+", " ", r.stdout.decode("utf-8", "ignore")).strip()
    if len(text) >= 40:
        return text
    try:
        with tempfile.TemporaryDirectory() as td:  # scanned PDF: OCR page 1
            subprocess.run(["pdftoppm", "-l", "1", "-r", "200", "-png", str(path), f"{td}/p"], capture_output=True, timeout=120)
            out = []
            for img in sorted(Path(td).glob("p*.png")):
                out.append(subprocess.run(["tesseract", str(img), "-", "-l", "eng"], capture_output=True, timeout=180).stdout.decode("utf-8", "ignore"))
            ocr_text = re.sub(r"\s+", " ", " ".join(out)).strip()
            if ocr_text:
                return ocr_text
    except (FileNotFoundError, Exception):
        pass
    # Fallback to filename so files named like Circular-No-228-2024.pdf can still match if OCR is absent
    stem_text = re.sub(r"(?i)circular[-_ ]*(?:no)?[-_ ]*(\d+)[-_ ]+(\d+)", r"Circular No. \1/\2", path.stem)
    return text or stem_text


def is_corr(text: str) -> bool:
    return "corrigendum" in text[:500].lower()


def pick(cands, corr, label):
    """cands: [(row, row_is_corrigendum)] -> single row or None."""
    same = [r for r, rc in cands if rc == corr]
    return same[0] if len(same) == 1 else (cands[0][0] if len(cands) == 1 else None)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("kind", choices=["circulars", "instructions", "notifications"])
    ap.add_argument("root", type=Path)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--workers", type=int, default=6)
    a = ap.parse_args()
    files = sorted(p for p in a.root.rglob("*.pdf") if p.is_file())
    with ThreadPoolExecutor(a.workers) as ex:
        texts = list(ex.map(first_page, files))

    model = {"circulars": Circular, "instructions": Instruction, "notifications": Notification}[a.kind]
    stats = defaultdict(int)
    unmatched, ambiguous = [], []
    with SessionLocal() as db:
        rows = db.scalars(select(model)).all()
        index = defaultdict(list)
        for r in rows:
            if a.kind == "notifications":
                index[(r.category.value, r.number)].append((r, "corrigendum" in (r.head or "").lower()))
            else:
                k = doc_key(r.title, strict=False)
                if k:
                    corr = "corrigendum" in r.title.lower() or r.subject.lower().startswith("corrigendum")
                    index[k].append((r, corr))
        claimed: dict[int, Path] = {}
        for f, t in zip(files, texts):
            if a.kind == "notifications":
                parts = [x.lower() for x in f.relative_to(a.root).parts]
                cat = next((CATS[x] for x in parts if x in CATS), None)
                m = NOTIF.search(t)
                key = (cat, f"{int(m.group(1))}/{m.group(2)}") if (cat and m) else None
            else:
                key = doc_key(t, strict=False)
            cands = index.get(key, []) if key else []
            row = pick(cands, is_corr(t), key) if cands else None
            if row is None and len(cands) > 1:  # several records share the number: pick by subject-word overlap, only if clearly best
                tl = t.lower()
                def score(r):
                    ws = re.findall(r"[a-z]{5,}", (r.subject or r.title).lower())[:15]
                    return sum(w in tl for w in ws) / max(1, len(ws))
                ranked = sorted(((score(r), r) for r, _ in cands), key=lambda x: -x[0])
                if ranked[0][0] >= 0.5 and ranked[0][0] - ranked[1][0] >= 0.25:
                    row = ranked[0][1]
            if not cands and a.kind != "notifications":
                tl = t.lower()
                by_title = [r for r in rows if len(title_words(r.title)) >= 3 and all(w in tl for w in title_words(r.title))]
                if len(by_title) == 1:
                    cands, row, key = [(by_title[0], False)], by_title[0], ("title", by_title[0].id)
            if not key or not cands:
                unmatched.append(f.name); stats["unmatched"] += 1; continue
            if row is None:
                ambiguous.append(f"{f.name} -> {key} ({len(cands)} candidates)"); stats["ambiguous"] += 1; continue
            if row.id in claimed:
                stats["duplicate_file_for_same_record"] += 1; continue
            claimed[row.id] = f
            stats["matched"] += 1
        if not a.dry_run:
            for rid, f in claimed.items():
                row = db.get(model, rid)
                if row.pdf_storage_key:
                    stats["already_attached"] += 1
                    continue
                key = f"{a.kind}/{md5_file(str(f))}.pdf"
                storage.upload_file(str(f), key)
                row.pdf_storage_key = key
            db.commit()
    print(f"{a.kind}: {len(files)} PDFs, {len(rows)} records —", dict(stats))
    if ambiguous:
        print("ambiguous:", *ambiguous[:15], sep="\n  ")
    if unmatched:
        print(f"unmatched ({len(unmatched)}):", *unmatched[:15], sep="\n  ")


if __name__ == "__main__":
    main()
