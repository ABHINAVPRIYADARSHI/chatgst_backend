"""Backfill case_law.disposition from full_text using a rule-based heuristic.

Targets rows where disposition == 'unknown', disposition_verified is False,
and full_text is populated. Always leaves disposition_verified=False (strict
policy: only human review sets disposition_verified=True).

    python -m scripts.backfill_dispositions --self-test
    python -m scripts.backfill_dispositions --dry-run --court hc --limit 50
    python -m scripts.backfill_dispositions
"""
import argparse
import re
import time

from sqlalchemy import select, update
from sqlalchemy.exc import OperationalError

from app.db import SessionLocal
from app.models import CaseLaw, CourtType, Disposition

REVENUE_PARTY_RX = re.compile(
    r"^(?:the\s+)?(?:commissioner|principal\s+commissioner|chief\s+commissioner|"
    r"additional\s+commissioner|joint\s+commissioner|deputy\s+commissioner|"
    r"assistant\s+commissioner|superintendent|state\s+of\s+[a-z\s]+|union\s+of\s+india|"
    r"assistant\s+state\s+tax\s+officer|commercial\s+tax\s+officer|revenue|department)\b",
    re.I,
)
TITLE_SPLIT_RX = re.compile(r"\s+(?:v\.?s?\.?|versus)\s+", re.I)
REVENUE_APPEAL_RX = re.compile(r"\b(?:revenue(?:'s)?\s+appeal|department(?:'s)?\s+appeal)\b", re.I)

MIXED_RX = re.compile(
    r"\b(?:partly\s+allowed|allowed\s+in\s+part|partially\s+allowed|succeeds?\s+in\s+part|"
    r"partly\s+in\s+favour)\b",
    re.I,
)

PETITIONER_WIN_RX = re.compile(
    r"(?:"
    r"\b(?:writ\s+petition|petition|appeal|application)\s+(?:is|are|stands?)\s+(?:hereby\s+)?allowed\b|"
    r"\b(?:impugned\s+(?:order|notice|scn|show\s+cause\s+notice|proceedings?)|demand|assessment|order[-\s]in[-\s]original)"
    r"[^.]{0,80}\b(?:is|are|stands?)\s+(?:hereby\s+)?(?:quashed|set\s+aside)\b|"
    r"\bquashed\s+and\s+set\s+aside\b|"
    r"\b(?:matter|proceedings?)\s+(?:is|are|stands?)\s+remanded\b|"
    r"\brule\s+(?:is\s+)?made\s+absolute\b"
    r")",
    re.I,
)

PETITIONER_LOSS_RX = re.compile(
    r"(?:"
    r"\b(?:writ\s+petition|petition|appeal|application)\s+(?:is|are|stands?)\s+(?:hereby\s+)?dismissed\b|"
    r"\b(?:no\s+merit|devoid\s+of\s+merit|bereft\s+of\s+merit)[^.]{0,60}\b(?:dismissed|rejected)\b|"
    r"\brule\s+(?:is\s+)?discharged\b"
    r")",
    re.I,
)

EXPLICIT_FAVOUR_RX = re.compile(r"\bin\s+favour\s+of\s+the\s+(?:assessee|taxpayer|dealer)\b", re.I)
EXPLICIT_AGAINST_RX = re.compile(r"\bin\s+favour\s+of\s+the\s+(?:revenue|department)\b", re.I)


def is_revenue_petitioner(title: str, full_text: str) -> bool:
    if REVENUE_APPEAL_RX.search(title):
        return True
    parts = TITLE_SPLIT_RX.split(title.strip(), maxsplit=1)
    if len(parts) == 2 and REVENUE_PARTY_RX.search(parts[0].strip()):
        return True
    head = full_text[:1500]
    if REVENUE_APPEAL_RX.search(head):
        return True
    return False


def classify_disposition(title: str, full_text: str) -> Disposition:
    if not full_text or len(full_text.strip()) < 200:
        return Disposition.unknown

    tail = re.sub(r"\s+", " ", full_text[-3000:]).strip()

    if MIXED_RX.search(tail):
        return Disposition.mixed

    explicit_fav = bool(EXPLICIT_FAVOUR_RX.search(tail))
    explicit_ag = bool(EXPLICIT_AGAINST_RX.search(tail))
    if explicit_fav and not explicit_ag:
        return Disposition.favour
    if explicit_ag and not explicit_fav:
        return Disposition.against

    won = bool(PETITIONER_WIN_RX.search(tail))
    lost = bool(PETITIONER_LOSS_RX.search(tail))
    if won == lost:  # neither matched, or contradictory cues
        return Disposition.unknown

    rev_pet = is_revenue_petitioner(title or "", full_text)
    if won:
        return Disposition.against if rev_pet else Disposition.favour
    return Disposition.favour if rev_pet else Disposition.against


