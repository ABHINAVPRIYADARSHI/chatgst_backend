"""Backfill case_law.disposition from full_text using a rule-based heuristic.

Targets rows where disposition == 'unknown', disposition_verified is False,
and full_text is populated. Always leaves disposition_verified=False (strict
policy: only human review sets disposition_verified=True).

    python -m scripts.backfill_dispositions --self-test
    python -m scripts.backfill_dispositions --dry-run --court hc --limit 50
    python -m scripts.backfill_dispositions
"""
import argparse
import json
import re
import time

import httpx
from sqlalchemy import select, update
from sqlalchemy.exc import OperationalError

from app.core.config import get_settings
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

EXPLICIT_FAVOUR_RX = re.compile(r"\bin\s+favour\s+of\s+the\s+(?:assessee|taxpayer|dealer|applicant)\b", re.I)
EXPLICIT_AGAINST_RX = re.compile(r"\bin\s+favour\s+of\s+the\s+(?:revenue|department)\b", re.I)

AAAR_UPHOLD_RX = re.compile(
    r"\b(?:ruling\s+(?:pronounced\s+by\s+the\s+aar|of\s+the\s+aar|impugned\s+(?:order|ruling))\s+(?:is|stands?)\s+(?:hereby\s+)?(?:upheld|confirmed|maintained)|"
    r"uphold\s+the\s+(?:ruling|order)\s+of\s+the\s+aar|"
    r"no\s+reason\s+to\s+interfere\s+with\s+the\s+(?:ruling|order)|"
    r"appeal\s+(?:is|stands?)\s+(?:hereby\s+)?(?:dismissed|rejected))\b",
    re.I,
)
AAAR_OVERTURN_RX = re.compile(
    r"\b(?:ruling\s+(?:pronounced\s+by\s+the\s+aar|of\s+the\s+aar)\s+(?:is|stands?)\s+(?:hereby\s+)?(?:set\s+aside|quashed|overruled)|"
    r"set\s+aside\s+the\s+(?:ruling|order)\s+of\s+the\s+aar)\b",
    re.I,
)
AAAR_MODIFY_RX = re.compile(
    r"\b(?:ruling\s+(?:is|stands?)\s+(?:hereby\s+)?modified|modified\s+to\s+the\s+extent)\b",
    re.I,
)
AAR_REJECT_RX = re.compile(
    r"\b(?:application\s+(?:is|stands?)\s+(?:hereby\s+)?(?:rejected|dismissed|not\s+admitted|inadmissible|withdrawn|disposed\s+of\s+as\s+withdrawn)|"
    r"not\s+maintainable\s+before\s+this\s+authority)\b",
    re.I,
)
AAR_FAVOUR_CUES = re.compile(
    r"\b(?:eligible\s+(?:to|for)\s+(?:avail|claim)\s+(?:input\s+tax\s+credit|itc)|"
    r"(?<!not\s)exempt\s+from\s+(?:payment\s+of\s+)?gst|"
    r"not\s+liable\s+to\s+pay\s+gst|"
    r"nil\s+rate\s+of\s+(?:gst|tax))\b",
    re.I,
)
AAR_AGAINST_CUES = re.compile(
    r"\b(?:not\s+eligible\s+(?:to|for)\s+(?:avail|claim)\s+(?:input\s+tax\s+credit|itc)|"
    r"ineligible\s+for\s+(?:itc|input\s+tax\s+credit)|"
    r"not\s+exempt|"
    r"(?<!not\s)liable\s+to\s+pay\s+gst|"
    r"attracts?\s+(?:gst|cgst|sgst|igst)\s+@?\s*\d{1,2}%)\b",
    re.I,
)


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
    rev_pet = is_revenue_petitioner(title or "", full_text)
    if won != lost:
        return (Disposition.against if rev_pet else Disposition.favour) if won else (Disposition.favour if rev_pet else Disposition.against)

    if AAAR_MODIFY_RX.search(tail):
        return Disposition.mixed
    upheld = bool(AAAR_UPHOLD_RX.search(tail))
    overturned = bool(AAAR_OVERTURN_RX.search(tail))
    if upheld and not overturned:
        return Disposition.favour if rev_pet else Disposition.against
    if overturned and not upheld:
        return Disposition.against if rev_pet else Disposition.favour

    if AAR_REJECT_RX.search(tail):
        return Disposition.against

    aar_fav = bool(AAR_FAVOUR_CUES.search(tail))
    aar_ag = bool(AAR_AGAINST_CUES.search(tail))
    if aar_fav and aar_ag:
        return Disposition.mixed
    if aar_fav:
        return Disposition.favour
    if aar_ag:
        return Disposition.against

    return Disposition.unknown


