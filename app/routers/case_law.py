from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import desc, func, or_, select
from sqlalchemy.orm import Session

from app.core.pagination import page_params, paginate
from app.db import get_db
from app.models import CaseLaw, CourtType, Disposition
from app.schemas import CaseDetail, CaseOut, Facet, Page
from app.services.storage import signed_pdf_url

router = APIRouter(prefix="/cases", tags=["case-law"])


def _out(c: CaseLaw, cls=CaseOut):
    # Never show an outcome nobody actually read: unverified => "unknown".
    disp = c.disposition.value if c.disposition_verified else "unknown"
    return cls.model_validate(c).model_copy(update={"court_type": c.court_type.value, "disposition": disp,
                                                    "pdf_url": signed_pdf_url(c.pdf_storage_key)})


@router.get("", response_model=Page[CaseOut])
def list_cases(court: CourtType | None = None, year: int | None = None, q: str | None = Query(None, max_length=200),
               disposition: Disposition | None = None, court_name: str | None = Query(None, max_length=100),
               pp=Depends(page_params), db: Session = Depends(get_db)):
    stmt = select(CaseLaw)
    if court:
        stmt = stmt.where(CaseLaw.court_type == court)
    if year:
        stmt = stmt.where(CaseLaw.year == year)
    if court_name:
        stmt = stmt.where(CaseLaw.court_name.ilike(f"%{court_name}%"))
    if disposition:  # only verified outcomes are filterable
        stmt = stmt.where(CaseLaw.disposition == disposition, CaseLaw.disposition_verified.is_(True))
    if q:
        ts = func.websearch_to_tsquery("english", q)
        stmt = stmt.where(or_(CaseLaw.search_vector.op("@@")(ts), CaseLaw.title.ilike(f"%{q}%")))
        stmt = stmt.order_by(desc(func.ts_rank_cd(CaseLaw.search_vector, ts)), CaseLaw.id)
    else:
        stmt = stmt.order_by(CaseLaw.date_sortable.desc().nulls_last(), CaseLaw.id.desc())
    rows, total, page, size = paginate(db, stmt, pp)
    return Page(items=[_out(r) for r in rows], total=total, page=page, page_size=size)


@router.get("/facets/courts", response_model=list[Facet])
def court_facets(db: Session = Depends(get_db)):
    rows = db.execute(select(CaseLaw.court_type, func.count()).group_by(CaseLaw.court_type)).all()
    return [Facet(key=c.value, count=n) for c, n in rows]


@router.get("/facets/years", response_model=list[Facet])
def year_facets(court: CourtType | None = None, db: Session = Depends(get_db)):
    stmt = select(CaseLaw.year, func.count()).where(CaseLaw.year.is_not(None)).group_by(CaseLaw.year).order_by(desc(CaseLaw.year))
    if court:
        stmt = stmt.where(CaseLaw.court_type == court)
    return [Facet(key=str(y), count=c) for y, c in db.execute(stmt).all()]


@router.get("/facets/jurisdictions", response_model=list[Facet])
def jurisdiction_facets(court: CourtType | None = None, db: Session = Depends(get_db)):
    stmt = select(CaseLaw.court_name, func.count()).where(CaseLaw.court_name.is_not(None), CaseLaw.court_name != "")
    if court:
        stmt = stmt.where(CaseLaw.court_type == court)
    stmt = stmt.group_by(CaseLaw.court_name).order_by(desc(func.count()), CaseLaw.court_name)
    rows = db.execute(stmt).all()
    return [Facet(key=c, count=n) for c, n in rows if c]


@router.get("/{case_id}", response_model=CaseDetail)
def get_case(case_id: int, db: Session = Depends(get_db)):
    c = db.get(CaseLaw, case_id)
    if not c:
        raise HTTPException(404, "Not found")
    return _out(c, CaseDetail)
