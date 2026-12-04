"""Retrieval over the app's own resources (Postgres FTS) used to ground Chat and Dispute replies."""
import re
from sqlalchemy import text
from sqlalchemy.orm import Session
from app.core.logging import log_service

STOP = set("the a an is are was were of for to in on and or what how which who when where why can i do does did my me we you it its this that be by with as at from if not under about".split())

COURT_RANK = {"sc": 0, "hc": 1, "gstat": 2, "aaar": 3, "aar": 4}


def to_tsquery(q: str) -> str | None:
    words = [w for w in re.findall(r"[A-Za-z0-9]{2,}", q.lower()) if w not in STOP]
    words = list(dict.fromkeys(words))[:20]
    return " | ".join(words) if words else None


@log_service("chatgst.services.kb")
def search(db: Session, question: str, limit: int = 8) -> list[dict]:
    tsq = to_tsquery(question)
    if not tsq:
        return []
    per = max(2, limit // 2)
    out: list[dict] = []
    q = lambda sql, **kw: db.execute(text(sql), {"q": tsq, **kw}).mappings().all()
    for r in q("""SELECT id, title, subject, ts_rank_cd(search_vector, to_tsquery('english', :q)) r FROM circulars
                  WHERE search_vector @@ to_tsquery('english', :q) ORDER BY r DESC LIMIT :n""", n=per):
        out.append(dict(kind="circular", id=r["id"], title=r["title"], text=r["subject"][:700], rank=r["r"]))
    for r in q("""SELECT id, title, subject, ts_rank_cd(search_vector, to_tsquery('english', :q)) r FROM instructions
                  WHERE search_vector @@ to_tsquery('english', :q) ORDER BY r DESC LIMIT :n""", n=per):
        out.append(dict(kind="instruction", id=r["id"], title=r["title"], text=r["subject"][:700], rank=r["r"]))
    for r in q("""SELECT id, head, subject, summary, ts_rank_cd(search_vector, to_tsquery('english', :q)) r FROM notifications
                  WHERE search_vector @@ to_tsquery('english', :q) ORDER BY r DESC LIMIT :n""", n=per):
        out.append(dict(kind="notification", id=r["id"], title=r["head"], text=(r["subject"] + " " + " ".join(r["summary"] or []))[:900], rank=r["r"]))
    for r in q("""SELECT id, title, court_type, court_name, citation, date_text, summary,
                         disposition, disposition_verified, ts_rank_cd(search_vector, to_tsquery('english', :q)) r
                  FROM case_law WHERE search_vector @@ to_tsquery('english', :q) ORDER BY r DESC LIMIT :n""", n=per):
        disp = f" Outcome: {r['disposition']}." if r["disposition_verified"] else ""
        out.append(dict(kind="case_law", id=r["id"], title=f"{r['title']} ({r['court_name']})",
                        text=f"{r['citation']} {r['date_text']} {r['summary']}{disp}"[:800], rank=r["r"]))
    for r in q("""SELECT id, act_key, num, title, body, ts_rank_cd(search_vector, to_tsquery('english', :q)) r FROM legal_provisions
                  WHERE has_text AND search_vector @@ to_tsquery('english', :q) ORDER BY r DESC LIMIT :n""", n=per):
        label = "Rule" if r["act_key"] in ("cgstr", "igstr") else "Section"
        out.append(dict(kind="provision", id=r["id"], title=f"{r['act_key'].upper()} {label} {r['num']} — {r['title']}",
                        text=re.sub(r"\{\{\d+\}\}|\*\*", "", " ".join(r["body"]))[:1200], rank=r["r"]))
    for r in q("""SELECT i.id, i.hsn, i.description, s.label, s.cgst, s.sgst, s.igst, s.source,
                         ts_rank_cd(i.search_vector, to_tsquery('english', :q)) r
                  FROM rate_items i JOIN rate_schedules s ON s.id = i.schedule_id
                  WHERE i.search_vector @@ to_tsquery('english', :q) ORDER BY r DESC LIMIT :n""", n=per):
        out.append(dict(kind="rate", id=r["id"], title=f"HSN {r['hsn']} — {r['label']}",
                        text=f"{r['description']}. CGST {r['cgst']}% + SGST {r['sgst']}% (IGST {r['igst']}%). Source: {r['source']}", rank=r["r"]))
    out.sort(key=lambda d: -d["rank"])
    return out[:limit]


@log_service("chatgst.services.kb")
def authorities_for_dispute(db: Session, query: str, per_court: int = 4) -> list[dict]:
    """Candidate authorities, strictly ordered SC → HC → GSTAT → AAAR → AAR."""
    tsq = to_tsquery(query)
    if not tsq:
        return []
    rows = []
    for court in COURT_RANK:
        rows += db.execute(text("""SELECT id, title, court_type, court_name, citation, date_text, summary, disposition, disposition_verified
            FROM case_law WHERE court_type = :c AND search_vector @@ to_tsquery('english', :q)
            ORDER BY ts_rank_cd(search_vector, to_tsquery('english', :q)) DESC LIMIT :n"""),
            {"c": court, "q": tsq, "n": per_court}).mappings().all()
    return [dict(r) for r in rows]
