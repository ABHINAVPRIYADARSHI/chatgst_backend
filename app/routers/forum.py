from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, selectinload

from app.core.pagination import page_params, paginate
from app.db import get_db
from app.limiter import limiter
from app.models import FORUM_CATEGORIES, ForumAnswer, ForumComment, ForumQuestion, ForumVote, User
from app.routers.chat import SYSTEM as CHAT_SYSTEM
from app.schemas import (
    ForumAnswerCreate,
    ForumAnswerOut,
    ForumCommentCreate,
    ForumCommentOut,
    ForumQuestionCreate,
    ForumQuestionDetail,
    ForumQuestionSummary,
    ForumQuestionUpdate,
    Page,
    VoteOut,
)
from app.services import knowledge_base
from app.services.ai_providers import ProviderError, complete, get_app_ai
from app.services.auth import current_user, optional_user

router = APIRouter(prefix="/forum", tags=["forum"])


def _clean_tags(raw: list[str]) -> list[str]:
    seen: list[str] = []
    for t in raw:
        s = t.strip().lower()[:30]
        if s and s not in seen:
            seen.append(s)
        if len(seen) == 3:
            break
    return seen


def _validate_category(cat: str) -> str:
    if cat not in FORUM_CATEGORIES:
        raise HTTPException(422, f"Invalid category. Must be one of: {', '.join(FORUM_CATEGORIES)}")
    return cat


def _get_question_or_404(db: Session, qid: int) -> ForumQuestion:
    q = db.scalar(
        select(ForumQuestion)
        .options(selectinload(ForumQuestion.user))
        .where(ForumQuestion.id == qid, ForumQuestion.is_deleted.is_(False))
    )
    if not q:
        raise HTTPException(404, "Question not found")
    return q


def _require_owner_or_admin(user: User, owner_id: int | None, allow_admin: bool = True) -> None:
    if owner_id == user.id:
        return
    if allow_admin and user.is_admin:
        return
    raise HTTPException(403, "Not allowed")


def _toggle_vote(db: Session, user_id: int, kind: str, target) -> VoteOut:
    existing = db.scalar(
        select(ForumVote).where(
            ForumVote.user_id == user_id,
            ForumVote.target_kind == kind,
            ForumVote.target_id == target.id,
        )
    )
    if existing:
        db.delete(existing)
        target.vote_count = max(0, target.vote_count - 1)
        voted = False
    else:
        db.add(ForumVote(user_id=user_id, target_kind=kind, target_id=target.id))
        target.vote_count += 1
        voted = True
    db.commit()
    return VoteOut(vote_count=target.vote_count, voted=voted)


def _build_detail(db: Session, q: ForumQuestion, user: User | None) -> ForumQuestionDetail:
    answers = db.scalars(
        select(ForumAnswer)
        .options(
            selectinload(ForumAnswer.user),
            selectinload(ForumAnswer.comments).selectinload(ForumComment.user),
        )
        .where(ForumAnswer.question_id == q.id, ForumAnswer.is_deleted.is_(False))
        .order_by(ForumAnswer.vote_count.desc(), ForumAnswer.id.asc())
    ).all()

    q_voted = False
    a_voted_ids: set[int] = set()
    if user:
        votes = db.scalars(
            select(ForumVote).where(
                ForumVote.user_id == user.id,
                or_(
                    (ForumVote.target_kind == "question") & (ForumVote.target_id == q.id),
                    (ForumVote.target_kind == "answer") & (ForumVote.target_id.in_([a.id for a in answers] or [-1])),
                ),
            )
        ).all()
        for v in votes:
            if v.target_kind == "question":
                q_voted = True
            else:
                a_voted_ids.add(v.target_id)

    answer_outs = []
    for a in answers:
        visible_comments = [ForumCommentOut.model_validate(c) for c in a.comments if not c.is_deleted]
        a_out = ForumAnswerOut.model_validate(a).model_copy(
            update={"comments": visible_comments, "my_vote": a.id in a_voted_ids}
        )
        answer_outs.append(a_out)

    return ForumQuestionDetail.model_validate(q).model_copy(
        update={"answers": answer_outs, "my_vote": q_voted}
    )


@router.get("/questions", response_model=Page[ForumQuestionSummary])
def list_questions(
    category: str | None = None,
    q: str | None = Query(None, max_length=200),
    sort: Literal["newest", "top"] = "newest",
    pp=Depends(page_params),
    db: Session = Depends(get_db),
):
    stmt = (
        select(ForumQuestion)
        .options(selectinload(ForumQuestion.user))
        .where(ForumQuestion.is_deleted.is_(False))
    )
    if category:
        stmt = stmt.where(ForumQuestion.category == category)
    if q and q.strip():
        ts = func.plainto_tsquery("english", q.strip())
        stmt = stmt.where(
            or_(
                ForumQuestion.search_vector.op("@@")(ts),
                ForumQuestion.title.ilike(f"%{q.strip()}%"),
            )
        )
    if sort == "top":
        stmt = stmt.order_by(ForumQuestion.vote_count.desc(), ForumQuestion.id.desc())
    else:
        stmt = stmt.order_by(ForumQuestion.id.desc())

    rows, total, page, size = paginate(db, stmt, pp)
    return Page(items=[ForumQuestionSummary.model_validate(r) for r in rows], total=total, page=page, page_size=size)


