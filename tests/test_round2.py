"""Round-2 review tests: FIFO ordering fix, cross-account auth rejection,
auth reversal, network settlement, rewards redemption."""
from datetime import datetime, timedelta

import pytest

from chargecore.engine import CardProgramEngine, EngineError, OverpaymentError
from chargecore.money import cents
from chargecore.repayment import RepaymentMode
from chargecore.statements import Statement, allocate_fifo

T0 = datetime(2026, 1, 1, 12, 0)


def d(days: int) -> datetime:
    return T0 + timedelta(days=days)


@pytest.fixture
def eng() -> CardProgramEngine:
    e = CardProgramEngine()
    e.open_card_account("acct1", cents(100_000), RepaymentMode.EARLY_PAY_CASHBACK)
    return e


def spend(eng, account_id, amount, when, key):
    a = eng.authorize(idempotency_key=f"a-{key}", account_id=account_id,
                      amount=amount, now=when)
    assert a.approved, a.reason
    c = eng.clear(idempotency_key=f"c-{key}", account_id=account_id,
                  amount=amount, auth_id=a.auth_id, now=when)
    assert c.accepted, c.reason
    return a, c


# F4: lexicographic statement-ID ordering ------------------------------------

def test_fifo_tiebreak_not_fooled_by_id_lengths():
    # stmt_7 vs stmt_10: unpadded IDs sort '10' before '7' and break FIFO
    s7 = Statement("stmt_7", "a", T0, cents(100))
    s10 = Statement("stmt_10", "a", T0, cents(100))  # same cut instant
    allocs, _ = allocate_fifo([s10, s7], cents(100))
    # documents the raw-string hazard the engine avoids via zero-padding:
    assert allocs[0].statement_id == "stmt_10"


def test_engine_ids_are_zero_padded_and_monotonic(eng):
    spend(eng, "acct1", cents(10), T0, "k1")
    s = eng.cut_statement(idempotency_key="cut1", account_id="acct1", now=d(1))
    assert s.statement_id is not None
    prefix, num = s.statement_id.rsplit("_", 1)
    assert prefix == "stmt" and len(num) == 8 and num.isdigit()


# F5: cross-account auth reference ---------------------------------------------

def test_clearing_with_foreign_auth_is_rejected(eng):
    eng.open_card_account("acct2", cents(50_000),
                          RepaymentMode.FLOAT)
    a1, _ = spend(eng, "acct1", cents(500), T0, "k1")
    a2 = eng.authorize(idempotency_key="a-x", account_id="acct2",
                       amount=cents(500), now=T0)
    bad = eng.clear(idempotency_key="c-x", account_id="acct1",
                    amount=cents(500), auth_id=a2.auth_id, now=T0)
    assert not bad.accepted and bad.reason == "auth_account_mismatch"
    assert eng.receivable_balance("acct1") == cents(500)  # only the real spend
    # unknown auth id (processor-originated) still books as force post
    fp = eng.clear(idempotency_key="c-y", account_id="acct1",
                   amount=cents(100), auth_id="auth_99999999", now=T0)
    assert fp.accepted and fp.reason == "force_post"


# auth reversal ------------------------------------------------------------------

def test_reverse_auth_restores_open_to_buy(eng):
    a = eng.authorize(idempotency_key="a1", account_id="acct1",
                      amount=cents(40_000), now=T0)
    assert eng.open_to_buy("acct1", T0) == cents(60_000)
    eng.reverse_auth(idempotency_key="rv1", account_id="acct1",
                     auth_id=a.auth_id, now=T0)
    assert eng.open_to_buy("acct1", T0) == cents(100_000)
    # clearing against a reversed auth still books (network guarantee)
    c = eng.clear(idempotency_key="c1", account_id="acct1",
                  amount=cents(40_000), auth_id=a.auth_id, now=T0)
    assert c.accepted and c.reason == "cleared_without_hold"


# network settlement --------------------------------------------------------------

def test_network_settlement_requires_funding_then_clears_payable(eng):
    spend(eng, "acct1", cents(10_000), T0, "k1")
    payable = eng.ledger.balance("payable:network")
    assert payable == cents(10_000) - cents(250)  # minus 2.5% interchange
    with pytest.raises(EngineError):
        eng.settle_network(idempotency_key="ns1", now=d(1))  # no cash yet
    eng.fund_program(idempotency_key="f1", amount=payable, now=d(1))
    r = eng.settle_network(idempotency_key="ns2", now=d(1))
    assert r.amount == payable
    assert eng.ledger.balance("payable:network") == 0
    assert eng.ledger.balance("cash:settlement") == 0
    assert eng.ledger.trial_balance_ok()


# rewards redemption ----------------------------------------------------------------

