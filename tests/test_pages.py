from datetime import date

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from app import clock
from app.db import get_session
from app.ingest import create_client
from app.main import app
from app.models import (
    Agreement, AgreementStatus, Case, CaseState as S, Direction, Invoice, Language, Message,
)
from app.policy import Limits, load_limits

TODAY = date(2026, 12, 17)
MAD = 100
KH001_REPLY = ("Bonjour, pouvons-nous payer en 3 fois : 18 000 MAD le 21/12/2026, "
               "21 000 MAD le 15/01/2027 et 21 000 MAD le 05/02/2027 ?")
KH002_REPLY = "Notre gérant est en voyage. Nous proposons de régler en 5 fois : le 22/12, le 15/01, le 05/02, le 05/03 et le 05/04."


@pytest.fixture
def web(session):
    def override():
        yield session
    app.dependency_overrides[get_session] = override
    yield TestClient(app)
    app.dependency_overrides.clear()


@pytest.fixture
def demo_cases(session):
    clock.set_simulated_date(session, TODAY)
    a = create_client(session, "Atlas BTP", "001525478000032", "comptabilite@atlasbtp.example", Language.FR)
    b = create_client(session, "Sud Matériaux", "002187634000071", "finance@sudmateriaux.example", Language.FR)
    session.add(Invoice(case_id=a.case_id, number="F-120", amount_cents=60_000 * MAD,
                        issue_date=date(2026, 11, 10), due_date=date(2026, 12, 10)))
    session.add(Invoice(case_id=b.case_id, number="F-121", amount_cents=85_000 * MAD,
                        issue_date=date(2026, 11, 5), due_date=date(2026, 12, 5)))
    session.commit()


def state(session, case_id):
    session.expire_all()
    return session.get(Case, case_id).state


def test_dashboard_cards_and_table(web, demo_cases):
    r = web.get("/dashboard")
    assert r.status_code == 200
    overdue_tile = r.text[r.text.index("Montant en retard"):r.text.index("Montant promis")]
    assert "145 000,00<small>MAD</small>" in overdue_tile  # 60 000 + 85 000
    assert "KH-001" in r.text and "Sud Matériaux" in r.text
    assert 'badge grey' in r.text and "Premier e-mail de rappel à approuver" in r.text
    assert "Messages non associés" in r.text
    assert web.get("/").url.path == "/dashboard"


def test_kh001_followed_in_console_mode(web, session, demo_cases):
    r = web.get("/cases/KH-001")
    assert "[KH-001] Rappel de paiement – Facture F-120" in r.text   # draft shown before approval
    assert session.exec(select(Message)).all() == []                  # nothing sent yet

    r = web.post("/cases/KH-001/send-first")
    assert "Premier e-mail approuvé et envoyé" in r.text
    assert state(session, "KH-001") == S.REMINDED
    first = session.exec(select(Message)).one()
    assert first.subject == "[KH-001] Rappel de paiement – Facture F-120"
    assert first.recipient == "comptabilite@atlasbtp.example" and first.direction == Direction.OUT

    r = web.post("/cases/KH-001/simulate-reply", data={"body": KH001_REPLY})
    assert "Réponse du client reçue" in r.text
    assert state(session, "KH-001") == S.AWAITING_APPROVAL
    msgs = session.exec(select(Message).where(Message.case_id == "KH-001").order_by(Message.id)).all()
    assert [m.direction for m in msgs] == [Direction.OUT, Direction.IN, Direction.OUT]
    assert msgs[1].in_reply_to == first.message_id and msgs[2].in_reply_to == msgs[1].message_id
    assert msgs[2].subject.startswith("Re: [KH-001]")
    assert "18 000,00 MAD" in r.text and "Valider le plan" in r.text

    r = web.post("/cases/KH-001/approve-plan")
    assert "Plan validé" in r.text
    assert session.exec(select(Agreement)).one().status == AgreementStatus.SENT   # step 7: PDF sent at once
    assert state(session, "KH-001") == S.AWAITING_SIGNATURE

    r = web.get("/dashboard")
    assert "60 000,00 MAD" in r.text                  # promised
    r = web.post("/cases/KH-001/paid")
    assert state(session, "KH-001") == S.PAID
    assert session.exec(select(Invoice).where(Invoice.case_id == "KH-001")).one().paid_cents == 60_000 * MAD
    assert "60 000,00 MAD" in web.get("/dashboard").text  # recovered


