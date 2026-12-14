import enum
from datetime import date, datetime
from sqlalchemy import (Boolean, Date, DateTime, Enum, ForeignKey, Index, Integer, JSON, Numeric,
                        String, Text, UniqueConstraint, func)
from sqlalchemy.dialects.postgresql import TSVECTOR
from sqlalchemy.orm import Mapped, mapped_column, relationship
from app.db import Base


class CourtType(str, enum.Enum):
    sc = "sc"; hc = "hc"; gstat = "gstat"; aaar = "aaar"; aar = "aar"; other = "other"


class Disposition(str, enum.Enum):
    favour = "favour"; against = "against"; mixed = "mixed"; unknown = "unknown"


class NotifCategory(str, enum.Enum):
    ct = "ct"; ctr = "ctr"; igst = "igst"; igstr = "igstr"
    cess = "cess"; cessr = "cessr"; utgst = "utgst"; utgstr = "utgstr"


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Circular(Base, TimestampMixin):
    __tablename__ = "circulars"
    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column(String(300))
    subject: Mapped[str] = mapped_column(Text, default="")
    year: Mapped[int | None] = mapped_column(Integer, index=True)
    date_text: Mapped[str] = mapped_column(String(60), default="")
    tag: Mapped[str] = mapped_column(String(20), default="VERIFIED")
    pdf_storage_key: Mapped[str | None] = mapped_column(String(500))
    content_hash: Mapped[str] = mapped_column(String(64))
    search_vector: Mapped[str | None] = mapped_column(TSVECTOR)
    __table_args__ = (UniqueConstraint("content_hash", name="uq_circular_content"),
                      Index("ix_circulars_search", "search_vector", postgresql_using="gin"))


class Instruction(Base, TimestampMixin):
    __tablename__ = "instructions"
    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column(String(300))
    subject: Mapped[str] = mapped_column(Text, default="")
    year: Mapped[int | None] = mapped_column(Integer, index=True)
    date_text: Mapped[str] = mapped_column(String(60), default="")
    tag: Mapped[str] = mapped_column(String(20), default="VERIFIED")
    pdf_storage_key: Mapped[str | None] = mapped_column(String(500))
    content_hash: Mapped[str] = mapped_column(String(64))
    search_vector: Mapped[str | None] = mapped_column(TSVECTOR)
    __table_args__ = (UniqueConstraint("content_hash", name="uq_instruction_content"),
                      Index("ix_instructions_search", "search_vector", postgresql_using="gin"))


class Notification(Base, TimestampMixin):
    __tablename__ = "notifications"
    id: Mapped[int] = mapped_column(primary_key=True)
    category: Mapped[NotifCategory] = mapped_column(Enum(NotifCategory, name="notif_category"), index=True)
    year: Mapped[int] = mapped_column(Integer, index=True)
    number: Mapped[str] = mapped_column(String(40))
    series: Mapped[str] = mapped_column(String(80), default="")
    date_text: Mapped[str] = mapped_column(String(60), default="")
    date_sortable: Mapped[date | None] = mapped_column(Date)
    head: Mapped[str] = mapped_column(String(300), default="")
    subject: Mapped[str] = mapped_column(Text, default="")
    summary: Mapped[list] = mapped_column(JSON, default=list)
    tag: Mapped[str] = mapped_column(String(20), default="VERIFIED")
    pdf_storage_key: Mapped[str | None] = mapped_column(String(500))
    search_vector: Mapped[str | None] = mapped_column(TSVECTOR)
    __table_args__ = (UniqueConstraint("category", "head", "date_text", name="uq_notif_cat_head_date"),
                      Index("ix_notifications_search", "search_vector", postgresql_using="gin"))


