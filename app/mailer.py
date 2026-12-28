"""Email: send (console or Gmail SMTP), first reminder, incoming replies (Gmail IMAP).

Every message is stored in the Message table with a unique Message-ID, and replies
carry In-Reply-To / References so they stay in the case thread.
In gmail mode, mail is sent only to addresses listed in EMAIL_ALLOWLIST.
"""

import re
import smtplib
from datetime import timedelta
from pathlib import Path
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid

from sqlmodel import Session, select

from app import clock
from app.agent import footer, handle_reply, load_context
from app.config import settings
from app.events import log_event
from app.models import Case, CaseState, Client, Direction, Invoice, Message
from app.money import format_date, format_mad
from app.workflow import transition

DUE_SOON_DAYS = 5


def _smtp():
    """SMTP connection from .env: port 465 = SSL, 587 (or other) = STARTTLS. Gmail by default."""
    if settings.smtp_port == 465:
        return smtplib.SMTP_SSL(settings.smtp_host, settings.smtp_port, timeout=30)
    smtp = smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=30)
    smtp.starttls()
    return smtp


def _imap():
    import imaplib
    return imaplib.IMAP4_SSL(settings.imap_host, settings.imap_port)
POLL_SECONDS = 10


class MailError(ValueError):
    pass


def our_address() -> str:
    return settings.gmail_address or settings.company_email or "assistant@khalass.local"


def our_addresses() -> set[str]:
    return {a.lower() for a in (settings.gmail_address, settings.company_email, our_address()) if a}


def references_for(session: Session, case_id: str, in_reply_to: str | None) -> list[str]:
    """Message-IDs of this case's thread up to the message we answer, oldest first."""
    if not in_reply_to:
        return []
    ids = [m.message_id for m in session.exec(
        select(Message).where(Message.case_id == case_id).order_by(Message.id)).all()]
    if in_reply_to in ids:
        ids = ids[: ids.index(in_reply_to) + 1]
    else:
        ids.append(in_reply_to)
    return ids


def _smtp_send(msg: EmailMessage) -> None:
    """Send through Gmail. Errors never include the password."""
    try:
        with _smtp() as smtp:
            smtp.login(settings.gmail_address, settings.gmail_app_password)
            smtp.send_message(msg)
    except smtplib.SMTPAuthenticationError as exc:
        raise MailError(f"Connexion SMTP refusée (code {exc.smtp_code}). Vérifiez l'adresse et le mot de passe d'application.") from None
    except (smtplib.SMTPException, OSError) as exc:
        raise MailError(f"Envoi impossible ({type(exc).__name__}).") from None


def check_recipient(to: str | None) -> str:
    """Raise MailError if this address cannot receive mail in the current mode."""
    to = (to or "").strip().lower()
    if not to:
        raise MailError("Ce client n'a pas d'adresse e-mail.")
    mode = settings.email_mode
    if mode not in ("console", "gmail"):
        raise MailError(f"EMAIL_MODE inconnu : {mode}.")
    if mode == "gmail":
        if not settings.gmail_address or not settings.gmail_app_password:
            raise MailError("GMAIL_ADDRESS et GMAIL_APP_PASSWORD doivent être remplis dans .env.")
        if to not in settings.email_allowlist:
            raise MailError(f"{to} n'est pas dans EMAIL_ALLOWLIST : envoi refusé.")
    return to


def send_email(session: Session, case_id: str, to: str, subject: str, body: str,
               in_reply_to: str | None = None, attachments: list[Path] | None = None) -> Message:
    """Send one email for one case and store it. Console mode prints it instead of sending."""
    to = check_recipient(to)
    mode = settings.email_mode

    sender = our_address()
    message_id = make_msgid(domain=sender.split("@")[-1] or "khalass.local")
    email = EmailMessage()
    email["From"] = formataddr((settings.company_name or "Khalass", sender))
    email["To"] = to
    email["Subject"] = subject
    email["Date"] = formatdate(localtime=True)
    email["Message-ID"] = message_id
    if in_reply_to:
        email["In-Reply-To"] = in_reply_to
        email["References"] = " ".join(references_for(session, case_id, in_reply_to))
    email.set_content(body)
    for path in attachments or []:
        import mimetypes
        kind = mimetypes.guess_type(Path(path).name)[0] or "application/octet-stream"
        maintype, subtype = kind.split("/", 1)
        email.add_attachment(Path(path).read_bytes(), maintype=maintype, subtype=subtype,
                             filename=Path(path).name)

    if mode == "gmail":
        _smtp_send(email)
    else:
        joined = "".join(f"\n[pièce jointe : {Path(a).name}]" for a in attachments or [])
        print(f"\n=== E-MAIL (console) to={to} ===\nSubject: {subject}\n\n{body}{joined}\n=== fin ===\n", flush=True)

    msg = Message(created_at=clock.now(), case_id=case_id, direction=Direction.OUT, sender=sender, recipient=to,
                  subject=subject, body=body, message_id=message_id, in_reply_to=in_reply_to)
    session.add(msg)
    log_event(session, case_id, "email_sent", f"E-mail envoyé : {subject}")
    session.commit()
    return msg


