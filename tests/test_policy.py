import random
from datetime import date, timedelta

import pytest

from app.policy import Limits, build_counter_offer, load_limits, save_limits, validate_plan

TODAY = date(2026, 12, 17)
MAD = 100  # centimes


def d(y, m, day):
    return date(y, m, day)


def test_demo_plans_are_valid():
    kh001 = [(d(2026, 12, 21), 18_000 * MAD), (d(2027, 1, 15), 21_000 * MAD), (d(2027, 2, 5), 21_000 * MAD)]
    kh002 = [(d(2026, 12, 22), 25_500 * MAD), (d(2027, 1, 15), 29_750 * MAD), (d(2027, 2, 5), 29_750 * MAD)]
    assert validate_plan(60_000 * MAD, kh001, TODAY) == []
    assert validate_plan(85_000 * MAD, kh002, TODAY) == []


def test_rejects_four_payments():
    plan = [(TODAY + timedelta(days=10 * i + 1), 25_000 * MAD) for i in range(4)]
    errors = validate_plan(100_000 * MAD, plan, TODAY)
    assert any("maximum 3" in e for e in errors)


def test_rejects_five_payments_kh002():
    plan = [(TODAY + timedelta(days=10 * i + 1), 17_000 * MAD) for i in range(5)]
    assert validate_plan(85_000 * MAD, plan, TODAY)


def test_rejects_first_payment_under_30_percent():
    plan = [(d(2026, 12, 21), 17_999 * MAD), (d(2027, 1, 15), 21_000 * MAD), (d(2027, 2, 5), 21_001 * MAD)]
    errors = validate_plan(60_000 * MAD, plan, TODAY)
    assert any("30 %" in e for e in errors)


def test_first_payment_exactly_30_percent_in_centimes():
    total = 100_001  # 1000.01 MAD; 30% = 300.003 MAD -> needs 30_001 centimes
    assert validate_plan(total, [(TODAY, 30_000), (TODAY + timedelta(1), 70_001)], TODAY)
    assert validate_plan(total, [(TODAY, 30_001), (TODAY + timedelta(1), 70_000)], TODAY) == []


def test_rejects_last_payment_after_day_60():
    plan = [(TODAY + timedelta(days=1), 30_000 * MAD), (TODAY + timedelta(days=61), 70_000 * MAD)]
    errors = validate_plan(100_000 * MAD, plan, TODAY)
    assert any("60 jours" in e for e in errors)
    ok = [(TODAY + timedelta(days=1), 30_000 * MAD), (TODAY + timedelta(days=60), 70_000 * MAD)]
    assert validate_plan(100_000 * MAD, ok, TODAY) == []


def test_rejects_wrong_total():
    plan = [(d(2026, 12, 21), 18_000 * MAD), (d(2027, 1, 15), 21_000 * MAD), (d(2027, 2, 5), 20_999 * MAD)]
    errors = validate_plan(60_000 * MAD, plan, TODAY)
    assert any("sans remise" in e for e in errors)
    too_much = plan[:2] + [(d(2027, 2, 5), 21_001 * MAD)]
    assert validate_plan(60_000 * MAD, too_much, TODAY)


def test_rejects_past_unordered_and_non_positive():
    assert validate_plan(100, [(TODAY - timedelta(1), 100)], TODAY)
    assert validate_plan(100, [(TODAY + timedelta(5), 50), (TODAY + timedelta(2), 50)], TODAY)
    assert validate_plan(100, [(TODAY, 100), (TODAY + timedelta(2), 0)], TODAY)
    assert validate_plan(100, [], TODAY)


def test_counter_offer_matches_demo_amounts():
    amounts = [a for _, a in build_counter_offer(60_000 * MAD, TODAY)]
    assert amounts == [18_000 * MAD, 21_000 * MAD, 21_000 * MAD]
    amounts = [a for _, a in build_counter_offer(85_000 * MAD, TODAY)]
    assert amounts == [25_500 * MAD, 29_750 * MAD, 29_750 * MAD]


@pytest.mark.parametrize("total", [1, 99, 100, 101, 299, 300, 1_000, 33_333, 100_001, 999_999_97, 85_000_00])
def test_counter_offer_valid_for_awkward_totals(total):
    plan = build_counter_offer(total, TODAY)
    assert validate_plan(total, plan, TODAY) == []


def test_counter_offer_always_valid_random():
    rng = random.Random(42)
    limit_sets = [Limits(), Limits(2, 50, 30), Limits(1, 0, 10), Limits(6, 10, 3), Limits(3, 100, 1)]
    for _ in range(3000):
        total = rng.randint(1, 50_000_000)
        today = TODAY + timedelta(days=rng.randint(0, 400))
        limits = rng.choice(limit_sets)
        plan = build_counter_offer(total, today, limits)
        assert validate_plan(total, plan, today, limits) == [], (total, today, limits, plan)


def test_limits_saved_and_loaded(session):
    assert load_limits(session) == Limits()
    save_limits(session, Limits(max_payments=4, min_first_pct=25, max_days=90))
    assert load_limits(session) == Limits(4, 25, 90)
    with pytest.raises(ValueError):
        save_limits(session, Limits(max_payments=0))