@router.post("/questions", response_model=ForumQuestionDetail, status_code=201)
@limiter.limit("20/minute")
def create_question(
    request: Request,
    body: ForumQuestionCreate,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    cat = _validate_category(body.category)
    q = ForumQuestion(
        user_id=user.id,
        title=body.title.strip(),
        body=body.body.strip(),
        category=cat,
        tags=_clean_tags(body.tags),
    )
    db.add(q)
    db.commit()
    db.refresh(q)
    return _build_detail(db, _get_question_or_404(db, q.id), user)


@router.get("/questions/{qid}", response_model=ForumQuestionDetail)
def get_question(qid: int, user: User | None = Depends(optional_user), db: Session = Depends(get_db)):
    q = _get_question_or_404(db, qid)
    return _build_detail(db, q, user)


@router.put("/questions/{qid}", response_model=ForumQuestionDetail)
def update_question(
    qid: int,
    body: ForumQuestionUpdate,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    q = _get_question_or_404(db, qid)
    _require_owner_or_admin(user, q.user_id, allow_admin=False)
    if body.title is not None:
        q.title = body.title.strip()
    if body.body is not None:
        q.body = body.body.strip()
    if body.category is not None:
        q.category = _validate_category(body.category)
    if body.tags is not None:
        q.tags = _clean_tags(body.tags)
    db.commit()
    return _build_detail(db, _get_question_or_404(db, qid), user)


@router.delete("/questions/{qid}", status_code=204)
def delete_question(qid: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    q = _get_question_or_404(db, qid)
    _require_owner_or_admin(user, q.user_id, allow_admin=True)
    q.is_deleted = True
    db.commit()


@router.post("/questions/{qid}/answers", response_model=ForumAnswerOut, status_code=201)
@limiter.limit("30/minute")
def create_answer(
    request: Request,
    qid: int,
    body: ForumAnswerCreate,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    q = _get_question_or_404(db, qid)
    a = ForumAnswer(question_id=q.id, user_id=user.id, body=body.body.strip())
    q.answer_count += 1
    db.add(a)
    db.commit()
    db.refresh(a)
    return ForumAnswerOut.model_validate(a)


@router.put("/answers/{aid}", response_model=ForumAnswerOut)
def update_answer(
    aid: int,
    body: ForumAnswerCreate,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    a = db.scalar(
        select(ForumAnswer)
        .options(selectinload(ForumAnswer.user), selectinload(ForumAnswer.comments).selectinload(ForumComment.user))
        .where(ForumAnswer.id == aid, ForumAnswer.is_deleted.is_(False))
    )
    if not a:
        raise HTTPException(404, "Answer not found")
    _require_owner_or_admin(user, a.user_id, allow_admin=False)
    a.body = body.body.strip()
    db.commit()
    db.refresh(a)
    visible_comments = [ForumCommentOut.model_validate(c) for c in a.comments if not c.is_deleted]
    return ForumAnswerOut.model_validate(a).model_copy(update={"comments": visible_comments})


@router.delete("/answers/{aid}", status_code=204)
def delete_answer(aid: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    a = db.scalar(select(ForumAnswer).where(ForumAnswer.id == aid, ForumAnswer.is_deleted.is_(False)))
    if not a:
        raise HTTPException(404, "Answer not found")
    _require_owner_or_admin(user, a.user_id, allow_admin=True)
    a.is_deleted = True
    q = db.get(ForumQuestion, a.question_id)
    if q:
        q.answer_count = max(0, q.answer_count - 1)
    db.commit()


@router.post("/answers/{aid}/comments", response_model=ForumCommentOut, status_code=201)
@limiter.limit("40/minute")
def create_comment(
    request: Request,
    aid: int,
    body: ForumCommentCreate,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    a = db.scalar(select(ForumAnswer).where(ForumAnswer.id == aid, ForumAnswer.is_deleted.is_(False)))
    if not a:
        raise HTTPException(404, "Answer not found")
    c = ForumComment(answer_id=a.id, user_id=user.id, body=body.body.strip())
    db.add(c)
    db.commit()
    db.refresh(c)
    return ForumCommentOut.model_validate(c)


@router.delete("/comments/{cid}", status_code=204)
def delete_comment(cid: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    c = db.scalar(select(ForumComment).where(ForumComment.id == cid, ForumComment.is_deleted.is_(False)))
    if not c:
        raise HTTPException(404, "Comment not found")
    _require_owner_or_admin(user, c.user_id, allow_admin=True)
    c.is_deleted = True
    db.commit()


@router.post("/questions/{qid}/vote", response_model=VoteOut)
def vote_question(qid: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    q = _get_question_or_404(db, qid)
    return _toggle_vote(db, user.id, "question", q)


@router.post("/answers/{aid}/vote", response_model=VoteOut)
def vote_answer(aid: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    a = db.scalar(select(ForumAnswer).where(ForumAnswer.id == aid, ForumAnswer.is_deleted.is_(False)))
    if not a:
        raise HTTPException(404, "Answer not found")
    return _toggle_vote(db, user.id, "answer", a)


@router.post("/questions/{qid}/ai-answer", response_model=ForumAnswerOut, status_code=201)
@limiter.limit("10/minute")
async def ai_answer(
    request: Request,
    qid: int,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    q = _get_question_or_404(db, qid)
    key, model = get_app_ai()
    prompt_q = f"{q.title}\n\n{q.body}"
    hits = knowledge_base.search(db, prompt_q)
    ctx = "\n\n".join(f"[{i}] ({h['kind']}) {h['title']}\n{h['text']}" for i, h in enumerate(hits, 1)) or "(no matching sources found)"
    user_msg = f"SOURCES:\n{ctx}\n\nQUESTION: {prompt_q}"
    try:
        answer_text = await complete(key, model, CHAT_SYSTEM, [{"role": "user", "content": user_msg}], max_tokens=1500)
    except ProviderError as e:
        db.rollback()
        raise HTTPException(502, str(e))
    a = ForumAnswer(question_id=q.id, user_id=None, body=answer_text, is_ai=True)
    q.answer_count += 1
    db.add(a)
    db.commit()
    db.refresh(a)
    return ForumAnswerOut.model_validate(a)