# ---------------------------------------------------------------- due check and first reminder

def due_invoices(session: Session, case_id: str) -> list[Invoice]:
    """Unpaid invoices of one case that are due within 5 days, today, or overdue."""
    limit = clock.today() + timedelta(days=DUE_SOON_DAYS)
    return list(session.exec(
        select(Invoice).where(Invoice.case_id == case_id, Invoice.amount_cents > Invoice.paid_cents,
                              Invoice.due_date <= limit).order_by(Invoice.due_date)
    ).all())


def first_reminder(session: Session, case_id: str) -> tuple[str, str]:
    """Draft (subject, body) of the first email. Python template: amounts come from the database."""
    ctx = load_context(session, case_id)
    invoices = due_invoices(session, case_id)
    if not invoices:
        raise MailError("Aucune facture échue ou à échéance dans les 5 jours.")
    lang = ctx.client.language
    numbers = ", ".join(i.number for i in invoices)
    today = clock.today()
    lines = []
    for inv in invoices:
        owed = format_mad(inv.amount_cents - inv.paid_cents, lang)
        late = (today - inv.due_date).days
        if lang == "en":
            status = f"{late} days overdue" if late > 0 else ("due today" if late == 0 else f"due in {-late} days")
            lines.append(f"- Invoice {inv.number}: {owed}, due {format_date(inv.due_date)} ({status})")
        else:
            status = f"en retard de {late} jours" if late > 0 else ("échue aujourd'hui" if late == 0 else f"échéance dans {-late} jours")
            lines.append(f"- Facture {inv.number} : {owed}, échéance le {format_date(inv.due_date)} ({status})")
    company = settings.company_name or ("notre entreprise" if lang == "fr" else "our company")
    if lang == "en":
        subject = f"[{case_id}] Payment reminder – Invoice {numbers}"
        body = (f"Hello,\n\nUnless we are mistaken, the following amount from {company} is still unpaid:\n\n"
                + "\n".join(lines)
                + "\n\nCould you tell us when the payment will be made? If you need a payment schedule, "
                  "simply reply to this email.\n\nBest regards,")
    else:
        subject = f"[{case_id}] Rappel de paiement – Facture {numbers}"
        body = (f"Bonjour,\n\nSauf erreur de notre part, le montant suivant dû à {company} reste impayé :\n\n"
                + "\n".join(lines)
                + "\n\nPouvez-vous nous indiquer la date du règlement ? Si vous avez besoin d'un échéancier, "
                  "il suffit de répondre à cet e-mail.\n\nCordialement,")
    return subject, body + footer(ctx, lang)


def send_first_reminder(session: Session, case_id: str) -> Message:
    """Sent only after the employee approved the draft on the case page."""
    case = session.get(Case, case_id)
    if case is None or case.state != CaseState.PENDING:
        raise MailError("Le premier e-mail ne peut être envoyé que pour un dossier en attente.")
    client = session.exec(select(Client).where(Client.case_id == case_id)).one()
    subject, body = first_reminder(session, case_id)
    msg = send_email(session, case_id, client.email or "", subject, body)
    transition(session, case, CaseState.REMINDED, "Premier e-mail approuvé et envoyé.")
    return msg


# ---------------------------------------------------------------- acknowledgment of debt

