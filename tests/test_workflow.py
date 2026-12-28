import pytest
from sqlmodel import select

from app.ingest import create_client
from app.models import Case, CaseState as S, Event, Language
from app.workflow import IllegalTransition, flag_manager, transition


@pytest.fixture
def case(session):
    client = create_client(session, "Atlas BTP", "001525478000032", "a@x.example", Language.FR)
    session.commit()
    return session.get(Case, client.case_id)


def states_events(session, case_id):
    return session.exec(
        select(Event).where(Event.case_id == case_id, Event.type == "state_change")
    ).all()


def test_kept_promise_path(session, case):
    for new in [S.REMINDED, S.NEGOTIATING, S.AWAITING_APPROVAL, S.AWAITING_SIGNATURE, S.AGREED, S.PAID]:
        transition(session, case, new)
    assert case.state == S.PAID
    assert len(states_events(session, case.case_id)) == 6


def test_broken_promise_path(session, case):
    for new in [S.REMINDED, S.NEGOTIATING, S.AWAITING_APPROVAL, S.AWAITING_SIGNATURE,
                S.AGREED, S.BROKEN, S.LEGAL_READY]:
        transition(session, case, new)
    assert case.state == S.LEGAL_READY


@pytest.mark.parametrize("path,illegal", [
    ([], S.AGREED),                                  # skip everything
    ([], S.NEGOTIATING),                             # reply before first email
    ([], S.BROKEN),
    ([S.REMINDED], S.AWAITING_SIGNATURE),            # no manager approval
    ([S.REMINDED, S.NEGOTIATING], S.AGREED),
    ([S.REMINDED, S.NEGOTIATING, S.AWAITING_APPROVAL, S.AWAITING_SIGNATURE], S.BROKEN),
    ([S.REMINDED, S.NEGOTIATING, S.AWAITING_APPROVAL], S.LEGAL_READY),
    ([S.REMINDED, S.NEGOTIATING, S.AWAITING_APPROVAL, S.AWAITING_SIGNATURE, S.AGREED, S.PAID], S.BROKEN),
    ([S.REMINDED], S.REMINDED),
])
def test_illegal_transitions_rejected(session, case, path, illegal):
    for new in path:
        transition(session, case, new)
    before = case.state
    n_events = len(states_events(session, case.case_id))
    with pytest.raises(IllegalTransition):
        transition(session, case, illegal)
    session.refresh(case)
    assert case.state == before
    assert len(states_events(session, case.case_id)) == n_events


def test_manager_rejects_plan(session, case):
    for new in [S.REMINDED, S.NEGOTIATING, S.AWAITING_APPROVAL, S.NEGOTIATING]:
        transition(session, case, new)
    assert case.state == S.NEGOTIATING


def test_manager_breaks_after_refusal(session, case):
    transition(session, case, S.REMINDED)
    transition(session, case, S.BROKEN, "Refus du client")
    assert case.state == S.BROKEN


def test_full_payment_closes_any_open_case(session, case):
    transition(session, case, S.REMINDED)
    transition(session, case, S.PAID, "Paiement complet confirmé")
    assert case.state == S.PAID


def test_new_invoice_reopens_paid_case(session, case):
    transition(session, case, S.PAID)
    transition(session, case, S.PENDING, "Nouvelle facture")
    assert case.state == S.PENDING


def test_flag_manager_keeps_state(session, case):
    transition(session, case, S.REMINDED)
    transition(session, case, S.NEGOTIATING)
    flag_manager(session, case, "Le client conteste la facture.")
    assert case.needs_manager is True
    assert case.state == S.NEGOTIATING
    assert session.exec(select(Event).where(Event.type == "manager_alert")).one()
