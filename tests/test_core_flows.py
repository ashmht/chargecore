"""Scenario tests: the flows an interviewer will poke at."""
from datetime import datetime, timedelta

import pytest

from chargecore.engine import (CardProgramEngine, EngineError,
                             IdempotencyConflict, OverpaymentError)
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
    c = eng.clear(idempotency_key=f"c-{key}", account_id="acct1",
                  amount=amount, auth_id=a.auth_id, now=when)
    assert c.accepted, c.reason
    return c


# --- auth / clearing ---------------------------------------------------------

def test_auth_consumes_open_to_buy_and_clearing_moves_it_to_receivable(eng):
    assert eng.open_to_buy("acct1", T0) == cents(100_000)
    a = eng.authorize(idempotency_key="a1", account_id="acct1",
                      amount=cents(10_000), now=T0)
    assert a.approved
    assert eng.open_to_buy("acct1", T0) == cents(90_000)
    eng.clear(idempotency_key="c1", account_id="acct1", amount=cents(10_000),
              auth_id=a.auth_id, now=T0)
    # hold released, receivable created: OTB unchanged, receivable = 10k
    assert eng.open_to_buy("acct1", T0) == cents(90_000)
    assert eng.receivable_balance("acct1") == cents(10_000)
    assert eng.ledger.trial_balance_ok()


def test_auth_declined_over_limit(eng):
    a = eng.authorize(idempotency_key="a1", account_id="acct1",
                      amount=cents(100_001), now=T0)
    assert not a.approved and a.reason == "insufficient_open_to_buy"


def test_over_capture_within_tolerance_ok_beyond_rejected(eng):
    a = eng.authorize(idempotency_key="a1", account_id="acct1",
                      amount=cents(100), now=T0)
    ok = eng.clear(idempotency_key="c1", account_id="acct1",
                   amount=cents(120), auth_id=a.auth_id, now=T0)  # +20% tip
    assert ok.accepted and ok.reason == "captured"
    a2 = eng.authorize(idempotency_key="a2", account_id="acct1",
                       amount=cents(100), now=T0)
    bad = eng.clear(idempotency_key="c2", account_id="acct1",
                    amount=cents(121), auth_id=a2.auth_id, now=T0)
    assert not bad.accepted and bad.reason == "over_capture_tolerance"


def test_force_post_and_expired_auth_clearing_still_book(eng):
    fp = eng.clear(idempotency_key="c1", account_id="acct1",
                   amount=cents(50), auth_id=None, now=T0)
    assert fp.accepted and fp.reason == "force_post"
    a = eng.authorize(idempotency_key="a1", account_id="acct1",
                      amount=cents(60), now=T0)
    late = eng.clear(idempotency_key="c2", account_id="acct1",
                     amount=cents(60), auth_id=a.auth_id, now=d(8))  # TTL 7d
    assert late.accepted and late.reason == "cleared_without_hold"
    assert eng.receivable_balance("acct1") == cents(110)


# --- idempotency --------------------------------------------------------------

def test_replay_returns_same_result_and_posts_nothing(eng):
    spend(eng, cents(500), T0, "k1")
    n = len(eng.ledger.entries())
    a2 = eng.authorize(idempotency_key="a-k1", account_id="acct1",
                       amount=cents(500), now=d(3))
    c2 = eng.clear(idempotency_key="c-k1", account_id="acct1",
                   amount=cents(500), auth_id=a2.auth_id, now=d(3))
    assert len(eng.ledger.entries()) == n
    assert eng.receivable_balance("acct1") == cents(500)
    assert c2.accepted


def test_same_key_different_payload_conflicts(eng):
    eng.authorize(idempotency_key="a1", account_id="acct1",
                  amount=cents(500), now=T0)
    with pytest.raises(IdempotencyConflict):
        eng.authorize(idempotency_key="a1", account_id="acct1",
                      amount=cents(501), now=T0)


# --- statements / repayment modes ----------------------------------------------

