"""Lawyer file: a ZIP with dossier_KH-xxx.pdf and annexes/ (original documents).

Python fills a fixed template from the database. The LLM writes nothing here.
Every item is checked to belong to the case before anything is written.
"""

import zipfile
from html import escape
from pathlib import Path

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import cm
from reportlab.platypus import KeepTogether, PageBreak, Paragraph, SimpleDocTemplate, Spacer
from sqlmodel import Session, select

from app import clock
from app.config import settings
from app.documents import DEMO_MARK, _footer, _styles, _table, check_same_case, output_dir
from app.events import log_event
from app.models import (
    Agreement, AgreementInvoice, AgreementStatus, Case, CaseState, Client, Direction, DocStatus, DocType, Document,
    Event, Installment, Invoice, Message,
)
from app.money import format_date, format_mad, local_time
from app.workflow import IllegalTransition, clear_manager_flag, transition

DRAFT_MARK = "BROUILLON – à vérifier par un avocat"

# Documents a lawyer expects, in this order. A missing one is listed as missing.
EXPECTED = [
    (DocType.INVOICE, "Facture", "Facture manquante"),
    (DocType.CONTRACT, "Contrat", "Contrat manquant"),
    (DocType.DELIVERY_NOTE, "Bon de livraison", "Bon de livraison manquant"),
    (DocType.SIGNED_ACK, "Reconnaissance de dette signée", "Reconnaissance de dette signée manquante"),
]
AGREEMENT_LABELS = {
    AgreementStatus.PROPOSED: "proposé", AgreementStatus.APPROVED: "validé", AgreementStatus.SENT: "envoyé",
    AgreementStatus.SIGNED: "signé", AgreementStatus.BROKEN: "non tenu", AgreementStatus.COMPLETED: "terminé",
}


def zip_path(case_id: str) -> Path:
    return output_dir(case_id) / f"dossier_{case_id}.zip"


def _p(text: str) -> str:
    """Plain text (possibly from an email) made safe for a reportlab Paragraph."""
    return escape(text or "").replace("\n", "<br/>")


def collect(session: Session, case_id: str) -> dict:
    """Everything the file needs, read by case_id, plus the cross-links that could point elsewhere."""
    case = session.get(Case, case_id)
    if case is None:
        raise IllegalTransition(f"Dossier {case_id} introuvable.")
    client = session.exec(select(Client).where(Client.case_id == case_id)).one()
    agreements = list(session.exec(select(Agreement).where(Agreement.case_id == case_id).order_by(Agreement.id)).all())
    invoices = list(session.exec(select(Invoice).where(Invoice.case_id == case_id).order_by(Invoice.due_date)).all())
    docs = list(session.exec(select(Document).where(Document.case_id == case_id,
                                                     Document.status == DocStatus.ACCEPTED)).all())
    items: list[tuple[str, str | None]] = [(f"le client {client.name}", client.case_id)]
    plans = []
    for agr in agreements:
        links = session.exec(select(AgreementInvoice).where(AgreementInvoice.agreement_id == agr.id)).all()
        linked = [session.get(Invoice, link.invoice_id) for link in links]
        insts = list(session.exec(select(Installment).where(Installment.agreement_id == agr.id)
                                  .order_by(Installment.due_date)).all())
        signed = session.get(Document, agr.signed_document_id) if agr.signed_document_id else None
        items += [(f"l'échéancier n°{agr.id}", agr.case_id)]
        items += [(f"la facture {i.number} de l'échéancier n°{agr.id}", i.case_id) for i in linked]
        items += [(f"l'échéance du {format_date(i.due_date)}", i.case_id) for i in insts]
        if signed is not None:
            items.append((f"le document signé « {signed.filename} »", signed.case_id))
            if signed not in docs:
                docs.append(signed)
        plans.append((agr, insts, signed))
    items += [(f"la facture {i.number}", i.case_id) for i in invoices]
    items += [(f"le document « {d.filename} »", d.case_id) for d in docs]
    check_same_case(case_id, items)

    messages = list(session.exec(select(Message).where(Message.case_id == case_id).order_by(Message.id)).all())
    events = list(session.exec(select(Event).where(Event.case_id == case_id).order_by(Event.id)).all())
    from app.legal import references_for_case
    return {"case": case, "client": client, "invoices": invoices, "docs": docs, "plans": plans,
            "messages": messages, "events": events, "legal": references_for_case(session, case, k=6)}


def annexes(data: dict) -> tuple[list[Document], list[str]]:
    """Documents to attach (invoice, contract, delivery note, signed acknowledgment) and missing ones."""
    attached, missing = [], []
    for doc_type, _label, missing_label in EXPECTED:
        found = [d for d in data["docs"] if d.type == doc_type and (doc_type != DocType.SIGNED_ACK or d.reviewed)]
        if found:
            attached += found
        else:
            missing.append(missing_label)
    return attached, missing


