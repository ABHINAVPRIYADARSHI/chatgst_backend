"""Interactive menu bot and feature dispatcher for WhatsApp Cloud API."""
from datetime import datetime, timezone
import logging
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.db import SessionLocal
from app.models import (
    CaseLaw,
    ChatMessage,
    ChatSession,
    Circular,
    GSTForm,
    LegalProvision,
    Notification,
    Officer,
    RateItem,
    RateSchedule,
    User,
    WhatsAppSession,
)
from app.routers.chat import SYSTEM as CHAT_SYSTEM
from app.services import knowledge_base, storage, whatsapp as wa
from app.services.ai_providers import ProviderError, complete, get_app_ai
from app.services.knowledge_base import to_tsquery

logger = logging.getLogger("chatgst.services.whatsapp_bot")

GREETINGS = {"hi", "hello", "hey", "start", "menu", "0", "help"}
PAGE_SIZE = 5

MODE_PROMPTS = {
    "ai_chat": "🤖 *GST AI Assistant*\nAsk any Indian GST question. I'll answer using the ChatGST legal library.",
    "case_law": "⚖️ *Court Cases*\nType a keyword, section, or issue (e.g. _Section 16(4) ITC_ or _fake invoice_).",
    "acts": "📜 *Acts & Rules*\nType a section/rule number or keyword (e.g. _Section 16_ or _Rule 36_).",
    "documents": "📄 *Notifications, Circulars & Forms*\nType a topic, number, or form code (e.g. _GSTR-3B_ or _circular 183_).",
    "officers": "🏛️ *Officer Contacts*\nType a city, state, or zone (e.g. _Mumbai_, _Delhi_, _Karnataka_).",
    "rates": "💹 *HSN & GST Rates*\nType an HSN code or goods/service description (e.g. _8471_ or _restaurant_).",
}


def _get_or_create_session(db: Session, phone_number: str) -> WhatsAppSession:
    session = db.scalar(select(WhatsAppSession).where(WhatsAppSession.phone_number == phone_number))
    user = db.scalar(select(User).where(User.phone_number == phone_number))
    now = datetime.now(timezone.utc)
    if session is None:
        session = WhatsAppSession(
            phone_number=phone_number,
            user_id=user.id if user else None,
            mode="menu",
            context={},
            last_inbound_at=now,
        )
        db.add(session)
        db.flush()
    else:
        if user and session.user_id != user.id:
            session.user_id = user.id
        session.last_inbound_at = now
    return session


async def _send_main_menu(to: str, session: WhatsAppSession) -> None:
    settings = get_settings()
    quota_note = (
        "Registered account linked ✓"
        if session.user_id
        else f"Free trial: {max(0, settings.WHATSAPP_FREE_QUOTA - session.free_queries_used)}/{settings.WHATSAPP_FREE_QUOTA} queries left"
    )
    sections = [
        {
            "title": "ChatGST Services",
            "rows": [
                {"id": "mode:ai_chat", "title": "GST AI Assistant", "description": "Ask any GST question with citations"},
                {"id": "mode:case_law", "title": "Court Cases", "description": "Search SC, HC, GSTAT, AAAR & AAR"},
                {"id": "mode:acts", "title": "Acts & Rules", "description": "Look up CGST/IGST sections & rules"},
                {"id": "mode:documents", "title": "Circulars & Forms", "description": "Notifications, circulars & GST forms"},
                {"id": "mode:officers", "title": "Officer Contacts", "description": "CGST & SGST officer directory"},
                {"id": "mode:rates", "title": "HSN & GST Rates", "description": "Search tax rates & HSN codes"},
            ],
        }
    ]
    await wa.send_interactive_list(
        to=to,
        header="ChatGST on WhatsApp",
        body="Welcome to *ChatGST*! Choose a service from the menu below to get started.",
        button_text="Open Menu",
        sections=sections,
        footer=quota_note,
    )


def _has_quota(session: WhatsAppSession) -> bool:
    if session.user_id is not None:
        return True
    return session.free_queries_used < get_settings().WHATSAPP_FREE_QUOTA


def _consume_quota(session: WhatsAppSession) -> None:
    if session.user_id is None:
        session.free_queries_used += 1