def test_kh002_counter_offer_and_reject(web, session, demo_cases):
    web.post("/cases/KH-002/send-first")
    r = web.post("/cases/KH-002/simulate-reply", data={"body": KH002_REPLY})
    assert state(session, "KH-002") == S.NEGOTIATING
    assert "25 500,00 MAD le 22/12/2026" in r.text
    web.post("/cases/KH-002/simulate-reply", data={"body": "D'accord, nous acceptons cet échéancier."})
    assert state(session, "KH-002") == S.AWAITING_APPROVAL
    r = web.post("/cases/KH-002/reject-plan")
    assert state(session, "KH-002") == S.NEGOTIATING and "repasse en négociation" in r.text
    assert session.exec(select(Agreement)).all() == []


def test_case_page_isolated(web, session, demo_cases):
    web.post("/cases/KH-001/send-first")
    web.post("/cases/KH-002/send-first")
    r = web.get("/cases/KH-001")
    content = r.text[r.text.index('<div class="page">'):]   # the case itself; the side nav lists every case on purpose
    assert "F-120" in content and "F-121" not in content and "Sud Matériaux" not in content


def test_dispute_stops_and_manager_resumes_or_breaks(web, session, demo_cases):
    web.post("/cases/KH-001/send-first")
    r = web.post("/cases/KH-001/simulate-reply", data={"body": "Nous contestons cette facture, marchandise non conforme."})
    assert "Réponses automatiques arrêtées" in r.text
    assert len(session.exec(select(Message).where(Message.case_id == "KH-001")).all()) == 2  # no auto answer
    assert "Le client conteste" in web.get("/dashboard").text
    web.post("/cases/KH-001/resume")
    session.expire_all()
    assert not session.get(Case, "KH-001").needs_manager
    web.post("/cases/KH-001/broken")
    assert state(session, "KH-001") == S.BROKEN


def test_illegal_action_shows_error_not_crash(web, session, demo_cases):
    r = web.post("/cases/KH-001/approve-plan")
    assert r.status_code == 200 and "Aucun plan en attente" in r.text
    r = web.post("/cases/KH-001/simulate-reply", data={"body": "Bonjour"})
    assert "Aucun e-mail envoyé" in r.text
    assert web.get("/cases/KH-999").url.path == "/dashboard"


def test_version_changes_when_case_changes(web, demo_cases):
    v1 = web.get("/cases/KH-001/version").json()["version"]
    web.post("/cases/KH-001/send-first")
    assert web.get("/cases/KH-001/version").json()["version"] != v1


def test_settings_limits_lawyer_and_date(web, session, demo_cases):
    assert "Limites de négociation" in web.get("/settings").text
    web.post("/settings/limits", data={"max_payments": "4", "min_first_pct": "25", "max_days": "90"})
    assert load_limits(session) == Limits(4, 25, 90)
    r = web.post("/settings/limits", data={"max_payments": "0", "min_first_pct": "25", "max_days": "90"})
    assert "Limites invalides" in r.text and load_limits(session) == Limits(4, 25, 90)

    r = web.post("/settings/lawyer", data={"lawyer_email": "maitre@cabinet.example"})
    assert 'value="maitre@cabinet.example"' in r.text

    r = web.post("/settings/date", data={"date": "2026-12-28"})
    assert clock.today() == date(2026, 12, 28) and "Démonstration – dates simulées" in r.text
    r = web.post("/settings/date/clear")
    assert not clock.is_simulated() and "dates simulées" not in r.text


def test_aging_chart_buckets(web, session, demo_cases):
    from app.views import aging
    clock.set_simulated_date(session, date(2026, 12, 17))   # F-120 is 7 days late, F-121 is 12 days late
    buckets = {label: cents for label, cents, _pct, _c in aging(session)}
    owed = sum(i.amount_cents - i.paid_cents for i in session.exec(select(Invoice)).all())
    assert sum(buckets.values()) == owed                    # every unpaid centime is in exactly one bucket
    assert buckets["1 – 30 j"] == 145_000_00
    assert "Balance âgée des impayés" in web.get("/dashboard").text
