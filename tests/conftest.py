import pytest
from sqlmodel import Session

from app import clock
from app.config import settings
from app.db import init_db, make_engine


@pytest.fixture(autouse=True)
def offline_modes(monkeypatch):
    """Tests never call the live LLM and never send real email, whatever .env says."""
    monkeypatch.setattr(settings, "llm_mode", "mock")
    monkeypatch.setattr(settings, "email_mode", "console")
    monkeypatch.setattr(settings, "anthropic_api_key", "")


@pytest.fixture
def session(monkeypatch):
    monkeypatch.setattr(settings, "company_ice", "001122334000055")
    monkeypatch.setattr(settings, "company_email", "facturation@albaraka.example")
    monkeypatch.setattr(settings, "company_name", "Matériaux Al Baraka SARL")
    eng = make_engine("sqlite://")
    init_db(eng)
    with Session(eng) as s:
        yield s
    clock._simulated = None