async def _send_quota_exhausted(to: str) -> None:
    settings = get_settings()
    await wa.send_buttons(
        to=to,
        body=(
            f"You've used all {settings.WHATSAPP_FREE_QUOTA} free WhatsApp queries.\n\n"
            f"Sign up or link this phone number on ChatGST for full access:\n{settings.PUBLIC_APP_URL}/signup"
        ),
        buttons=[("btn:menu", "Main Menu")],
    )


def _extract_input(msg: dict) -> tuple[str, str | None]:
    """Return (text_body, interactive_id) from a Meta WhatsApp message object."""
    mtype = msg.get("type")
    if mtype == "text":
        return (msg.get("text", {}).get("body") or "").strip(), None
    if mtype == "interactive":
        inter = msg.get("interactive", {})
        itype = inter.get("type")
        if itype == "list_reply":
            lr = inter.get("list_reply", {})
            return (lr.get("title") or "").strip(), lr.get("id")
        if itype == "button_reply":
            br = inter.get("button_reply", {})
            return (br.get("title") or "").strip(), br.get("id")
    return "", None


async def _handle_ai_chat(db: Session, session: WhatsAppSession, query: str) -> None:
    key, model = get_app_ai()
    if not key:
        await wa.send_text(session.phone_number, "AI assistant is currently unavailable. Please try another menu option.")
        return

    history: list[dict] = []
    chat_sess: ChatSession | None = None
    if session.user_id is not None:
        if session.chat_session_id:
            chat_sess = db.get(ChatSession, session.chat_session_id)
        if chat_sess is None or chat_sess.user_id != session.user_id:
            chat_sess = ChatSession(user_id=session.user_id, title=f"WA: {query[:55]}")
            db.add(chat_sess)
            db.flush()
            session.chat_session_id = chat_sess.id
        history = [{"role": m.role, "content": m.content} for m in chat_sess.messages[-6:]]

    hits = knowledge_base.search(db, query)
    ctx = "\n\n".join(f"[{i}] ({h['kind']}) {h['title']}\n{h['text']}" for i, h in enumerate(hits, 1)) or "(no matching sources found)"
    user_msg = f"SOURCES:\n{ctx}\n\nQUESTION: {query}"

    try:
        answer = await complete(key, model, CHAT_SYSTEM, history + [{"role": "user", "content": user_msg}], max_tokens=1500)
    except ProviderError as exc:
        logger.error("WhatsApp AI provider error: %s", exc)
        await wa.send_text(session.phone_number, "Sorry, I couldn't process that right now. Please try again shortly.")
        return

    if chat_sess is not None:
        sources_json = [{"n": i, "kind": h["kind"], "id": h["id"], "title": h["title"]} for i, h in enumerate(hits, 1)]
        db.add_all([
            ChatMessage(session_id=chat_sess.id, role="user", content=query),
            ChatMessage(session_id=chat_sess.id, role="assistant", content=answer, sources=sources_json),
        ])

    await wa.send_text(session.phone_number, answer)
    await wa.send_buttons(session.phone_number, "Ask another question or switch service:", [("btn:menu", "Main Menu")])


async def _search_cases(db: Session, session: WhatsAppSession, query: str, offset: int = 0) -> None:
    ts = to_tsquery(query)
    stmt = select(CaseLaw)
    if ts:
        stmt = stmt.where(CaseLaw.search_vector.op("@@")(func.to_tsquery("english", ts)))
    else:
        stmt = stmt.where(or_(CaseLaw.title.ilike(f"%{query}%"), CaseLaw.summary.ilike(f"%{query}%")))
    rows = db.scalars(stmt.order_by(CaseLaw.date_sortable.desc().nulls_last(), CaseLaw.id.desc()).offset(offset).limit(PAGE_SIZE + 1)).all()

    if not rows:
        await wa.send_buttons(session.phone_number, f"No court cases found for _{query}_.", [("btn:menu", "Main Menu")])
        return

    has_more = len(rows) > PAGE_SIZE
    items = rows[:PAGE_SIZE]
    session.context = {"query": query, "offset": offset}

    list_rows = [
        {
            "id": f"item:case:{c.id}",
            "title": c.title[:24],
            "description": f"{c.court_type.value.upper()} | {c.citation or c.date_text}"[:72],
        }
        for c in items
    ]
    await wa.send_interactive_list(
        to=session.phone_number,
        header="Court Case Results",
        body=f"Found matches for _{query}_. Tap a case to view its summary & PDF:",
        button_text="View Cases",
        sections=[{"title": "Cases", "rows": list_rows}],
    )
    if has_more:
        await wa.send_buttons(session.phone_number, "Want more results?", [("btn:next", "Show More"), ("btn:menu", "Main Menu")])


