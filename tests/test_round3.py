"""Round-3 review tests: prepaying current-cycle (unbilled) spend."""
from datetime import datetime, timedelta

import pytest

from chargecore.engine import CardProgramEngine, OverpaymentError
from chargecore.money import cents
from chargecore.repayment import RepaymentMode

T0 = datetime(2026, 1, 1, 12, 0)


def d(days: int) -> datetime:
    return T0 + timedelta(days=days)


@pytest.fixture
def eng() -> CardProgramEngine:
    e = CardProgramEngine()
    e.open_card_account("acct1", cents(100_000), RepaymentMode.EARLY_PAY_CASHBACK)
    return e


def spend(eng, amount, when, key):
    a = eng.authorize(idempotency_key=f"a-{key}", account_id="acct1",
                      amount=amount, now=when)
    assert a.approved, a.reason
    eng.clear(idempotency_key=f"c-{key}", account_id="acct1",
              amount=amount, auth_id=a.auth_id, now=when)


def test_prepay_unbilled_spend_reduces_next_statement(eng):
    spend(eng, cents(1_000), T0, "k1")
    p = eng.initiate_payment(idempotency_key="p1", account_id="acct1",
                             amount=cents(400), now=d(1))
    eng.settle_payment(idempotency_key="s1", payment_id=p.payment_id, now=d(3))
    assert eng.receivable_balance("acct1") == cents(600)
    s = eng.cut_statement(idempotency_key="cut1", account_id="acct1", now=d(5))
    stmt = eng.accounts["acct1"].statements[s.statement_id]
    assert stmt.total == cents(1_000) and stmt.remaining == cents(600)
    assert eng.ledger.trial_balance_ok()


def test_fully_prepaid_statement_earns_reward_at_cut(eng):
    spend(eng, cents(10_000), T0, "k1")
    p = eng.initiate_payment(idempotency_key="p1", account_id="acct1",
                             amount=cents(10_000), now=d(1))
    eng.settle_payment(idempotency_key="s1", payment_id=p.payment_id, now=d(3))
    eng.cut_statement(idempotency_key="cut1", account_id="acct1", now=d(5))
    # prepaid on cash basis: full reward, on the full base
    assert eng.rewards_balance("acct1") == cents(175)


def test_prepaid_but_unsettled_at_cut_rewards_on_settlement_not_at_cut(eng):
    spend(eng, cents(10_000), T0, "k1")
    p = eng.initiate_payment(idempotency_key="p1", account_id="acct1",
                             amount=cents(10_000), now=d(1))
    eng.cut_statement(idempotency_key="cut1", account_id="acct1", now=d(2))
    assert eng.rewards_balance("acct1") == 0        # money hasn't landed
    eng.settle_payment(idempotency_key="s1", payment_id=p.payment_id, now=d(4))
    assert eng.rewards_balance("acct1") == cents(175)  # granted at settlement


def test_prepayment_bounce_before_cut_reopens_unbilled(eng):
    spend(eng, cents(1_000), T0, "k1")
    p = eng.initiate_payment(idempotency_key="p1", account_id="acct1",
                             amount=cents(1_000), now=d(1))
    eng.process_return(idempotency_key="r1", payment_id=p.payment_id,
                       return_code="R02", now=d(2))
    a = eng.accounts["acct1"]
    assert a.unbilled_paid == 0 and a.unbilled_open == cents(1_000)
    assert eng.receivable_balance("acct1") == cents(1_000)
    # the dead payment must not poison the cut: a fresh settled prepayment
    # of the full amount still earns the reward (F9)
    p2 = eng.initiate_payment(idempotency_key="p2", account_id="acct1",
                              amount=cents(1_000), now=d(3))
    eng.settle_payment(idempotency_key="s2", payment_id=p2.payment_id, now=d(4))
    eng.cut_statement(idempotency_key="cut1", account_id="acct1", now=d(5))
    assert eng.rewards_balance("acct1") == 1750  # 1.75% of $1,000 = $17.50
    assert eng.ledger.trial_balance_ok()


def test_prepayment_bounce_after_cut_lands_on_the_statement(eng):
    spend(eng, cents(1_000), T0, "k1")
    p = eng.initiate_payment(idempotency_key="p1", account_id="acct1",
                             amount=cents(1_000), now=d(1))
    eng.settle_payment(idempotency_key="s1", payment_id=p.payment_id, now=d(3))
    s = eng.cut_statement(idempotency_key="cut1", account_id="acct1", now=d(5))
    assert eng.rewards_balance("acct1") == 1750
    eng.process_return(idempotency_key="r1", payment_id=p.payment_id,
                       return_code="R10", now=d(20))
    stmt = eng.accounts["acct1"].statements[s.statement_id]
    assert stmt.remaining == cents(1_000)           # cohort reopened
    assert eng.rewards_balance("acct1") == 0        # reward clawed
    assert eng.ledger.trial_balance_ok()


def test_payment_still_capped_at_statements_plus_unbilled(eng):
    spend(eng, cents(100), T0, "k1")
    with pytest.raises(OverpaymentError):
        eng.initiate_payment(idempotency_key="p1", account_id="acct1",
                             amount=cents(101), now=d(1))


def test_statements_absorb_before_unbilled(eng):
    spend(eng, cents(100), T0, "k1")
    eng.cut_statement(idempotency_key="cut1", account_id="acct1", now=d(1))
    spend(eng, cents(200), d(2), "k2")              # current cycle
    eng.initiate_payment(idempotency_key="p1", account_id="acct1",
                         amount=cents(150), now=d(3))
    a = eng.accounts["acct1"]
    stmt = next(iter(a.statements.values()))
    assert stmt.remaining == 0                      # oldest first
    assert a.unbilled_paid == cents(50)
