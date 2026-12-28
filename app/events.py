"""Timeline events. Every important action is logged here."""

from sqlmodel import Session

from app import clock
from app.models import Event


def log_event(session: Session, case_id: str | None, type: str, description: str) -> Event:
    """Add an event stamped with the application date. The caller commits."""
    ev = Event(case_id=case_id, type=type, description=description, app_date=clock.today())
    session.add(ev)
    return ev