async def _send_case_detail(db: Session, to: str, case_id: int) -> None:
    c = db.get(CaseLaw, case_id)
    if not c:
        await wa.send_text(to, "Case not found.")
        return
    disp = f"\n*Disposition:* {c.disposition.value.title()}" if c.disposition_verified else ""
    msg = (
        f"⚖️ *{c.title}*\n"
        f"*Court:* {c.court_name or c.court_type.value.upper()}\n"
        f"*Citation:* {c.citation or '-'}\n"
        f"*Date:* {c.date_text or '-'}{disp}\n\n"
        f"{c.summary or c.issue or 'No summary available.'}"
    )
    await wa.send_text(to, msg)
    pdf_url = storage.signed_pdf_url(c.pdf_storage_key)
    if pdf_url:
        await wa.send_document(to, pdf_url, f"case_{c.id}.pdf", caption=c.title[:200])
    await wa.send_buttons(to, "Search another case or return to menu:", [("btn:menu", "Main Menu")])


async def _search_acts(db: Session, session: WhatsAppSession, query: str, offset: int = 0) -> None:
    ts = to_tsquery(query)
    stmt = select(LegalProvision)
    if ts:
        stmt = stmt.where(
            or_(
                LegalProvision.search_vector.op("@@")(func.to_tsquery("english", ts)),
                LegalProvision.num.ilike(f"%{query}%"),
            )
        )
    else:
        stmt = stmt.where(or_(LegalProvision.num.ilike(f"%{query}%"), LegalProvision.title.ilike(f"%{query}%")))
    rows = db.scalars(stmt.order_by(LegalProvision.position, LegalProvision.id).offset(offset).limit(PAGE_SIZE + 1)).all()

    if not rows:
        await wa.send_buttons(session.phone_number, f"No sections or rules found for _{query}_.", [("btn:menu", "Main Menu")])
        return

    has_more = len(rows) > PAGE_SIZE
    items = rows[:PAGE_SIZE]
    session.context = {"query": query, "offset": offset}

    list_rows = [
        {
            "id": f"item:act:{p.id}",
            "title": f"{p.act_key.upper()} {p.num}"[:24],
            "description": p.title[:72],
        }
        for p in items
    ]
    await wa.send_interactive_list(
        to=session.phone_number,
        header="Acts & Rules",
        body=f"Provisions matching _{query}_. Tap one to read:",
        button_text="View Provisions",
        sections=[{"title": "Provisions", "rows": list_rows}],
    )
    if has_more:
        await wa.send_buttons(session.phone_number, "Want more results?", [("btn:next", "Show More"), ("btn:menu", "Main Menu")])


async def _send_act_detail(db: Session, to: str, prov_id: int) -> None:
    p = db.get(LegalProvision, prov_id)
    if not p:
        await wa.send_text(to, "Provision not found.")
        return
    body_text = "\n\n".join(str(b) for b in (p.body or [])) if isinstance(p.body, list) else str(p.body or "")
    msg = f"📜 *{p.act_key.upper()} — {p.kind.title()} {p.num}*\n*{p.title}*\n\n{body_text or 'Full text not available.'}"
    await wa.send_text(to, msg)
    await wa.send_buttons(to, "Search another section or return to menu:", [("btn:menu", "Main Menu")])


