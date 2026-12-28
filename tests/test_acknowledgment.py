from datetime import date
from email.message import EmailMessage
from io import BytesIO
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pypdf import PdfReader, PdfWriter
from sqlmodel import select

from app import clock, config, mailer
from app.config import settings
from app.db import get_session
from app.documents import LEGAL_FOOTER, IsolationError, generate_acknowledgment
from app.ingest import create_client
from app.mailer import handle_raw, send_first_reminder
from app.main import app
from app.models import (
    Agreement, AgreementStatus, Case, CaseState as S, DocType, Document, Installment, Invoice, Language, Message,
)
from app.workflow import IllegalTransition, approve_plan, confirm_signature

MAD = 100
ATLAS = "comptabilite@atlasbtp.example"
SUD = "finance@sudmateriaux.example"
KH001_REPLY = ("Bonjour, pouvons-nous payer en 3 fois : 18 000 MAD le 21/12/2026, "
               "21 000 MAD le 15/01/2027 et 21 000 MAD le 05/02/2027 ?")


@pytest.fixture
def dirs(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "OUTPUT_DIR", tmp_path / "output")
    monkeypatch.setattr(config, "UPLOAD_DIR", tmp_path / "uploads")
    monkeypatch.setattr(settings, "company_ice", "001122334000055")
    return tmp_path


@pytest.fixture
def web(session):
    def override():
        yield session
    app.dependency_overrides[get_session] = override
    yield TestClient(app)
    app.dependency_overrides.clear()


@pytest.fixture
def cases(session, dirs):
    clock.set_simulated_date(session, date(2026, 12, 17))
    a = create_client(session, "Atlas BTP", "001525478000032", ATLAS, Language.FR)
    b = create_client(session, "Sud Matériaux", "002187634000071", SUD, Language.FR)
    session.add(Invoice(case_id=a.case_id, number="F-120", amount_cents=60_000 * MAD,
                        issue_date=date(2026, 11, 10), due_date=date(2026, 12, 10)))
    session.add(Invoice(case_id=b.case_id, number="F-121", amount_cents=85_000 * MAD,
                        issue_date=date(2026, 11, 5), due_date=date(2026, 12, 5)))
    session.commit()


def state(session, case_id):
    session.expire_all()
    return session.get(Case, case_id).state


def pdf_text(path) -> str:
    return "\n".join(page.extract_text() for page in PdfReader(str(path)).pages)


def signed_copy(path: Path) -> bytes:
    """The client's 'signed' copy: same pages, different bytes."""
    writer = PdfWriter(clone_from=str(path))
    writer.add_metadata({"/Subject": "signé par le client"})
    out = BytesIO()
    writer.write(out)
    return out.getvalue()


def to_awaiting_approval(web, case_id="KH-001", reply=KH001_REPLY):
    web.post(f"/cases/{case_id}/send-first")
    web.post(f"/cases/{case_id}/simulate-reply", data={"body": reply})


def test_approval_generates_pdf_and_emails_it(web, session, cases):
    to_awaiting_approval(web)
    assert state(session, "KH-001") == S.AWAITING_APPROVAL
    r = web.post("/cases/KH-001/approve-plan")
    assert "Reconnaissance de dette envoyée" in r.text
    assert state(session, "KH-001") == S.AWAITING_SIGNATURE
    assert session.exec(select(Agreement)).one().status == AgreementStatus.SENT

    ack = session.exec(select(Document).where(Document.type == DocType.ACK)).one()
    assert ack.case_id == "KH-001" and Path(ack.path).exists()
    text = pdf_text(ack.path)
    for expected in ("Reconnaissance de dette et échéancier", "Atlas BTP", "001525478000032", "001122334000055",
                     "F-120", "60 000,00 MAD", "21/12/2026", "18 000,00 MAD", "15/01/2027", "05/02/2027",
                     "21 000,00 MAD", "Fait à", "Signatures", LEGAL_FOOTER, "Démonstration – dates simulées"):
        assert expected in text, expected
    sent = session.exec(select(Message).order_by(Message.id.desc())).first()
    assert sent.subject == "[KH-001] Reconnaissance de dette à signer"


def test_signed_pdf_received_then_confirmed(web, session, cases):
    to_awaiting_approval(web)
    web.post("/cases/KH-001/approve-plan")
    ack = session.exec(select(Document).where(Document.type == DocType.ACK)).one()

    r = web.post("/cases/KH-001/simulate-reply", data={"body": "Ci-joint le document signé."},
                 files={"attachment": ("reconnaissance_signee.pdf", signed_copy(Path(ack.path)), "application/pdf")})
    assert "Confirmer la signature" in r.text
    assert state(session, "KH-001") == S.AWAITING_SIGNATURE       # nothing automatic
    signed = session.exec(select(Document).where(Document.type == DocType.SIGNED_ACK)).one()
    assert not signed.reviewed and signed.reason is None
    assert "Copie signée reçue" in web.get("/dashboard").text

    r = web.post(f"/cases/KH-001/confirm-signature/{signed.id}")
    assert "Accord signé" in r.text
    assert state(session, "KH-001") == S.AGREED
    agr = session.exec(select(Agreement)).one()
    assert agr.status == AgreementStatus.SIGNED and agr.signed_document_id == signed.id