def test_early_pay_cashback_grants_175bps(eng):
    spend(eng, cents(10_000), T0, "k1")
    s = eng.cut_statement(idempotency_key="cut1", account_id="acct1", now=d(1))
    p = eng.initiate_payment(idempotency_key="p1", account_id="acct1",
                             amount=cents(10_000), now=d(3))
    r = eng.settle_payment(idempotency_key="s1", payment_id=p.payment_id,
                           now=d(5))  # inside 10-day window
    assert r.rewards_granted_value == cents(175)  # 1.75% of $10k
    assert eng.rewards_balance("acct1") == cents(175)
    assert eng.receivable_balance("acct1") == 0


def test_late_full_payment_earns_nothing(eng):
    spend(eng, cents(10_000), T0, "k1")
    eng.cut_statement(idempotency_key="cut1", account_id="acct1", now=d(1))
    p = eng.initiate_payment(idempotency_key="p1", account_id="acct1",
                             amount=cents(10_000), now=d(30))
    r = eng.settle_payment(idempotency_key="s1", payment_id=p.payment_id,
                           now=d(32))  # past early-pay window, before due date
    assert r.rewards_granted_value == 0


def test_float_mode_never_rewards():
    e = CardProgramEngine()
    e.open_card_account("acct1", cents(100_000), RepaymentMode.FLOAT)
    a = e.authorize(idempotency_key="a1", account_id="acct1",
                    amount=cents(10_000), now=T0)
    e.clear(idempotency_key="c1", account_id="acct1", amount=cents(10_000),
            auth_id=a.auth_id, now=T0)
    e.cut_statement(idempotency_key="cut1", account_id="acct1", now=d(1))
    p = e.initiate_payment(idempotency_key="p1", account_id="acct1",
                           amount=cents(10_000), now=d(2))
    r = e.settle_payment(idempotency_key="s1", payment_id=p.payment_id, now=d(4))
    assert r.rewards_granted_value == 0


def test_points_mode_accrues_points_liability():
    e = CardProgramEngine()
    e.open_card_account("acct1", cents(100_000), RepaymentMode.POINTS)
    a = e.authorize(idempotency_key="a1", account_id="acct1",
                    amount=cents(10_000), now=T0)
    e.clear(idempotency_key="c1", account_id="acct1", amount=cents(10_000),
            auth_id=a.auth_id, now=T0)
    e.cut_statement(idempotency_key="cut1", account_id="acct1", now=d(1))
    p = e.initiate_payment(idempotency_key="p1", account_id="acct1",
                           amount=cents(10_000), now=d(2))
    r = e.settle_payment(idempotency_key="s1", payment_id=p.payment_id, now=d(4))
    # 1.75 pts/$ on $10,000 = 17,500 pts = $175.00 liability at 1c/pt
    assert r.rewards_granted_value == cents(175)


def test_payments_allocate_fifo_across_statements(eng):
    spend(eng, cents(100), T0, "k1")
    eng.cut_statement(idempotency_key="cut1", account_id="acct1", now=d(1))
    spend(eng, cents(200), d(2), "k2")
    eng.cut_statement(idempotency_key="cut2", account_id="acct1", now=d(31))
    p = eng.initiate_payment(idempotency_key="p1", account_id="acct1",
                             amount=cents(150), now=d(32))
    a = eng.accounts["acct1"]
    older, newer = sorted(a.statements.values(), key=lambda s: s.cut_at)
    assert older.remaining == 0            # $100 fully covered first
    assert newer.remaining == cents(150)   # $50 applied to second


def test_overpayment_rejected(eng):
    spend(eng, cents(100), T0, "k1")
    eng.cut_statement(idempotency_key="cut1", account_id="acct1", now=d(1))
    with pytest.raises(OverpaymentError):
        eng.initiate_payment(idempotency_key="p1", account_id="acct1",
                             amount=cents(101), now=d(2))


def test_past_due_freezes_new_auths(eng):
    spend(eng, cents(100), T0, "k1")
    eng.cut_statement(idempotency_key="cut1", account_id="acct1", now=d(1))
    a = eng.authorize(idempotency_key="a2", account_id="acct1",
                      amount=cents(10), now=d(62))  # due was d(61)
    assert not a.approved and a.reason == "account_frozen"