class CaseLaw(Base, TimestampMixin):
    __tablename__ = "case_law"
    id: Mapped[int] = mapped_column(primary_key=True)
    court_type: Mapped[CourtType] = mapped_column(Enum(CourtType, name="court_type"), index=True)
    title: Mapped[str] = mapped_column(String(500))
    court_name: Mapped[str] = mapped_column(String(200), default="")
    court_line: Mapped[str] = mapped_column(String(200), default="")
    citation: Mapped[str] = mapped_column(String(300), default="")
    case_no: Mapped[str] = mapped_column(String(300), default="")
    date_text: Mapped[str] = mapped_column(String(60), default="")
    date_sortable: Mapped[date | None] = mapped_column(Date, index=True)
    year: Mapped[int | None] = mapped_column(Integer, index=True)
    summary: Mapped[str] = mapped_column(Text, default="")
    issue: Mapped[str] = mapped_column(Text, default="")
    full_text: Mapped[str | None] = mapped_column(Text)
    disposition: Mapped[Disposition] = mapped_column(Enum(Disposition, name="disposition"), default=Disposition.unknown, index=True)
    # Disposition is only ever shown to users when a human actually read the order.
    disposition_verified: Mapped[bool] = mapped_column(Boolean, default=False)
    tag: Mapped[str] = mapped_column(String(20), default="CATALOGUED", index=True)
    pdf_storage_key: Mapped[str | None] = mapped_column(String(500))
    source_file_hash: Mapped[str | None] = mapped_column(String(64), unique=True)
    search_vector: Mapped[str | None] = mapped_column(TSVECTOR)
    __table_args__ = (Index("ix_case_law_search", "search_vector", postgresql_using="gin"),
                      Index("ix_case_court_year", "court_type", "year"))


class Officer(Base):
    __tablename__ = "officers"
    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(10), index=True)  # cgst | sgst
    group_name: Mapped[str] = mapped_column(String(200), index=True)  # zone / state
    title: Mapped[str] = mapped_column(String(300))
    address: Mapped[str] = mapped_column(Text, default="")
    email: Mapped[str] = mapped_column(String(300), default="")
    phone: Mapped[str] = mapped_column(String(200), default="")
    search_vector: Mapped[str | None] = mapped_column(TSVECTOR)
    __table_args__ = (Index("ix_officers_search", "search_vector", postgresql_using="gin"),)


class NewsItem(Base, TimestampMixin):
    __tablename__ = "news_items"
    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column(String(500))
    url: Mapped[str] = mapped_column(String(1000), default="")
    source: Mapped[str] = mapped_column(String(200), default="")
    category: Mapped[str] = mapped_column(String(40), default="")
    body: Mapped[str] = mapped_column(Text, default="")
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    published_text: Mapped[str] = mapped_column(String(60), default="")
    verified: Mapped[bool] = mapped_column(Boolean, default=False)
    origin: Mapped[str] = mapped_column(String(10), default="curated")  # curated | rss
    url_hash: Mapped[str] = mapped_column(String(64), unique=True)


class RateSchedule(Base):
    __tablename__ = "rate_schedules"
    id: Mapped[int] = mapped_column(primary_key=True)
    key: Mapped[str] = mapped_column(String(40), unique=True)
    label: Mapped[str] = mapped_column(String(120))
    cgst: Mapped[float] = mapped_column(Numeric(6, 3))
    sgst: Mapped[float] = mapped_column(Numeric(6, 3))
    igst: Mapped[float] = mapped_column(Numeric(6, 3))
    source: Mapped[str] = mapped_column(String(300), default="")
    items: Mapped[list["RateItem"]] = relationship(back_populates="schedule", cascade="all, delete-orphan")


class RateItem(Base):
    __tablename__ = "rate_items"
    id: Mapped[int] = mapped_column(primary_key=True)
    schedule_id: Mapped[int] = mapped_column(ForeignKey("rate_schedules.id", ondelete="CASCADE"), index=True)
    hsn: Mapped[str] = mapped_column(String(40), default="", index=True)
    description: Mapped[str] = mapped_column(Text)
    search_vector: Mapped[str | None] = mapped_column(TSVECTOR)
    schedule: Mapped[RateSchedule] = relationship(back_populates="items")
    __table_args__ = (Index("ix_rate_items_search", "search_vector", postgresql_using="gin"),)


class RefData(Base):
    """Small JSON reference blobs: registration options, refund categories, return types."""
    __tablename__ = "ref_data"
    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(40), index=True)
    key: Mapped[str] = mapped_column(String(80))
    position: Mapped[int] = mapped_column(Integer, default=0)
    data: Mapped[dict] = mapped_column(JSON)
    __table_args__ = (UniqueConstraint("kind", "key", name="uq_ref_kind_key"),)


