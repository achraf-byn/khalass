"""Step 8: simulated date, daily check, broken promise, lawyer file. Full demo scenarios (section 13)."""

import zipfile
from datetime import date
from io import BytesIO
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pypdf import PdfReader, PdfWriter
from sqlmodel import select

from app import clock, config
from app.config import settings
from app.db import get_session
from app.documents import IsolationError
from app.ingest import confirm_document, import_clients, ingest_file
from app.legal_file import prepare_legal_file, zip_path
from app.main import app
from app.models import (
    Agreement, AgreementStatus, Case, CaseState as S, Direction, DocType, Document, Installment, Invoice, Message,
)
from app.workflow import IllegalTransition, daily_check
from scripts.make_demo_files import make_demo_files

KH001_REPLY = ("Bonjour, pouvons-nous payer en 3 fois : 18 000 MAD le 21/12/2026, "
               "21 000 MAD le 15/01/2027 et 21 000 MAD le 05/02/2027 ?")
KH002_REPLY = ("Bonjour, notre gérant est en déplacement. Nous proposons de régler en 5 fois : "
               "le 22/12, le 15/01, le 05/02, le 05/03 et le 05/04.")
KH002_ACCEPT = "D'accord, nous acceptons cet échéancier."
INVOICE_FIELDS = {
    "facture_F120.pdf": {"case_id": "KH-001", "number": "F-120", "amount": "60000", "issue_date": "2026-11-10",
                         "due_date": "2026-12-10"},
    "facture_F121.pdf": {"case_id": "KH-002", "number": "F-121", "amount": "85000", "issue_date": "2026-11-05",
                         "due_date": "2026-12-05"},
}


@pytest.fixture
def web(session, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "UPLOAD_DIR", tmp_path / "uploads")
    monkeypatch.setattr(config, "OUTPUT_DIR", tmp_path / "output")

    def override():
        yield session
    app.dependency_overrides[get_session] = override
    yield TestClient(app)
    app.dependency_overrides.clear()


@pytest.fixture
def demo(session, web, tmp_path):
    """Section 13 start: clients imported, 4 documents accepted and reviewed, CV quarantined."""
    clock.set_simulated_date(session, date(2026, 12, 17))
    d = tmp_path / "demo"
    make_demo_files(d)
    import_clients(session, d / "clients.csv")
    for name in ["facture_F120.pdf", "contrat_atlas.docx", "facture_F121.pdf", "BL_sud.pdf", "cv_ahmed.pdf"]:
        outcome = ingest_file(session, d / name, name)
        if name == "cv_ahmed.pdf":
            assert not outcome.ok
            continue
        doc = outcome.documents[0]
        confirm_document(session, doc.id, INVOICE_FIELDS.get(name, {"case_id": doc.case_id}))
    return d


def state(session, case_id):
    session.expire_all()
    return session.get(Case, case_id).state


def simulate_date(web, value: str):
    return web.post("/settings/date", data={"date": value})


def sign(session, web, case_id):
    """The client returns the signed PDF; the employee confirms the signature."""
    ack = session.exec(select(Document).where(Document.case_id == case_id, Document.type == DocType.ACK)).one()
    writer = PdfWriter(clone_from=ack.path)
    writer.add_metadata({"/Subject": "signé"})
    buf = BytesIO()
    writer.write(buf)
    web.post(f"/cases/{case_id}/simulate-reply", data={"body": "Ci-joint le document signé."},
             files={"attachment": ("reconnaissance_signee.pdf", buf.getvalue(), "application/pdf")})
    signed = session.exec(select(Document).where(Document.case_id == case_id,
                                                 Document.type == DocType.SIGNED_ACK)).one()
    web.post(f"/cases/{case_id}/confirm-signature/{signed.id}")
    assert state(session, case_id) == S.AGREED


def installments(session, case_id):
    session.expire_all()
    return list(session.exec(select(Installment).where(Installment.case_id == case_id)
                             .order_by(Installment.due_date)).all())


