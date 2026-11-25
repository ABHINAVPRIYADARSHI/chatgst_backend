from fastapi import Query
from sqlalchemy import func, select
from sqlalchemy.orm import Session


def page_params(page: int = Query(1, ge=1, le=100000), page_size: int = Query(25, ge=1, le=100)):
    return page, page_size


def paginate(db: Session, stmt, pp: tuple[int, int]):
    page, size = pp
    total = db.scalar(select(func.count()).select_from(stmt.order_by(None).subquery()))
    rows = db.scalars(stmt.limit(size).offset((page - 1) * size)).all()
    return rows, total, page, size
