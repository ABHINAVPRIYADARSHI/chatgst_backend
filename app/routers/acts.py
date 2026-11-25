from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.pagination import page_params, paginate
from app.db import get_db
from app.models import LegalProvision as LP
from app.schemas import Page
from pydantic import BaseModel

router = APIRouter(prefix="/acts", tags=["acts"])

LABELS = {"cgst": ("CGST Act, 2017", "act"), "igst": ("IGST Act, 2017", "act"), "utgst": ("UTGST Act, 2017", "act"),
          "cess": ("GST (Compensation to States) Act, 2017", "act"), "cgstr": ("CGST Rules, 2017", "rule"), "igstr": ("IGST Rules, 2017", "rule")}


class SectionOut(BaseModel):
    act_key: str
    act_label: str
    kind: str
    chapter: str
    num: str
    title: str
    body: list
    footnotes: list
    has_text: bool


def _out(p: LP) -> SectionOut:
    return SectionOut(act_key=p.act_key, act_label=LABELS.get(p.act_key, (p.act_key, ""))[0], kind=p.kind, chapter=p.chapter,
                      num=p.num, title=p.title, body=p.body or [], footnotes=p.footnotes or [], has_text=p.has_text)


@router.get("")
def list_acts(db: Session = Depends(get_db)):
    rows = {k: (n, t) for k, n, t in db.execute(select(LP.act_key, func.count(), func.count().filter(LP.has_text)).group_by(LP.act_key))}
    return [dict(key=k, label=l, kind=kind, count=rows.get(k, (0, 0))[0], with_text=rows.get(k, (0, 0))[1]) for k, (l, kind) in LABELS.items()]


@router.get("/search", response_model=Page[SectionOut])
def search(q: str = Query(..., min_length=2, max_length=200), act: str | None = None, pp=Depends(page_params), db: Session = Depends(get_db)):
    ts = func.websearch_to_tsquery("english", q)
    stmt = select(LP).where(LP.search_vector.op("@@")(ts))
    if act:
        stmt = stmt.where(LP.act_key == act)
    stmt = stmt.order_by(func.ts_rank_cd(LP.search_vector, ts).desc(), LP.id)
    rows, total, page, size = paginate(db, stmt, pp)
    return Page(items=[_out(r) for r in rows], total=total, page=page, page_size=size)


@router.get("/{key}/structure")
def structure(key: str, db: Session = Depends(get_db)):
    if key not in LABELS:
        raise HTTPException(404, "Unknown act")
    chapters: dict[str, list] = {}
    for p in db.scalars(select(LP).where(LP.act_key == key).order_by(LP.position)):
        chapters.setdefault(p.chapter, []).append(dict(num=p.num, title=p.title, has_text=p.has_text))
    return dict(key=key, label=LABELS[key][0], kind=LABELS[key][1], chapters=[dict(chapter=c, items=i) for c, i in chapters.items()])


@router.get("/{key}/sections/{num}", response_model=SectionOut)
def section(key: str, num: str, db: Session = Depends(get_db)):
    p = db.scalar(select(LP).where(LP.act_key == key, LP.num == num))
    if not p:
        raise HTTPException(404, "Not found")
    return _out(p)
