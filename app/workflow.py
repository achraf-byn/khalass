"""Case state machine. Every state change goes through transition()."""


from sqlmodel import Session, select

from app import clock
from app.events import log_event
from app.models import Agreement, AgreementInvoice, AgreementStatus, Case, CaseState as S, Installment, Invoice

ALLOWED: dict[S, set[S]] = {
    S.PENDING: {S.REMINDED},
    S.REMINDED: {S.NEGOTIATING, S.BROKEN},          # BROKEN: manager, after a refusal
    S.NEGOTIATING: {S.AWAITING_APPROVAL, S.BROKEN},  # BROKEN: manager, after a refusal
    S.AWAITING_APPROVAL: {S.AWAITING_SIGNATURE, S.NEGOTIATING},  # NEGOTIATING: plan rejected
    S.AWAITING_SIGNATURE: {S.AGREED},
    S.AGREED: {S.PAID, S.BROKEN},
    S.BROKEN: {S.LEGAL_READY},
    S.LEGAL_READY: set(),
    S.PAID: {S.PENDING},                             # a new invoice arrives
}
# Full payment confirmed by the manager closes any open case.
for _state in S:
    if _state != S.PAID:
        ALLOWED[_state].add(S.PAID)

STATE_LABELS = {
    S.PENDING: "En attente",
    S.REMINDED: "Relancé",
    S.NEGOTIATING: "En négociation",
    S.AWAITING_APPROVAL: "Validation du responsable",
    S.AWAITING_SIGNATURE: "Signature attendue",
    S.AGREED: "Accord signé",
    S.PAID: "Payé",
    S.BROKEN: "Promesse non tenue",
    S.LEGAL_READY: "Dossier avocat prêt",
}


class IllegalTransition(ValueError):
    pass


def can_transition(current: S, new: S) -> bool:
    return new in ALLOWED[current]


def transition(session: Session, case: Case, new_state: S, reason: str = "") -> Case:
    """Move a case to new_state, or raise IllegalTransition. Logs an Event and commits."""
    old = S(case.state)
    new_state = S(new_state)
    if not can_transition(old, new_state):
        raise IllegalTransition(
            f"{case.case_id} : passage de « {STATE_LABELS[old]} » à "
            f"« {STATE_LABELS[new_state]} » interdit."
        )
    case.state = new_state
    session.add(case)
    text = f"{STATE_LABELS[old]} → {STATE_LABELS[new_state]}"
    log_event(session, case.case_id, "state_change", f"{text}. {reason}".strip() if reason else text)
    session.commit()
    session.refresh(case)
    return case


def flag_manager(session: Session, case: Case, reason: str) -> Case:
    """Stop automatic replies and alert the manager. Never changes state or payments."""
    case.needs_manager = True
    case.manager_reason = reason
    session.add(case)
    log_event(session, case.case_id, "manager_alert", reason)
    session.commit()
    session.refresh(case)
    return case


def clear_manager_flag(session: Session, case: Case, note: str = "") -> Case:
    case.needs_manager = False
    case.manager_reason = None
    session.add(case)
    log_event(session, case.case_id, "manager_resumed", note or "Le responsable a repris le dossier.")
    session.commit()
    session.refresh(case)
    return case


# ---------------------------------------------------------------- manager actions on a case

def current_agreement(session: Session, case_id: str) -> Agreement | None:
    """The latest agreement of this case that is not broken or completed."""
    return session.exec(
        select(Agreement).where(
            Agreement.case_id == case_id,
            Agreement.status.in_([AgreementStatus.PROPOSED, AgreementStatus.APPROVED,
                                  AgreementStatus.SENT, AgreementStatus.SIGNED]),
        ).order_by(Agreement.id.desc())
    ).first()


def installments_of(session: Session, case_id: str, agreement_id: int) -> list[Installment]:
    return list(session.exec(
        select(Installment).where(Installment.case_id == case_id, Installment.agreement_id == agreement_id)
        .order_by(Installment.due_date)
    ).all())


