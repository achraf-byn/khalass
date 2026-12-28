"""Claude wrapper. Every LLM call goes through call_structured().

- mock mode: the caller's mock function builds the answer; nothing leaves the machine.
- live mode: messages.parse() with a Pydantic output model, cost logged in LLMCall,
  refused once the logged cost reaches LLM_BUDGET_USD. One retry, then LLMUnavailable.
"""

from collections.abc import Callable
from typing import TypeVar

from pydantic import BaseModel
from sqlmodel import Session, func, select

from app.config import MODEL_PRICES, settings
from app.models import LLMCall

T = TypeVar("T", bound=BaseModel)
MAX_ATTEMPTS = 2  # first try + one retry


class LLMUnavailable(Exception):
    """The LLM could not give an answer (budget reached, API error, refusal)."""


def cost_usd(model: str, input_tokens: int, output_tokens: int) -> float:
    price_in, price_out = MODEL_PRICES.get(model, max(MODEL_PRICES.values()))
    return (input_tokens * price_in + output_tokens * price_out) / 1_000_000


def spent_usd(session: Session) -> float:
    return float(session.exec(select(func.coalesce(func.sum(LLMCall.cost_usd), 0.0))).one())


def _client():
    import anthropic

    key = settings.anthropic_api_key or None  # None: SDK resolves env / `ant auth login`
    return anthropic.Anthropic(api_key=key, max_retries=0)  # we retry ourselves


def _log(session: Session, case_id: str | None, model: str, tin: int, tout: int, cost: float) -> None:
    session.add(LLMCall(case_id=case_id, model=model, input_tokens=tin, output_tokens=tout, cost_usd=cost))
    session.commit()


def call_structured(
    session: Session,
    *,
    case_id: str | None,
    model: str,
    system: str,
    prompt: str,
    output_model: type[T],
    mock: Callable[[], T],
    max_tokens: int = 4000,
) -> T:
    """One structured LLM call for ONE case. Raises LLMUnavailable on failure."""
    if settings.llm_mode != "live":
        result = mock()
        _log(session, case_id, f"mock:{model}", 0, 0, 0.0)
        return result

    if spent_usd(session) >= settings.llm_budget_usd:
        raise LLMUnavailable("budget LLM atteint")

    last_error = "inconnue"
    for _ in range(MAX_ATTEMPTS):
        try:
            response = _client().messages.parse(
                model=model,
                max_tokens=max_tokens,
                system=system,
                messages=[{"role": "user", "content": prompt}],
                output_format=output_model,
                output_config={"effort": "low"},
            )
        except Exception as exc:  # API, network or parsing error: never log the payload
            last_error = type(exc).__name__
            continue
        usage = response.usage
        _log(session, case_id, model, usage.input_tokens, usage.output_tokens,
             cost_usd(model, usage.input_tokens, usage.output_tokens))
        if response.stop_reason == "end_turn" and response.parsed_output is not None:
            return response.parsed_output
        last_error = f"stop_reason={response.stop_reason}"
    raise LLMUnavailable(f"erreur LLM : {last_error}")
