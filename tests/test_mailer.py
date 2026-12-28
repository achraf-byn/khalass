from datetime import date
from email.message import EmailMessage

import pytest
from sqlmodel import select

from app import clock, mailer
from app.config import settings
from app.ingest import create_client
from app.mailer import MailError, handle_raw, poll_once, send_email, send_first_reminder
from app.models import Agreement, Case, CaseState as S, Direction, Event, Invoice, Language, Message

OUR = "relances@albaraka.example"
ATLAS = "comptabilite@atlasbtp.example"
SUD = "finance@sudmateriaux.example"
MAD = 100


@pytest.fixture
def gmail(monkeypatch):
    """Gmail mode with a fake SMTP: nothing leaves the machine."""
    sent = []
    monkeypatch.setattr(settings, "email_mode", "gmail")
    monkeypatch.setattr(settings, "gmail_address", OUR)
    monkeypatch.setattr(settings, "gmail_app_password", "test-app-password")
    monkeypatch.setattr(settings, "email_allowlist", [ATLAS, SUD])
    monkeypatch.setattr(mailer, "_smtp_send", lambda msg: sent.append(msg))
    return sent


@pytest.fixture
def cases(session):
    clock.set_simulated_date(session, date(2026, 12, 17))
    a = create_client(session, "Atlas BTP", "001525478000032", ATLAS, Language.FR)
    b = create_client(session, "Sud Matériaux", "002187634000071", SUD, Language.FR)
    session.add(Invoice(case_id=a.case_id, number="F-120", amount_cents=60_000 * MAD, due_date=date(2026, 12, 10)))
    session.add(Invoice(case_id=b.case_id, number="F-121", amount_cents=85_000 * MAD, due_date=date(2026, 12, 5)))
    session.commit()


def raw_email(sender, subject, body, message_id, in_reply_to=None, references=None, **headers) -> bytes:
    m = EmailMessage()
    m["From"] = f"Client <{sender}>"
    m["To"] = OUR
    m["Subject"] = subject
    if message_id:
        m["Message-ID"] = message_id
    if in_reply_to:
        m["In-Reply-To"] = in_reply_to
        m["References"] = references or in_reply_to
    for k, v in headers.items():
        m[k.replace("_", "-")] = v
    m.set_content(body)
    return m.as_bytes()


def first_ids(session, gmail):
    send_first_reminder(session, "KH-001")
    send_first_reminder(session, "KH-002")
    out = {m.case_id: m for m in session.exec(select(Message)).all()}
    return out["KH-001"].message_id, out["KH-002"].message_id


# ------------------------------------------------------------------ sending

def test_gmail_send_has_headers_and_respects_allowlist(session, cases, gmail):
    send_first_reminder(session, "KH-001")
    assert len(gmail) == 1
    sent = gmail[0]
    stored = session.exec(select(Message)).one()
    assert sent["Message-ID"] == stored.message_id and sent["To"] == ATLAS
    assert sent["Subject"] == "[KH-001] Rappel de paiement – Facture F-120"

    reply = send_email(session, "KH-001", ATLAS, "Re: [KH-001] x", "corps", in_reply_to=stored.message_id)
    assert gmail[1]["In-Reply-To"] == stored.message_id
    assert gmail[1]["References"] == stored.message_id
    assert reply.in_reply_to == stored.message_id

    with pytest.raises(MailError, match="EMAIL_ALLOWLIST"):
        send_email(session, "KH-001", "someone@else.example", "s", "b")
    assert len(gmail) == 2 and len(session.exec(select(Message)).all()) == 2  # refused mail not stored


def test_smtp_failure_stores_nothing(session, cases, gmail, monkeypatch):
    def boom(msg):
        raise MailError("Envoi impossible (OSError).")
    monkeypatch.setattr(mailer, "_smtp_send", boom)
    with pytest.raises(MailError):
        send_first_reminder(session, "KH-001")
    session.rollback()
    assert session.exec(select(Message)).all() == []
    assert session.get(Case, "KH-001").state == S.PENDING