ACK_TEXT = {
    "fr": ("[{case_id}] Reconnaissance de dette à signer",
           "Bonjour,\n\nComme convenu, vous trouverez ci-joint la reconnaissance de dette et l'échéancier "
           "validés par notre responsable.\n\nMerci de l'imprimer, de la signer (avec la mention « Bon pour "
           "reconnaissance de dette » et votre cachet), puis de nous la renvoyer en pièce jointe PDF en "
           "répondant à cet e-mail.\n\nCordialement,"),
    "en": ("[{case_id}] Acknowledgment of debt to sign",
           "Hello,\n\nAs agreed, please find attached the acknowledgment of debt and the payment schedule "
           "approved by our manager.\n\nPlease print it, sign it (with your company stamp), and send it back "
           "to us as a PDF attachment by replying to this email.\n\nBest regards,"),
}

ASK_SIGNED_PDF = {
    "fr": "Bonjour,\n\nMerci pour votre accord, que nous avons bien noté. Pour finaliser, merci de nous renvoyer "
          "la reconnaissance de dette signée, en pièce jointe PDF, en répondant à cet e-mail.\n\nCordialement,",
    "en": "Hello,\n\nThank you for your agreement, which we have recorded. To complete it, please send us back "
          "the signed acknowledgment of debt as a PDF attachment by replying to this email.\n\nBest regards,",
}


def send_acknowledgment(session: Session, case_id: str) -> Message:
    """After the manager approved the plan: generate the PDF, email it, wait for the signature."""
    from app.documents import generate_acknowledgment
    from app.models import AgreementStatus
    from app.workflow import current_agreement

    case = session.get(Case, case_id)
    agr = current_agreement(session, case_id)
    if case is None or case.state != CaseState.AWAITING_APPROVAL or agr is None \
            or agr.status != AgreementStatus.APPROVED:
        raise MailError("Le plan doit d'abord être validé par le responsable.")
    client = session.exec(select(Client).where(Client.case_id == case_id)).one()
    check_recipient(client.email)  # before creating the PDF, so a failed send leaves nothing behind
    doc = generate_acknowledgment(session, case_id, agr.id)
    ctx = load_context(session, case_id)
    subject, body = ACK_TEXT[client.language]
    last = last_outgoing(session, case_id)
    msg = send_email(session, case_id, client.email or "", subject.format(case_id=case_id),
                     body + footer(ctx, client.language),
                     in_reply_to=last.message_id if last else None, attachments=[Path(doc.path)])
    agr.status = AgreementStatus.SENT
    session.add(agr)
    session.commit()
    transition(session, case, CaseState.AWAITING_SIGNATURE, "Reconnaissance de dette envoyée au client.")
    return msg


INSTALLMENT_REMINDER = {
    "fr": ("[{case_id}] Rappel – échéance du {date}",
           "Bonjour,\n\nSauf erreur de notre part, nous n'avons pas reçu le paiement de {amount} prévu le {date} "
           "dans l'échéancier que vous avez signé.\n\nMerci de procéder au règlement dans les meilleurs délais, ou "
           "de nous indiquer la date à laquelle il sera effectué. Si le paiement a déjà été fait, merci de ne pas "
           "tenir compte de ce message.\n\nCordialement,"),
    "en": ("[{case_id}] Reminder – payment due on {date}",
           "Hello,\n\nUnless we are mistaken, we have not received the payment of {amount} due on {date} under "
           "the payment schedule you signed.\n\nPlease make the payment as soon as possible, or let us know when "
           "it will be made. If you have already paid, please disregard this message.\n\nBest regards,"),
}


def send_installment_reminder(session: Session, case_id: str, inst) -> Message:
    """Fixed template, the day after a missed instalment. Sent automatically by the daily check."""
    from app.money import format_date, format_mad

    client = session.exec(select(Client).where(Client.case_id == case_id)).one()
    if inst.case_id != case_id:
        raise MailError(f"L'échéance n°{inst.id} n'appartient pas au dossier {case_id}.")
    lang = client.language
    subject, body = INSTALLMENT_REMINDER[lang]
    values = {"case_id": case_id, "date": format_date(inst.due_date), "amount": format_mad(inst.amount_cents, lang)}
    ctx = load_context(session, case_id)
    last = last_outgoing(session, case_id)
    return send_email(session, case_id, client.email or "", subject.format(**values),
                      body.format(**values) + footer(ctx, lang), in_reply_to=last.message_id if last else None)


LAWYER_TEXT = ("[{case_id}] Dossier de recouvrement – {client}",
               "Bonjour Maître,\n\nVeuillez trouver ci-joint le dossier de recouvrement {case_id} concernant "
               "{client} : récapitulatif PDF et pièces annexes (factures, échanges, reconnaissance de dette).\n\n"
               "Le projet de mise en demeure inclus est un brouillon à vérifier.\n\nCordialement,\n{company}")


