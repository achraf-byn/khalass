"""The scripted section 13 demo passes in mock mode (the same script runs it live)."""

from app import clock
from app.config import settings
from scripts.make_demo_files import make_demo_files
from scripts.run_demo import COMPANY, Demo


def test_full_demo_passes_in_mock_mode(tmp_path, monkeypatch):
    from app import config

    monkeypatch.setattr(config, "UPLOAD_DIR", config.UPLOAD_DIR)   # restored after Demo changes them
    monkeypatch.setattr(config, "OUTPUT_DIR", config.OUTPUT_DIR)
    monkeypatch.setattr(settings, "company_name", COMPANY[0])
    monkeypatch.setattr(settings, "company_ice", COMPANY[1])
    monkeypatch.setattr(settings, "company_email", COMPANY[2])
    make_demo_files(tmp_path / "demo")
    demo = Demo(tmp_path)
    try:
        report = demo.run(tmp_path / "demo")
    finally:
        demo.close()
        clock._simulated = None
    failed = [(n, d) for n, ok, d in report.checks if not ok]
    assert not failed and len(report.checks) >= 38
