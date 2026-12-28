"""Generate the fictional demo files of section 13 into data/demo/.

Usage:  uv run python scripts/make_demo_files.py [output_dir]

All names, ICEs and emails are fictional. Set COMPANY_NAME / COMPANY_ICE / COMPANY_EMAIL
in .env to the SUPPLIER values below so the supplier is never matched as a client.
"""

import csv
import sys
from pathlib import Path

from docx import Document as DocxDocument
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas

DEFAULT_OUT = Path(__file__).resolve().parent.parent / "data" / "demo"

SUPPLIER = {
    "name": "Matériaux Al Baraka SARL",
    "ice": "001122334000055",
    "email": "facturation@albaraka.example",
    "address": "12, rue des Orangers, Casablanca",
}
CLIENTS = [
    {"name": "Atlas BTP", "ice": "001525478000032", "email": "comptabilite@atlasbtp.example", "language": "fr"},
    {"name": "Sud Matériaux", "ice": "002187634000071", "email": "finance@sudmateriaux.example", "language": "fr"},
]
ATLAS, SUD = CLIENTS


def _pdf(path: Path, lines: list[str]) -> None:
    c = canvas.Canvas(str(path), pagesize=A4)
    _w, h = A4
    y = h - 60
    for line in lines:
        if line.startswith("# "):
            c.setFont("Helvetica-Bold", 16)
            line = line[2:]
        else:
            c.setFont("Helvetica", 11)
        c.drawString(50, y, line)
        y -= 20
    c.save()


def _parties(client: dict) -> list[str]:
    return [
        f"Fournisseur : {SUPPLIER['name']}",
        f"{SUPPLIER['address']}",
        f"ICE : {SUPPLIER['ice']}   E-mail : {SUPPLIER['email']}",
        "",
        f"Client : {client['name']}",
        f"ICE : {client['ice']}   E-mail : {client['email']}",
        "",
    ]


def make_invoice(path: Path, number: str, client: dict, issue: str, due: str, items, ht: str, tva: str, total: str) -> None:
    lines = [f"# FACTURE N° {number}", ""] + _parties(client)
    lines += [f"Date de facture : {issue}", f"Date d'échéance : {due}", "", "Désignation / Montant HT"]
    lines += [f"- {label} : {amount} MAD" for label, amount in items]
    lines += ["", f"Total HT : {ht} MAD", f"TVA 20 % : {tva} MAD", f"TOTAL TTC : {total} MAD", "", "Paiement par virement à 30 jours."]
    _pdf(path, lines)


def make_delivery_note(path: Path) -> None:
    lines = ["# BON DE LIVRAISON N° BL-0457", ""] + _parties(SUD)
    lines += [
        "Date de livraison : 28/10/2026",
        "Référence facture : F-121",
        "",
        "- Ciment CPJ 45, 400 sacs",
        "- Fer à béton 12 mm, 6 tonnes",
        "",
        "Marchandise reçue en bon état.",
        "Signature et cachet du client : Sud Matériaux (reçu par M. Karim)",
    ]
    _pdf(path, lines)


def make_cv(path: Path) -> None:
    _pdf(path, [
        "# Ahmed Benali - Curriculum Vitae",
        "",
        "Comptable junior",
        "E-mail : ahmed.benali@mail.example   Tél : 06 00 00 00 00",
        "",
        "Formation : Licence en gestion, 2024",
        "Expérience : stage de 6 mois en cabinet comptable",
        "Langues : arabe, français, anglais",
    ])


def make_contract(path: Path) -> None:
    doc = DocxDocument()
    doc.add_heading("Contrat de fourniture de matériaux", level=1)
    doc.add_paragraph(
        f"Entre {SUPPLIER['name']}, ICE {SUPPLIER['ice']}, e-mail {SUPPLIER['email']}, "
        "ci-après « le Fournisseur »,"
    )
    doc.add_paragraph(
        f"et {ATLAS['name']}, ICE {ATLAS['ice']}, e-mail {ATLAS['email']}, ci-après « le Client »."
    )
    doc.add_paragraph("Contrat n° C-2026-031, signé à Casablanca le 01/09/2026.")
    doc.add_paragraph(
        "Article 1 : Le Fournisseur livre au Client des matériaux de construction selon les bons de commande."
    )
    doc.add_paragraph("Article 2 : Les factures sont payables à 30 jours à compter de leur date d'émission.")
    doc.add_paragraph("Signatures des deux parties.")
    doc.save(str(path))


def make_clients_csv(path: Path) -> None:
    with path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=["name", "ice", "email", "language"])
        writer.writeheader()
        writer.writerows(CLIENTS)


def make_demo_files(out_dir: Path = DEFAULT_OUT) -> list[Path]:
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    make_clients_csv(out_dir / "clients.csv")
    make_invoice(
        out_dir / "facture_F120.pdf", "F-120", ATLAS, "10/11/2026", "10/12/2026",
        [("Parpaings 20x20x50, 8 000 unités", "30 000,00"), ("Ciment CPJ 45, 500 sacs", "20 000,00")],
        "50 000,00", "10 000,00", "60 000,00",
    )
    make_contract(out_dir / "contrat_atlas.docx")
    make_invoice(
        out_dir / "facture_F121.pdf", "F-121", SUD, "05/11/2026", "05/12/2026",
        [("Ciment CPJ 45, 400 sacs", "35 000,00"), ("Fer à béton 12 mm, 6 tonnes", "35 833,33")],
        "70 833,33", "14 166,67", "85 000,00",
    )
    make_delivery_note(out_dir / "BL_sud.pdf")
    make_cv(out_dir / "cv_ahmed.pdf")
    return sorted(out_dir.iterdir())


if __name__ == "__main__":
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_OUT
    for p in make_demo_files(target):
        print(f"créé : {p}")
