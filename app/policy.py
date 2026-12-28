"""Manager limits for payment plans. Pure Python, no LLM calls.

A plan is a list of (due_date, amount_cents), in payment order.
"""

from dataclasses import asdict, dataclass
from datetime import date, timedelta

from sqlmodel import Session

from app.models import Setting

Plan = list[tuple[date, int]]


@dataclass(frozen=True)
class Limits:
    max_payments: int = 3       # including the first one
    min_first_pct: int = 30     # first payment, % of the total
    max_days: int = 60          # last payment at most N days after the proposal date


SETTING_PREFIX = "policy."


def load_limits(session: Session) -> Limits:
    """Read the limits from the Setting table; missing keys use the defaults."""
    values = {}
    for name in asdict(Limits()):
        row = session.get(Setting, SETTING_PREFIX + name)
        if row:
            values[name] = int(row.value)
    return Limits(**values)


def save_limits(session: Session, limits: Limits) -> None:
    if limits.max_payments < 1 or not 0 <= limits.min_first_pct <= 100 or limits.max_days < 1:
        raise ValueError("Limites invalides.")
    for name, value in asdict(limits).items():
        key = SETTING_PREFIX + name
        row = session.get(Setting, key) or Setting(key=key, value="")
        row.value = str(value)
        session.add(row)
    session.commit()


def validate_plan(total: int, plan: Plan, today: date, limits: Limits = Limits()) -> list[str]:
    """Return the list of broken rules, in French. An empty list means the plan is valid."""
    errors: list[str] = []
    if total <= 0:
        return ["Le montant dû doit être positif."]
    if not plan:
        return ["L'échéancier est vide."]

    if len(plan) > limits.max_payments:
        errors.append(f"{len(plan)} paiements proposés, maximum {limits.max_payments}.")
    if any(amount <= 0 for _, amount in plan):
        errors.append("Chaque paiement doit être positif.")
    dates = [d for d, _ in plan]
    if dates[0] < today:
        errors.append("Le premier paiement ne peut pas être dans le passé.")
    if any(b <= a for a, b in zip(dates, dates[1:])):
        errors.append("Les dates doivent être dans l'ordre et toutes différentes.")
    first = plan[0][1]
    if first * 100 < total * limits.min_first_pct:
        errors.append(f"Le premier paiement doit être au moins {limits.min_first_pct} % du total.")
    if dates[-1] > today + timedelta(days=limits.max_days):
        errors.append(f"Le dernier paiement doit être au plus {limits.max_days} jours après aujourd'hui.")
    paid = sum(amount for _, amount in plan)
    if paid != total:
        errors.append("La somme des paiements doit être égale au montant dû, sans remise.")
    return errors


def _ceil_div(a: int, b: int) -> int:
    return -(-a // b)


def _split_amounts(total: int, max_count: int, limits: Limits) -> list[int]:
    """First payment: the minimum percentage, rounded up to a whole dirham.
    The rest is split equally in whole dirhams; leftover centimes go on the last payment.
    May return fewer than max_count payments for tiny totals (no payment under 1 MAD).
    """
    first = min(total, _ceil_div(_ceil_div(total * limits.min_first_pct, 100), 100) * 100)
    rest = total - first
    n_rest = max_count - 1
    while n_rest > 0 and rest // n_rest < 100:
        n_rest -= 1
    if rest > 0 and n_rest == 0:  # tiny amounts: pay everything at once
        first, rest = total, 0
    if rest == 0:
        n_rest = 0
    share = rest // n_rest // 100 * 100 if n_rest else 0
    amounts = [first] + [share] * n_rest
    amounts[-1] += total - sum(amounts)
    return amounts


def _default_plan(total: int, today: date, limits: Limits) -> Plan:
    """Dates: first in 5 days, last on the last allowed day, others evenly spaced."""
    # need one distinct day per payment
    amounts = _split_amounts(total, min(limits.max_payments, limits.max_days + 1), limits)
    n = len(amounts)
    first_day = min(5, limits.max_days)
    if n == 1:
        offsets = [first_day]
    else:
        last_day = limits.max_days
        offsets = [first_day + round(i * (last_day - first_day) / (n - 1)) for i in range(n)]
        if len(set(offsets)) < n:  # very short windows: consecutive days
            offsets = list(range(limits.max_days - n + 1, limits.max_days + 1))
    return [(today + timedelta(days=o), a) for o, a in zip(offsets, amounts)]


def build_counter_offer(
    total: int, today: date, limits: Limits = Limits(), preferred_dates: list[date] | None = None
) -> Plan:
    """Build a plan that always passes validate_plan.

    If the client proposed dates, keep those inside the limits (at most max_payments);
    if some were too late, the last allowed day is added. Otherwise use default dates.
    """
    if total <= 0:
        raise ValueError("Le montant dû doit être positif.")
    if preferred_dates:
        last_day = today + timedelta(days=limits.max_days)
        inside = sorted({d for d in preferred_dates if today <= d <= last_day})
        too_late = any(d > last_day for d in preferred_dates)
        dates = inside[: limits.max_payments]
        if too_late and len(dates) < limits.max_payments and last_day not in dates:
            dates.append(last_day)
        if dates:
            amounts = _split_amounts(total, len(dates), limits)
            plan = list(zip(dates[: len(amounts) - 1] + [dates[-1]], amounts))
            if not validate_plan(total, plan, today, limits):
                return plan
    return _default_plan(total, today, limits)