def plan_of(session, case_id):
    return [(i.due_date, i.amount_cents // 100) for i in installments(session, case_id)]


# ---------------------------------------------------------------- full demo scenarios

def test_kh001_keeps_the_promise(session, web, demo):
    web.post("/cases/KH-001/send-first")
    web.post("/cases/KH-001/simulate-reply", data={"body": KH001_REPLY})
    assert plan_of(session, "KH-001") == [(date(2026, 12, 21), 18_000), (date(2027, 1, 15), 21_000),
                                         (date(2027, 2, 5), 21_000)]
    web.post("/cases/KH-001/approve-plan")
    sign(session, web, "KH-001")

    for n, inst in enumerate(installments(session, "KH-001"), 1):
        simulate_date(web, inst.due_date.isoformat())
        r = web.post(f"/cases/KH-001/installments/{inst.id}/paid")
        assert "Paiement de l&#39;échéance confirmé" in r.text or "Paiement complet" in r.text
        if n < 3:
            assert state(session, "KH-001") == S.AGREED
    assert state(session, "KH-001") == S.PAID
    inv = session.exec(select(Invoice).where(Invoice.case_id == "KH-001")).one()
    assert inv.paid_cents == inv.amount_cents
    assert session.exec(select(Agreement).where(Agreement.case_id == "KH-001")).one().status == \
        AgreementStatus.COMPLETED
    # no reminder was ever needed
    assert not any("échéance du" in m.subject for m in session.exec(select(Message)).all())


def test_kh002_breaks_the_promise_and_ends_with_the_zip(session, web, demo):
    web.post("/cases/KH-002/send-first")
    web.post("/cases/KH-002/simulate-reply", data={"body": KH002_REPLY})
    refusal = session.exec(select(Message).where(Message.case_id == "KH-002", Message.direction == Direction.OUT)
                           .order_by(Message.id.desc())).first()
    assert "25 500,00 MAD le 22/12/2026" in refusal.body                 # 5 refused, counter-offer in 3
    web.post("/cases/KH-002/simulate-reply", data={"body": KH002_ACCEPT})
    assert plan_of(session, "KH-002") == [(date(2026, 12, 22), 25_500), (date(2027, 1, 15), 29_750),
                                         (date(2027, 2, 5), 29_750)]
    web.post("/cases/KH-002/approve-plan")
    sign(session, web, "KH-002")

    # 2026-12-23: the day after the missed instalment, one reminder
    r = simulate_date(web, "2026-12-23")
    assert "relance envoyée" in r.text and "Démonstration" in r.text
    reminder = session.exec(select(Message).order_by(Message.id.desc())).first()
    assert reminder.subject == "[KH-002] Rappel – échéance du 22/12/2026"
    assert reminder.recipient == "finance@sudmateriaux.example" and "25 500,00 MAD" in reminder.body
    assert reminder.created_at.date() == date(2026, 12, 23)            # stamped with the simulated day
    assert state(session, "KH-002") == S.AGREED
    simulate_date(web, "2026-12-24")
    simulate_date(web, "2026-12-27")                                   # 5 days late: not yet broken
    assert state(session, "KH-002") == S.AGREED
    assert len([m for m in session.exec(select(Message)).all() if "Rappel – échéance" in m.subject]) == 1

    # 2026-12-28: still unpaid, BROKEN, manager alerted
    r = simulate_date(web, "2026-12-28")
    assert "Promesse non tenue" in r.text
    assert state(session, "KH-002") == S.BROKEN
    case = session.get(Case, "KH-002")
    assert case.needs_manager and "6 jours" in case.manager_reason
    dash = web.get("/dashboard").text
    assert "Promesse non tenue" in dash and "85 000,00 MAD" in dash
    assert "Préparer le dossier" in web.get("/cases/KH-002").text

    r = web.post("/cases/KH-002/legal-file")
    assert "Dossier avocat prêt" in r.text and "Télécharger le dossier" in r.text
    assert state(session, "KH-002") == S.LEGAL_READY
    download = web.get("/cases/KH-002/legal-file")
    assert download.headers["content-type"] == "application/zip"

    z = zipfile.ZipFile(BytesIO(download.content))
    names = z.namelist()
    assert "dossier_KH-002.pdf" in names
    annexes = [n for n in names if n.startswith("annexes/")]
    assert any(n.endswith("facture_F121.pdf") for n in annexes)
    assert any(n.endswith("BL_sud.pdf") for n in annexes)
    assert any(n.endswith("reconnaissance_signee.pdf") for n in annexes)
    assert not any("F120" in n or "atlas" in n for n in names)          # nothing from KH-001

    text = "\n".join(p.extract_text() for p in PdfReader(BytesIO(z.read("dossier_KH-002.pdf"))).pages)
    sections = ["1. Parties", "2. Montant dû", "3. Factures", "4. Chronologie", "5. Messages envoyés et reçus",
                "6. Promesses et échéances non tenues", "7. Liste des annexes", "8. Projet de mise en demeure"]
    positions = [text.index(t) for t in sections]
    assert positions == sorted(positions)                               # fixed order
    for expected in ("Sud Matériaux", "002187634000071", "85 000,00 MAD", "23 jours", "F-121",
                     "Contrat manquant", "BROUILLON – à vérifier par un avocat", "Démonstration – dates simulées",
                     "NON PAYÉE – 6 jours de retard", "[KH-002] Rappel – échéance du 22/12/2026",
                     "notre gérant est en déplacement"):
        assert expected in text, expected
    assert "Atlas" not in text and "F-120" not in text


# ---------------------------------------------------------------- daily check details

def agreed_kh002(session, web):
    web.post("/cases/KH-002/send-first")
    web.post("/cases/KH-002/simulate-reply", data={"body": KH002_REPLY})
    web.post("/cases/KH-002/simulate-reply", data={"body": KH002_ACCEPT})
    web.post("/cases/KH-002/approve-plan")
    sign(session, web, "KH-002")


def test_daily_check_twice_sends_one_reminder(session, web, demo):
    agreed_kh002(session, web)
    clock.set_simulated_date(session, date(2026, 12, 23))
    assert len(daily_check(session)) == 1
    assert daily_check(session) == []
    assert installments(session, "KH-002")[0].reminded_at == date(2026, 12, 23)


def test_paid_instalment_is_not_reminded_nor_broken(session, web, demo):
    agreed_kh002(session, web)
    first = installments(session, "KH-002")[0]
    clock.set_simulated_date(session, date(2026, 12, 22))
    web.post(f"/cases/KH-002/installments/{first.id}/paid")
    clock.set_simulated_date(session, date(2026, 12, 30))
    assert daily_check(session) == []
    assert state(session, "KH-002") == S.AGREED
    inv = session.exec(select(Invoice).where(Invoice.case_id == "KH-002")).one()
    assert inv.paid_cents == 25_500 * 100


def test_instalment_of_other_case_refused(session, web, demo):
    agreed_kh002(session, web)
    other = installments(session, "KH-002")[0]
    web.post("/cases/KH-001/send-first")
    web.post("/cases/KH-001/simulate-reply", data={"body": KH001_REPLY})
    web.post("/cases/KH-001/approve-plan")
    sign(session, web, "KH-001")
    r = web.post(f"/cases/KH-001/installments/{other.id}/paid")
    assert "introuvable" in r.text
    assert installments(session, "KH-002")[0].paid_at is None


def test_legal_file_only_when_broken(session, web, demo):
    with pytest.raises(IllegalTransition):
        prepare_legal_file(session, "KH-001")
    assert web.get("/cases/KH-001/legal-file").status_code == 200   # redirected back with a message
    assert not zip_path("KH-001").exists()


def test_lawyer_file_with_item_of_other_case_is_refused(session, web, demo):
    agreed_kh002(session, web)
    clock.set_simulated_date(session, date(2026, 12, 28))
    daily_check(session)
    assert state(session, "KH-002") == S.BROKEN
    # corrupted link: the plan of KH-002 points to the contract of KH-001
    contract = session.exec(select(Document).where(Document.type == DocType.CONTRACT)).one()
    assert contract.case_id == "KH-001"
    agr = session.exec(select(Agreement).where(Agreement.case_id == "KH-002")).one()
    agr.signed_document_id = contract.id
    session.add(agr)
    session.commit()
    with pytest.raises(IsolationError, match="contrat_atlas.docx.*KH-001"):
        prepare_legal_file(session, "KH-002")
    assert state(session, "KH-002") == S.BROKEN
    assert not zip_path("KH-002").exists()
    r = web.post("/cases/KH-002/legal-file")
    assert "Document refusé" in r.text


def test_send_to_lawyer_needs_email_and_confirmation(session, web, demo, capsys):
    agreed_kh002(session, web)
    simulate_date(web, "2026-12-28")
    web.post("/cases/KH-002/legal-file")
    page = web.get("/cases/KH-002").text
    assert "Ajouter l'avocat" in page and "Envoyer à l'avocat" not in page

    web.post("/cases/KH-002/lawyer-email", data={"lawyer_email": "maitre@cabinet.example"})
    page = web.get("/cases/KH-002").text
    assert "Envoyer à l'avocat" in page and "maitre@cabinet.example" in page

    r = web.post("/cases/KH-002/send-lawyer", data={})                 # no confirmation
    assert "Cochez la confirmation" in r.text
    assert not session.exec(select(Message).where(Message.recipient == "maitre@cabinet.example")).all()

    r = web.post("/cases/KH-002/send-lawyer", data={"confirm": "yes"})
    assert "Dossier envoyé à l&#39;avocat" in r.text
    sent = session.exec(select(Message).where(Message.recipient == "maitre@cabinet.example")).one()
    assert sent.case_id == "KH-002" and "[KH-002]" in sent.subject
    assert "[pièce jointe : dossier_KH-002.zip]" in capsys.readouterr().out


def test_send_to_lawyer_respects_allowlist_in_gmail_mode(session, web, demo, monkeypatch):
    agreed_kh002(session, web)
    simulate_date(web, "2026-12-28")
    web.post("/cases/KH-002/legal-file")
    web.post("/cases/KH-002/lawyer-email", data={"lawyer_email": "maitre@cabinet.example"})
    monkeypatch.setattr(settings, "email_mode", "gmail")
    monkeypatch.setattr(settings, "gmail_address", "relances@albaraka.example")
    monkeypatch.setattr(settings, "gmail_app_password", "x")
    monkeypatch.setattr(settings, "email_allowlist", ["finance@sudmateriaux.example"])
    r = web.post("/cases/KH-002/send-lawyer", data={"confirm": "yes"})
    assert "EMAIL_ALLOWLIST" in r.text


def test_old_database_gets_new_column(tmp_path):
    import sqlite3

    from app.db import init_db, make_engine

    db = tmp_path / "old.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE installment (id INTEGER PRIMARY KEY, case_id VARCHAR, agreement_id INTEGER, "
                "due_date DATE, amount_cents INTEGER, paid_at DATE)")
    con.commit()
    con.close()
    init_db(make_engine(f"sqlite:///{db.as_posix()}"))
    con = sqlite3.connect(db)
    cols = [row[1] for row in con.execute("PRAGMA table_info(installment)")]
    con.close()
    assert "reminded_at" in cols
