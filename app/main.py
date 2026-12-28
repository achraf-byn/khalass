"""FastAPI app: routes and startup. Pages are server-rendered Jinja2 in French."""

import shutil
import threading
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlmodel import Session, select

from app import clock, config
from app.config import BASE_DIR, OUTPUT_DIR, UPLOAD_DIR, settings
from app.db import engine, get_session, init_db
from app.ingest import (
    ReviewError, add_client, confirm_document, delete_document, extracted_of, import_clients,
    ingest_file, reclassify_document,
)
from app.llm import spent_usd
from app.mailer import (
    POLL_SECONDS, MailError, first_reminder, send_acknowledgment, send_first_reminder, send_to_lawyer,
    simulate_client_reply, start_polling,
)
from app.legal import DISCLAIMER, SUPPORTED, references_for_case, reindex, sources
from app.legal_file import prepare_legal_file, zip_path
from app.models import AgreementStatus, Case, CaseState, Client, DocStatus, DocType, Document
from app.money import format_date, format_mad, local_time, short_mad
from app.policy import Limits, load_limits, save_limits
from app.views import (
    LAWYER_KEY, case_detail, case_rows, case_version, dashboard_chart, get_setting, nav_counts, notifications,
    set_setting, totals, unmatched_messages,
)
from app.workflow import (
    STATE_LABELS, IllegalTransition, approve_plan, clear_manager_flag, confirm_full_payment, confirm_installment,
    confirm_signature, daily_check, mark_broken, reject_plan,
)

APP_DIR = BASE_DIR / "app"


@asynccontextmanager
async def lifespan(_app: FastAPI):
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    init_db()
    with Session(engine) as session:
        clock.load_simulated_date(session)
        for line in daily_check(session):
            print(f"Vérification du jour – {line}", flush=True)
        legal = reindex(session)
        if legal.indexed or legal.skipped:
            print(f"Textes juridiques : {len(legal.indexed)} indexé(s), {len(legal.skipped)} ignoré(s).", flush=True)
    stop = threading.Event()
    if settings.email_mode == "gmail":
        start_polling(engine, stop)
        print(f"Relève Gmail active : toutes les {POLL_SECONDS} secondes.", flush=True)
    yield
    stop.set()


app = FastAPI(title="Khalass", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=APP_DIR / "static"), name="static")


def _modes(_request: Request) -> dict:
    return {"email_mode": settings.email_mode, "llm_mode": settings.llm_mode,
            "company": settings.company_name or "Votre société"}


def render(request: Request, session: Session, name: str, ctx: dict):
    """Every page gets the sidebar counters."""
    return templates.TemplateResponse(request, name, {**ctx, "nav": nav_counts(session)})


BADGE_COLORS = {
    CaseState.PENDING: "grey", CaseState.REMINDED: "sky", CaseState.NEGOTIATING: "blue",
    CaseState.AWAITING_APPROVAL: "orange", CaseState.AWAITING_SIGNATURE: "orange",
    CaseState.AGREED: "green", CaseState.PAID: "green",
    CaseState.BROKEN: "red", CaseState.LEGAL_READY: "red",
}
AGREEMENT_LABELS = {
    AgreementStatus.PROPOSED: "proposé", AgreementStatus.APPROVED: "validé par le responsable",
    AgreementStatus.SENT: "envoyé au client pour signature", AgreementStatus.SIGNED: "signé",
    AgreementStatus.BROKEN: "non tenu", AgreementStatus.COMPLETED: "terminé",
}

templates = Jinja2Templates(directory=APP_DIR / "templates", context_processors=[_modes])
templates.env.globals.update(clock=clock, format_mad=format_mad, short_mad=short_mad, format_date=format_date, local_time=local_time,
                             state_labels=STATE_LABELS, agreement_labels=AGREEMENT_LABELS,
                             state_badge=lambda s: BADGE_COLORS[CaseState(s)])

DOC_TYPE_LABELS = {
    DocType.INVOICE: "Facture", DocType.CONTRACT: "Contrat", DocType.DELIVERY_NOTE: "Bon de livraison",
    DocType.OTHER: "Autre", DocType.ACK: "Reconnaissance de dette", DocType.SIGNED_ACK: "Reconnaissance signée",
}
templates.env.globals["doc_type_labels"] = DOC_TYPE_LABELS


