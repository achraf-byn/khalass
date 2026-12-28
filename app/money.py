"""Money helpers. Amounts are integer centimes everywhere."""

from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation


def to_cents(text: str | None) -> int | None:
    """'18000' or '18000.50' (MAD) -> centimes. None if missing or invalid."""
    if text is None:
        return None
    try:
        value = Decimal(str(text).strip().replace(" ", "").replace(" ", ""))
    except InvalidOperation:
        return None
    if value <= 0:
        return None
    return int((value * 100).quantize(Decimal("1")))


def format_mad(cents: int, lang: str = "fr") -> str:
    whole, cent = divmod(cents, 100)
    grouped = f"{whole:,}"
    if lang == "en":
        return f"MAD {grouped}.{cent:02d}"
    return f"{grouped.replace(',', ' ')},{cent:02d} MAD"


def format_date(d: date) -> str:
    return d.strftime("%d/%m/%Y")


def local_time(dt: datetime, fmt: str = "%d/%m/%Y %H:%M") -> str:
    """Timestamps are stored in UTC (SQLite drops the timezone): show them in local time."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone().strftime(fmt)


def short_mad(cents: int) -> str:
    """Compact amount for charts: 85000 MAD -> "85k", 2300 MAD -> "2,3k", 450 MAD -> "450"."""
    mad = cents / 100
    if mad >= 10_000:
        return f"{mad / 1000:.0f}k"
    if mad >= 1_000:
        return f"{mad / 1000:.1f}k".replace(".", ",").replace(",0k", "k")
    return f"{mad:.0f}"
