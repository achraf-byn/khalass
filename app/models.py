"""Tables and enums. Money is always integer centimes."""

from datetime import date, datetime, timezone
from enum import StrEnum

from sqlalchemy import UniqueConstraint
from sqlmodel import Field, SQLModel


def _now() -> datetime:
    return datetime.now(timezone.utc)


class CaseState(StrEnum):
    PENDING = "PENDING"
    REMINDED = "REMINDED"
    NEGOTIATING = "NEGOTIATING"
    AWAITING_APPROVAL = "AWAITING_APPROVAL"
    AWAITING_SIGNATURE = "AWAITING_SIGNATURE"
    AGREED = "AGREED"
    PAID = "PAID"
    BROKEN = "BROKEN"
    LEGAL_READY = "LEGAL_READY"


class Language(StrEnum):
    FR = "fr"
    EN = "en"


class DocType(StrEnum):
    INVOICE = "invoice"
    CONTRACT = "contract"
    DELIVERY_NOTE = "delivery_note"
    OTHER = "other"
    SIGNED_ACK = "signed_ack"
    ACK = "ack"


class DocStatus(StrEnum):
    ACCEPTED = "accepted"
    QUARANTINED = "quarantined"


class Direction(StrEnum):
    IN = "in"
    OUT = "out"


class AgreementStatus(StrEnum):
    PROPOSED = "proposed"
    APPROVED = "approved"
    SENT = "sent"
    SIGNED = "signed"
    BROKEN = "broken"
    COMPLETED = "completed"


class Case(SQLModel, table=True):
    case_id: str = Field(primary_key=True)
    state: CaseState = Field(default=CaseState.PENDING)
    needs_manager: bool = False
    manager_reason: str | None = None
    auto_replies_count: int = 0


class Client(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    case_id: str = Field(foreign_key="case.case_id", unique=True, index=True)
    name: str
    ice: str | None = Field(default=None, unique=True)
    email: str | None = None
    language: Language = Field(default=Language.FR)


class Invoice(SQLModel, table=True):
    __table_args__ = (UniqueConstraint("case_id", "number"),)
    id: int | None = Field(default=None, primary_key=True)
    case_id: str = Field(foreign_key="case.case_id", index=True)
    number: str
    amount_cents: int
    issue_date: date | None = None
    due_date: date
    paid_cents: int = 0


class Document(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    case_id: str | None = Field(default=None, foreign_key="case.case_id", index=True)
    type: DocType
    filename: str
    path: str
    sha256: str = Field(index=True)  # one CSV/Excel file may give one Document per client
    status: DocStatus = Field(default=DocStatus.ACCEPTED)
    reason: str | None = None
    extracted: str | None = None     # JSON of the extracted fields, shown in the review table
    reviewed: bool = False           # True once the employee confirmed the fields


class Message(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    case_id: str | None = Field(default=None, foreign_key="case.case_id", index=True)
    direction: Direction
    sender: str
    recipient: str
    subject: str
    body: str
    message_id: str = Field(unique=True, index=True)
    in_reply_to: str | None = None
    created_at: datetime = Field(default_factory=_now)


class Agreement(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    case_id: str = Field(foreign_key="case.case_id", index=True)
    total_cents: int
    status: AgreementStatus = Field(default=AgreementStatus.PROPOSED)
    email_acceptance_at: datetime | None = None
    signed_document_id: int | None = Field(default=None, foreign_key="document.id")


class AgreementInvoice(SQLModel, table=True):
    agreement_id: int = Field(foreign_key="agreement.id", primary_key=True)
    invoice_id: int = Field(foreign_key="invoice.id", primary_key=True)


class Installment(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    case_id: str = Field(foreign_key="case.case_id", index=True)
    agreement_id: int = Field(foreign_key="agreement.id")
    due_date: date
    amount_cents: int
    paid_at: date | None = None
    reminded_at: date | None = None  # reminder sent the day after a missed instalment


class Event(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    case_id: str | None = Field(default=None, foreign_key="case.case_id", index=True)
    type: str
    description: str
    app_date: date
    created_at: datetime = Field(default_factory=_now)


class LLMCall(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    case_id: str | None = Field(default=None, foreign_key="case.case_id", index=True)
    model: str
    input_tokens: int
    output_tokens: int
    cost_usd: float
    created_at: datetime = Field(default_factory=_now)


class Setting(SQLModel, table=True):
    key: str = Field(primary_key=True)
    value: str


class LegalChunk(SQLModel, table=True):
    """One article (or excerpt) of a legal text from data/legal/, for the legal search."""
    id: int | None = Field(default=None, primary_key=True)
    source: str = Field(index=True)       # file name
    title: str                            # readable name of the text
    ref: str                              # "Article 78" or "Extrait 3"
    text: str
    file_sha256: str = Field(index=True)