def static_url(name: str) -> str:
    """URL of a static file with its modification time, so browsers never keep an old copy."""
    path = Path(__file__).parent / "static" / name
    version = int(path.stat().st_mtime) if path.exists() else 0
    return f"/static/{name}?v={version}"


templates.env.globals["static_url"] = static_url

# Single-user app: a simple in-memory list of messages shown once on the next page.
_flash: list[tuple[str, str]] = []


def flash(kind: str, text: str) -> None:
    _flash.append((kind, text))


def take_flash() -> list[tuple[str, str]]:
    items = list(_flash)
    _flash.clear()
    return items


def back(url: str = "/import") -> RedirectResponse:
    return RedirectResponse(url, status_code=303)


def _save_upload(upload: UploadFile, folder: Path) -> Path:
    path = folder / Path(upload.filename or "fichier").name
    with path.open("wb") as out:
        shutil.copyfileobj(upload.file, out)
    return path


@app.get("/")
def home():
    return back("/dashboard")


# ---------------------------------------------------------------- Importer

@app.get("/import")
def importer_page(request: Request, session: Session = Depends(get_session)):
    clients = session.exec(select(Client).order_by(Client.case_id)).all()
    to_review = session.exec(
        select(Document).where(Document.status == DocStatus.ACCEPTED, Document.reviewed == False)  # noqa: E712
        .order_by(Document.id)
    ).all()
    quarantined = session.exec(
        select(Document).where(Document.status == DocStatus.QUARANTINED).order_by(Document.id)
    ).all()
    clients_by_case = {c.case_id: c for c in clients}
    return render(request, session, "importer.html", {
        "clients": clients, "clients_by_case": clients_by_case,
        "to_review": [(d, extracted_of(d)) for d in to_review],
        "quarantined": [(d, extracted_of(d)) for d in quarantined],
        "messages": take_flash(),
    })


@app.post("/import/clients")
def import_clients_route(file: UploadFile, session: Session = Depends(get_session)):
    suffix = Path(file.filename or "").suffix.lower()
    if suffix not in (".csv", ".xlsx"):
        flash("error", "Importez la liste des clients en .csv ou .xlsx.")
        return back()
    with tempfile.TemporaryDirectory() as tmp:
        path = _save_upload(file, Path(tmp))
        try:
            result = import_clients(session, path)
        except ValueError as exc:
            flash("error", str(exc))
            return back()
    if result.created:
        flash("ok", f"{len(result.created)} client(s) créé(s) : {', '.join(result.created)}.")
    for text in result.skipped:
        flash("info", text)
    for text in result.warnings:
        flash("warn", text)
    if not (result.created or result.skipped or result.warnings):
        flash("info", "Aucun client dans le fichier.")
    return back()


@app.post("/import/client")
async def add_client_form(request: Request, session: Session = Depends(get_session)):
    form = await request.form()
    try:
        client = add_client(session, form.get("name", ""), form.get("ice", ""),
                            form.get("email", ""), form.get("language", "fr"))
        flash("ok", f"Client ajouté : {client.case_id} – {client.name}.")
    except (ReviewError, ValueError) as exc:
        flash("error", str(exc))
    return back()


@app.post("/import/documents")
def import_documents(files: list[UploadFile], session: Session = Depends(get_session)):
    with tempfile.TemporaryDirectory() as tmp:
        for upload in files:
            if not upload.filename:
                continue
            path = _save_upload(upload, Path(tmp))
            outcome = ingest_file(session, path, upload.filename)
            if outcome.ok:
                flash("ok", f"{outcome.filename} : {outcome.message}")
            elif outcome.documents:
                flash("warn", f"{outcome.filename} : mis dans « Fichiers à vérifier » – {outcome.message}")
            else:
                flash("error", f"{outcome.filename} : {outcome.message}")
    return back()


@app.post("/documents/{doc_id}/confirm")
async def confirm_route(doc_id: int, request: Request, session: Session = Depends(get_session)):
    form = dict(await request.form())
    try:
        doc = confirm_document(session, doc_id, form)
        flash("ok", f"{doc.filename} confirmé pour {doc.case_id}.")
    except ReviewError as exc:
        flash("error", str(exc))
    return back()