def build_pdf(data: dict, path: Path, annex_names: list[tuple[Document, str]], missing: list[str]) -> None:
    s = _styles()
    small = ParagraphStyle("small", parent=s["p"], fontSize=9, leading=12)
    draft = ParagraphStyle("draft", parent=s["h"], textColor=colors.HexColor("#b00020"))
    case, client, invoices = data["case"], data["client"], data["invoices"]
    today = clock.today()
    owed = sum(i.amount_cents - i.paid_cents for i in invoices)
    received = sum(i.paid_cents for i in invoices)
    unpaid_dates = [i.due_date for i in invoices if i.amount_cents > i.paid_cents]
    late = max(0, (today - min(unpaid_dates)).days) if unpaid_dates else 0
    company = settings.company_name or "—"

    story = [Paragraph(f"Dossier de recouvrement {case.case_id}", s["title"]),
             Paragraph(f"{_p(client.name)} · préparé le {format_date(today)}", s["sub"])]
    if clock.is_simulated():
        story += [Spacer(1, 4), Paragraph(DEMO_MARK, s["demo"])]

    # 1. Parties
    story += [Paragraph("1. Parties", s["h"]), _table([
        ["", "Créancier", "Débiteur"],
        ["Raison sociale", company, client.name],
        ["ICE", settings.company_ice or "—", client.ice or "—"],
        ["E-mail", settings.company_email or settings.gmail_address or "—", client.email or "—"],
    ], [3.2 * cm, 6.9 * cm, 6.9 * cm])]

    # 2. Amounts
    story += [Paragraph("2. Montant dû", s["h"]), _table([
        ["Montant restant dû", format_mad(owed)],
        ["Paiements reçus", format_mad(received)],
        ["Jours de retard (depuis la plus ancienne échéance impayée)", f"{late} jours"],
    ], [11 * cm, 6 * cm], header=False)]

    # 3. Invoices
    story += [Paragraph("3. Factures", s["h"]), _table(
        [["Facture", "Date", "Échéance", "Montant", "Payé", "Reste dû"]]
        + [[i.number, format_date(i.issue_date) if i.issue_date else "—", format_date(i.due_date),
            format_mad(i.amount_cents), format_mad(i.paid_cents), format_mad(i.amount_cents - i.paid_cents)]
           for i in invoices],
        [2.4 * cm, 2.4 * cm, 2.4 * cm, 3.3 * cm, 3.3 * cm, 3.3 * cm])]

    # 4. Timeline
    story += [Paragraph("4. Chronologie", s["h"]), _table(
        [["Date", "Événement"]]
        + [[format_date(e.app_date), Paragraph(_p(e.description), small)] for e in data["events"]],
        [2.6 * cm, 14.4 * cm])]

    # 5. Messages
    story.append(Paragraph("5. Messages envoyés et reçus", s["h"]))
    if not data["messages"]:
        story.append(Paragraph("Aucun message.", s["p"]))
    for m in data["messages"]:
        way = "Envoyé" if m.direction == Direction.OUT else "Reçu"
        head = (f"<b>{way}</b> le {local_time(m.created_at, '%d/%m/%Y %H:%M')} · de {_p(m.sender)} "
                f"à {_p(m.recipient)}<br/><b>Objet :</b> {_p(m.subject)}")
        story.append(KeepTogether([Paragraph(head, small), Spacer(1, 2), Paragraph(_p(m.body), small),
                                   Spacer(1, 8)]))

    # 6. Promises and broken instalments
    story.append(Paragraph("6. Promesses et échéances non tenues", s["h"]))
    if not data["plans"]:
        story.append(Paragraph("Aucun échéancier.", s["p"]))
    for agr, insts, signed in data["plans"]:
        lines = [f"Échéancier n°{agr.id} : {AGREEMENT_LABELS[agr.status]}, total {format_mad(agr.total_cents)}."]
        if agr.email_acceptance_at:
            lines.append(f"Accord par e-mail le {local_time(agr.email_acceptance_at, '%d/%m/%Y')}.")
        lines.append(f"Reconnaissance de dette signée : {signed.filename}." if signed
                     else "Pas de reconnaissance de dette signée.")
        rows = [["Échéance", "Montant", "Situation"]]
        for i in insts:
            if i.paid_at:
                status = f"Payée le {format_date(i.paid_at)}"
            elif i.due_date < today:
                status = f"NON PAYÉE – {(today - i.due_date).days} jours de retard"
                if i.reminded_at:
                    status += f" (relance le {format_date(i.reminded_at)})"
            else:
                status = "À venir"
            rows.append([format_date(i.due_date), format_mad(i.amount_cents), status])
        story += [Paragraph(" ".join(lines), s["p"]), Spacer(1, 3),
                  _table(rows, [3 * cm, 4 * cm, 10 * cm]), Spacer(1, 6)]

    # 7. Annexes
    story.append(Paragraph("7. Liste des annexes", s["h"]))
    rows = [["Annexe", "Type", "Fichier"]]
    rows += [[name.split("/")[-1].split("_")[0], dict((t, l) for t, l, _ in EXPECTED).get(d.type, d.type), d.filename]
             for d, name in annex_names]
    rows += [["—", Paragraph(f"<b>{_p(m)}</b>", s["p"]), ""] for m in missing]
    story.append(_table(rows, [2 * cm, 6 * cm, 9 * cm]))

    # 8. Draft formal notice
    inv_list = ", ".join(f"{i.number} du {format_date(i.issue_date) if i.issue_date else '—'}"
                         for i in invoices if i.amount_cents > i.paid_cents)
    signed_any = next((sg for _a, _i, sg in data["plans"] if sg), None)
    ack_line = (" Par une reconnaissance de dette signée, vous vous êtes engagé à régler cette somme selon un "
                "échéancier que vous n'avez pas respecté." if signed_any else "")
    story += [PageBreak(), Paragraph(f"8. Projet de mise en demeure – {DRAFT_MARK}", draft), Paragraph(
        f"{_p(company)}<br/>ICE {settings.company_ice or '—'}<br/><br/>"
        f"À l'attention de {_p(client.name)} (ICE {client.ice or '—'})<br/><br/>"
        f"<b>Objet : mise en demeure de payer – dossier {case.case_id}</b><br/><br/>"
        f"Madame, Monsieur,<br/><br/>"
        f"Malgré nos relances, vous restez redevable envers notre société de la somme de "
        f"<b>{format_mad(owed)}</b> au titre des factures suivantes : {_p(inv_list) or '—'}.{ack_line}<br/><br/>"
        f"Nous vous mettons en demeure de régler cette somme dans un délai de ____ jours à compter de la "
        f"réception de la présente. À défaut, nous nous réservons le droit d'engager toute action utile "
        f"pour le recouvrement de notre créance.<br/><br/>"
        f"Fait à ____________, le ____________<br/><br/>Signature : ____________", s["p"]),
        Spacer(1, 6), Paragraph(f"<b>{DRAFT_MARK}</b>", draft)]

    # 9. Legal references (verbatim excerpts from the texts in data/legal/, found by local search)
    from app.legal import DISCLAIMER
    story += [Spacer(1, 14), Paragraph("9. Références juridiques à vérifier", s["h"]),
              Paragraph(f"<i>{DISCLAIMER} Textes cités tels quels, trouvés par recherche dans les textes "
                        f"officiels fournis par l'entreprise. Ils n'ont pas été envoyés au client.</i>", small)]
    if not data.get("legal"):
        story.append(Paragraph("Aucun texte juridique chargé dans data/legal/.", s["p"]))
    for hit in data.get("legal") or []:
        story.append(KeepTogether([Paragraph(f"<b>{_p(hit.title)} – {_p(hit.ref)}</b> "
                                             f"<font color='#6f6f6f'>({_p(hit.source)})</font>", small),
                                   Paragraph(_p(hit.text[:1500]), small), Spacer(1, 6)]))

    SimpleDocTemplate(str(path), pagesize=A4, leftMargin=2 * cm, rightMargin=2 * cm, topMargin=1.8 * cm,
                      bottomMargin=2 * cm, title=f"Dossier {case.case_id}",
                      author=company).build(story, onFirstPage=_footer, onLaterPages=_footer)