def fetch_chunk(last_id: int, chunk_size: int, court: str | None) -> list[tuple[int, str, str]]:
    stmt = (
        select(CaseLaw.id, CaseLaw.title, CaseLaw.full_text)
        .where(
            CaseLaw.id > last_id,
            CaseLaw.disposition == Disposition.unknown,
            CaseLaw.disposition_verified.is_(False),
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
    by_disp: dict[Disposition, list[int]] = {}
    for row in updates:
        by_disp.setdefault(row["disposition"], []).append(row["id"])
    for attempt in range(3):
        try:
            with SessionLocal() as db:
                for disp, ids in by_disp.items():
                    db.execute(update(CaseLaw).where(CaseLaw.id.in_(ids)).values(disposition=disp))
                db.commit()
            return
        except OperationalError:
            if attempt == 2:
                raise
            time.sleep(1.5 * (attempt + 1))


def _self_test() -> None:
    pad = "Facts of the case regarding GST input tax credit and show cause notice. " * 4
    assert classify_disposition("ABC Traders v. Union of India", pad + "The writ petition is allowed and the impugned order is quashed and set aside.") == Disposition.favour
    assert classify_disposition("ABC Traders v. State of UP", pad + "We find no merit. The writ petition is dismissed.") == Disposition.against
    assert classify_disposition("Commissioner of CGST v. XYZ Ltd", pad + "Revenue's appeal is dismissed.") == Disposition.favour
    assert classify_disposition("Commissioner of CGST v. XYZ Ltd", pad + "The appeal is allowed and the order is set aside.") == Disposition.against
    assert classify_disposition("ABC Traders v. Union of India", pad + "The writ petition is partly allowed.") == Disposition.mixed
    assert classify_disposition("ABC Traders v. Union of India", pad + "The writ petition is disposed of with liberty.") == Disposition.unknown
    print("self-test passed (6/6)")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--self-test", action="store_true", help="run heuristic unit checks and exit")
    ap.add_argument("--dry-run", action="store_true", help="preview detected dispositions without updating the DB")
    ap.add_argument("--limit", type=int, default=0, help="max candidate rows to inspect (0 = all)")
    ap.add_argument("--court", choices=[c.value for c in CourtType], help="filter by court_type")
    ap.add_argument("--batch", type=int, default=100, help="rows to fetch & commit per chunk")
    a = ap.parse_args(argv)

    if a.self_test:
        _self_test()
        return

    print(f"Starting disposition backfill (dry_run={a.dry_run}, court={a.court or 'all'}, batch={a.batch})")
    stats = dict(examined=0, updated=0, skipped=0, favour=0, against=0, mixed=0)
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
            disp = classify_disposition(title, full_text)
            if disp == Disposition.unknown:
                stats["skipped"] += 1
                continue

            stats["updated"] += 1
            stats[disp.value] += 1
            if len(samples) < 15:
                samples.append((cid, disp.value, title))
            if not a.dry_run:
                updates.append({"id": cid, "disposition": disp})

        if not a.dry_run and updates:
            commit_updates(updates)

        if stats["examined"] % 200 == 0 or len(chunk) < take:
            print(f"  examined={stats['examined']} updated={stats['updated']} skipped={stats['skipped']}", flush=True)

    print("\n" + "=" * 60)
    print(f"DISPOSITION BACKFILL ({'DRY RUN' if a.dry_run else 'COMPLETED'})")
    print("=" * 60)
    print(f"Examined: {stats['examined']}")
    print(f"Updated:  {stats['updated']} (favour={stats['favour']}, against={stats['against']}, mixed={stats['mixed']})")
    print(f"Skipped:  {stats['skipped']}")
    print("=" * 60)

    if samples:
        print(f"\nSample Classifications ({len(samples)}):")
        for cid, disp, title in samples:
            print(f"  [#{cid}] {disp:<7} | {title[:75]}")


if __name__ == "__main__":
    main()
