"""Idempotent loader for the integrated reference data (extracted from the prototype).

Run:  python -m scripts.load_seed_data [path/to/extracted_all.json]
Safe to re-run: every table uses a natural unique key + ON CONFLICT DO NOTHING.
"""
import json
import sys
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert

from app.db import SessionLocal
from app.models import (CaseLaw, Circular, Disposition, Instruction, NewsItem, Notification, Officer, RateItem,
                        RateSchedule, RefData, CourtType, LegalProvision)
from app.services.parsing import (cap, derive_citation_and_case_no, derive_court, extract_date_from_sub, parse_date,
                                  sha, split_case_description, trailing_paren_date, year_from)

HERE = Path(__file__).parent


def chunks(seq, n=1000):
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


def bulk_ignore(db, model, rows, conflict_cols):
    if not rows:
        return 0
    n = 0
    for part in chunks(rows):
        r = db.execute(insert(model).values(part).on_conflict_do_nothing(index_elements=conflict_cols))
        n += r.rowcount
    return n


def load_docs(db, model, items, label):
    rows, seen = [], set()
    for it in items:
        title = cap(it["title"], 300)
        sub = it.get("sub", "")
        ch = sha(title, sub)
        if ch in seen:
            continue
        seen.add(ch)
        dt = trailing_paren_date(sub)
        rows.append(dict(title=title, subject=sub, content_hash=ch, year=year_from(title, dt, sub), date_text=cap(dt, 60),
                         tag=cap(it.get("tag", "VERIFIED"), 20)))
    bulk_ignore(db, model, rows, ["content_hash"])
    print(f"{label}: {len(rows)} unique rows ({len(items) - len(rows)} exact duplicates skipped)")


def load_notifications(db, data):
    rows, seen = [], set()
    for cat, years in data.items():
        for y, items in years.items():
            for it in items:
                key = (cat, it.get("head", ""), it.get("date", ""))
                if key in seen:
                    continue
                seen.add(key)
                rows.append(dict(category=cat, year=int(y), number=cap(it["number"], 40), series=cap(it.get("series"), 80),
                                 date_text=cap(it.get("date"), 60), date_sortable=parse_date(it.get("date", "")),
                                 head=cap(it.get("head"), 300), subject=it.get("subject", ""),
                                 summary=it.get("summary", []), tag=cap(it.get("tag", "VERIFIED"), 20)))
    bulk_ignore(db, Notification, rows, ["category", "head", "date_text"])
    print(f"notifications: {len(rows)} unique rows")


def load_cases(db, case_items, disp_by_title):
    total = 0
    for court, items in case_items.items():
        rows, seen = [], set()
        for it in items:
            raw_title, sub = it["title"], it.get("sub", "")
            title = re.sub(r"\s*\(\d+\)\s*$", "", re.sub(r"^[A-Za-z]+(\s+[A-Za-z]+)?\s+Ct\.?\s*\d+\s+", "", raw_title, flags=re.I)).strip()
            h = sha("seed", court, title, sub)
            if h in seen:
                continue
            seen.add(h)
            court_name, court_line = derive_court(court, title, sub)
            ds = extract_date_from_sub(sub)
            dsort = parse_date(ds)
            cit, no = derive_citation_and_case_no(sub)
            verified = title in disp_by_title
            used = {x.strip() for x in (cit + " · " + no).split(" · ") if x.strip()}
            desc = " · ".join(x for x in split_case_description(sub).split(" · ") if x.strip() not in used)
            rows.append(dict(
                court_type=court, title=cap(title, 500), court_name=cap(court_name, 200), court_line=cap(court_line, 200),
                citation=cap(cit, 300), case_no=cap(no, 300), date_text=cap(ds, 60), date_sortable=dsort,
                year=dsort.year if dsort else year_from(ds, sub if len(sub) < 200 else sub[:200]),
                summary=desc or sub, issue="",
                disposition=Disposition(disp_by_title[title]) if verified else Disposition.unknown,
                disposition_verified=verified, tag=cap(it.get("tag", "CATALOGUED"), 20), source_file_hash=h))
        bulk_ignore(db, CaseLaw, rows, ["source_file_hash"])
        total += len(rows)
        print(f"case_law[{court}]: {len(rows)} unique rows")
    return total