def test_unchanged_pdf_is_flagged(web, session, cases):
    to_awaiting_approval(web)
    web.post("/cases/KH-001/approve-plan")
    ack = session.exec(select(Document).where(Document.type == DocType.ACK)).one()
    web.post("/cases/KH-001/simulate-reply", data={"body": ""},
             files={"attachment": ("copie.pdf", Path(ack.path).read_bytes(), "application/pdf")})
    signed = session.exec(select(Document).where(Document.type == DocType.SIGNED_ACK)).one()
    assert "pas signé" in signed.reason


def test_j_accepte_is_email_acceptance_not_signature(web, session, cases):
    to_awaiting_approval(web)
    web.post("/cases/KH-001/approve-plan")
    r = web.post("/cases/KH-001/simulate-reply", data={"body": "J'accepte."})
    assert state(session, "KH-001") == S.AWAITING_SIGNATURE
    agr = session.exec(select(Agreement)).one()
    assert agr.email_acceptance_at is not None and agr.status == AgreementStatus.SENT
    assert "Accord par e-mail" in r.text
    answer = session.exec(select(Message).order_by(Message.id.desc())).first()
    assert "signée" in answer.body and "PDF" in answer.body
    assert "signature" not in answer.body.lower().replace("signée", "")   # never called a signature


def test_signed_pdf_by_real_email_attachment(session, cases, monkeypatch):
    sent = []
    monkeypatch.setattr(settings, "email_mode", "gmail")
    monkeypatch.setattr(settings, "gmail_address", "relances@albaraka.example")
    monkeypatch.setattr(settings, "gmail_app_password", "x")
    monkeypatch.setattr(settings, "email_allowlist", [ATLAS])
    monkeypatch.setattr(mailer, "_smtp_send", lambda m: sent.append(m))
    send_first_reminder(session, "KH-001")
    first = session.exec(select(Message)).one()
    m = EmailMessage()
    m["From"], m["Subject"], m["Message-ID"], m["In-Reply-To"] = ATLAS, "Re: [KH-001] Rappel", "<p1@atlas>", first.message_id
    m.set_content(KH001_REPLY)
    handle_raw(session, m.as_bytes())
    approve_plan(session, session.get(Case, "KH-001"))
    mailer.send_acknowledgment(session, "KH-001")
    assert sent[-1].get_payload()[1].get_filename().startswith("reconnaissance_dette_KH-001")

    ack_out = session.exec(select(Message).order_by(Message.id.desc())).first()
    ack = session.exec(select(Document).where(Document.type == DocType.ACK)).one()
    reply = EmailMessage()
    reply["From"], reply["Subject"] = ATLAS, "Re: [KH-001] Reconnaissance de dette à signer"
    reply["Message-ID"], reply["In-Reply-To"] = "<p2@atlas>", ack_out.message_id
    reply.set_content("Voici le document signé.")
    reply.add_attachment(signed_copy(Path(ack.path)), maintype="application", subtype="pdf", filename="signe.pdf")
    assert handle_raw(session, reply.as_bytes()) == "matched:KH-001"
    signed = session.exec(select(Document).where(Document.type == DocType.SIGNED_ACK)).one()
    confirm_signature(session, session.get(Case, "KH-001"), signed.id)
    assert state(session, "KH-001") == S.AGREED


def test_confirm_signature_refuses_other_case_document(web, session, cases):
    to_awaiting_approval(web)
    web.post("/cases/KH-001/approve-plan")
    other = Document(case_id="KH-002", type=DocType.SIGNED_ACK, filename="x.pdf", path="x", sha256="0")
    session.add(other)
    session.commit()
    with pytest.raises(IllegalTransition):
        confirm_signature(session, session.get(Case, "KH-001"), other.id)
    assert state(session, "KH-001") == S.AWAITING_SIGNATURE


def test_pdf_refused_when_an_item_belongs_to_another_case(web, session, cases):
    to_awaiting_approval(web)
    agr = session.exec(select(Agreement)).one()
    approve_plan(session, session.get(Case, "KH-001"))
    inst = session.exec(select(Installment).where(Installment.agreement_id == agr.id)).first()
    inst.case_id = "KH-002"          # corrupted data: an item of another case
    session.add(inst)
    session.commit()
    with pytest.raises(IsolationError, match="KH-002"):
        generate_acknowledgment(session, "KH-001", agr.id)
    assert not list((Path(config.OUTPUT_DIR)).glob("**/*.pdf"))


def test_failed_send_keeps_plan_approved_and_retry_button(web, session, cases, monkeypatch):
    to_awaiting_approval(web)
    client_email = "comptabilite@atlasbtp.example"
    from app.models import Client
    c = session.exec(select(Client).where(Client.case_id == "KH-001")).one()
    c.email = None
    session.add(c)
    session.commit()
    r = web.post("/cases/KH-001/approve-plan")
    assert "pas d&#39;adresse e-mail" in r.text and "Envoyer la reconnaissance de dette" in r.text
    assert state(session, "KH-001") == S.AWAITING_APPROVAL
    assert session.exec(select(Document).where(Document.type == DocType.ACK)).all() == []  # no orphan PDF
    c.email = client_email
    session.add(c)
    session.commit()
    web.post("/cases/KH-001/send-ack")
    assert state(session, "KH-001") == S.AWAITING_SIGNATURE
