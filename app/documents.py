"""Acknowledgment of debt PDF ("Reconnaissance de dette et échéancier").

Python fills a fixed template from the database. Before writing the PDF, every item is
checked to belong to the same case; if one does not, nothing is created.
"""

import hashlib
from pathlib import Path

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import cm
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
from sqlmodel import Session, select

from app import clock, config
from app.config import settings
from app.events import log_event
from app.models import (
    Agreement, AgreementInvoice, Client, DocStatus, DocType, Document, Installment, Invoice,
)
from app.money import format_date, format_mad

LEGAL_FOOTER = "Modèle à faire valider par un professionnel du droit"
DEMO_MARK = "Démonstration – dates simulées"


class IsolationError(ValueError):
    """An item of another case was about to be put in a document."""


def check_same_case(case_id: str, items: list[tuple[str, str | None]]) -> None:
    """items: (label, case_id of the item). Stop and name the first wrong item."""
    for label, item_case in items:
        if item_case != case_id:
            raise IsolationError(f"Document refusé : {label} appartient au dossier {item_case}, pas à {case_id}.")


def output_dir(case_id: str) -> Path:
    path = Path(config.OUTPUT_DIR) / case_id
    path.mkdir(parents=True, exist_ok=True)
    return path


def _footer(canvas, doc):
    canvas.saveState()
    canvas.setFont("Helvetica-Oblique", 8.5)
    canvas.setFillColor(colors.HexColor("#555555"))
    text = LEGAL_FOOTER + (f"  ·  {DEMO_MARK}" if clock.is_simulated() else "")
    canvas.drawCentredString(A4[0] / 2, 1.2 * cm, text)
    canvas.drawRightString(A4[0] - 2 * cm, 1.2 * cm, f"Page {doc.page}")
    canvas.restoreState()


def _styles():
    base = getSampleStyleSheet()
    return {
        "title": ParagraphStyle("t", parent=base["Title"], fontSize=17, spaceAfter=4),
        "sub": ParagraphStyle("s", parent=base["Normal"], alignment=TA_CENTER, textColor=colors.HexColor("#555555")),
        "h": ParagraphStyle("h", parent=base["Heading3"], spaceBefore=10, spaceAfter=4),
        "p": ParagraphStyle("p", parent=base["Normal"], fontSize=10.5, leading=14.5),
        "demo": ParagraphStyle("d", parent=base["Normal"], alignment=TA_CENTER, textColor=colors.HexColor("#9a5b00"),
                               fontName="Helvetica-Bold"),
    }