class User(Base, TimestampMixin):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str | None] = mapped_column(String(320), unique=True, index=True, nullable=True)
    phone_number: Mapped[str | None] = mapped_column(String(20), unique=True, index=True, nullable=True)
    full_name: Mapped[str | None] = mapped_column(String(100))
    password_hash: Mapped[str] = mapped_column(String(200))
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    is_email_verified: Mapped[bool] = mapped_column(Boolean, default=False)
    is_phone_verified: Mapped[bool] = mapped_column(Boolean, default=False)


class OtpVerification(Base, TimestampMixin):
    __tablename__ = "otp_verifications"
    id: Mapped[int] = mapped_column(primary_key=True)
    identifier: Mapped[str] = mapped_column(String(320), index=True)
    purpose: Mapped[str] = mapped_column(String(30), index=True)
    otp_hash: Mapped[str] = mapped_column(String(128))
    salt: Mapped[str] = mapped_column(String(32))
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, default=5)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    __table_args__ = (
        Index("ix_otp_identifier_purpose", "identifier", "purpose"),
    )


class ChatSession(Base, TimestampMixin):
    __tablename__ = "chat_sessions"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    title: Mapped[str] = mapped_column(String(200), default="New chat")
    messages: Mapped[list["ChatMessage"]] = relationship(back_populates="session", cascade="all, delete-orphan",
                                                         order_by="ChatMessage.id")


class ChatMessage(Base, TimestampMixin):
    __tablename__ = "chat_messages"
    id: Mapped[int] = mapped_column(primary_key=True)
    session_id: Mapped[int] = mapped_column(ForeignKey("chat_sessions.id", ondelete="CASCADE"), index=True)
    role: Mapped[str] = mapped_column(String(12))
    content: Mapped[str] = mapped_column(Text)
    sources: Mapped[list] = mapped_column(JSON, default=list)
    session: Mapped[ChatSession] = relationship(back_populates="messages")


class Bookmark(Base, TimestampMixin):
    __tablename__ = "bookmarks"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(20))
    ref_id: Mapped[int] = mapped_column(Integer)
    __table_args__ = (UniqueConstraint("user_id", "kind", "ref_id", name="uq_bookmark"),)


class LegalProvision(Base):
    """A section of an Act or a rule of the Rules, with consolidated text + footnotes when available."""
    __tablename__ = "legal_provisions"
    id: Mapped[int] = mapped_column(primary_key=True)
    act_key: Mapped[str] = mapped_column(String(10), index=True)  # cgst|igst|utgst|cess|cgstr|igstr
    kind: Mapped[str] = mapped_column(String(10))  # act | rule
    chapter: Mapped[str] = mapped_column(String(300), default="")
    position: Mapped[int] = mapped_column(Integer, default=0)
    num: Mapped[str] = mapped_column(String(20))
    title: Mapped[str] = mapped_column(String(500))
    body: Mapped[list] = mapped_column(JSON, default=list)
    footnotes: Mapped[list] = mapped_column(JSON, default=list)
    has_text: Mapped[bool] = mapped_column(Boolean, default=False)
    search_vector: Mapped[str | None] = mapped_column(TSVECTOR)
    __table_args__ = (UniqueConstraint("act_key", "num", name="uq_provision_act_num"),
                      Index("ix_provisions_search", "search_vector", postgresql_using="gin"))


class GSTForm(Base, TimestampMixin):
    """GST statutory forms (REG, GSTR, RFD, DRC, APL, ASMT, etc.) with PDF storage key in R2."""
    __tablename__ = "gst_forms"
    id: Mapped[int] = mapped_column(primary_key=True)
    form_code: Mapped[str] = mapped_column(String(80), index=True)
    category: Mapped[str] = mapped_column(String(80), index=True)
    title: Mapped[str] = mapped_column(String(500))
    rule_reference: Mapped[str] = mapped_column(String(150), default="")
    description: Mapped[str] = mapped_column(Text, default="")
    pdf_storage_key: Mapped[str | None] = mapped_column(String(500))
    content_hash: Mapped[str] = mapped_column(String(64))
    search_vector: Mapped[str | None] = mapped_column(TSVECTOR)
    __table_args__ = (
        UniqueConstraint("content_hash", name="uq_gst_form_content"),
        Index("ix_gst_forms_search", "search_vector", postgresql_using="gin"),
    )