def load_officers(db, data):
    for kind, groups in data.items():
        if db.scalar(select(func.count()).select_from(Officer).where(Officer.kind == kind)):
            print(f"officers[{kind}]: already loaded, skipped")
            continue
        rows = [dict(kind=kind, group_name=cap(g, 200), title=cap(o.get("title"), 300), address=o.get("address", ""),
                     email=cap(o.get("email"), 300), phone=cap(o.get("phone"), 200))
                for g, offs in groups.items() for o in offs]
        for part in chunks(rows):
            db.execute(insert(Officer).values(part))
        print(f"officers[{kind}]: {len(rows)} inserted in {len(groups)} groups")


def load_news(db, items):
    rows = [dict(title=cap(n["title"], 500), source=cap(n.get("source"), 200), category=cap(n.get("tag"), 40),
                 body=n.get("body", ""), published_text=cap(n.get("date"), 60),
                 published_at=None, verified=bool(n.get("verified")), origin="curated", url_hash=sha("curated", n["title"]))
            for n in items]
    for r in rows:
        d = parse_date(r["published_text"])
        if d:
            from datetime import datetime, timezone
            r["published_at"] = datetime(d.year, d.month, d.day, tzinfo=timezone.utc)
    bulk_ignore(db, NewsItem, rows, ["url_hash"])
    print(f"news: {len(rows)} rows")


def load_rates(db, schedules):
    new_sched = 0
    new_items = 0
    for s in schedules:
        row = db.scalar(select(RateSchedule).where(RateSchedule.key == s["key"]))
        if row is None:
            row = RateSchedule(key=s["key"], label=cap(s["label"], 120), cgst=s["cgst"], sgst=s["sgst"],
                               igst=s["igst"], source=cap(s.get("source"), 300))
            db.add(row)
            db.flush()
            new_sched += 1
        if db.scalar(select(func.count()).select_from(RateItem).where(RateItem.schedule_id == row.id)):
            continue
        rows = [dict(schedule_id=row.id, hsn=cap(i.get("hsn"), 40), description=i.get("desc", "")) for i in s["items"]]
        for part in chunks(rows, 2000):
            db.execute(insert(RateItem).values(part))
        new_items += len(rows)
    print(f"rate schedules: {new_sched} inserted, {new_items} items inserted")


def load_provisions(db, structure, texts):
    rows, with_text = [], 0
    for act, chapters in structure.items():
        kind = "rule" if act in ("cgstr", "igstr") else "act"
        pos = 0
        for ch in chapters:
            for it in ch["items"]:
                t = texts.get(f"{act}-{it['num']}")
                pos += 1
                with_text += bool(t)
                rows.append(dict(act_key=act, kind=kind, chapter=cap(ch["chapter"], 300), position=pos, num=cap(it["num"], 20),
                                 title=cap(it["title"], 500), body=(t or {}).get("body", []), footnotes=(t or {}).get("footnotes", []),
                                 has_text=bool(t)))
    bulk_ignore(db, LegalProvision, rows, ["act_key", "num"])
    print(f"legal_provisions: {len(rows)} rows ({with_text} with consolidated text)")


def load_ref(db, kind, items, key_fn):
    rows = [dict(kind=kind, key=cap(key_fn(x), 80), position=i, data=x) for i, x in enumerate(items)]
    bulk_ignore(db, RefData, rows, ["kind", "key"])
    print(f"ref[{kind}]: {len(rows)} rows")


def main(path=None):
    path = Path(path) if path else HERE / "extracted_all.json"
    d = json.loads(path.read_text(encoding="utf-8"))
    disp = d.get("DISPOSITION_BY_TITLE") or {}
    with SessionLocal() as db:
        load_docs(db, Circular, d["CIRCULARS_DATA"], "circulars")
        load_docs(db, Instruction, d["INSTRUCTIONS_DATA"], "instructions")
        load_notifications(db, d["NOTIF_DATA"])
        load_cases(db, d["CASE_ITEMS"], disp)
        load_officers(db, d["OFFICER_DATA"])
        load_news(db, d["NEWS_ITEMS"])
        load_rates(db, d["GST_RATE_SCHEDULES"])
        load_provisions(db, d.get("STRUCTURE", {}), d.get("SECTION_TEXT", {}))
        load_ref(db, "registration", d["REGISTRATION_OPTIONS"], lambda x: x["key"])
        load_ref(db, "refund", d["REFUND_CATEGORIES"], lambda x: x["key"])
        load_ref(db, "return", d["RETURN_TYPES"], lambda x: x["form"])
        load_ref(db, "news_feed", [{"url": u} for u in d.get("ECONOMIC_NEWS_FEEDS", [])], lambda x: sha(x["url"])[:40])
        db.commit()


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else None)