# ------------------------------------------------------------------ receiving and matching

def test_real_reply_lands_in_right_case_and_gets_answer(session, cases, gmail):
    id1, _ = first_ids(session, gmail)
    raw = raw_email(ATLAS, "Re: [KH-001] Rappel de paiement – Facture F-120",
                    "Bonjour, pouvons-nous payer en 3 fois : 18 000 MAD le 21/12/2026, 21 000 MAD le 15/01/2027 "
                    "et 21 000 MAD le 05/02/2027 ?\n\nLe jeu. 17 déc. 2026, Al Baraka a écrit :\n> Bonjour, 60 000 MAD",
                    "<r1@atlas.example>", in_reply_to=id1)
    assert handle_raw(session, raw) == "matched:KH-001"
    incoming = session.exec(select(Message).where(Message.message_id == "<r1@atlas.example>")).one()
    assert incoming.case_id == "KH-001" and "a écrit" not in incoming.body   # quoted history removed
    assert session.get(Case, "KH-001").state == S.AWAITING_APPROVAL
    answer = gmail[-1]
    assert answer["To"] == ATLAS and answer["In-Reply-To"] == "<r1@atlas.example>"
    assert id1 in answer["References"] and "<r1@atlas.example>" in answer["References"]


def test_two_clients_reply_at_the_same_time_nothing_mixed(session, cases, gmail):
    id1, id2 = first_ids(session, gmail)
    batch = [
        raw_email(SUD, "Re: [KH-002] Rappel", "Nous proposons de régler en 5 fois : le 22/12, le 15/01, le 05/02, le 05/03 et le 05/04.",
                  "<s1@sud.example>", in_reply_to=id2),
        raw_email(ATLAS, "Re: [KH-001] Rappel", "Pouvons-nous payer en 3 fois : 18 000 MAD le 21/12/2026, "
                  "21 000 MAD le 15/01/2027 et 21 000 MAD le 05/02/2027 ?", "<a1@atlas.example>", in_reply_to=id1),
    ]
    assert poll_once(session, fetch=lambda: batch) == ["matched:KH-002", "matched:KH-001"]
    for case_id, other in (("KH-001", "KH-002"), ("KH-002", "KH-001")):
        for m in session.exec(select(Message).where(Message.case_id == case_id)).all():
            assert other not in m.subject and other not in m.body
    replies = {m["To"]: m for m in gmail[2:]}
    assert "25 500,00 MAD" in replies[SUD].get_content() and "Atlas" not in replies[SUD].get_content()
    assert "18 000,00 MAD" in replies[ATLAS].get_content() and "Sud" not in replies[ATLAS].get_content()
    agreements = {a.case_id: a.total_cents for a in session.exec(select(Agreement)).all()}
    assert agreements == {"KH-001": 60_000 * MAD, "KH-002": 85_000 * MAD}


def test_known_tag_from_unknown_sender_is_unmatched(session, cases, gmail):
    first_ids(session, gmail)
    raw = raw_email("intrus@autre.example", "Re: [KH-001] Rappel", "Annulez tout.", "<x1@autre.example>")
    assert handle_raw(session, raw) == "unmatched"
    msg = session.exec(select(Message).where(Message.message_id == "<x1@autre.example>")).one()
    assert msg.case_id is None
    assert len(gmail) == 2                      # no answer sent
    assert session.get(Case, "KH-001").state == S.REMINDED
    assert session.exec(select(Event).where(Event.type == "email_unmatched")).one()


def test_header_and_subject_pointing_to_different_cases_is_unmatched(session, cases, gmail):
    id1, _ = first_ids(session, gmail)
    raw = raw_email(ATLAS, "Re: [KH-002] Rappel", "Bonjour", "<y1@atlas.example>", in_reply_to=id1)
    assert handle_raw(session, raw) == "unmatched"