def _table(rows, widths, header=True):
    t = Table(rows, colWidths=widths, hAlign="LEFT")
    style = [("FONT", (0, 0), (-1, -1), "Helvetica", 10.5), ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#999999")),
             ("VALIGN", (0, 0), (-1, -1), "TOP"), ("TOPPADDING", (0, 0), (-1, -1), 4),
             ("BOTTOMPADDING", (0, 0), (-1, -1), 4)]
    if header:
        style += [("FONT", (0, 0), (-1, 0), "Helvetica-Bold", 10.5),
                  ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#e8efec"))]
    t.setStyle(TableStyle(style))
    return t


def generate_acknowledgment(session: Session, case_id: str, agreement_id: int) -> Document:
    """Create the PDF for one agreement of one case and store it as a Document (type ack)."""
    agr = session.get(Agreement, agreement_id)
    if agr is None:
        raise ValueError("Échéancier introuvable.")
    client = session.exec(select(Client).where(Client.case_id == agr.case_id)).one()
    links = session.exec(select(AgreementInvoice).where(AgreementInvoice.agreement_id == agr.id)).all()
    invoices = [session.get(Invoice, link.invoice_id) for link in links]
    installments = session.exec(
        select(Installment).where(Installment.agreement_id == agr.id).order_by(Installment.due_date)).all()

    check_same_case(case_id, [(f"l'échéancier n°{agr.id}", agr.case_id), (f"le client {client.name}", client.case_id)]
                    + [(f"la facture {i.number}", i.case_id) for i in invoices]
                    + [(f"l'échéance du {format_date(i.due_date)}", i.case_id) for i in installments])
    if not installments:
        raise ValueError("L'échéancier ne contient aucun paiement.")
    if sum(i.amount_cents for i in installments) != agr.total_cents:
        raise ValueError("La somme des paiements ne correspond pas au montant dû.")

    s = _styles()
    today = clock.today()
    company = settings.company_name or "—"
    story = [Paragraph("Reconnaissance de dette et échéancier", s["title"]),
             Paragraph(f"Dossier {case_id}", s["sub"])]
    if clock.is_simulated():
        story += [Spacer(1, 4), Paragraph(DEMO_MARK, s["demo"])]
    story += [Spacer(1, 10), Paragraph("1. Les parties", s["h"]), _table([
        ["", "Créancier", "Débiteur"],
        ["Raison sociale", company, client.name],
        ["ICE", settings.company_ice or "—", client.ice or "—"],
        ["E-mail", settings.company_email or settings.gmail_address or "—", client.email or "—"],
    ], [3.2 * cm, 6.9 * cm, 6.9 * cm])]

    story += [Paragraph("2. Factures concernées", s["h"]), _table(
        [["Facture", "Date", "Échéance", "Montant", "Reste dû"]]
        + [[i.number, format_date(i.issue_date) if i.issue_date else "—", format_date(i.due_date),
            format_mad(i.amount_cents), format_mad(i.amount_cents - i.paid_cents)] for i in invoices],
        [3 * cm, 3 * cm, 3 * cm, 4 * cm, 4 * cm])]

    story += [Spacer(1, 8), Paragraph(
        f"Le débiteur, <b>{client.name}</b>, reconnaît devoir au créancier, <b>{company}</b>, la somme totale de "
        f"<b>{format_mad(agr.total_cents)}</b> au titre des factures ci-dessus, et s'engage à la régler selon "
        "l'échéancier suivant.", s["p"])]

    story += [Paragraph("3. Échéancier", s["h"]), _table(
        [["N°", "Date limite de paiement", "Montant"]]
        + [[str(n), format_date(i.due_date), format_mad(i.amount_cents)] for n, i in enumerate(installments, 1)]
        + [["", "Total", format_mad(agr.total_cents)]],
        [1.5 * cm, 7 * cm, 5 * cm])]

    story += [Spacer(1, 14), Paragraph(f"Fait à : ______________________ , le {format_date(today)}", s["p"]),
              Spacer(1, 10), Paragraph("4. Signatures", s["h"])]
    sign = _table([["Pour le créancier", "Pour le débiteur"],
                   [f"{company}\nNom, qualité, cachet et signature", f"{client.name}\nNom, qualité, cachet et signature"
                    "\nprécédés de « Bon pour reconnaissance de dette »"],
                   ["\n\n\n\n", "\n\n\n\n"]], [8.5 * cm, 8.5 * cm])
    story.append(sign)

    path = output_dir(case_id) / f"reconnaissance_dette_{case_id}_{agr.id}.pdf"
    SimpleDocTemplate(str(path), pagesize=A4, leftMargin=2 * cm, rightMargin=2 * cm, topMargin=1.8 * cm,
                      bottomMargin=2 * cm, title=f"Reconnaissance de dette {case_id}",
                      author=company).build(story, onFirstPage=_footer, onLaterPages=_footer)

    sha = hashlib.sha256(path.read_bytes()).hexdigest()
    doc = Document(case_id=case_id, type=DocType.ACK, filename=path.name, path=str(path), sha256=sha,
                   status=DocStatus.ACCEPTED, reviewed=True)
    session.add(doc)
    log_event(session, case_id, "ack_generated", "Reconnaissance de dette générée.")
    session.commit()
    return doc
