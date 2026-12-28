"""Data for the pages: dashboard totals, case table, notifications, case detail."""

from dataclasses import dataclass, field

from sqlmodel import Session, select

from app import clock
from app.mailer import due_invoices, thread
from app.models import (
    AgreementStatus, Case, CaseState, Client, Document, DocStatus, DocType, Event, Installment, Invoice, Message,
    Setting, Agreement,
)
from app.workflow import current_agreement, installments_of

PROMISED_STATUSES = (AgreementStatus.APPROVED, AgreementStatus.SENT, AgreementStatus.SIGNED)
OPEN_STATES = [s for s in CaseState if s != CaseState.PAID]


@dataclass
class CaseRow:
    case: Case
    client: Client
    owed: int
    days_late: int
    next_step: str


@dataclass
class Totals:
    overdue: int = 0
    promised: int = 0
    recovered: int = 0


def days_late(invoices: list[Invoice]) -> int:
    unpaid = [i.due_date for i in invoices if i.amount_cents > i.paid_cents]
    return max(0, (clock.today() - min(unpaid)).days) if unpaid else 0


def next_step(session: Session, case: Case) -> str:
    if case.needs_manager:
        return "Responsable : " + (case.manager_reason or "à vérifier")
    s = CaseState(case.state)
    if s == CaseState.AWAITING_SIGNATURE and pending_signed(session, case.case_id):
        return "Copie signée reçue : à vérifier et confirmer"
    if s == CaseState.PENDING:
        return "Premier e-mail à approuver" if due_invoices(session, case.case_id) else "Pas encore échu"
    return {
        CaseState.REMINDED: "En attente de la réponse du client",
        CaseState.NEGOTIATING: "Négociation en cours",
        CaseState.AWAITING_APPROVAL: "Plan à valider par le responsable",
        CaseState.AWAITING_SIGNATURE: "Reconnaissance de dette à signer",
        CaseState.AGREED: "Suivi des échéances",
        CaseState.PAID: "Terminé",
        CaseState.BROKEN: "Préparer le dossier avocat",
        CaseState.LEGAL_READY: "Dossier avocat prêt",
    }[s]


def pending_signed(session: Session, case_id: str) -> list[Document]:
    return list(session.exec(
        select(Document).where(Document.case_id == case_id, Document.type == DocType.SIGNED_ACK,
                               Document.reviewed == False)  # noqa: E712
    ).all())


def totals(session: Session) -> Totals:
    today = clock.today()
    t = Totals()
    for inv in session.exec(select(Invoice)).all():
        t.recovered += inv.paid_cents
        if inv.due_date < today:
            t.overdue += inv.amount_cents - inv.paid_cents
    promised = session.exec(
        select(Installment).join(Agreement, Agreement.id == Installment.agreement_id)
        .where(Agreement.status.in_(PROMISED_STATUSES), Installment.paid_at == None)  # noqa: E711
    ).all()
    t.promised = sum(i.amount_cents for i in promised)
    return t


def case_rows(session: Session) -> list[CaseRow]:
    rows = []
    for case in session.exec(select(Case).order_by(Case.case_id)).all():
        client = session.exec(select(Client).where(Client.case_id == case.case_id)).one()
        invoices = list(session.exec(select(Invoice).where(Invoice.case_id == case.case_id)).all())
        owed = sum(i.amount_cents - i.paid_cents for i in invoices)
        rows.append(CaseRow(case, client, owed, days_late(invoices), next_step(session, case)))
    return rows


