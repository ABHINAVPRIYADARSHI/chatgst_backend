"""Backfill case_law.summary from existing full_text using a non-LLM extractive heuristic.

Targets rows where summary is empty ('') and full_text is populated.
Does NOT download PDFs or overwrite non-empty seed summaries.

    python -m scripts.backfill_summaries --dry-run --limit 25
    python -m scripts.backfill_summaries --court hc --limit 100
    python -m scripts.backfill_summaries
"""
import argparse
import re
import time

from sqlalchemy import or_, select, update
from sqlalchemy.exc import OperationalError

from app.db import SessionLocal
from app.models import CaseLaw, CourtType

ABBREV_RX = re.compile(
    r"\b(?:No|Nos|Art|Sec|u/s|Rs|v|vs|M/s|Smt|Sri|Shri|Dr|Mr|Mrs|Ms|Hon'ble|w\.e\.f|i\.e|e\.g|etc|dt|Anr|Ors|Ld|Adv)\.",
    re.I,
)
PAGE_NOISE_RX = re.compile(
    r"(?:^\s*Page\s+\d+\s+of\s+\d+\s*$|^\s*Neutral\s+Citation.*$|^\s*\d{4}:[A-Z]{2,6}:\d+\s*$|^\s*[-_=]{3,}\s*$)",
    re.I | re.M,
)
BODY_START_RX = re.compile(
    r"(?:^|\n)\s*(?:JUDGMENT|ORAL\s+ORDER|FINAL\s+ORDER|ORDER|RULING)\s*(?:\n|:)|"
    r"(?:^|\n)\s*1\.\s+(?:By\s+means\s+of|The\s+present|This\s+(?:writ|appeal|application)|Heard|Challenge)",
    re.I,
)
NOISE_LINE_RX = re.compile(
    r"(?:^|\b)(?:for\s+the\s+(?:petitioner|appellant|respondent|revenue|assessee|applicant)|"
    r"advocate|sd/-|copy\s+to\s*:|digitally\s+signed\s+by|coram\s*:|neutral\s+citation|"
    r"counsel\s+for\s+(?:petitioner|respondent|appellant))(?:$|\b)",
    re.I,
)

ISSUE_CUES = re.compile(
    r"\b(?:writ\s+petition|challeng(?:e|ed|ing)|impugned(?:\s+order)?|show\s+cause\s+notice|\bscn\b|"
    r"adjudication|aggrieved\s+by|assailing|seeks|question\s+raised|appeal\s+is\s+directed)\b",
    re.I,
)
GST_ANCHORS = re.compile(
    r"\b(?:cgst|sgst|igst|utgst|gst|section\s+\d+|rule\s+\d+|\bitc\b|input\s+tax\s+credit|"
    r"refund|registration|cancellation|penalty|detention|e-?way\s+bill|gstr-?\d[a-z]?|"
    r"natural\s+justice|limitation|demand|assessment|taxable|exemption|classification|"
    r"hsn|sac|advance\s+ruling|tax\s+invoice|rcm|reverse\s+charge)\b",
    re.I,
)
HOLDING_CUES = re.compile(
    r"\b(?:quashed|set\s+aside|remanded|dismissed|allowed|disposed\s+of|we\s+hold|held\s+that|"
    r"in\s+view\s+of|accordingly|no\s+merit|deserves\s+to\s+be|directed\s+to|directs\s+that|"
    r"liable\s+to\s+be|not\s+sustainable)\b",
    re.I,
)
BOILERPLATE_PENALTY = re.compile(
    r"\b(?:heard\s+learned\s+counsel|perused\s+the\s+record|counter\s+affidavit|rejoinder\s+affidavit|"
    r"list\s+this\s+matter|put\s+up|as\s+fresh|next\s+date\s+of\s+listing|"
    r"learned\s+standing\s+counsel|time\s+is\s+granted)\b",
    re.I,
)


def clean_text(raw: str) -> str:
    text = raw.replace("\f", "\n").replace("\r\n", "\n").replace("\r", "\n")
    text = PAGE_NOISE_RX.sub("", text)
    # Collapse horizontal spaces per line while preserving paragraph breaks.
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in text.split("\n")]
    merged: list[str] = []
    for ln in lines:
        if not ln:
            if merged and merged[-1] != "":
                merged.append("")
            continue
        if merged and merged[-1] and not merged[-1].endswith((".", ":", ";", "?", "!")):
            merged[-1] = f"{merged[-1]} {ln}"
        else:
            merged.append(ln)
    return "\n".join(merged).strip()


def locate_body(text: str) -> str:
    m = BODY_START_RX.search(text[:8000])
    if m and m.start() < len(text) * 0.65:
        return text[m.start():].strip()
    return text


def split_sentences(text: str) -> list[str]:
    # Protect common legal abbreviations from triggering sentence splits.
    protected = ABBREV_RX.sub(lambda m: m.group(0).replace(".", "<DOT>"), text)
    protected = re.sub(r"\s+", " ", protected).strip()
    parts = re.split(r"(?<=[.!?])\s+(?=[A-Z0-9\"'(])", protected)
    return [p.replace("<DOT>", ".").strip() for p in parts if p.strip()]


def score_sentence(sent: str, idx: int, total: int) -> int:
    if len(sent) < 35 or len(sent) > 650:
        return -100
    if NOISE_LINE_RX.search(sent):
        return -100
    # Reject sentences that are mostly numbers/punctuation (tables, dates, cause numbers).
    alpha = sum(c.isalpha() for c in sent)
    if alpha < len(sent) * 0.55:
        return -100

    score = 0
    score += 3 * len(ISSUE_CUES.findall(sent))
    score += 2 * len(GST_ANCHORS.findall(sent))
    score += 3 * len(HOLDING_CUES.findall(sent))
    score -= 4 * len(BOILERPLATE_PENALTY.findall(sent))
    if idx < 5 or idx >= max(0, total - 5):
        score += 1
    return score


