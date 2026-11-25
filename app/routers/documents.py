from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import desc, func, or_, select
from sqlalchemy.orm import Session

from app.core.pagination import page_params, paginate
from app.db import get_db
from app.models import Circular, GSTForm, Instruction, NotifCategory, Notification
from app.schemas import DocOut, Facet, GSTFormOut, NotificationOut, Page
from app.services.storage import signed_pdf_url

router = APIRouter(tags=["documents"])


def _search(model, q: str):
    ts = func.websearch_to_tsquery("english", q)
    return or_(model.search_vector.op("@@")(ts), model.title.ilike(f"%{q}%"))


def _doc_out(i) -> DocOut:
    return DocOut.model_validate(i).model_copy(update={"pdf_url": signed_pdf_url(i.pdf_storage_key)})


def make_doc_routes(prefix: str, model):
    @router.get(f"/{prefix}", response_model=Page[DocOut], name=f"list_{prefix}")
    def list_docs(q: str | None = Query(None, max_length=200), year: int | None = None,
                  pp=Depends(page_params), db: Session = Depends(get_db)):
        stmt = select(model)
        if year:
            stmt = stmt.where(model.year == year)
        if q:
            stmt = stmt.where(_search(model, q))
        stmt = stmt.order_by(desc(model.year).nulls_last(), model.id.desc())
        rows, total, page, size = paginate(db, stmt, pp)
        return Page(items=[_doc_out(r) for r in rows], total=total, page=page, page_size=size)

    @router.get(f"/{prefix}/years", response_model=list[Facet], name=f"years_{prefix}")
    def years(db: Session = Depends(get_db)):
        rows = db.execute(select(model.year, func.count()).where(model.year.is_not(None))
                          .group_by(model.year).order_by(desc(model.year))).all()
        return [Facet(key=str(y), count=c) for y, c in rows]

    @router.get(f"/{prefix}/{{item_id}}", response_model=DocOut, name=f"get_{prefix}")
    def get_one(item_id: int, db: Session = Depends(get_db)):
        i = db.get(model, item_id)
        if not i:
            raise HTTPException(404, "Not found")
        return _doc_out(i)


make_doc_routes("circulars", Circular)
make_doc_routes("instructions", Instruction)


@router.get("/notifications", response_model=Page[NotificationOut])
def list_notifications(category: NotifCategory | None = None, year: int | None = None,
                       q: str | None = Query(None, max_length=200), pp=Depends(page_params), db: Session = Depends(get_db)):
    stmt = select(Notification)
    if category:
        stmt = stmt.where(Notification.category == category)
    if year:
        stmt = stmt.where(Notification.year == year)
    if q:
        ts = func.websearch_to_tsquery("english", q)
        stmt = stmt.where(or_(Notification.search_vector.op("@@")(ts), Notification.head.ilike(f"%{q}%")))
    stmt = stmt.order_by(desc(Notification.year), Notification.date_sortable.desc().nulls_last(), Notification.id.desc())
    rows, total, page, size = paginate(db, stmt, pp)
    items = [NotificationOut.model_validate(r).model_copy(update={"category": r.category.value, "pdf_url": signed_pdf_url(r.pdf_storage_key)}) for r in rows]
    return Page(items=items, total=total, page=page, page_size=size)


@router.get("/notifications/categories", response_model=list[Facet])
def notification_categories(db: Session = Depends(get_db)):
    rows = db.execute(select(Notification.category, func.count()).group_by(Notification.category)).all()
    return [Facet(key=c.value, count=n) for c, n in rows]


@router.get("/notifications/years", response_model=list[Facet])
def notification_years(category: NotifCategory | None = None, db: Session = Depends(get_db)):
    stmt = select(Notification.year, func.count()).group_by(Notification.year).order_by(desc(Notification.year))
    if category:
        stmt = stmt.where(Notification.category == category)
    return [Facet(key=str(y), count=c) for y, c in db.execute(stmt).all()]


@router.get("/notifications/{item_id}", response_model=NotificationOut)
def get_notification(item_id: int, db: Session = Depends(get_db)):
    r = db.get(Notification, item_id)
    if not r:
        raise HTTPException(404, "Not found")
    return NotificationOut.model_validate(r).model_copy(update={"category": r.category.value, "pdf_url": signed_pdf_url(r.pdf_storage_key)})


@router.get("/forms", response_model=Page[GSTFormOut])
def list_forms(category: str | None = None, q: str | None = Query(None, max_length=200),
               pp=Depends(page_params), db: Session = Depends(get_db)):
    stmt = select(GSTForm)
    if category:
        stmt = stmt.where(GSTForm.category == category)
    if q:
        ts = func.websearch_to_tsquery("english", q)
        stmt = stmt.where(or_(
            GSTForm.search_vector.op("@@")(ts),
            GSTForm.form_code.ilike(f"%{q}%"),
            GSTForm.title.ilike(f"%{q}%"),
            GSTForm.rule_reference.ilike(f"%{q}%"),
        ))
    stmt = stmt.order_by(GSTForm.category.asc(), GSTForm.form_code.asc())
    rows, total, page, size = paginate(db, stmt, pp)
    items = [GSTFormOut.model_validate(r).model_copy(update={"pdf_url": signed_pdf_url(r.pdf_storage_key)}) for r in rows]
    return Page(items=items, total=total, page=page, page_size=size)


@router.get("/forms/categories", response_model=list[Facet])
def form_categories(db: Session = Depends(get_db)):
    rows = db.execute(select(GSTForm.category, func.count()).group_by(GSTForm.category).order_by(GSTForm.category.asc())).all()
    return [Facet(key=c, count=n) for c, n in rows]


@router.get("/forms/{item_id}", response_model=GSTFormOut)
def get_form(item_id: int, db: Session = Depends(get_db)):
    r = db.get(GSTForm, item_id)
    if not r:
        raise HTTPException(404, "Not found")
    return GSTFormOut.model_validate(r).model_copy(update={"pdf_url": signed_pdf_url(r.pdf_storage_key)})