def notifications(rows: list[CaseRow]) -> list[tuple[str, str, str]]:
    """(level, case_id, text) for what needs a person now."""
    out = []
    for r in rows:
        s = CaseState(r.case.state)
        if r.case.needs_manager:
            out.append(("alert", r.case.case_id, r.case.manager_reason or "Intervention nécessaire"))
        elif r.next_step.startswith("Copie signée reçue"):
            out.append(("warn", r.case.case_id, r.next_step))
        elif s == CaseState.AWAITING_APPROVAL:
            out.append(("warn", r.case.case_id, "Un échéancier attend votre validation"))
        elif s == CaseState.PENDING and r.next_step == "Premier e-mail à approuver":
            out.append(("info", r.case.case_id, "Premier e-mail de rappel à approuver"))
        elif s == CaseState.BROKEN:
            out.append(("alert", r.case.case_id, "Promesse non tenue : préparez le dossier avocat"))
        elif s == CaseState.LEGAL_READY:
            out.append(("info", r.case.case_id, "Dossier avocat prêt : à télécharger ou envoyer"))
    return out


def unmatched_messages(session: Session) -> list[Message]:
    return list(session.exec(
        select(Message).where(Message.case_id == None).order_by(Message.id.desc())  # noqa: E711
    ).all())


@dataclass
class CaseDetail:
    case: Case
    client: Client
    invoices: list[Invoice]
    documents: list[Document]
    messages: list[Message]
    events: list[Event]
    agreement: Agreement | None
    installments: list[Installment] = field(default_factory=list)
    owed: int = 0
    days_late: int = 0
    next_step: str = ""
    due: list[Invoice] = field(default_factory=list)
    signed_pending: list[Document] = field(default_factory=list)


def case_detail(session: Session, case_id: str) -> CaseDetail | None:
    """Everything shown on one case page. Every query filters by this case_id."""
    case = session.get(Case, case_id)
    if case is None:
        return None
    client = session.exec(select(Client).where(Client.case_id == case_id)).one()
    invoices = list(session.exec(select(Invoice).where(Invoice.case_id == case_id).order_by(Invoice.due_date)).all())
    documents = list(session.exec(
        select(Document).where(Document.case_id == case_id, Document.status == DocStatus.ACCEPTED)
        .order_by(Document.id)
    ).all())
    events = list(session.exec(
        select(Event).where(Event.case_id == case_id).order_by(Event.id.desc())
    ).all())
    agr = current_agreement(session, case_id)
    if agr is None:   # a broken or completed plan stays visible on the page
        agr = session.exec(select(Agreement).where(Agreement.case_id == case_id)
                           .order_by(Agreement.id.desc())).first()
    return CaseDetail(
        case=case, client=client, invoices=invoices, documents=documents,
        messages=thread(session, case_id), events=events, agreement=agr,
        installments=installments_of(session, case_id, agr.id) if agr else [],
        owed=sum(i.amount_cents - i.paid_cents for i in invoices), days_late=days_late(invoices),
        next_step=next_step(session, case), due=due_invoices(session, case_id),
        signed_pending=pending_signed(session, case_id),
    )


def case_version(session: Session, case_id: str) -> str:
    """Changes whenever something new happens in the case (used by the 5 s refresh)."""
    last_event = session.exec(select(Event.id).where(Event.case_id == case_id).order_by(Event.id.desc())).first()
    last_msg = session.exec(select(Message.id).where(Message.case_id == case_id).order_by(Message.id.desc())).first()
    case = session.get(Case, case_id)
    return f"{last_event}-{last_msg}-{case.state if case else ''}-{case.needs_manager if case else ''}"


# ---------------------------------------------------------------- settings stored in the DB

LAWYER_KEY = "lawyer_email"


def get_setting(session: Session, key: str, default: str = "") -> str:
    row = session.get(Setting, key)
    return row.value if row else default


def set_setting(session: Session, key: str, value: str) -> None:
    row = session.get(Setting, key) or Setting(key=key, value="")
    row.value = value
    session.add(row)
    session.commit()


# ---------------------------------------------------------------- layout and dashboard charts

