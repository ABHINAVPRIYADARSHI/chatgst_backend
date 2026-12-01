from datetime import date, datetime
from typing import Generic, TypeVar
from pydantic import BaseModel, ConfigDict, EmailStr, Field

T = TypeVar("T")


class Page(BaseModel, Generic[T]):
    items: list[T]
    total: int
    page: int
    page_size: int


class ORM(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class DocOut(ORM):
    id: int
    title: str
    subject: str
    year: int | None
    date_text: str
    tag: str
    pdf_url: str | None = None


class GSTFormOut(ORM):
    id: int
    form_code: str
    category: str
    title: str
    rule_reference: str
    description: str
    pdf_url: str | None = None



class NotificationOut(ORM):
    id: int
    category: str
    year: int
    number: str
    series: str
    date_text: str
    head: str
    subject: str
    summary: list[str]
    tag: str
    pdf_url: str | None = None


class CaseOut(ORM):
    id: int
    court_type: str
    title: str
    court_name: str
    court_line: str
    citation: str
    case_no: str
    date_text: str
    year: int | None
    summary: str
    issue: str
    # "favour" | "against" | "mixed" | "unknown" — only ever non-unknown when a human verified it
    disposition: str
    disposition_verified: bool
    tag: str
    pdf_url: str | None = None


class CaseDetail(CaseOut):
    full_text: str | None = None


class OfficerOut(ORM):
    id: int
    kind: str
    group_name: str
    title: str
    address: str
    email: str
    phone: str


class NewsOut(ORM):
    id: int
    title: str
    url: str
    source: str
    category: str
    body: str
    published_text: str
    published_at: datetime | None
    verified: bool
    origin: str


class RateItemOut(BaseModel):
    hsn: str
    description: str
    schedule_key: str
    schedule_label: str
    cgst: float
    sgst: float
    igst: float
    source: str


class Facet(BaseModel):
    key: str
    count: int


class RegisterIn(BaseModel):
    email: EmailStr
    password: str = Field(min_length=8, max_length=72)


class SendOtpIn(BaseModel):
    identifier: str = Field(min_length=3, max_length=320)
    purpose: str = Field(default="register", pattern="^(register|login|reset_password|link_contact)$")


class VerifyOtpIn(BaseModel):
    identifier: str = Field(min_length=3, max_length=320)
    purpose: str = Field(pattern="^(register|login|reset_password|link_contact)$")
    code: str = Field(min_length=6, max_length=6)


class RegisterWithOtpIn(BaseModel):
    identifier: str = Field(min_length=3, max_length=320)
    password: str = Field(min_length=8, max_length=72)
    verification_token: str
    full_name: str | None = Field(None, max_length=100)


class LoginPasswordIn(BaseModel):
    identifier: str = Field(min_length=3, max_length=320)
    password: str = Field(min_length=1, max_length=72)


class LoginOtpIn(BaseModel):
    identifier: str = Field(min_length=3, max_length=320)
    code: str = Field(min_length=6, max_length=6)


class ForgotPasswordIn(BaseModel):
    identifier: str = Field(min_length=3, max_length=320)
    verification_token: str
    new_password: str = Field(min_length=8, max_length=72)


class LinkContactIn(BaseModel):
    identifier: str = Field(min_length=3, max_length=320)
    verification_token: str


class TokenOut(BaseModel):
    access_token: str
    token_type: str = "bearer"


class UserOut(ORM):
    id: int
    email: str | None = None
    phone_number: str | None = None
    full_name: str | None = None
    is_admin: bool
    is_email_verified: bool = False
    is_phone_verified: bool = False


class UserUpdate(BaseModel):
    full_name: str | None = Field(None, max_length=100)


class ChatIn(BaseModel):
    message: str = Field(min_length=1, max_length=4000)
    session_id: int | None = None


class SourceRef(BaseModel):
    n: int
    kind: str
    id: int
    title: str


class ChatOut(BaseModel):
    session_id: int
    answer: str
    sources: list[SourceRef]


class MessageOut(ORM):
    id: int
    role: str
    content: str
    sources: list
    created_at: datetime


class SessionOut(ORM):
    id: int
    title: str
    created_at: datetime


# --- Forum ---
class ForumQuestionCreate(BaseModel):
    title: str = Field(min_length=10, max_length=300)
    body: str = Field(min_length=20, max_length=10000)
    category: str
    tags: list[str] = Field(default_factory=list, max_length=3)


class ForumQuestionUpdate(BaseModel):
    title: str | None = Field(None, min_length=10, max_length=300)
    body: str | None = Field(None, min_length=20, max_length=10000)
    category: str | None = None
    tags: list[str] | None = Field(None, max_length=3)


class ForumAnswerCreate(BaseModel):
    body: str = Field(min_length=10, max_length=10000)


class ForumCommentCreate(BaseModel):
    body: str = Field(min_length=2, max_length=1000)


class ForumAuthor(ORM):
    id: int
    full_name: str | None = None
    email: str


class ForumCommentOut(ORM):
    id: int
    answer_id: int
    body: str
    created_at: datetime
    user: ForumAuthor | None = None


class ForumAnswerOut(ORM):
    id: int
    question_id: int
    body: str
    vote_count: int
    is_ai: bool
    created_at: datetime
    user: ForumAuthor | None = None
    comments: list[ForumCommentOut] = []
    my_vote: bool = False


class ForumQuestionSummary(ORM):
    id: int
    title: str
    category: str
    tags: list[str]
    vote_count: int
    answer_count: int
    created_at: datetime
    user: ForumAuthor | None = None


class ForumQuestionDetail(ForumQuestionSummary):
    body: str
    answers: list[ForumAnswerOut] = []
    my_vote: bool = False


class VoteOut(BaseModel):
    vote_count: int
    voted: bool