# --- the nasty one: R01 after settlement -----------------------------------------

def test_r01_after_settlement_reverses_cash_reopens_statement_claws_reward(eng):
    spend(eng, cents(10_000), T0, "k1")
    eng.cut_statement(idempotency_key="cut1", account_id="acct1", now=d(1))
    p = eng.initiate_payment(idempotency_key="p1", account_id="acct1",
                             amount=cents(10_000), now=d(2))
    eng.settle_payment(idempotency_key="s1", payment_id=p.payment_id, now=d(4))
    assert eng.rewards_balance("acct1") == cents(175)
    assert eng.receivable_balance("acct1") == 0

    r = eng.process_return(idempotency_key="r1", payment_id=p.payment_id,
                           return_code="R01", now=d(7))
    assert r.status == "returned:R01"
    assert eng.receivable_balance("acct1") == cents(10_000)  # reopened
    assert eng.rewards_balance("acct1") == 0                 # clawed back
    assert eng.ledger.balance("cash:settlement") == 0        # cash undone
    stmt = next(iter(eng.accounts["acct1"].statements.values()))
    assert stmt.remaining == cents(10_000)
    assert eng.ledger.trial_balance_ok()


def test_r01_can_drive_open_to_buy_negative(eng):
    spend(eng, cents(100_000), T0, "k1")  # max out the line
    eng.cut_statement(idempotency_key="cut1", account_id="acct1", now=d(1))
    p = eng.initiate_payment(idempotency_key="p1", account_id="acct1",
                             amount=cents(100_000), now=d(2))
    eng.settle_payment(idempotency_key="s1", payment_id=p.payment_id, now=d(4))
    # credit released, holder spends again
    spend(eng, cents(50_000), d(5), "k2")
    # then the repayment bounces
    eng.process_return(idempotency_key="r1", payment_id=p.payment_id,
                       return_code="R01", now=d(8))
    assert eng.open_to_buy("acct1", d(8)) == -cents(50_000)
    assert eng.receivable_balance("acct1") == cents(150_000)
    assert eng.ledger.trial_balance_ok()


def test_pre_settlement_return_unwinds_in_transit(eng):
    spend(eng, cents(1_000), T0, "k1")
    eng.cut_statement(idempotency_key="cut1", account_id="acct1", now=d(1))
    p = eng.initiate_payment(idempotency_key="p1", account_id="acct1",
                             amount=cents(1_000), now=d(2))
    eng.process_return(idempotency_key="r1", payment_id=p.payment_id,
                       return_code="R02", now=d(3))
    assert eng.ledger.balance("ach:in_transit") == 0
    assert eng.receivable_balance("acct1") == cents(1_000)
    assert eng.accounts["acct1"].in_flight_ach == 0
    assert eng.ledger.trial_balance_ok()


def test_split_payments_grant_exactly_one_reward_and_return_claws_it(eng):
    spend(eng, cents(10_000), T0, "k1")
    eng.cut_statement(idempotency_key="cut1", account_id="acct1", now=d(1))
    p1 = eng.initiate_payment(idempotency_key="p1", account_id="acct1",
                              amount=cents(6_000), now=d(2))
    p2 = eng.initiate_payment(idempotency_key="p2", account_id="acct1",
                              amount=cents(4_000), now=d(2))
    eng.settle_payment(idempotency_key="s1", payment_id=p1.payment_id, now=d(4))
    eng.settle_payment(idempotency_key="s2", payment_id=p2.payment_id, now=d(4))
    assert eng.rewards_balance("acct1") == cents(175)  # once, not twice
    # p1 bounces: statement reopens by 6k, reward (earned via p2's settlement)
    # must still be clawed back
    eng.process_return(idempotency_key="r1", payment_id=p1.payment_id,
                       return_code="R01", now=d(7))
    assert eng.rewards_balance("acct1") == 0
    assert eng.receivable_balance("acct1") == cents(6_000)
    assert eng.ledger.trial_balance_ok()
