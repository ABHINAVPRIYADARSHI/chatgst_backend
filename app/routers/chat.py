from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import get_db
from app.limiter import limiter
from app.models import ChatMessage, ChatSession, User
from app.schemas import ChatIn, ChatOut, MessageOut, SessionOut, SourceRef
from app.services import knowledge_base
from app.services.ai_providers import ProviderError, complete, get_app_ai
from app.services.auth import current_user

router = APIRouter(prefix="/chat", tags=["chat"])

SYSTEM = """You are ChatGST, an assistant for Indian GST (Goods and Services Tax) questions.
Answer ONLY from the numbered SOURCES provided from the app's own library (circulars, instructions, notifications, rate schedules, case law).
- Cite sources inline as [1], [2].
- If the sources do not cover the question, say so plainly instead of guessing; you may add general pointers but label them as not from the library.
- Never invent circular/notification numbers, section numbers, rates or case citations.
- Case-law outcomes may only be stated when the source states them.
- Be concise and practical. This is information, not professional advice."""


@router.get("/sessions", response_model=list[SessionOut])
def sessions(user: User = Depends(current_user), db: Session = Depends(get_db)):
    return db.scalars(select(ChatSession).where(ChatSession.user_id == user.id).order_by(ChatSession.id.desc()).limit(50)).all()


@router.get("/sessions/{sid}/messages", response_model=list[MessageOut])
def messages(sid: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    s = db.get(ChatSession, sid)
    if not s or s.user_id != user.id:
        raise HTTPException(404, "Not found")
    return s.messages


@router.delete("/sessions/{sid}", status_code=204)
def delete_session(sid: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    s = db.get(ChatSession, sid)
    if s and s.user_id == user.id:
        db.delete(s)
        db.commit()


@router.post("/ask", response_model=ChatOut)
@limiter.limit("30/minute")
async def ask(request: Request, body: ChatIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    key, model = get_app_ai()
    if body.session_id:
        s = db.get(ChatSession, body.session_id)
        if not s or s.user_id != user.id:
            raise HTTPException(404, "Session not found")
    else:
        s = ChatSession(user_id=user.id, title=body.message[:60])
        db.add(s)
        db.flush()
    history = [{"role": m.role, "content": m.content} for m in s.messages[-8:]]
    hits = knowledge_base.search(db, body.message)
    ctx = "\n\n".join(f"[{i}] ({h['kind']}) {h['title']}\n{h['text']}" for i, h in enumerate(hits, 1)) or "(no matching sources found)"
    user_msg = f"SOURCES:\n{ctx}\n\nQUESTION: {body.message}"
    try:
        answer = await complete(key, model, SYSTEM, history + [{"role": "user", "content": user_msg}], max_tokens=1500)
    except ProviderError as e:
        db.rollback()
        raise HTTPException(502, str(e))
    sources = [SourceRef(n=i, kind=h["kind"], id=h["id"], title=h["title"]) for i, h in enumerate(hits, 1)]
    db.add_all([ChatMessage(session_id=s.id, role="user", content=body.message),
                ChatMessage(session_id=s.id, role="assistant", content=answer, sources=[x.model_dump() for x in sources])])
    db.commit()
    return ChatOut(session_id=s.id, answer=answer, sources=sources)