@app.post("/documents/{doc_id}/delete")
def delete_route(doc_id: int, session: Session = Depends(get_session)):
    try:
        delete_document(session, doc_id)
        flash("ok", "Fichier supprimé.")
    except ReviewError as exc:
        flash("error", str(exc))
    return back()


@app.post("/documents/{doc_id}/reclassify")
async def reclassify_route(doc_id: int, request: Request, session: Session = Depends(get_session)):
    form = await request.form()
    try:
        doc = reclassify_document(session, doc_id, form.get("type", ""), form.get("case_id", ""))
        flash("ok", f"{doc.filename} reclassé : vérifiez les champs ci-dessous.")
    except ReviewError as exc:
        flash("error", str(exc))
    return back()


@app.get("/documents/{doc_id}/file")
def document_file(doc_id: int, session: Session = Depends(get_session)):
    doc = session.get(Document, doc_id)
    if doc is None or not Path(doc.path).exists():
        flash("error", "Fichier introuvable.")
        return back()
    return FileResponse(doc.path, filename=doc.filename)


# ---------------------------------------------------------------- Tableau de bord

@app.get("/dashboard")
def dashboard(request: Request, session: Session = Depends(get_session)):
    rows = case_rows(session)
    return render(request, session, "dashboard.html", {
        "totals": totals(session), "rows": rows, "notes": notifications(rows), "chart": dashboard_chart(session),
        "unmatched": unmatched_messages(session), "messages": take_flash(),
    })


# ---------------------------------------------------------------- Dossier KH-xxx

@app.get("/cases/{case_id}")
def case_page(case_id: str, request: Request, session: Session = Depends(get_session)):
    d = case_detail(session, case_id)
    if d is None:
        flash("error", f"Dossier {case_id} introuvable.")
        return back("/dashboard")
    draft = None
    if d.case.state == CaseState.PENDING and d.due:
        try:
            draft = first_reminder(session, case_id)
        except MailError:
            draft = None
    return render(request, session, "case.html", {
        "d": d, "draft": draft, "version": case_version(session, case_id), "messages": take_flash(),
        "lawyer_email": lawyer_email(session), "zip_ready": zip_path(case_id).exists(),
        "legal_refs": references_for_case(session, d.case), "legal_disclaimer": DISCLAIMER,
    })


@app.get("/cases/{case_id}/version")
def case_version_route(case_id: str, session: Session = Depends(get_session)):
    return JSONResponse({"version": case_version(session, case_id)})


def _case_action(session: Session, case_id: str, action, ok_text: str) -> RedirectResponse:
    case = session.get(Case, case_id)
    if case is None:
        flash("error", f"Dossier {case_id} introuvable.")
        return back("/dashboard")
    try:
        action(case)
        flash("ok", ok_text)
    except (IllegalTransition, MailError, ValueError) as exc:
        session.rollback()
        flash("error", str(exc))
    return back(f"/cases/{case_id}")


@app.post("/cases/{case_id}/send-first")
def send_first_route(case_id: str, session: Session = Depends(get_session)):
    return _case_action(session, case_id, lambda c: send_first_reminder(session, case_id),
                        "Premier e-mail approuvé et envoyé.")


@app.post("/cases/{case_id}/simulate-reply")
async def simulate_reply_route(case_id: str, request: Request, session: Session = Depends(get_session)):
    form = await request.form()
    body = str(form.get("body", ""))
    upload = form.get("attachment")
    attachment = None
    if upload is not None and getattr(upload, "filename", ""):
        attachment = (Path(upload.filename).name, await upload.read())
    return _case_action(session, case_id, lambda c: simulate_client_reply(session, case_id, body, attachment),
                        "Réponse du client reçue et traitée.")


@app.post("/cases/{case_id}/approve-plan")
def approve_plan_route(case_id: str, session: Session = Depends(get_session)):
    """Approve, then generate and email the acknowledgment of debt right away."""
    case = session.get(Case, case_id)
    if case is None:
        return back("/dashboard")
    try:
        approve_plan(session, case)
    except IllegalTransition as exc:
        flash("error", str(exc))
        return back(f"/cases/{case_id}")
    return _case_action(session, case_id, lambda c: send_acknowledgment(session, case_id),
                        "Plan validé. Reconnaissance de dette envoyée au client pour signature.")


