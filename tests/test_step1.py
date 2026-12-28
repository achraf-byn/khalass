from datetime import date
from pathlib import Path

import pandas as pd
import pytest
from sqlalchemy.exc import IntegrityError
from sqlmodel import select

from app import clock
from app.events import log_event
from app.ingest import import_clients, normalize_ice
from app.models import Case, CaseState, Client, Event, Invoice
from scripts.make_demo_files import make_demo_files


@pytest.fixture
def demo_dir(tmp_path) -> Path:
    make_demo_files(tmp_path)
    return tmp_path


def test_demo_files_created(demo_dir):
    names = {p.name for p in demo_dir.iterdir()}
    assert names == {
        "clients.csv", "facture_F120.pdf", "contrat_atlas.docx",
        "facture_F121.pdf", "BL_sud.pdf", "cv_ahmed.pdf",
    }


def test_import_clients_csv_creates_two_cases(session, demo_dir):
    result = import_clients(session, demo_dir / "clients.csv")
    assert result.created == ["KH-001", "KH-002"]
    assert result.skipped == []

    clients = {c.case_id: c for c in session.exec(select(Client)).all()}
    assert clients["KH-001"].name == "Atlas BTP"
    assert clients["KH-002"].name == "Sud Matériaux"
    # leading zeros kept
    assert clients["KH-001"].ice == "001525478000032"
    assert clients["KH-002"].ice == "002187634000071"

    cases = session.exec(select(Case)).all()
    assert {c.case_id for c in cases} == {"KH-001", "KH-002"}
    assert all(c.state == CaseState.PENDING for c in cases)
    events = session.exec(select(Event).where(Event.type == "case_created")).all()
    assert len(events) == 2


def test_reimport_does_not_duplicate(session, demo_dir):
    import_clients(session, demo_dir / "clients.csv")
    result = import_clients(session, demo_dir / "clients.csv")
    assert result.created == []
    assert len(result.skipped) == 2
    assert len(session.exec(select(Case)).all()) == 2


def test_case_ids_never_reused(session, tmp_path):
    (tmp_path / "a.csv").write_text("name,ice,email,language\nA,000000000000001,a@x.example,fr\n", encoding="utf-8")
    (tmp_path / "b.csv").write_text("name,ice,email,language\nB,000000000000002,b@x.example,en\n", encoding="utf-8")
    assert import_clients(session, tmp_path / "a.csv").created == ["KH-001"]
    assert import_clients(session, tmp_path / "b.csv").created == ["KH-002"]


def test_excel_numeric_ice_is_padded_with_warning(session, tmp_path):
    path = tmp_path / "clients.xlsx"
    pd.DataFrame(
        [{"name": "Atlas BTP", "ice": 1525478000032, "email": "a@x.example", "language": "fr"}]
    ).to_excel(path, index=False)
    result = import_clients(session, path)
    client = session.exec(select(Client)).one()
    assert client.ice == "001525478000032"
    assert any("Vérifiez" in w for w in result.warnings)


def test_normalize_ice():
    assert normalize_ice("001525478000032") == ("001525478000032", False)
    assert normalize_ice(1525478000032) == ("001525478000032", True)
    assert normalize_ice("1525478000032.0") == ("001525478000032", True)
    assert normalize_ice("") == (None, False)


def test_company_ice_is_never_a_client(session, tmp_path):
    path = tmp_path / "c.csv"
    path.write_text(
        "name,ice,email,language\nNous-mêmes,001122334000055,autre@x.example,fr\n", encoding="utf-8"
    )
    result = import_clients(session, path)
    assert result.created == []
    assert session.exec(select(Client)).all() == []


def test_missing_columns_rejected(session, tmp_path):
    path = tmp_path / "bad.csv"
    path.write_text("name,email\nA,a@x.example\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Colonnes manquantes"):
        import_clients(session, path)


def test_simulated_clock_and_event_date(session):
    clock.set_simulated_date(session, date(2026, 12, 28))
    assert clock.today() == date(2026, 12, 28)
    assert clock.is_simulated()

    clock._simulated = None
    clock.load_simulated_date(session)  # restored from the Setting table
    assert clock.today() == date(2026, 12, 28)

    ev = log_event(session, None, "test", "x")
    session.commit()
    assert ev.app_date == date(2026, 12, 28)

    clock.set_simulated_date(session, None)
    assert not clock.is_simulated()
    assert clock.today() == date.today()


def test_foreign_keys_enforced(session):
    session.add(Invoice(case_id="KH-999", number="F-1", amount_cents=100, due_date=date(2026, 12, 1)))
    with pytest.raises(IntegrityError):
        session.commit()
