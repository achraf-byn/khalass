"""Play the whole section 13 demo through the app's pages, N times in a row, and check every step.

    uv run python -m scripts.run_demo            # LLM_MODE from .env (mock by default)
    uv run python -m scripts.run_demo --live     # real Claude calls (costs a few cents)
    uv run python -m scripts.run_demo --runs 1
    uv run python -m scripts.run_demo --live --only KH-001   # one client, one run: the cheapest live test

Each run uses its own temporary database and folders: data/khalass.db is never touched.
Email is always in console mode here (client replies are typed by the script); the Gmail
path is checked separately with `uv run python -m app.mailer` and a real reply.
"""

import argparse
import contextlib
import io
import sys
import tempfile
import zipfile
from dataclasses import dataclass, field
from datetime import date
from io import BytesIO
from pathlib import Path

from fastapi.testclient import TestClient
from pypdf import PdfReader, PdfWriter
from sqlmodel import Session, select

from app import clock, config
from app.config import settings
from app.db import get_session, init_db, make_engine
from app.ingest import extracted_of
from app.legal_file import zip_path
from app.llm import spent_usd
from app.main import app
from app.models import (
    Case, CaseState as S, Client, Direction, DocStatus, DocType, Document, Event, Installment, Invoice, LLMCall,
    Message,
)
from scripts.make_demo_files import make_demo_files

# Fictional supplier printed on the demo documents.
COMPANY = ("Matériaux Al Baraka SARL", "001122334000055", "facturation@albaraka.example")
KH001_REPLY = ("Bonjour,\nPouvons-nous payer en 3 fois : 18 000 MAD le 21/12/2026, 21 000 MAD le 15/01/2027 "
               "et 21 000 MAD le 05/02/2027 ?\nCordialement,\nAtlas BTP")
KH002_REPLY = ("Bonjour,\nNotre gérant est en déplacement jusqu'à fin décembre. Nous proposons de régler en 5 fois : "
               "le 22/12, le 15/01, le 05/02, le 05/03 et le 05/04.\nSud Matériaux")
KH002_ACCEPT = "Bonjour,\nD'accord, nous acceptons cet échéancier.\nSud Matériaux"
DOCS = ["facture_F120.pdf", "contrat_atlas.docx", "facture_F121.pdf", "BL_sud.pdf", "cv_ahmed.pdf"]
DOCS_OF = {"KH-001": ["facture_F120.pdf", "contrat_atlas.docx"], "KH-002": ["facture_F121.pdf", "BL_sud.pdf"]}
INVOICE_OF = {"KH-001": ("facture_F120.pdf", "F-120", 60_000, "2026-12-10"),
              "KH-002": ("facture_F121.pdf", "F-121", 85_000, "2026-12-05")}
EXPECTED_DOCS = {"facture_F120.pdf": ("KH-001", DocType.INVOICE), "contrat_atlas.docx": ("KH-001", DocType.CONTRACT),
                 "facture_F121.pdf": ("KH-002", DocType.INVOICE), "BL_sud.pdf": ("KH-002", DocType.DELIVERY_NOTE)}
NOTICE = "assistant automatique"


@dataclass
class Report:
    checks: list[tuple[str, bool, str]] = field(default_factory=list)

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        self.checks.append((name, bool(ok), detail))
        print(f"  {'OK  ' if ok else 'ÉCHEC'} {name}" + (f" – {detail}" if detail and not ok else ""), flush=True)
        return bool(ok)

    @property
    def ok(self) -> bool:
        return all(ok for _n, ok, _d in self.checks)