@app.post("/cases/{case_id}/send-ack")
def send_ack_route(case_id: str, session: Session = Depends(get_session)):
    return _case_action(session, case_id, lambda c: send_acknowledgment(session, case_id),
                        "Reconnaissance de dette envoyée au client pour signature.")


@app.post("/cases/{case_id}/confirm-signature/{doc_id}")
def confirm_signature_route(case_id: str, doc_id: int, session: Session = Depends(get_session)):
    return _case_action(session, case_id, lambda c: confirm_signature(session, c, doc_id),
                        "Signature confirmée : le dossier passe en « Accord signé ».")


@app.post("/cases/{case_id}/reject-plan")
def reject_plan_route(case_id: str, session: Session = Depends(get_session)):
    return _case_action(session, case_id, lambda c: reject_plan(session, c),
                        "Plan refusé : le dossier repasse en négociation.")


@app.post("/cases/{case_id}/resume")
def resume_route(case_id: str, session: Session = Depends(get_session)):
    return _case_action(session, case_id, lambda c: clear_manager_flag(session, c),
                        "Réponses automatiques reprises.")


@app.post("/cases/{case_id}/broken")
def broken_route(case_id: str, session: Session = Depends(get_session)):
    return _case_action(session, case_id, lambda c: mark_broken(session, c, "Refus du client, décision du responsable."),
                        "Dossier passé en « Promesse non tenue ».")


@app.post("/cases/{case_id}/installments/{inst_id}/paid")
def installment_paid_route(case_id: str, inst_id: int, session: Session = Depends(get_session)):
    return _case_action(session, case_id, lambda c: confirm_installment(session, c, inst_id),
                        "Paiement de l'échéance confirmé.")


@app.post("/cases/{case_id}/legal-file")
def legal_file_route(case_id: str, session: Session = Depends(get_session)):
    return _case_action(session, case_id, lambda c: prepare_legal_file(session, case_id),
                        "Dossier avocat prêt.")


@app.get("/cases/{case_id}/legal-file")
def legal_file_download(case_id: str, session: Session = Depends(get_session)):
    case = session.get(Case, case_id)
    path = zip_path(case_id) if case else None
    if case is None or case.state != CaseState.LEGAL_READY or not path.exists():
        flash("error", "Le dossier avocat n'est pas encore prêt.")
        return back(f"/cases/{case_id}" if case else "/dashboard")
    return FileResponse(path, filename=path.name, media_type="application/zip")


def lawyer_email(session: Session) -> str:
    return get_setting(session, LAWYER_KEY, settings.lawyer_email).strip().lower()


@app.post("/cases/{case_id}/send-lawyer")
async def send_lawyer_route(case_id: str, request: Request, session: Session = Depends(get_session)):
    """Sent only after the manager ticks the confirmation box."""
    confirmed = (await request.form()).get("confirm") == "yes"
    to = lawyer_email(session)

    def action(case):
        if case.state != CaseState.LEGAL_READY or not zip_path(case_id).exists():
            raise IllegalTransition("Le dossier avocat n'est pas prêt.")
        if not to:
            raise ValueError("Aucun e-mail d'avocat enregistré.")
        if not confirmed:
            raise ValueError("Cochez la confirmation du responsable avant l'envoi.")
        send_to_lawyer(session, case_id, to, zip_path(case_id))

    return _case_action(session, case_id, action, f"Dossier envoyé à l'avocat ({to}).")


@app.post("/cases/{case_id}/lawyer-email")
async def case_lawyer_email(case_id: str, request: Request, session: Session = Depends(get_session)):
    email = str((await request.form()).get("lawyer_email", "")).strip().lower()
    if "@" not in email or "." not in email.split("@")[-1]:
        flash("error", "E-mail invalide.")
    else:
        set_setting(session, LAWYER_KEY, email)
        flash("ok", "E-mail de l'avocat enregistré.")
    return back(f"/cases/{case_id}")


