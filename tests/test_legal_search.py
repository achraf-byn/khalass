"""Legal search (RAG retrieval) and configurable mail servers. All texts here are fictional placeholders."""

import smtplib

from sqlmodel import select

from app import legal, mailer
from app.config import settings
from app.models import Case, CaseState, LegalChunk

# Fictional sample, shaped like a code with articles. Not a real legal text.
SAMPLE = """TEXTE D'ESSAI SUR LES DÉLAIS

Article premier
Le présent texte d'essai s'applique aux relations entre commerçants.

Article 2
Le délai de paiement des factures entre commerçants ne peut dépasser soixante jours.

Article 3
Tout retard de paiement donne lieu à des pénalités de retard calculées sur le montant de la créance.

Article 4 bis
La reconnaissance de dette signée par le débiteur fixe l'échéancier des paiements.

Article 5
La mise en demeure précède l'injonction de payer devant le tribunal de commerce.
"""


def write_sample(folder, name="texte_essai.txt", text=SAMPLE):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_text(text, encoding="utf-8")


def test_split_by_article():
    parts = legal.split_articles(SAMPLE)
    assert [ref for ref, _ in parts] == ["Article premier", "Article 2", "Article 3", "Article 4 bis", "Article 5"]
    assert "soixante jours" in dict(parts)["Article 2"]


def test_text_without_articles_is_split_in_excerpts():
    parts = legal.split_articles("Premier paragraphe sur le paiement.\n\nSecond paragraphe sur la créance.")
    assert parts[0][0] == "Extrait 1"


def test_index_and_search(session, tmp_path):
    write_sample(tmp_path)
    report = legal.reindex(session, tmp_path)
    assert report.indexed == ["texte_essai.txt"]
    assert legal.sources(session) == [("texte_essai.txt", "Texte essai", 5)]

    hits = legal.search(session, "délai de paiement d'une facture")
    assert hits and hits[0].ref == "Article 2"
    assert legal.search(session, "pénalités pour retard")[0].ref == "Article 3"
    assert legal.search(session, "zzz inconnu") == []


def test_reindex_skips_unchanged_and_removes_deleted(session, tmp_path):
    write_sample(tmp_path)
    legal.reindex(session, tmp_path)
    again = legal.reindex(session, tmp_path)
    assert again.unchanged == ["texte_essai.txt"] and not again.indexed
    (tmp_path / "texte_essai.txt").unlink()
    gone = legal.reindex(session, tmp_path)
    assert gone.removed == ["texte_essai.txt"]
    assert session.exec(select(LegalChunk)).all() == []


def test_empty_file_is_reported_not_indexed(session, tmp_path):
    write_sample(tmp_path, "vide.txt", "  ")
    report = legal.reindex(session, tmp_path)
    assert report.skipped and "vide.txt" in report.skipped[0]


def test_case_query_follows_the_state(session, tmp_path):
    write_sample(tmp_path)
    legal.reindex(session, tmp_path)
    broken = Case(case_id="KH-001", state=CaseState.BROKEN)
    refs = [h.ref for h in legal.references_for_case(session, broken)]
    assert "Article 5" in refs                       # formal notice / payment order
    agreed = Case(case_id="KH-002", state=CaseState.AGREED)
    assert "Article 4 bis" in [h.ref for h in legal.references_for_case(session, agreed)]


def test_case_query_has_no_client_data():
    case = Case(case_id="KH-001", state=CaseState.BROKEN, manager_reason="Atlas BTP conteste la facture F-120")
    q = legal.case_query(case)
    assert "Atlas" not in q and "F-120" not in q and "KH-001" not in q


def test_legal_texts_never_reach_client_emails():
    """The agent that writes client emails must not import the legal search (no law cited to clients)."""
    import inspect
    from app import agent
    src = inspect.getsource(agent)
    assert "app.legal " not in src and "from app.legal import" not in src and "import legal" not in src


# ---------------------------------------------------------------- mail servers

class FakeSMTP:
    def __init__(self, host, port, timeout=None):
        self.host, self.port, self.tls = host, port, False

    def starttls(self):
        self.tls = True


def test_smtp_port_465_uses_ssl(monkeypatch):
    monkeypatch.setattr(smtplib, "SMTP_SSL", FakeSMTP)
    monkeypatch.setattr(settings, "smtp_host", "smtp.gmail.com")
    monkeypatch.setattr(settings, "smtp_port", 465)
    smtp = mailer._smtp()
    assert (smtp.host, smtp.port, smtp.tls) == ("smtp.gmail.com", 465, False)


def test_smtp_port_587_uses_starttls(monkeypatch):
    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(settings, "smtp_host", "smtp.office365.com")
    monkeypatch.setattr(settings, "smtp_port", 587)
    smtp = mailer._smtp()
    assert (smtp.host, smtp.port, smtp.tls) == ("smtp.office365.com", 587, True)


def test_settings_page_never_shows_the_password(monkeypatch, session):
    from fastapi.testclient import TestClient
    from app.db import get_session
    from app.main import app
    monkeypatch.setattr(settings, "gmail_app_password", "secret-test-value")
    app.dependency_overrides[get_session] = lambda: session
    try:
        page = TestClient(app).get("/settings").text
    finally:
        app.dependency_overrides.clear()
    assert "secret-test-value" not in page and "renseigné" in page and "Textes juridiques" in page