async def _search_documents(db: Session, session: WhatsAppSession, query: str, offset: int = 0) -> None:
    ts = to_tsquery(query)
    results: list[dict] = []

    def _match(model):
        if ts:
            return model.search_vector.op("@@")(func.to_tsquery("english", ts))
        return model.title.ilike(f"%{query}%")

    for c in db.scalars(select(Circular).where(_match(Circular)).order_by(Circular.id.desc()).limit(3)).all():
        results.append({"id": f"item:circ:{c.id}", "title": c.title[:24], "description": f"Circular | {c.date_text}"[:72]})
    for n in db.scalars(select(Notification).where(_match(Notification)).order_by(Notification.id.desc()).limit(3)).all():
        results.append({"id": f"item:notif:{n.id}", "title": f"Notif {n.number}"[:24], "description": (n.head or n.subject)[:72]})
    for f in db.scalars(select(GSTForm).where(_match(GSTForm)).order_by(GSTForm.id.desc()).limit(3)).all():
        results.append({"id": f"item:form:{f.id}", "title": f.form_code[:24], "description": f.title[:72]})

    if not results:
        await wa.send_buttons(session.phone_number, f"No notifications, circulars, or forms found for _{query}_.", [("btn:menu", "Main Menu")])
        return

    await wa.send_interactive_list(
        to=session.phone_number,
        header="Documents & Forms",
        body=f"Top matches for _{query}_. Tap one to view & get PDF:",
        button_text="View Documents",
        sections=[{"title": "Results", "rows": results[:10]}],
    )


async def _send_document_detail(db: Session, to: str, kind: str, item_id: int) -> None:
    if kind == "circ":
        obj = db.get(Circular, item_id)
        if not obj:
            await wa.send_text(to, "Circular not found.")
            return
        await wa.send_text(to, f"📄 *{obj.title}*\n*Date:* {obj.date_text or '-'}\n\n{obj.subject or ''}")
        pdf_url = storage.signed_pdf_url(obj.pdf_storage_key)
        if pdf_url:
            await wa.send_document(to, pdf_url, f"circular_{obj.id}.pdf", caption=obj.title[:200])
    elif kind == "notif":
        obj = db.get(Notification, item_id)
        if not obj:
            await wa.send_text(to, "Notification not found.")
            return
        await wa.send_text(to, f"📄 *Notification {obj.number}* ({obj.category.value.upper()})\n*Date:* {obj.date_text or '-'}\n\n{obj.subject or obj.head}")
        pdf_url = storage.signed_pdf_url(obj.pdf_storage_key)
        if pdf_url:
            await wa.send_document(to, pdf_url, f"notification_{obj.id}.pdf", caption=(obj.head or obj.number)[:200])
    elif kind == "form":
        obj = db.get(GSTForm, item_id)
        if not obj:
            await wa.send_text(to, "Form not found.")
            return
        await wa.send_text(to, f"📝 *{obj.form_code}* — {obj.title}\n*Rule:* {obj.rule_reference or '-'}\n\n{obj.description or ''}")
        pdf_url = storage.signed_pdf_url(obj.pdf_storage_key)
        if pdf_url:
            await wa.send_document(to, pdf_url, f"{obj.form_code}.pdf", caption=obj.title[:200])
    await wa.send_buttons(to, "Search another document or return to menu:", [("btn:menu", "Main Menu")])


async def _search_officers(db: Session, session: WhatsAppSession, query: str) -> None:
    ts = to_tsquery(query)
    stmt = select(Officer)
    if ts:
        stmt = stmt.where(Officer.search_vector.op("@@")(func.to_tsquery("english", ts)))
    else:
        stmt = stmt.where(or_(Officer.group_name.ilike(f"%{query}%"), Officer.title.ilike(f"%{query}%")))
    rows = db.scalars(stmt.limit(5)).all()
    if not rows:
        await wa.send_buttons(session.phone_number, f"No officer contacts found for _{query}_.", [("btn:menu", "Main Menu")])
        return
    lines = ["🏛️ *Officer Contacts*\n"]
    for o in rows:
        lines.append(
            f"*{o.title}* ({o.kind.upper()} — {o.group_name})\n"
            f"📞 {o.phone or '-'} | ✉️ {o.email or '-'}\n"
            f"📍 {o.address or '-'}\n"
        )
    await wa.send_text(session.phone_number, "\n".join(lines))
    await wa.send_buttons(session.phone_number, "Search another location or return to menu:", [("btn:menu", "Main Menu")])