def fetch_chunk(last_id: int, chunk_size: int, court: str | None) -> list[tuple[int, str, str, str]]:
    stmt = (
        select(CaseLaw.id, CaseLaw.court_type, CaseLaw.title, CaseLaw.full_text)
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
                return [(r.id, r.court_type.value if hasattr(r.court_type, "value") else str(r.court_type), r.title, r.full_text) for r in db.execute(stmt).all()]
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
    assert classify_disposition("ABC Ltd", pad + "The appeal is dismissed and the ruling pronounced by the AAR is upheld.") == Disposition.against
    assert classify_disposition("ABC Ltd", pad + "The application is rejected as not maintainable.") == Disposition.against
    assert classify_disposition("ABC Ltd", pad + "We rule that the applicant is eligible to avail input tax credit.") == Disposition.favour
    print("self-test passed (9/9)")


LLM_SYSTEM = (
    "You classify Indian GST Advance Ruling (AAR/AAAR), GSTAT/NAA, and court orders into tax-payer disposition.\n"
    "For each case, return ONLY a JSON array of objects: [{\"id\": <int>, \"disposition\": \"favour\"|\"against\"|\"mixed\"|\"unknown\"}].\n"
    "Rules:\n"
    "- \"favour\": outcome favours the taxpayer/applicant/assessee (e.g., exempt, nil rate, eligible for ITC, not liable to GST, taxpayer appeal allowed, revenue appeal dismissed; in Anti-Profiteering/NAA/NAPA Section 171 cases, no profiteering established / allegation dropped / proceedings closed).\n"
    "- \"against\": outcome favours the revenue/department (e.g., taxable, not exempt, ineligible for ITC, liable to pay GST, application rejected/dismissed, taxpayer appeal dismissed, AAR ruling adverse to taxpayer upheld; in Anti-Profiteering/NAA/NAPA Section 171 cases, profiteering established / respondent directed to refund or deposit profiteered amount with interest or penalty).\n"
    "- \"mixed\": multiple questions/issues where some favour taxpayer and some favour revenue, or ruling modified partly.\n"
    "- \"unknown\": procedural/withdrawn without merits or truly unclear from the excerpt."
)


def classify_batch_llm(items: list[tuple[int, str, str, str]], api_key: str, model: str) -> dict[int, Disposition]:
    if not items:
        return {}
    payload_cases = [
        {
            "id": cid,
            "court_type": ctype,
            "title": (title or "")[:200],
            "head": re.sub(r"\s+", " ", ft[:700]),
            "ruling_tail": re.sub(r"\s+", " ", ft[-2200:]),
        }
        for cid, ctype, title, ft in items
    ]
    body = {
        "systemInstruction": {"parts": [{"text": LLM_SYSTEM}]},
        "contents": [{"role": "user", "parts": [{"text": json.dumps(payload_cases, ensure_ascii=False)}]}],
        "generationConfig": {"responseMimeType": "application/json", "temperature": 0.0},
    }
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    for attempt in range(4):
        try:
            with httpx.Client(timeout=httpx.Timeout(120, connect=15)) as c:
                r = c.post(url, headers={"x-goog-api-key": api_key}, json=body)
            if r.status_code in (429, 500, 502, 503, 504):
                time.sleep(2 * (attempt + 1))
                continue
            r.raise_for_status()
            cand = (r.json().get("candidates") or [{}])[0]
            raw = "\n".join(p.get("text", "") for p in cand.get("content", {}).get("parts", []))
            parsed = json.loads(raw)
            out: dict[int, Disposition] = {}
            if isinstance(parsed, list):
                for obj in parsed:
                    if isinstance(obj, dict) and "id" in obj and obj.get("disposition") in ("favour", "against", "mixed", "unknown"):
                        out[int(obj["id"])] = Disposition(obj["disposition"])
            return out
        except Exception as e:
            if attempt == 3:
                print(f"  [LLM WARN] batch failed: {type(e).__name__}: {e}", flush=True)
                return {}
            time.sleep(2 * (attempt + 1))
    return {}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--self-test", action="store_true", help="run heuristic unit checks and exit")
    ap.add_argument("--dry-run", action="store_true", help="preview detected dispositions without updating the DB")
    ap.add_argument("--limit", type=int, default=0, help="max candidate rows to inspect (0 = all)")
    ap.add_argument("--court", choices=[c.value for c in CourtType], help="filter by court_type")
    ap.add_argument("--batch", type=int, default=100, help="rows to fetch & commit per chunk")
    ap.add_argument("--use-llm", action="store_true", help="use Gemini (AI_API_KEY) for rows that regex leaves unknown")
    ap.add_argument("--llm-batch", type=int, default=10, help="cases per Gemini API call")
    ap.add_argument("--model", help="override AI_MODEL from .env")
    a = ap.parse_args(argv)

    if a.self_test:
        _self_test()
        return

    api_key, model = ("", "")
    if a.use_llm:
        s = get_settings()
        api_key = s.AI_API_KEY
        model = a.model or s.AI_MODEL or "gemini-2.5-flash"
        if not api_key:
            raise RuntimeError("AI_API_KEY is not set in .env")

    print(f"Starting disposition backfill (dry_run={a.dry_run}, court={a.court or 'all'}, batch={a.batch}, use_llm={a.use_llm}, model={model or 'regex'})")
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
        llm_queue: list[tuple[int, str, str, str]] = []
        for cid, ctype, title, full_text in chunk:
            last_id = cid
            stats["examined"] += 1
            disp = classify_disposition(title, full_text)
            if disp == Disposition.unknown:
                if a.use_llm:
                    llm_queue.append((cid, ctype, title, full_text))
                else:
                    stats["skipped"] += 1
                continue

            stats["updated"] += 1
            stats[disp.value] += 1
            if len(samples) < 15:
                samples.append((cid, disp.value, title))
            if not a.dry_run:
                updates.append({"id": cid, "disposition": disp})

        if a.use_llm and llm_queue:
            title_by_id = {cid: title for cid, _, title, _ in llm_queue}
            for i in range(0, len(llm_queue), a.llm_batch):
                sub = llm_queue[i : i + a.llm_batch]
                res = classify_batch_llm(sub, api_key, model)
                for cid, _, title, _ in sub:
                    disp = res.get(cid, Disposition.unknown)
                    if disp == Disposition.unknown:
                        stats["skipped"] += 1
                        continue
                    stats["updated"] += 1
                    stats[disp.value] += 1
                    if len(samples) < 15:
                        samples.append((cid, disp.value, title_by_id[cid]))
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