@app.post("/daily-check")
def daily_check_route(session: Session = Depends(get_session)):
    flash_daily(daily_check(session))
    return back("/dashboard")


def flash_daily(lines: list[str]) -> None:
    if not lines:
        flash("ok", "Vérification du jour : rien à signaler.")
    for line in lines:
        flash("error" if "Promesse non tenue" in line or "non envoyée" in line else "ok", line)


@app.post("/cases/{case_id}/paid")
def paid_route(case_id: str, session: Session = Depends(get_session)):
    return _case_action(session, case_id, lambda c: confirm_full_payment(session, c),
                        "Paiement complet confirmé.")


# ---------------------------------------------------------------- Paramètres

@app.get("/settings")
def settings_page(request: Request, session: Session = Depends(get_session)):
    return render(request, session, "settings.html", {
        "limits": load_limits(session),
        "lawyer_email": get_setting(session, LAWYER_KEY, settings.lawyer_email),
        "spent": spent_usd(session), "budget": settings.llm_budget_usd,
        "company_name": settings.company_name, "company_ice": settings.company_ice,
        "legal_sources": sources(session), "legal_dir": str(config.LEGAL_DIR),
        "mail": {"address": settings.gmail_address, "password_set": bool(settings.gmail_app_password),
                 "smtp": f"{settings.smtp_host}:{settings.smtp_port}", "imap": f"{settings.imap_host}:{settings.imap_port}",
                 "allowlist": settings.email_allowlist},
        "messages": take_flash(),
    })


@app.post("/settings/limits")
async def settings_limits(request: Request, session: Session = Depends(get_session)):
    form = await request.form()
    try:
        limits = Limits(int(form.get("max_payments", "")), int(form.get("min_first_pct", "")),
                        int(form.get("max_days", "")))
        save_limits(session, limits)
        flash("ok", "Limites enregistrées.")
    except ValueError:
        flash("error", "Limites invalides.")
    return back("/settings")


@app.post("/settings/legal/upload")
def legal_upload(files: list[UploadFile], session: Session = Depends(get_session)):
    """Add official legal texts to data/legal/, then index them."""
    folder = Path(config.LEGAL_DIR)
    folder.mkdir(parents=True, exist_ok=True)
    for upload in files:
        name = Path(upload.filename or "").name
        if not name:
            continue
        if Path(name).suffix.lower() not in SUPPORTED:
            flash("error", f"{name} : format non pris en charge (PDF, DOCX, TXT ou MD).")
            continue
        _save_upload(upload, folder)
    _flash_legal(reindex(session))
    return back("/settings")


@app.post("/settings/legal/reindex")
def legal_reindex(session: Session = Depends(get_session)):
    _flash_legal(reindex(session))
    return back("/settings")


def _flash_legal(report) -> None:
    flash("ok", f"Textes juridiques : {len(report.indexed)} indexé(s), {len(report.unchanged)} inchangé(s)"
                + (f", {len(report.removed)} retiré(s)." if report.removed else "."))
    for line in report.skipped:
        flash("warn", line)


@app.post("/settings/lawyer")
async def settings_lawyer(request: Request, session: Session = Depends(get_session)):
    email = str((await request.form()).get("lawyer_email", "")).strip().lower()
    if email and ("@" not in email or "." not in email.split("@")[-1]):
        flash("error", "E-mail invalide.")
    else:
        set_setting(session, LAWYER_KEY, email)
        flash("ok", "E-mail de l'avocat enregistré." if email else "E-mail de l'avocat retiré.")
    return back("/settings")


@app.post("/settings/date")
async def settings_date(request: Request, session: Session = Depends(get_session)):
    from datetime import date

    try:
        value = date.fromisoformat(str((await request.form()).get("date", "")))
    except ValueError:
        flash("error", "Date invalide.")
        return back("/settings")
    clock.set_simulated_date(session, value)
    flash("ok", f"Date simulée : {format_date(value)}.")
    flash_daily(daily_check(session))
    return back("/settings")


@app.post("/settings/date/clear")
def settings_date_clear(session: Session = Depends(get_session)):
    clock.set_simulated_date(session, None)
    flash("ok", "Retour à la vraie date.")
    flash_daily(daily_check(session))
    return back("/settings")