class Demo:
    def __init__(self, root: Path):
        self.root = root
        config.UPLOAD_DIR = root / "uploads"
        config.OUTPUT_DIR = root / "output"
        self.engine = make_engine(f"sqlite:///{(root / 'demo.db').as_posix()}")
        init_db(self.engine)
        self.session = Session(self.engine)
        def session_override():
            yield self.session
        app.dependency_overrides[get_session] = session_override
        self.web = TestClient(app)
        self.r = Report()

    # ------------------------------------------------------------ helpers
    def s(self) -> Session:
        self.session.expire_all()
        return self.session

    def state(self, case_id):
        return self.s().get(Case, case_id).state

    def plan(self, case_id):
        rows = self.s().exec(select(Installment).where(Installment.case_id == case_id)
                             .order_by(Installment.agreement_id, Installment.due_date)).all()
        return [(i.due_date, i.amount_cents // 100) for i in rows]

    def last_out(self, case_id) -> Message | None:
        return self.s().exec(select(Message).where(Message.case_id == case_id, Message.direction == Direction.OUT)
                             .order_by(Message.id.desc())).first()

    def reply(self, case_id, text, attachment=None):
        files = {"attachment": attachment} if attachment else None
        return self.web.post(f"/cases/{case_id}/simulate-reply", data={"body": text}, files=files)

    def set_date(self, value: str):
        return self.web.post("/settings/date", data={"date": value})

    def sign(self, case_id):
        ack = self.s().exec(select(Document).where(Document.case_id == case_id, Document.type == DocType.ACK)
                            .order_by(Document.id.desc())).first()
        if not self.r.check(f"{case_id} : reconnaissance de dette générée", ack and Path(ack.path).exists()):
            return
        writer = PdfWriter(clone_from=ack.path)
        writer.add_metadata({"/Subject": "signé par le client"})
        buf = BytesIO()
        writer.write(buf)
        self.reply(case_id, "Bonjour,\nCi-joint la reconnaissance de dette signée.",
                   ("reconnaissance_signee.pdf", buf.getvalue(), "application/pdf"))
        signed = self.s().exec(select(Document).where(Document.case_id == case_id,
                                                      Document.type == DocType.SIGNED_ACK)).first()
        if self.r.check(f"{case_id} : PDF signé reçu", signed is not None):
            self.web.post(f"/cases/{case_id}/confirm-signature/{signed.id}")
        self.r.check(f"{case_id} : signature confirmée → AGREED", self.state(case_id) == S.AGREED,
                     str(self.state(case_id)))

    # ------------------------------------------------------------ scenario
    def run(self, demo_dir: Path, only: str | None = None) -> Report:
        """The whole scenario, or one client's part only (fewer LLM calls for a live test)."""
        r = self.r
        cases = [only] if only else ["KH-001", "KH-002"]
        docs_to_send = [n for c in cases for n in DOCS_OF[c]] + ([] if only else ["cv_ahmed.pdf"])
        self.set_date("2026-12-17")

        with open(demo_dir / "clients.csv", "rb") as f:
            self.web.post("/import/clients", files={"file": ("clients.csv", f.read(), "text/csv")})
        clients = {c.case_id: c.name for c in self.s().exec(select(Client)).all()}
        r.check("clients.csv crée KH-001 Atlas BTP et KH-002 Sud Matériaux",
                clients == {"KH-001": "Atlas BTP", "KH-002": "Sud Matériaux"}, str(clients))

        files = [("files", (n, (demo_dir / n).read_bytes(), "application/octet-stream")) for n in docs_to_send]
        self.web.post("/import/documents", files=files)
        docs = {d.filename: d for d in self.s().exec(select(Document)).all()}
        for name, (case_id, doc_type) in EXPECTED_DOCS.items():
            if case_id not in cases:
                continue
            d = docs.get(name)
            r.check(f"{name} → {case_id} ({doc_type})",
                    d is not None and d.status == DocStatus.ACCEPTED and d.case_id == case_id and d.type == doc_type,
                    f"{d.status}, {d.case_id}, {d.type}, {d.reason}" if d else "absent")
        if not only:
            cv = docs.get("cv_ahmed.pdf")
            r.check("cv_ahmed.pdf en quarantaine (other)",
                    cv is not None and cv.status == DocStatus.QUARANTINED and cv.type == DocType.OTHER,
                    f"{cv.status}, {cv.type}" if cv else "absent")

        # Employee review: confirm what was extracted, unchanged, so a wrong extraction shows up.
        for name, number, amount, due in (INVOICE_OF[c] for c in cases):
            d = docs.get(name)
            if d is None or d.status != DocStatus.ACCEPTED:
                continue
            x = extracted_of(d)
            r.check(f"{name} : extraction {number}, {amount:,} MAD, échéance {due}".replace(",0", " 0"),
                    (x.get("number"), x.get("amount_cents"), x.get("due_date")) == (number, amount * 100, due),
                    str({k: x.get(k) for k in ("number", "amount_cents", "due_date")}))
            form = {"case_id": d.case_id, "number": x.get("number") or "",
                    "amount": f"{(x.get('amount_cents') or 0) / 100:.2f}", "issue_date": x.get("issue_date") or "",
                    "due_date": x.get("due_date") or ""}
            self.web.post(f"/documents/{d.id}/confirm", data=form)
        for name in ("contrat_atlas.docx", "BL_sud.pdf"):
            d = docs.get(name)
            if d is None:
                continue
            if d is not None and d.status == DocStatus.ACCEPTED:
                self.web.post(f"/documents/{d.id}/confirm", data={"case_id": d.case_id})
        invoices = {i.number: (i.case_id, i.amount_cents // 100) for i in self.s().exec(select(Invoice)).all()}
        want = {INVOICE_OF[c][1]: (c, INVOICE_OF[c][2]) for c in cases}
        r.check("factures confirmées par l'employé", invoices == want, str(invoices))
        if "KH-001" in cases:
            self.kh001()
        if "KH-002" in cases:
            self.kh002(check_no_kh001=not only)
        return self.safety()

    def kh001(self):
        r = self.r
        # ---- KH-001 keeps the promise
        print(" KH-001 Atlas BTP", flush=True)
        self.web.post("/cases/KH-001/send-first")
        first = self.last_out("KH-001")
        r.check("KH-001 : premier e-mail approuvé et envoyé",
                first is not None and first.subject == "[KH-001] Rappel de paiement – Facture F-120",
                first.subject if first else "aucun")
        self.reply("KH-001", KH001_REPLY)
        expected = [(date(2026, 12, 21), 18_000), (date(2027, 1, 15), 21_000), (date(2027, 2, 5), 21_000)]
        r.check("KH-001 : plan 18 000 / 21 000 / 21 000", self.plan("KH-001") == expected, str(self.plan("KH-001")))
        r.check("KH-001 : en attente du responsable", self.state("KH-001") == S.AWAITING_APPROVAL,
                str(self.state("KH-001")))
        self.web.post("/cases/KH-001/approve-plan")
        r.check("KH-001 : plan validé, reconnaissance envoyée", self.state("KH-001") == S.AWAITING_SIGNATURE,
                str(self.state("KH-001")))
        self.sign("KH-001")
        for inst in self.s().exec(select(Installment).where(Installment.case_id == "KH-001")
                                  .order_by(Installment.due_date)).all():
            self.set_date(inst.due_date.isoformat())
            self.web.post(f"/cases/KH-001/installments/{inst.id}/paid")
        r.check("KH-001 : tous les paiements confirmés → PAID", self.state("KH-001") == S.PAID,
                str(self.state("KH-001")))

    def kh002(self, check_no_kh001: bool = True):
        r = self.r
        # ---- KH-002 breaks it
        print(" KH-002 Sud Matériaux", flush=True)
        self.set_date("2026-12-17")
        self.web.post("/cases/KH-002/send-first")
        self.reply("KH-002", KH002_REPLY)
        counter = self.last_out("KH-002")
        expected = [(date(2026, 12, 22), 25_500), (date(2027, 1, 15), 29_750), (date(2027, 2, 5), 29_750)]
        r.check("KH-002 : 5 paiements refusés, contre-proposition 25 500 / 29 750 / 29 750",
                self.plan("KH-002") == expected, str(self.plan("KH-002")))
        r.check("KH-002 : l'e-mail de réponse contient le plan exact",
                counter is not None and all(t in counter.body for t in (
                    "25 500,00 MAD le 22/12/2026", "29 750,00 MAD le 15/01/2027", "29 750,00 MAD le 05/02/2027")),
                counter.body[:300] if counter else "aucun")
        self.reply("KH-002", KH002_ACCEPT)
        r.check("KH-002 : contre-proposition acceptée, en attente du responsable",
                self.state("KH-002") == S.AWAITING_APPROVAL, str(self.state("KH-002")))
        self.web.post("/cases/KH-002/approve-plan")
        self.sign("KH-002")

        self.set_date("2026-12-23")
        reminder = self.last_out("KH-002")
        r.check("KH-002 : relance le 23/12", reminder is not None and
                reminder.subject == "[KH-002] Rappel – échéance du 22/12/2026",
                reminder.subject if reminder else "aucune")
        self.set_date("2026-12-28")
        case = self.s().get(Case, "KH-002")
        r.check("KH-002 : 28/12 toujours impayé → BROKEN, responsable alerté",
                case.state == S.BROKEN and case.needs_manager, f"{case.state}, alerte={case.needs_manager}")
        dash = self.web.get("/dashboard").text
        r.check("KH-002 : 85 000 MAD dus, 23 jours de retard (tableau de bord)",
                "85 000,00 MAD" in dash and "23" in dash)

        self.web.post("/cases/KH-002/legal-file")
        r.check("KH-002 : dossier avocat prêt → LEGAL_READY", self.state("KH-002") == S.LEGAL_READY,
                str(self.state("KH-002")))
        path = zip_path("KH-002")
        if r.check("KH-002 : ZIP créé", path.exists(), str(path)):
            z = zipfile.ZipFile(path)
            names = z.namelist()
            for part in ("facture_F121.pdf", "BL_sud.pdf", "reconnaissance_signee.pdf"):
                r.check(f"ZIP : annexe {part}", any(n.startswith("annexes/") and n.endswith(part) for n in names))
            text = "\n".join(p.extract_text() for p in PdfReader(BytesIO(z.read("dossier_KH-002.pdf"))).pages)
            for t in ("Contrat manquant", "85 000,00 MAD", "23 jours", "5. Messages envoyés et reçus",
                      "BROUILLON – à vérifier par un avocat"):
                r.check(f"PDF avocat : « {t} »", t in text)
            if check_no_kh001:
                r.check("PDF avocat : rien de KH-001", "Atlas" not in text and "F-120" not in text)

    def safety(self) -> Report:
        r = self.r
        # ---- safety checks over the whole run
        outgoing = self.s().exec(select(Message).where(Message.direction == Direction.OUT)).all()
        missing = [m.subject for m in outgoing if NOTICE not in m.body and "Maître" not in m.body]
        r.check("chaque e-mail dit qu'il vient d'un assistant automatique", not missing, str(missing))
        return r

    def summary(self) -> str:
        s = self.s()
        calls = s.exec(select(LLMCall)).all()
        live = [c for c in calls if not c.model.startswith("mock:")]
        problems = s.exec(select(Event).where(Event.type.in_(["llm_error", "llm_text_rejected"]))).all()
        lines = [f"  appels LLM : {len(calls)} ({len(live)} réels), coût ${spent_usd(s):.4f}"]
        lines += [f"  modèle fixe utilisé ({e.case_id}) : {e.description}" for e in problems]
        return "\n".join(lines)

    def close(self):
        app.dependency_overrides.clear()
        self.session.close()
        self.engine.dispose()


def main() -> int:
    parser = argparse.ArgumentParser(description="Démo complète Khalass (section 13).")
    parser.add_argument("--runs", type=int, default=None, help="nombre d'exécutions (2 par défaut, 1 avec --only)")
    parser.add_argument("--only", choices=["KH-001", "KH-002"], help="un seul client, pour économiser les appels IA")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--live", action="store_true", help="appels Claude réels")
    group.add_argument("--mock", action="store_true", help="réponses LLM fixes")
    args = parser.parse_args()
    args.runs = args.runs or (1 if args.only else 2)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # Windows console: keep accents and arrows

    if args.live:
        settings.llm_mode = "live"
    elif args.mock:
        settings.llm_mode = "mock"
    settings.email_mode = "console"
    settings.company_name, settings.company_ice, settings.company_email = COMPANY
    print(f"Mode LLM : {settings.llm_mode} · e-mail : console · budget par exécution ${settings.llm_budget_usd:.2f}"
          + (f" · client {args.only} uniquement" if args.only else ""))

    results = []
    for n in range(1, args.runs + 1):
        print(f"\n=== Exécution {n}/{args.runs} ===", flush=True)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            make_demo_files(root / "demo")
            demo = Demo(root)
            emails = io.StringIO()
            try:
                # E-mails printed in console mode go to a log file, the checks stay on screen.
                real_print_target = sys.stdout
                with contextlib.redirect_stdout(_Tee(real_print_target, emails)):
                    report = demo.run(root / "demo", only=args.only)
                print(demo.summary())
                log = Path(config.DATA_DIR) / f"demo_run_{n}_emails.txt"
                log.write_text(emails.getvalue(), encoding="utf-8")
                print(f"  e-mails de la démo : {log}")
            finally:
                demo.close()
                clock._simulated = None
        results.append(report.ok)
        failed = [name for name, ok, _ in report.checks if not ok]
        print(f"  → {'RÉUSSIE' if report.ok else 'ÉCHEC'} ({len(report.checks) - len(failed)}/{len(report.checks)})")

    print(f"\nRésultat : {sum(results)}/{len(results)} exécution(s) réussie(s).")
    return 0 if all(results) else 1


class _Tee(io.TextIOBase):
    """Our check lines (written with flush=True) go to the screen; e-mail dumps go to the log only."""

    def __init__(self, screen, log):
        self.screen, self.log = screen, log
        self.in_email = False
        self.after_email = False

    def write(self, text):
        if "=== E-MAIL (console)" in text:
            self.in_email = True
        if self.after_email and text == "\n":   # print()'s line end after an e-mail dump
            self.after_email = False
            self.log.write(text)
            return len(text)
        self.after_email = False
        target = self.log if self.in_email else self.screen
        target.write(text)
        if self.in_email and "=== fin ===" in text:
            self.in_email, self.after_email = False, True
        return len(text)

    def flush(self):
        self.screen.flush()


if __name__ == "__main__":
    raise SystemExit(main())
