"""Settings read from the environment (.env). Defaults let the app start with no keys."""

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
DEMO_DIR = DATA_DIR / "demo"
UPLOAD_DIR = DATA_DIR / "uploads"
OUTPUT_DIR = DATA_DIR / "output"
DB_PATH = DATA_DIR / "khalass.db"
LEGAL_DIR = DATA_DIR / "legal"          # official legal texts you provide (.pdf .docx .txt .md)

load_dotenv(BASE_DIR / ".env", encoding="utf-8")

# USD per million tokens: (input, output)
MODEL_PRICES = {
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-sonnet-5-5": (2.00, 10.00),
}


def _env(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


def _env_list(name: str) -> list[str]:
    return [x.strip().lower() for x in _env(name).split(",") if x.strip()]


@dataclass
class Settings:
    anthropic_api_key: str = field(default_factory=lambda: _env("ANTHROPIC_API_KEY"), repr=False)
    model_fast: str = field(default_factory=lambda: _env("MODEL_FAST", "claude-haiku-5-5"))
    model_negotiate: str = field(default_factory=lambda: _env("MODEL_NEGOTIATE", "claude-sonnet-5-5"))
    llm_mode: str = field(default_factory=lambda: _env("LLM_MODE", "mock") or "mock")
    llm_budget_usd: float = field(default_factory=lambda: float(_env("LLM_BUDGET_USD", "2.50") or "2.50"))

    email_mode: str = field(default_factory=lambda: _env("EMAIL_MODE", "console") or "console")
    gmail_address: str = field(default_factory=lambda: _env("GMAIL_ADDRESS"))
    gmail_app_password: str = field(default_factory=lambda: _env("GMAIL_APP_PASSWORD"), repr=False)
    email_allowlist: list[str] = field(default_factory=lambda: _env_list("EMAIL_ALLOWLIST"))
    # Mail servers: Gmail by default; any provider with SMTP + IMAP works (Outlook, OVH, IONOS...).
    smtp_host: str = field(default_factory=lambda: _env("SMTP_HOST", "smtp.gmail.com") or "smtp.gmail.com")
    smtp_port: int = field(default_factory=lambda: int(_env("SMTP_PORT", "465") or "465"))
    imap_host: str = field(default_factory=lambda: _env("IMAP_HOST", "imap.gmail.com") or "imap.gmail.com")
    imap_port: int = field(default_factory=lambda: int(_env("IMAP_PORT", "993") or "993"))

    company_name: str = field(default_factory=lambda: _env("COMPANY_NAME"))
    company_ice: str = field(default_factory=lambda: _env("COMPANY_ICE"))
    company_email: str = field(default_factory=lambda: _env("COMPANY_EMAIL").lower())
    lawyer_email: str = field(default_factory=lambda: _env("LAWYER_EMAIL"))


settings = Settings()
