from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import desc, func, or_, select
from sqlalchemy.orm import Session

from app.core.pagination import page_params, paginate
from app.db import get_db
from app.models import NewsItem, Officer, RateItem, RateSchedule, RefData
from app.schemas import Facet, NewsOut, OfficerOut, Page, RateItemOut

router = APIRouter(tags=["reference"])


@router.get("/officers/groups", response_model=list[Facet])
def officer_groups(kind: str = Query(..., pattern="^(cgst|sgst)$"), db: Session = Depends(get_db)):
    rows = db.execute(select(Officer.group_name, func.count()).where(Officer.kind == kind)
                      .group_by(Officer.group_name).order_by(Officer.group_name)).all()
    return [Facet(key=g, count=c) for g, c in rows]


@router.get("/officers", response_model=Page[OfficerOut])
def list_officers(kind: str = Query(..., pattern="^(cgst|sgst)$"), group: str | None = None,
                  q: str | None = Query(None, max_length=200), pp=Depends(page_params), db: Session = Depends(get_db)):
    stmt = select(Officer).where(Officer.kind == kind)
    if group:
        stmt = stmt.where(Officer.group_name == group)
    if q:
        stmt = stmt.where(or_(Officer.search_vector.op("@@")(func.websearch_to_tsquery("simple", q)),
                              Officer.title.ilike(f"%{q}%"), Officer.email.ilike(f"%{q}%")))
    stmt = stmt.order_by(Officer.group_name, Officer.id)
    rows, total, page, size = paginate(db, stmt, pp)
    return Page(items=[OfficerOut.model_validate(r) for r in rows], total=total, page=page, page_size=size)


@router.get("/news", response_model=Page[NewsOut])
def list_news(category: str | None = None, q: str | None = Query(None, max_length=200),
              pp=Depends(page_params), db: Session = Depends(get_db)):
    stmt = select(NewsItem)
    if category:
        stmt = stmt.where(NewsItem.category == category)
    if q:
        stmt = stmt.where(or_(NewsItem.title.ilike(f"%{q}%"), NewsItem.body.ilike(f"%{q}%")))
    stmt = stmt.order_by(NewsItem.published_at.desc().nulls_last(), NewsItem.id.desc())
    rows, total, page, size = paginate(db, stmt, pp)
    return Page(items=[NewsOut.model_validate(r) for r in rows], total=total, page=page, page_size=size)


@router.get("/rates/schedules")
def rate_schedules(db: Session = Depends(get_db)):
    counts = dict(db.execute(select(RateItem.schedule_id, func.count()).group_by(RateItem.schedule_id)).all())
    return [dict(key=s.key, label=s.label, cgst=float(s.cgst), sgst=float(s.sgst), igst=float(s.igst),
                 source=s.source, item_count=counts.get(s.id, 0))
            for s in db.scalars(select(RateSchedule).order_by(RateSchedule.igst, RateSchedule.id))]


@router.get("/rates/search", response_model=Page[RateItemOut])
def rate_search(q: str | None = Query(None, min_length=2, max_length=200), schedule: str | None = None,
                pp=Depends(page_params), db: Session = Depends(get_db)):
    if not q and not schedule:
        raise HTTPException(400, "Provide a search query (min 2 chars) or a schedule")
    stmt = select(RateItem, RateSchedule).join(RateSchedule, RateSchedule.id == RateItem.schedule_id)
    if schedule:
        stmt = stmt.where(RateSchedule.key == schedule)
    if q:
        ts = func.websearch_to_tsquery("english", q)
        stmt = stmt.where(or_(RateItem.search_vector.op("@@")(ts), RateItem.hsn.like(f"{q}%"), RateItem.description.ilike(f"%{q}%")))
        stmt = stmt.order_by(desc(func.ts_rank_cd(RateItem.search_vector, ts)), RateItem.id)
    else:
        stmt = stmt.order_by(RateItem.hsn, RateItem.id)
    page, size = pp
    total = db.scalar(select(func.count()).select_from(stmt.order_by(None).subquery()))
    rows = db.execute(stmt.limit(size).offset((page - 1) * size)).all()
    items = [RateItemOut(hsn=i.hsn, description=i.description, schedule_key=s.key, schedule_label=s.label,
                         cgst=float(s.cgst), sgst=float(s.sgst), igst=float(s.igst), source=s.source) for i, s in rows]
    return Page(items=items, total=total, page=page, page_size=size)


@router.get("/ref/{kind}")
def ref_data(kind: str, db: Session = Depends(get_db)):
    if kind not in ("registration", "refund", "return"):
        raise HTTPException(404, "Unknown reference set")
    return [r.data for r in db.scalars(select(RefData).where(RefData.kind == kind).order_by(RefData.position))]