def approve_plan(session: Session, case: Case) -> Agreement:
    """Manager approves the proposed plan. The acknowledgment of debt follows (step 7)."""
    if case.state != S.AWAITING_APPROVAL:
        raise IllegalTransition("Aucun plan en attente de validation.")
    agr = current_agreement(session, case.case_id)
    if agr is None or agr.status != AgreementStatus.PROPOSED:
        raise IllegalTransition("Aucun plan proposé dans ce dossier.")
    agr.status = AgreementStatus.APPROVED
    session.add(agr)
    log_event(session, case.case_id, "plan_approved", "Échéancier validé par le responsable.")
    session.commit()
    return agr


def reject_plan(session: Session, case: Case, note: str = "") -> Case:
    """Manager rejects the plan: back to negotiation, the proposed plan is removed."""
    agr = current_agreement(session, case.case_id)
    if case.state != S.AWAITING_APPROVAL or agr is None or agr.status != AgreementStatus.PROPOSED:
        raise IllegalTransition("Aucun plan à refuser.")
    for row in installments_of(session, case.case_id, agr.id):
        session.delete(row)
    for row in session.exec(select(AgreementInvoice).where(AgreementInvoice.agreement_id == agr.id)).all():
        session.delete(row)
    session.flush()
    session.delete(agr)
    session.commit()
    return transition(session, case, S.NEGOTIATING, f"Plan refusé par le responsable. {note}".strip())


def confirm_full_payment(session: Session, case: Case) -> Case:
    """Manager confirms that everything owed was received: invoices paid, case PAID."""
    if case.state == S.PAID:
        raise IllegalTransition("Ce dossier est déjà payé.")
    invoices = session.exec(select(Invoice).where(Invoice.case_id == case.case_id)).all()
    for inv in invoices:
        inv.paid_cents = inv.amount_cents
        session.add(inv)
    agr = current_agreement(session, case.case_id)
    if agr is not None:
        for inst in installments_of(session, case.case_id, agr.id):
            if inst.paid_at is None:
                inst.paid_at = clock.today()
                session.add(inst)
        agr.status = AgreementStatus.COMPLETED
        session.add(agr)
    case.needs_manager = False
    case.manager_reason = None
    session.add(case)
    log_event(session, case.case_id, "payment_confirmed", "Paiement complet confirmé par le responsable.")
    session.commit()
    return transition(session, case, S.PAID, "Paiement complet.")


def mark_broken(session: Session, case: Case, reason: str = "Refus du client") -> Case:
    """Manager decision after a refusal (REMINDED / NEGOTIATING), or a broken promise (AGREED)."""
    agr = current_agreement(session, case.case_id)
    if agr is not None and agr.status != AgreementStatus.PROPOSED:
        agr.status = AgreementStatus.BROKEN
        session.add(agr)
    return transition(session, case, S.BROKEN, reason)


def confirm_signature(session: Session, case: Case, doc_id: int) -> Case:
    """The employee opened the returned PDF and confirms it is signed: link it, case AGREED."""
    from app.models import DocType, Document

    if case.state != S.AWAITING_SIGNATURE:
        raise IllegalTransition("Ce dossier n'attend pas de signature.")
    doc = session.get(Document, doc_id)
    if doc is None or doc.case_id != case.case_id or doc.type != DocType.SIGNED_ACK:
        raise IllegalTransition("Document signé introuvable dans ce dossier.")
    agr = current_agreement(session, case.case_id)
    if agr is None or agr.status != AgreementStatus.SENT:
        raise IllegalTransition("Aucune reconnaissance de dette envoyée dans ce dossier.")
    agr.status = AgreementStatus.SIGNED
    agr.signed_document_id = doc.id
    doc.reviewed = True
    session.add(agr)
    session.add(doc)
    log_event(session, case.case_id, "signature_confirmed", f"Signature confirmée par l'employé ({doc.filename}).")
    session.commit()
    return transition(session, case, S.AGREED, "Reconnaissance de dette signée.")