def send_to_lawyer(session: Session, case_id: str, lawyer_email: str, zip_path: Path) -> Message:
    client = session.exec(select(Client).where(Client.case_id == case_id)).one()
    subject, body = LAWYER_TEXT
    values = {"case_id": case_id, "client": client.name, "company": settings.company_name or ""}
    return send_email(session, case_id, lawyer_email, subject.format(**values), body.format(**values),
                      attachments=[zip_path])


# ---------------------------------------------------------------- incoming replies

def thread(session: Session, case_id: str) -> list[Message]:
    return list(session.exec(
        select(Message).where(Message.case_id == case_id).order_by(Message.id)
    ).all())


def last_outgoing(session: Session, case_id: str) -> Message | None:
    return session.exec(
        select(Message).where(Message.case_id == case_id, Message.direction == Direction.OUT)
        .order_by(Message.id.desc())
    ).first()


def save_signed_copies(session: Session, case_id: str, attachments: list[tuple[str, bytes]]) -> list:
    """Store the PDFs a client returned while we wait for the signature. The employee confirms them."""
    import hashlib as _hashlib

    from app import config
    from app.ingest import safe_name
    from app.models import DocStatus, DocType, Document

    sent_shas = {d.sha256 for d in session.exec(
        select(Document).where(Document.case_id == case_id, Document.type == DocType.ACK)).all()}
    docs = []
    for name, content in attachments:
        if not name.lower().endswith(".pdf") or not content:
            log_event(session, case_id, "attachment_ignored", f"Pièce jointe ignorée (pas un PDF) : {name}")
            continue
        sha = _hashlib.sha256(content).hexdigest()
        folder = Path(config.UPLOAD_DIR)
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{sha[:12]}_{safe_name(name)}"
        path.write_bytes(content)
        note = None
        if sha in sent_shas:
            note = "Fichier identique au document envoyé : il n'est probablement pas signé."
        doc = Document(case_id=case_id, type=DocType.SIGNED_ACK, filename=Path(name).name, path=str(path),
                       sha256=sha, status=DocStatus.ACCEPTED, reviewed=False, reason=note)
        session.add(doc)
        log_event(session, case_id, "signed_copy_received",
                  f"Copie signée reçue ({doc.filename}) : à vérifier et confirmer." + (f" {note}" if note else ""))
        docs.append(doc)
    session.commit()
    return docs


def process_incoming(session: Session, case_id: str, sender: str, subject: str, body: str,
                     message_id: str | None = None, in_reply_to: str | None = None,
                     attachments: list[tuple[str, bytes]] | None = None) -> Message | None:
    """Store a reply already matched to this case, run the agent, send its answer if any.

    A PDF returned while we wait for the signature is stored for the employee to confirm;
    the agent does not answer it. Returns the answer sent, or None.
    """
    incoming = Message(created_at=clock.now(), case_id=case_id, direction=Direction.IN, sender=sender.lower(),
                       recipient=our_address(), subject=subject, body=body,
                       message_id=message_id or make_msgid(domain="client.local"), in_reply_to=in_reply_to)
    session.add(incoming)
    log_event(session, case_id, "email_received", f"Réponse du client : {subject}")
    session.commit()

    case = session.get(Case, case_id)
    pdfs = [a for a in attachments or [] if a[0].lower().endswith(".pdf")]
    if case.state == CaseState.AWAITING_SIGNATURE and pdfs:
        save_signed_copies(session, case_id, attachments)
        return None
    if attachments:
        names = ", ".join(a[0] for a in attachments)
        log_event(session, case_id, "attachment_ignored", f"Pièces jointes non utilisées à cette étape : {names}")
        session.commit()

    result = handle_reply(session, case_id, body)
    if not result.reply:
        return None
    client = session.exec(select(Client).where(Client.case_id == case_id)).one()
    reply_subject = subject if subject.lower().startswith(("re:", "re :")) else f"Re: {subject}"
    if f"[{case_id}]" not in reply_subject:
        reply_subject = f"[{case_id}] {reply_subject}"
    return send_email(session, case_id, client.email or sender, reply_subject, result.reply,
                      in_reply_to=incoming.message_id)