async def _search_rates(db: Session, session: WhatsAppSession, query: str) -> None:
    ts = to_tsquery(query)
    stmt = select(RateItem, RateSchedule).join(RateSchedule, RateItem.schedule_id == RateSchedule.id)
    if ts:
        stmt = stmt.where(or_(RateItem.search_vector.op("@@")(func.to_tsquery("english", ts)), RateItem.hsn.ilike(f"%{query}%")))
    else:
        stmt = stmt.where(or_(RateItem.hsn.ilike(f"%{query}%"), RateItem.description.ilike(f"%{query}%")))
    rows = db.execute(stmt.limit(5)).all()
    if not rows:
        await wa.send_buttons(session.phone_number, f"No HSN/rate items found for _{query}_.", [("btn:menu", "Main Menu")])
        return
    lines = ["💹 *GST Rate Results*\n"]
    for item, sched in rows:
        lines.append(
            f"*HSN {item.hsn or '-'}* — {sched.label} (IGST {sched.igst}% | CGST {sched.cgst}% + SGST {sched.sgst}%)\n"
            f"{item.description[:250]}\n"
        )
    await wa.send_text(session.phone_number, "\n".join(lines))
    await wa.send_buttons(session.phone_number, "Search another HSN or return to menu:", [("btn:menu", "Main Menu")])


async def _dispatch_query(db: Session, session: WhatsAppSession, query: str, offset: int = 0) -> None:
    if not _has_quota(session):
        await _send_quota_exhausted(session.phone_number)
        return
    _consume_quota(session)

    if session.mode == "ai_chat":
        await _handle_ai_chat(db, session, query)
    elif session.mode == "case_law":
        await _search_cases(db, session, query, offset=offset)
    elif session.mode == "acts":
        await _search_acts(db, session, query, offset=offset)
    elif session.mode == "documents":
        await _search_documents(db, session, query, offset=offset)
    elif session.mode == "officers":
        await _search_officers(db, session, query)
    elif session.mode == "rates":
        await _search_rates(db, session, query)
    else:
        await _send_main_menu(session.phone_number, session)


async def handle_incoming_message(msg: dict) -> None:
    """Process one inbound Meta WhatsApp message in a background task."""
    raw_from = msg.get("from", "")
    wa_id = msg.get("id", "")
    if not raw_from:
        return

    try:
        phone = wa.normalize_wa_phone(raw_from)
    except ValueError:
        logger.warning("Ignoring invalid WhatsApp sender: %s", raw_from)
        return

    if wa_id:
        await wa.mark_as_read(wa_id)

    text_body, inter_id = _extract_input(msg)
    db = SessionLocal()
    try:
        session = _get_or_create_session(db, phone)

        # 1. Interactive menu / button / item selections
        if inter_id:
            if inter_id == "btn:menu":
                session.mode = "menu"
                session.context = {}
                await _send_main_menu(phone, session)
            elif inter_id.startswith("mode:"):
                new_mode = inter_id.split(":", 1)[1]
                session.mode = new_mode
                session.context = {}
                prompt = MODE_PROMPTS.get(new_mode, "Type your query:")
                await wa.send_buttons(phone, prompt, [("btn:menu", "Main Menu")])
            elif inter_id == "btn:next":
                ctx = session.context or {}
                last_q = ctx.get("query")
                next_offset = int(ctx.get("offset", 0)) + PAGE_SIZE
                if last_q:
                    await _dispatch_query(db, session, last_q, offset=next_offset)
                else:
                    await _send_main_menu(phone, session)
            elif inter_id.startswith("item:case:"):
                await _send_case_detail(db, phone, int(inter_id.rsplit(":", 1)[1]))
            elif inter_id.startswith("item:act:"):
                await _send_act_detail(db, phone, int(inter_id.rsplit(":", 1)[1]))
            elif inter_id.startswith("item:"):
                _, kind, item_id = inter_id.split(":", 2)
                await _send_document_detail(db, phone, kind, int(item_id))
            db.commit()
            return

        # 2. Text messages
        if not text_body:
            await wa.send_buttons(phone, "Please send a text query or open the menu.", [("btn:menu", "Main Menu")])
            db.commit()
            return

        if text_body.lower() in GREETINGS or session.mode == "menu":
            session.mode = "menu"
            await _send_main_menu(phone, session)
            db.commit()
            return

        await _dispatch_query(db, session, text_body, offset=0)
        db.commit()
    except Exception:
        db.rollback()
        logger.exception("Error handling WhatsApp message from %s", phone)
        await wa.send_text(phone, "Sorry, something went wrong. Type *menu* to start over.")
    finally:
        db.close()
