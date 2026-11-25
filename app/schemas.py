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


class TokenOut(BaseModel):
    access_token: str
    token_type: str = "bearer"


class UserOut(ORM):
    id: int
    email: str
    is_admin: bool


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