def prepare_legal_file(session: Session, case_id: str) -> Path:
    """Button "Préparer le dossier": BROKEN -> LEGAL_READY with the ZIP."""
    case = session.get(Case, case_id)
    if case is None or case.state != CaseState.BROKEN:
        raise IllegalTransition("Le dossier avocat se prépare quand la promesse n'est pas tenue.")
    data = collect(session, case_id)          # raises IsolationError before anything is written
    attached, missing = annexes(data)
    names = [(d, f"annexes/{n:02d}_{Path(d.filename).name}") for n, d in enumerate(attached, 1)]
    for d, _name in names:
        if not Path(d.path).exists():
            raise ValueError(f"Fichier introuvable pour l'annexe « {d.filename} ».")

    folder = output_dir(case_id)
    pdf = folder / f"dossier_{case_id}.pdf"
    build_pdf(data, pdf, names, missing)
    target = zip_path(case_id)
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as z:
        z.write(pdf, pdf.name)
        for d, name in names:
            z.write(d.path, name)

    log_event(session, case_id, "legal_file_ready",
              f"Dossier avocat préparé : {len(names)} annexe(s)" + (f", {', '.join(missing)}." if missing else "."))
    session.commit()
    if case.needs_manager:
        clear_manager_flag(session, case, "Dossier avocat préparé.")
    transition(session, case, CaseState.LEGAL_READY, "Dossier avocat prêt.")
    return target
