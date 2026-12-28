"""Application date. All business logic must call today(), never date.today()."""

from datetime import date

from sqlmodel import Session

from app.models import Setting

SIMULATED_KEY = "simulated_date"
_simulated: date | None = None


def today() -> date:
    return _simulated or date.today()


def is_simulated() -> bool:
    return _simulated is not None


def set_simulated_date(session: Session, value: date | None) -> None:
    """Set (or clear with None) the simulated date and persist it."""
    global _simulated
    _simulated = value
    row = session.get(Setting, SIMULATED_KEY)
    if value is None:
        if row:
            session.delete(row)
    elif row:
        row.value = value.isoformat()
        session.add(row)
    else:
        session.add(Setting(key=SIMULATED_KEY, value=value.isoformat()))
    session.commit()


def load_simulated_date(session: Session) -> None:
    """Restore the simulated date stored in the database (called at startup)."""
    global _simulated
    row = session.get(Setting, SIMULATED_KEY)
    _simulated = date.fromisoformat(row.value) if row else None


def now():
    """Timestamp for stored messages: the simulated day (if any) with the real time of day, in UTC."""
    from datetime import datetime, timezone

    real = datetime.now(timezone.utc)
    return datetime.combine(_simulated, real.timetz()) if _simulated else real