def simulate_client_reply(session: Session, case_id: str, body: str,
                          attachment: tuple[str, bytes] | None = None) -> Message | None:
    """Console mode only: the employee types what the client would answer (and may attach a PDF)."""
    if settings.email_mode != "console":
        raise MailError("La simulation de réponse n'existe qu'en mode console.")
    if not body.strip() and not attachment:
        raise MailError("Écrivez la réponse du client ou joignez un PDF.")
    client = session.exec(select(Client).where(Client.case_id == case_id)).one()
    last = last_outgoing(session, case_id)
    if last is None:
        raise MailError("Aucun e-mail envoyé à ce client pour l'instant.")
    subject = last.subject if last.subject.lower().startswith("re:") else f"Re: {last.subject}"
    return process_incoming(session, case_id, client.email or "client@inconnu", subject, body,
                            in_reply_to=last.message_id, attachments=[attachment] if attachment else [])


# ---------------------------------------------------------------- receiving (section 9)

import hashlib  # noqa: E402
import html  # noqa: E402
import imaplib  # noqa: E402
import threading  # noqa: E402
from dataclasses import dataclass, field  # noqa: E402
from email import message_from_bytes, policy  # noqa: E402
from email.utils import parseaddr  # noqa: E402

from app.agent import new_text  # noqa: E402

CASE_TAG_RE = re.compile(r"\[(KH-\d{3,})\]", re.I)
MSGID_RE = re.compile(r"<[^<>\s]+>")


@dataclass
class Incoming:
    message_id: str
    sender: str
    subject: str
    body: str
    in_reply_to: str | None
    references: list[str] = field(default_factory=list)
    auto: bool = False
    attachments: list[tuple[str, bytes]] = field(default_factory=list)  # (filename, content), used in step 7


def _text_of(msg) -> str:
    part = msg.get_body(preferencelist=("plain", "html"))
    if part is None:
        return ""
    content = part.get_content()
    if part.get_content_type() == "text/html":
        content = re.sub(r"(?is)<(script|style).*?</\1>", "", content)
        content = re.sub(r"(?i)<br\s*/?>|</p>|</div>", "\n", content)
        content = html.unescape(re.sub(r"<[^>]+>", "", content))
    return content


def parse_email(raw: bytes) -> Incoming:
    msg = message_from_bytes(raw, policy=policy.default)
    message_id = (msg.get("Message-ID") or "").strip()
    if not MSGID_RE.fullmatch(message_id):
        # no usable Message-ID: a stable one from the content, so polling twice stores it once
        message_id = f"<sha256-{hashlib.sha256(raw).hexdigest()[:32]}@khalass.local>"
    in_reply_to = MSGID_RE.findall(msg.get("In-Reply-To") or "")
    auto_submitted = (msg.get("Auto-Submitted") or "no").strip().lower()
    precedence = (msg.get("Precedence") or "").strip().lower()
    attachments = []
    for part in msg.iter_attachments():
        name = part.get_filename()
        if name:
            attachments.append((name, part.get_payload(decode=True) or b""))
    return Incoming(
        message_id=message_id,
        sender=parseaddr(msg.get("From") or "")[1].strip().lower(),
        subject=str(msg.get("Subject") or "").strip(),
        body=new_text(_text_of(msg)),
        in_reply_to=in_reply_to[0] if in_reply_to else None,
        references=MSGID_RE.findall(msg.get("References") or ""),
        auto=auto_submitted != "no" or precedence in ("auto_reply", "bulk", "junk", "list"),
        attachments=attachments,
    )


def match_case(session: Session, mail: Incoming) -> tuple[str | None, str]:
    """Return (case_id, reason). A reply is accepted only if the sender is the case's client
    AND (In-Reply-To/References point to that case OR the subject carries its [KH-xxx])."""
    ids = set(mail.references) | ({mail.in_reply_to} if mail.in_reply_to else set())
    header_cases = set()
    if ids:
        header_cases = {m.case_id for m in session.exec(select(Message).where(Message.message_id.in_(ids))).all()
                        if m.case_id}
    subject_cases = {t.upper() for t in CASE_TAG_RE.findall(mail.subject)}

    if len(header_cases) > 1 or len(subject_cases) > 1:
        return None, "Plusieurs dossiers possibles"
    if header_cases and subject_cases and header_cases != subject_cases:
        return None, "L'objet et l'en-tête désignent des dossiers différents"
    candidates = header_cases or subject_cases
    if not candidates:
        return None, "Aucun dossier reconnu"
    case_id = candidates.pop()
    client = session.exec(select(Client).where(Client.case_id == case_id)).first()
    if client is None:
        return None, f"Dossier {case_id} inconnu"
    if not client.email or client.email.lower() != mail.sender:
        return None, f"Expéditeur différent du client de {case_id}"
    return case_id, "ok"