def trim_clean(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    cut = text[: max_chars - 1]
    for sep in ("; ", ", ", " "):
        pos = cut.rfind(sep)
        if pos >= max_chars // 2:
            cut = cut[:pos]
            break
    return cut.rstrip(" ,;:-") + "…"


def summarize_order(full_text: str, min_chars: int = 300, target_chars: int = 280, max_chars: int = 350) -> str:
    if not full_text or len(full_text.strip()) < min_chars:
        return ""
    body = locate_body(clean_text(full_text))
    if len(body) < min_chars:
        return ""

    sentences = split_sentences(body)
    if not sentences:
        return ""

    scored = [(score_sentence(s, i, len(sentences)), i, s) for i, s in enumerate(sentences)]
    viable = [item for item in scored if item[0] >= 3]
    if not viable:
        return ""

    viable.sort(key=lambda x: (-x[0], x[1]))
    best_score, best_idx, best_sent = viable[0]

    # If the top sentence is compact, try pairing it with a second high-scoring sentence within max_chars.
    chosen = [(best_idx, best_sent)]
    if len(best_sent) < target_chars - 30:
        for sc, idx, sent in viable[1:]:
            if idx == best_idx:
                continue
            combined_len = len(best_sent) + 1 + len(sent)
            if combined_len <= max_chars:
                chosen.append((idx, sent))
                break

    chosen.sort(key=lambda x: x[0])
    result = " ".join(s for _, s in chosen)
    if len(result) > max_chars:
        # Prefer trimming the single best sentence rather than truncating a 2-sentence pair mid-second-sentence.
        result = trim_clean(best_sent, max_chars)
    return result


def fetch_chunk(last_id: int, chunk_size: int, court: str | None) -> list[tuple[int, str, str]]:
    """Fetch a small keyset-paginated chunk of (id, title, full_text) with retry on transient SSL drops."""
    stmt = (
        select(CaseLaw.id, CaseLaw.title, CaseLaw.full_text)
        .where(
            CaseLaw.id > last_id,
            or_(CaseLaw.summary == "", CaseLaw.summary.is_(None)),
            CaseLaw.full_text.is_not(None),
            CaseLaw.full_text != "",
        )
        .order_by(CaseLaw.id)
        .limit(chunk_size)
    )
    if court:
        stmt = stmt.where(CaseLaw.court_type == court)
    for attempt in range(3):
        try:
            with SessionLocal() as db:
                return [(r.id, r.title, r.full_text) for r in db.execute(stmt).all()]
        except OperationalError:
            if attempt == 2:
                raise
            time.sleep(1.5 * (attempt + 1))
    return []


def commit_updates(updates: list[dict]) -> None:
    if not updates:
        return
    for attempt in range(3):
        try:
            with SessionLocal() as db:
                db.execute(update(CaseLaw), updates)
                db.commit()
            return
        except OperationalError:
            if attempt == 2:
                raise
            time.sleep(1.5 * (attempt + 1))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true", help="preview generated summaries without updating the database")
    ap.add_argument("--limit", type=int, default=0, help="max number of candidate rows to inspect (0 = all)")
    ap.add_argument("--court", choices=[c.value for c in CourtType], help="filter by court_type")
    ap.add_argument("--batch", type=int, default=50, help="rows to fetch & commit per chunk")
    ap.add_argument("--min-chars", type=int, default=300, help="minimum full_text length required")
    ap.add_argument("--target-chars", type=int, default=280, help="preferred summary length")
    ap.add_argument("--max-chars", type=int, default=350, help="hard maximum summary length")
    a = ap.parse_args(argv)

    print(f"Starting summary backfill (dry_run={a.dry_run}, court={a.court or 'all'}, batch={a.batch}, max_chars={a.max_chars})")
    stats = dict(examined=0, updated=0, skipped=0)
    samples: list[tuple[int, str, str]] = []
    last_id = 0

    while True:
        take = a.batch if not a.limit else min(a.batch, a.limit - stats["examined"])
        if take <= 0:
            break
        chunk = fetch_chunk(last_id, take, a.court)
        if not chunk:
            break

        updates: list[dict] = []
        for cid, title, full_text in chunk:
            last_id = cid
            stats["examined"] += 1
            summary = summarize_order(
                full_text or "",
                min_chars=a.min_chars,
                target_chars=a.target_chars,
                max_chars=a.max_chars,
            )
            if not summary:
                stats["skipped"] += 1
                continue

            stats["updated"] += 1
            if len(samples) < 15:
                samples.append((cid, title, summary))
            if not a.dry_run:
                updates.append({"id": cid, "summary": summary})

        if not a.dry_run and updates:
            commit_updates(updates)

        if stats["examined"] % 200 == 0 or len(chunk) < take:
            print(f"  examined={stats['examined']} updated={stats['updated']} skipped={stats['skipped']}", flush=True)

    print("\n" + "=" * 60)
    print(f"SUMMARY BACKFILL ({'DRY RUN' if a.dry_run else 'COMPLETED'})")
    print("=" * 60)
    print(f"Examined: {stats['examined']}")
    print(f"Updated:  {stats['updated']}")
    print(f"Skipped (insufficient context): {stats['skipped']}")
    print("=" * 60)

    if samples:
        print(f"\nSample Summaries ({len(samples)}):")
        for cid, title, summ in samples:
            print(f"  [#{cid}] {title[:70]}")
            print(f"       -> ({len(summ)} chars) {summ}\n")

    return stats


if __name__ == "__main__":
    main()