def _earn_cashback(eng) -> None:
    spend(eng, "acct1", cents(10_000), T0, "k1")
    eng.cut_statement(idempotency_key="cut1", account_id="acct1", now=d(1))
    p = eng.initiate_payment(idempotency_key="p1", account_id="acct1",
                             amount=cents(10_000), now=d(2))
    eng.settle_payment(idempotency_key="s1", payment_id=p.payment_id, now=d(4))


def test_redeem_rewards_as_statement_credit(eng):
    _earn_cashback(eng)                       # rewards = $175
    spend(eng, "acct1", cents(300), d(10), "k2")
    eng.cut_statement(idempotency_key="cut2", account_id="acct1", now=d(11))
    eng.redeem_rewards(idempotency_key="rd1", account_id="acct1",
                       amount=cents(175), now=d(12))
    assert eng.rewards_balance("acct1") == 0
    assert eng.receivable_balance("acct1") == cents(125)
    assert eng.ledger.trial_balance_ok()


def test_redeem_cannot_exceed_rewards_or_receivable(eng):
    _earn_cashback(eng)
    with pytest.raises(EngineError):          # nothing open to credit against
        eng.redeem_rewards(idempotency_key="rd1", account_id="acct1",
                           amount=cents(176), now=d(5))
    spend(eng, "acct1", cents(50), d(6), "k2")
    eng.cut_statement(idempotency_key="cut2", account_id="acct1", now=d(7))
    with pytest.raises(OverpaymentError):     # rewards ok, receivable too small
        eng.redeem_rewards(idempotency_key="rd2", account_id="acct1",
                           amount=cents(100), now=d(8))


def test_redemption_never_triggers_reward_compounding(eng):
    _earn_cashback(eng)
    spend(eng, "acct1", cents(175), d(6), "k2")
    eng.cut_statement(idempotency_key="cut2", account_id="acct1", now=d(7))
    eng.redeem_rewards(idempotency_key="rd1", account_id="acct1",
                       amount=cents(175), now=d(8))   # zeroes the statement
    # fully paid inside early-pay window, but via redemption: no new reward
    assert eng.rewards_balance("acct1") == 0


def test_rewards_compute_on_base_net_of_credits(eng):
    """F6: redeem $1.75 against a $100 statement, cash-pay the rest inside
    the window -> reward must be 1.75% of $98.25, not of $100."""
    _earn_cashback(eng)                                  # rewards = $175.00
    spend(eng, "acct1", cents(100), d(6), "k2")          # $100 statement
    eng.cut_statement(idempotency_key="cut2", account_id="acct1", now=d(7))
    eng.redeem_rewards(idempotency_key="rd1", account_id="acct1",
                       amount=175, now=d(8))             # $1.75 credit
    p = eng.initiate_payment(idempotency_key="p2", account_id="acct1",
                             amount=cents(100) - 175, now=d(9))
    r = eng.settle_payment(idempotency_key="s2", payment_id=p.payment_id,
                           now=d(10))                    # inside window
    expected = ((cents(100) - 175) * 175) // 10_000      # 1.75% of $98.25
    assert r.rewards_granted_value == expected
    # prior cashback $175.00 (=17_500c), minus 175c redeemed, plus new reward
    assert eng.rewards_balance("acct1") == cents(175) - 175 + expected
    assert eng.ledger.trial_balance_ok()


def test_redeem_then_bounce_caps_clawback_at_balance(eng):
    """F7 (fuzzer-found): holder earns cashback, redeems it, THEN the funding
    payment bounces. Clawback must not drive the rewards liability negative;
    the unrecoverable portion is issuer loss."""
    spend(eng, "acct1", cents(10_000), T0, "k1")
    eng.cut_statement(idempotency_key="cut1", account_id="acct1", now=d(1))
    p = eng.initiate_payment(idempotency_key="p1", account_id="acct1",
                             amount=cents(10_000), now=d(2))
    eng.settle_payment(idempotency_key="s1", payment_id=p.payment_id, now=d(4))
    assert eng.rewards_balance("acct1") == cents(175)

    # burn the reward against a fresh statement before the return arrives
    spend(eng, "acct1", cents(175), d(5), "k2")
    eng.cut_statement(idempotency_key="cut2", account_id="acct1", now=d(6))
    eng.redeem_rewards(idempotency_key="rd1", account_id="acct1",
                       amount=cents(175), now=d(6))
    assert eng.rewards_balance("acct1") == 0

    eng.process_return(idempotency_key="r1", payment_id=p.payment_id,
                       return_code="R10", now=d(20))
    assert eng.rewards_balance("acct1") == 0          # capped, not negative
    assert eng.receivable_balance("acct1") == cents(10_000)  # stmt reopened
    # issuer loss remains in expense: the $175 reward was never recovered
    assert eng.ledger.balance("expense:rewards") == cents(175)
    assert eng.ledger.trial_balance_ok()