FORUM_CATEGORIES = [
    "itc", "returns", "registration", "rates", "ewaybill",
    "refund", "audit", "litigation", "export", "other",
]


class ForumQuestion(Base, TimestampMixin):
    __tablename__ = "forum_questions"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    title: Mapped[str] = mapped_column(String(300))
    body: Mapped[str] = mapped_column(Text)
    category: Mapped[str] = mapped_column(String(40), index=True)
    tags: Mapped[list] = mapped_column(JSON, default=list)
    vote_count: Mapped[int] = mapped_column(Integer, default=0, index=True)
    answer_count: Mapped[int] = mapped_column(Integer, default=0)
    is_deleted: Mapped[bool] = mapped_column(Boolean, default=False)
    search_vector: Mapped[str | None] = mapped_column(TSVECTOR)
    user: Mapped["User | None"] = relationship(foreign_keys=[user_id])
    answers: Mapped[list["ForumAnswer"]] = relationship(
        back_populates="question",
        cascade="all, delete-orphan",
        order_by="ForumAnswer.vote_count.desc()",
    )
    __table_args__ = (
        Index("ix_forum_questions_search", "search_vector", postgresql_using="gin"),
    )


class ForumAnswer(Base, TimestampMixin):
    __tablename__ = "forum_answers"
    id: Mapped[int] = mapped_column(primary_key=True)
    question_id: Mapped[int] = mapped_column(ForeignKey("forum_questions.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    body: Mapped[str] = mapped_column(Text)
    vote_count: Mapped[int] = mapped_column(Integer, default=0, index=True)
    is_ai: Mapped[bool] = mapped_column(Boolean, default=False)
    is_deleted: Mapped[bool] = mapped_column(Boolean, default=False)
    question: Mapped["ForumQuestion"] = relationship(back_populates="answers")
    user: Mapped["User | None"] = relationship(foreign_keys=[user_id])
    comments: Mapped[list["ForumComment"]] = relationship(
        back_populates="answer",
        cascade="all, delete-orphan",
        order_by="ForumComment.id",
    )


class ForumComment(Base, TimestampMixin):
    __tablename__ = "forum_comments"
    id: Mapped[int] = mapped_column(primary_key=True)
    answer_id: Mapped[int] = mapped_column(ForeignKey("forum_answers.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    body: Mapped[str] = mapped_column(String(1000))
    is_deleted: Mapped[bool] = mapped_column(Boolean, default=False)
    answer: Mapped["ForumAnswer"] = relationship(back_populates="comments")
    user: Mapped["User | None"] = relationship(foreign_keys=[user_id])


class ForumVote(Base):
    """One row per (user, target). target_kind: 'question' | 'answer'."""
    __tablename__ = "forum_votes"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    target_kind: Mapped[str] = mapped_column(String(10))
    target_id: Mapped[int] = mapped_column(Integer)
    __table_args__ = (
        UniqueConstraint("user_id", "target_kind", "target_id", name="uq_forum_vote"),
        Index("ix_forum_vote_target", "target_kind", "target_id"),
    )


class WhatsAppSession(Base, TimestampMixin):
    """Per-phone WhatsApp bot session state, mode, and free-tier quota tracking."""
    __tablename__ = "whatsapp_sessions"
    id: Mapped[int] = mapped_column(primary_key=True)
    phone_number: Mapped[str] = mapped_column(String(20), unique=True, index=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    mode: Mapped[str] = mapped_column(String(30), default="menu")
    chat_session_id: Mapped[int | None] = mapped_column(ForeignKey("chat_sessions.id", ondelete="SET NULL"), nullable=True)
    context: Mapped[dict] = mapped_column(JSON, default=dict)
    free_queries_used: Mapped[int] = mapped_column(Integer, default=0)
    quota_reset_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_inbound_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
    user: Mapped["User | None"] = relationship(foreign_keys=[user_id])


class WhatsAppProcessedMessage(Base, TimestampMixin):
    """Deduplication log for incoming Meta WhatsApp webhook message IDs."""
    __tablename__ = "whatsapp_processed_messages"
    wa_message_id: Mapped[str] = mapped_column(String(128), primary_key=True)
