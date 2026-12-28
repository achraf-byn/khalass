from datetime import date
from pathlib import Path

import pandas as pd
import pytest
from fastapi.testclient import TestClient
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas
from sqlmodel import select

from app import config, ingest
from app.db import get_session
from app.ingest import DOC_REFUSED, ReviewError, confirm_document, ingest_file, import_clients
from app.main import app
from app.models import Case, CaseState, DocStatus, DocType, Document, Invoice
from app.workflow import transition
from scripts.make_demo_files import make_demo_files

DEMO_DOCS = ["facture_F120.pdf", "contrat_atlas.docx", "facture_F121.pdf", "BL_sud.pdf", "cv_ahmed.pdf"]


@pytest.fixture
def demo(tmp_path, monkeypatch, session):
    monkeypatch.setattr(config, "UPLOAD_DIR", tmp_path / "uploads")
    d = tmp_path / "demo"
    make_demo_files(d)
    import_clients(session, d / "clients.csv")
    return d


def _pdf(path: Path, lines: list[str], draw_only=False) -> Path:
    c = canvas.Canvas(str(path), pagesize=A4)
    if draw_only:
        c.rect(100, 100, 200, 200, fill=1)  # an "image", no text
    for i, line in enumerate(lines):
        c.drawString(50, 800 - 20 * i, line)
    c.save()
    return path


def test_demo_documents_4_accepted_cv_quarantined(session, demo):
    outcomes = {f: ingest_file(session, demo / f, f) for f in DEMO_DOCS}
    expected_case = {"facture_F120.pdf": "KH-001", "contrat_atlas.docx": "KH-001",
                     "facture_F121.pdf": "KH-002", "BL_sud.pdf": "KH-002"}
    for name, case_id in expected_case.items():
        o = outcomes[name]
        assert o.ok, (name, o.message)
        assert o.documents[0].case_id == case_id
        assert o.documents[0].status == DocStatus.ACCEPTED and not o.documents[0].reviewed
    cv = outcomes["cv_ahmed.pdf"]
    assert not cv.ok and cv.documents[0].status == DocStatus.QUARANTINED
    assert cv.documents[0].type == DocType.OTHER and "other" in cv.documents[0].reason

    f120 = ingest.extracted_of(outcomes["facture_F120.pdf"].documents[0])
    assert (f120["number"], f120["amount_cents"], f120["due_date"]) == ("F-120", 6_000_000, "2026-12-10")
    f121 = ingest.extracted_of(outcomes["facture_F121.pdf"].documents[0])
    assert (f121["number"], f121["amount_cents"], f121["due_date"]) == ("F-121", 8_500_000, "2026-12-05")
    # nothing is used before the employee's review
    assert session.exec(select(Invoice)).all() == []


def test_review_creates_invoice_and_paid_case_reopens(session, demo):
    doc = ingest_file(session, demo / "facture_F120.pdf", "facture_F120.pdf").documents[0]
    case = session.get(Case, "KH-001")
    transition(session, case, CaseState.PAID)
    confirm_document(session, doc.id, {"case_id": "KH-001", "number": "F-120", "amount": "60 000,00",
                                       "issue_date": "2026-11-10", "due_date": "2026-12-10"})
    inv = session.exec(select(Invoice)).one()
    assert (inv.case_id, inv.amount_cents, inv.due_date) == ("KH-001", 6_000_000, date(2026, 12, 10))
    assert session.get(Case, "KH-001").state == CaseState.PENDING
    with pytest.raises(ReviewError):
        confirm_document(session, doc.id, {})


def test_review_rejects_invalid_and_duplicate_invoice(session, demo):
    doc = ingest_file(session, demo / "facture_F120.pdf", "facture_F120.pdf").documents[0]
    with pytest.raises(ReviewError):
        confirm_document(session, doc.id, {"case_id": "KH-001", "number": "F-120", "amount": "0", "due_date": "2026-12-10"})
    session.add(Invoice(case_id="KH-001", number="F-120", amount_cents=1, due_date=date(2026, 12, 1)))
    session.commit()
    with pytest.raises(ReviewError, match="existe déjà"):
        confirm_document(session, doc.id, {"case_id": "KH-001", "number": "F-120", "amount": "60000", "due_date": "2026-12-10"})


def test_duplicate_file_refused(session, demo):
    assert ingest_file(session, demo / "facture_F120.pdf", "facture_F120.pdf").ok
    again = ingest_file(session, demo / "facture_F120.pdf", "copie.pdf")
    assert not again.ok and "doublon" in again.message and not again.documents


def test_doc_format_refused(session, demo, tmp_path):
    p = tmp_path / "vieux.doc"
    p.write_bytes(b"old word file")
    o = ingest_file(session, p, "vieux.doc")
    assert not o.ok and o.message == DOC_REFUSED
    assert session.exec(select(Document)).all() == []


def test_scanned_pdf_quarantined(session, demo, tmp_path):
    p = _pdf(tmp_path / "scan.pdf", [], draw_only=True)
    o = ingest_file(session, p, "scan.pdf")
    assert o.documents[0].status == DocStatus.QUARANTINED
    assert o.documents[0].reason == "PDF scanné, texte illisible"


def test_company_ice_and_email_never_match(session, demo, tmp_path):
    p = _pdf(tmp_path / "f.pdf", ["FACTURE N° F-999", "Fournisseur ICE : 001122334000055",
                                  "facturation@albaraka.example", "TOTAL TTC : 1 000,00 MAD",
                                  "Date d'échéance : 01/01/2027"])
    o = ingest_file(session, p, "f.pdf")
    assert o.documents[0].status == DocStatus.QUARANTINED and "Client inconnu" in o.documents[0].reason