# ---------------------------------------------------------------- follow-up of a signed plan

BROKEN_AFTER_DAYS = 5   # unpaid more than 5 days after an instalment's due date: BROKEN


def confirm_installment(session: Session, case: Case, inst_id: int) -> Installment:
    """The manager confirms one instalment was received. The last one closes the case (PAID)."""
    if case.state != S.AGREED:
        raise IllegalTransition("Les paiements d'échéances se confirment quand l'accord est signé.")
    inst = session.get(Installment, inst_id)
    agr = current_agreement(session, case.case_id)
    if inst is None or inst.case_id != case.case_id or agr is None or inst.agreement_id != agr.id:
        raise IllegalTransition("Échéance introuvable dans ce dossier.")
    if inst.paid_at is not None:
        raise IllegalTransition("Cette échéance est déjà confirmée.")
    inst.paid_at = clock.today()
    session.add(inst)
    # Apply the money to the plan's invoices, oldest due date first.
    remaining = inst.amount_cents
    links = session.exec(select(AgreementInvoice).where(AgreementInvoice.agreement_id == agr.id)).all()
    invoices = sorted((session.get(Invoice, link.invoice_id) for link in links), key=lambda i: i.due_date)
    for inv in invoices:
        if inv.case_id != case.case_id:
            raise IllegalTransition(f"La facture {inv.number} n'appartient pas à {case.case_id}.")
        take = min(remaining, inv.amount_cents - inv.paid_cents)
        inv.paid_cents += take
        remaining -= take
        session.add(inv)
    from app.money import format_date, format_mad
    log_event(session, case.case_id, "installment_paid",
              f"Paiement reçu : {format_mad(inst.amount_cents)} (échéance du {format_date(inst.due_date)}).")
    session.commit()
    if all(i.paid_at for i in installments_of(session, case.case_id, agr.id)):
        agr.status = AgreementStatus.COMPLETED
        session.add(agr)
        session.commit()
        transition(session, case, S.PAID, "Toutes les échéances sont payées.")
    return inst


def daily_check(session: Session) -> list[str]:
    """Run once a day (and each time the simulated date changes) on every signed plan.

    - the day after a missed instalment: one reminder email to the client;
    - unpaid more than 5 days after its due date: BROKEN and alert the manager.
    Returns what was done, in French, for the screen.
    """
    from app.mailer import MailError, send_installment_reminder
    from app.money import format_date, format_mad

    today = clock.today()
    done = []
    for case in session.exec(select(Case).where(Case.state == S.AGREED).order_by(Case.case_id)).all():
        agr = current_agreement(session, case.case_id)
        if agr is None:
            continue
        unpaid = [i for i in installments_of(session, case.case_id, agr.id) if i.paid_at is None]
        late = [i for i in unpaid if (today - i.due_date).days > BROKEN_AFTER_DAYS]
        if late:
            first = late[0]
            days = (today - first.due_date).days
            reason = (f"Promesse non tenue : échéance du {format_date(first.due_date)} "
                      f"({format_mad(first.amount_cents)}) impayée depuis {days} jours. Préparez le dossier avocat.")
            mark_broken(session, case, reason)
            flag_manager(session, case, reason)
            done.append(f"{case.case_id} : {reason}")
            continue
        for inst in unpaid:
            if inst.due_date < today and inst.reminded_at is None:
                try:
                    send_installment_reminder(session, case.case_id, inst)
                except MailError as exc:
                    session.rollback()
                    log_event(session, case.case_id, "reminder_failed", f"Relance non envoyée : {exc}")
                    session.commit()
                    done.append(f"{case.case_id} : relance non envoyée ({exc})")
                    continue
                inst.reminded_at = today
                session.add(inst)
                log_event(session, case.case_id, "installment_reminder",
                          f"Relance envoyée : échéance du {format_date(inst.due_date)} non reçue.")
                session.commit()
                done.append(f"{case.case_id} : relance envoyée pour l'échéance du {format_date(inst.due_date)}.")
    return done