def nav_counts(session: Session) -> dict:
    """Small counters shown in the sidebar on every page."""
    rows = case_rows(session)
    quarantined = session.exec(select(Document).where(Document.status == DocStatus.QUARANTINED)).all()
    to_review = session.exec(select(Document).where(Document.status == DocStatus.ACCEPTED,
                                                    Document.reviewed == False)).all()  # noqa: E712
    from app.config import settings
    from app.llm import spent_usd

    spent = spent_usd(session)
    budget = settings.llm_budget_usd or 0
    return {"todo": len(notifications(rows)), "import": len(quarantined) + len(to_review), "cases": len(rows),
            "case_list": [(r.case.case_id, r.client.name, r.case.state, r.case.needs_manager) for r in rows],
            "spent": spent, "budget": budget, "budget_pct": min(100, round(100 * spent / budget)) if budget else 0}


@dataclass
class ChartBar:
    case_id: str
    name: str
    invoiced: int
    recovered: int
    owed: int
    h_invoiced: float     # bar heights in % of the chart
    h_recovered: float
    pct: int              # recovered / invoiced


@dataclass
class Chart:
    bars: list[ChartBar]
    ticks: list[int]      # amounts in cents for the y axis, top first
    bubbles: list[tuple[str, str, int, float]]   # (colour, label, cents, share %)
    aging: list[tuple[str, int, float, str]] = field(default_factory=list)  # (label, cents, bar %, colour)


AGING_BUCKETS = [  # (label, first day late, last day late, colour): Carbon red shades, darker = older
    ("À échoir", None, 0, "var(--viz-1)"), ("1 – 30 j", 1, 30, "#ff8389"), ("31 – 60 j", 31, 60, "#fa4d56"),
    ("61 – 90 j", 61, 90, "#da1e28"), ("+ 90 j", 91, None, "#750e13"),
]


def aging(session: Session) -> list[tuple[str, int, float, str]]:
    """Unpaid invoice amounts grouped by days late ("balance âgée"). Not yet due counts as day 0."""
    today = clock.today()
    sums = [0] * len(AGING_BUCKETS)
    for inv in session.exec(select(Invoice)).all():
        left = inv.amount_cents - inv.paid_cents
        if left <= 0:
            continue
        late = (today - inv.due_date).days
        for n, (_label, low, high, _c) in enumerate(AGING_BUCKETS):
            if (low is None or late >= low) and (high is None or late <= high):
                sums[n] += left
                break
    top = max(sums) or 1
    return [(label, v, round(100 * v / top, 1), c) for (label, _l, _h, c), v in zip(AGING_BUCKETS, sums)]


def dashboard_chart(session: Session) -> Chart:
    import math

    bars = []
    for case in session.exec(select(Case).order_by(Case.case_id)).all():
        client = session.exec(select(Client).where(Client.case_id == case.case_id)).one()
        invoices = session.exec(select(Invoice).where(Invoice.case_id == case.case_id)).all()
        invoiced = sum(i.amount_cents for i in invoices)
        recovered = sum(i.paid_cents for i in invoices)
        bars.append(ChartBar(case.case_id, client.name, invoiced, recovered, invoiced - recovered, 0, 0,
                             round(100 * recovered / invoiced) if invoiced else 0))
    top = max([b.invoiced for b in bars] + [1])
    step = 10 ** max(0, len(str(top // 4)) - 1)          # round the axis to a readable step
    top = math.ceil(top / 4 / step) * step * 4
    for b in bars:
        b.h_invoiced = 100 * b.invoiced / top
        b.h_recovered = 100 * b.recovered / top
    t = totals(session)
    values = [("var(--viz-3)", "En retard", t.overdue), ("var(--viz-1)", "Promis", t.promised), ("var(--viz-2)", "Récupéré", t.recovered)]
    total = sum(v for _c, _l, v in values) or 1
    # (colour, label, cents, share of the total in %) for the Carbon meter chart
    bubbles = [(c, label, v, round(100 * v / total, 1)) for c, label, v in values]
    return Chart(bars=bars, ticks=[top * k // 4 for k in range(4, -1, -1)], bubbles=bubbles, aging=aging(session))