def test_invoice_missing_fields_quarantined(session, demo, tmp_path):
    p = _pdf(tmp_path / "f.pdf", ["FACTURE", "Client : Atlas BTP", "ICE : 001525478000032"])
    o = ingest_file(session, p, "f.pdf")
    doc = o.documents[0]
    assert doc.status == DocStatus.QUARANTINED
    assert "numéro" in doc.reason and "montant" in doc.reason and "échéance" in doc.reason


def test_match_by_email_then_name_needs_confirmation(session, demo, tmp_path):
    by_email = _pdf(tmp_path / "a.pdf", ["CONTRAT N° C-1", "contact : finance@sudmateriaux.example"])
    assert ingest_file(session, by_email, "a.pdf").documents[0].case_id == "KH-002"
    by_name = _pdf(tmp_path / "b.pdf", ["BON DE LIVRAISON N° BL-9", "Client : Atlas BTP"])
    doc = ingest_file(session, by_name, "b.pdf").documents[0]
    data = ingest.extracted_of(doc)
    assert doc.case_id == "KH-001" and data["match"] == "name" and data["warnings"]


def test_csv_invoices_rows_matched_separately(session, demo, tmp_path):
    p = tmp_path / "factures.csv"
    p.write_text("invoice_number,client_ice,amount,issue_date,due_date\n"
                 "F-200,001525478000032,1000.50,2026-11-01,2026-12-01\n"
                 "F-201,002187634000071,2500,2026-11-02,2026-12-02\n", encoding="utf-8")
    o = ingest_file(session, p, "factures.csv")
    assert o.ok and sorted(d.case_id for d in o.documents) == ["KH-001", "KH-002"]
    for d in o.documents:
        confirm_document(session, d.id, {"case_id": d.case_id})
    invoices = {i.number: i for i in session.exec(select(Invoice)).all()}
    assert (invoices["F-200"].case_id, invoices["F-200"].amount_cents) == ("KH-001", 100_050)
    assert (invoices["F-201"].case_id, invoices["F-201"].amount_cents) == ("KH-002", 250_000)


def test_excel_numeric_ice_padded_and_unknown_row_quarantines_file(session, demo, tmp_path):
    ok = tmp_path / "ok.xlsx"
    pd.DataFrame([{"invoice_number": "F-300", "client_ice": 1525478000032, "amount": 500,
                   "issue_date": "2026-11-01", "due_date": "2026-12-01"}]).to_excel(ok, index=False)
    o = ingest_file(session, ok, "ok.xlsx")
    assert o.ok and o.documents[0].case_id == "KH-001"
    assert "zéros" in ingest.extracted_of(o.documents[0])["rows"][0]["warnings"][0]

    bad = tmp_path / "bad.csv"
    bad.write_text("invoice_number,client_ice,amount,issue_date,due_date\n"
                   "F-400,001525478000032,100,2026-11-01,2026-12-01\n"
                   "F-401,009999999999999,100,2026-11-01,2026-12-01\n", encoding="utf-8")
    o = ingest_file(session, bad, "bad.csv")
    assert not o.ok and o.documents[0].status == DocStatus.QUARANTINED
    assert "Client inconnu" in o.documents[0].reason


def test_reclassify_and_delete(session, demo):
    cv = ingest_file(session, demo / "cv_ahmed.pdf", "cv_ahmed.pdf").documents[0]
    ingest.reclassify_document(session, cv.id, "contract", "KH-001")
    assert cv.status == DocStatus.ACCEPTED and cv.case_id == "KH-001"
    path = Path(cv.path)
    ingest.delete_document(session, cv.id)
    assert session.get(Document, cv.id) is None and not path.exists()


# ------------------------------------------------------------------ Importer page

@pytest.fixture
def web(session):
    def override():
        yield session
    app.dependency_overrides[get_session] = override
    yield TestClient(app)
    app.dependency_overrides.clear()


def test_importer_page_full_flow(web, session, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "UPLOAD_DIR", tmp_path / "uploads")
    d = tmp_path / "demo"
    make_demo_files(d)
    assert web.get("/import").status_code == 200

    r = web.post("/import/clients", files={"file": ("clients.csv", (d / "clients.csv").read_bytes(), "text/csv")})
    assert r.status_code == 200 and "KH-001, KH-002" in r.text

    files = [("files", (f, (d / f).read_bytes())) for f in DEMO_DOCS]
    r = web.post("/import/documents", files=files)
    assert r.text.count('class="flash ok"') == 4 and r.text.count('class="flash warn"') == 1
    assert "cv_ahmed.pdf" in r.text and "Fichiers à vérifier" in r.text

    doc = session.exec(select(Document).where(Document.filename == "facture_F120.pdf")).one()
    r = web.post(f"/documents/{doc.id}/confirm", data={"case_id": "KH-001", "number": "F-120",
                 "amount": "60000.00", "issue_date": "2026-11-10", "due_date": "2026-12-10"})
    assert "confirmé pour KH-001" in r.text
    assert session.exec(select(Invoice)).one().amount_cents == 6_000_000

    r = web.post("/import/documents", files=[("files", ("vieux.doc", b"x"))])
    assert "Convertissez le fichier en .docx" in r.text