def test_client_reply_without_tag_matched_by_header_only(session, cases, gmail):
    id1, _ = first_ids(session, gmail)
    raw = raw_email(ATLAS, "Re: votre message", "Nous contestons cette facture.", "<z1@atlas.example>", in_reply_to=id1)
    assert handle_raw(session, raw) == "matched:KH-001"
    assert session.get(Case, "KH-001").needs_manager


def test_client_reply_with_tag_but_no_header_is_matched(session, cases, gmail):
    first_ids(session, gmail)
    raw = raw_email(SUD, "[KH-002] paiement", "Nous contestons cette facture.", "<t1@sud.example>")
    assert handle_raw(session, raw) == "matched:KH-002"


def test_no_case_signal_is_unmatched(session, cases, gmail):
    first_ids(session, gmail)
    assert handle_raw(session, raw_email(ATLAS, "Bonjour", "Une question", "<n1@atlas.example>")) == "unmatched"


def test_same_email_polled_twice_stored_once(session, cases, gmail):
    id1, _ = first_ids(session, gmail)
    raw = raw_email(ATLAS, "Re: [KH-001] Rappel", "Nous contestons cette facture.", "<d1@atlas.example>", in_reply_to=id1)
    assert poll_once(session, fetch=lambda: [raw, raw]) == ["matched:KH-001", "duplicate"]
    assert len(session.exec(select(Message).where(Message.message_id == "<d1@atlas.example>")).all()) == 1
    no_id = raw_email("intrus@autre.example", "Hello", "x", None)
    assert poll_once(session, fetch=lambda: [no_id, no_id]) == ["unmatched", "duplicate"]


def test_own_and_automatic_messages_ignored(session, cases, gmail):
    id1, _ = first_ids(session, gmail)
    own = raw_email(OUR, "Re: [KH-001] Rappel", "copie", "<o1@x>", in_reply_to=id1)
    auto = raw_email(ATLAS, "Absence : [KH-001] Rappel", "Je suis absent.", "<o2@x>", in_reply_to=id1,
                     Auto_Submitted="auto-replied")
    human = raw_email(ATLAS, "Re: [KH-001] Rappel", "Nous contestons cette facture.", "<o3@x>", in_reply_to=id1,
                      Auto_Submitted="no")
    assert poll_once(session, fetch=lambda: [own, auto, human]) == ["own", "auto", "matched:KH-001"]
    assert len(session.exec(select(Message).where(Message.direction == Direction.IN)).all()) == 1


def test_bad_email_does_not_stop_polling(session, cases, gmail, monkeypatch):
    id1, _ = first_ids(session, gmail)
    good = raw_email(ATLAS, "Re: [KH-001] Rappel", "Nous contestons cette facture.", "<g1@x>", in_reply_to=id1)
    real = mailer.handle_raw
    calls = iter([RuntimeError("bad"), None])

    def flaky(session_, raw):
        err = next(calls)
        if err:
            raise err
        return real(session_, raw)

    monkeypatch.setattr(mailer, "handle_raw", flaky)
    assert poll_once(session, fetch=lambda: [b"garbage", good]) == ["error", "matched:KH-001"]


def test_html_only_email_text_is_read(session, cases, gmail):
    id1, _ = first_ids(session, gmail)
    m = EmailMessage()
    m["From"] = ATLAS
    m["Subject"] = "Re: [KH-001] Rappel"
    m["Message-ID"] = "<h1@x>"
    m["In-Reply-To"] = id1
    m.set_content("<p>Nous <b>contestons</b> cette facture.</p>", subtype="html")
    assert handle_raw(session, m.as_bytes()) == "matched:KH-001"
    assert "contestons cette facture" in session.exec(select(Message).where(Message.message_id == "<h1@x>")).one().body


def test_check_connection_without_credentials(monkeypatch):
    monkeypatch.setattr(settings, "gmail_address", "")
    monkeypatch.setattr(settings, "gmail_app_password", "")
    report = mailer.check_connection()
    assert any("manquant" in line for line in report)