def handle_raw(session: Session, raw: bytes) -> str:
    """Process one received email. Returns what happened (for logs and tests)."""
    mail = parse_email(raw)
    if session.exec(select(Message).where(Message.message_id == mail.message_id)).first():
        return "duplicate"
    if mail.sender in our_addresses():
        return "own"
    if mail.auto:
        return "auto"

    case_id, reason = match_case(session, mail)
    if case_id is None:
        session.add(Message(created_at=clock.now(), case_id=None, direction=Direction.IN, sender=mail.sender, recipient=our_address(),
                            subject=mail.subject, body=mail.body, message_id=mail.message_id,
                            in_reply_to=mail.in_reply_to))
        log_event(session, None, "email_unmatched", f"Message non associé de {mail.sender} : {reason}")
        session.commit()
        return "unmatched"

    process_incoming(session, case_id, mail.sender, mail.subject, mail.body,
                     message_id=mail.message_id, in_reply_to=mail.in_reply_to, attachments=mail.attachments)
    return f"matched:{case_id}"


# ---------------------------------------------------------------- IMAP polling

def fetch_unseen() -> list[bytes]:
    """Read unseen emails of the Gmail inbox and mark them as seen."""
    raws = []
    with _imap() as imap:
        imap.login(settings.gmail_address, settings.gmail_app_password)
        imap.select("INBOX")
        status, data = imap.search(None, "UNSEEN")
        if status != "OK":
            return raws
        for num in data[0].split():
            status, parts = imap.fetch(num, "(BODY.PEEK[])")
            if status == "OK" and parts and isinstance(parts[0], tuple):
                raws.append(parts[0][1])
            imap.store(num, "+FLAGS", "\\Seen")
    return raws


def poll_once(session: Session, fetch=fetch_unseen) -> list[str]:
    results = []
    for raw in fetch():
        try:
            results.append(handle_raw(session, raw))
        except Exception as exc:  # one bad email must not stop the others
            session.rollback()
            log_event(session, None, "email_error", f"E-mail reçu non traité ({type(exc).__name__}).")
            session.commit()
            results.append("error")
    return results


def start_polling(engine, stop: threading.Event) -> threading.Thread:
    """Background thread: poll Gmail every 10 seconds until `stop` is set."""

    def loop():
        while not stop.is_set():
            try:
                with Session(engine) as session:
                    poll_once(session)
            except imaplib.IMAP4.error:
                print("Gmail IMAP : connexion refusée. Vérifiez GMAIL_ADDRESS / GMAIL_APP_PASSWORD.", flush=True)
            except Exception as exc:
                print(f"Gmail IMAP : erreur {type(exc).__name__}, nouvel essai dans {POLL_SECONDS} s.", flush=True)
            stop.wait(POLL_SECONDS)

    thread = threading.Thread(target=loop, name="imap-poll", daemon=True)
    thread.start()
    return thread


def check_connection() -> list[str]:
    """Log in to SMTP and IMAP without sending anything. Never prints secrets."""
    report = [f"Adresse : {settings.gmail_address or '(vide)'}",
              f"Serveurs : SMTP {settings.smtp_host}:{settings.smtp_port} · IMAP {settings.imap_host}:{settings.imap_port}",
              f"Liste autorisée : {', '.join(settings.email_allowlist) or '(vide : aucun envoi possible)'}"]
    if not settings.gmail_address or not settings.gmail_app_password:
        return report + ["GMAIL_ADDRESS ou GMAIL_APP_PASSWORD manquant dans .env."]
    try:
        with _smtp() as smtp:
            smtp.login(settings.gmail_address, settings.gmail_app_password)
        report.append("SMTP : connexion OK")
    except Exception as exc:
        report.append(f"SMTP : échec ({type(exc).__name__})")
    try:
        with _imap() as imap:
            imap.login(settings.gmail_address, settings.gmail_app_password)
            imap.select("INBOX")
        report.append("IMAP : connexion OK")
    except Exception as exc:
        report.append(f"IMAP : échec ({type(exc).__name__})")
    return report


if __name__ == "__main__":
    for line in check_connection():
        print(line)
