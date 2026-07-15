"""Property tests (I1–I6): throw random-but-legal operation sequences at the
engine and assert the accounting invariants after every step. This is the
fuzz-tested-invariants pattern: don't enumerate scenarios, generate them.
"""
from datetime import datetime, timedelta

from hypothesis import settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, initialize, invariant, rule

from chargecore.card import AuthStatus
from chargecore.engine import CardProgramEngine, OverpaymentError
from chargecore.money import cents
from chargecore.repayment import RepaymentMode

T0 = datetime(2026, 1, 1)
LIMIT = cents(1_000_000)


class CardProgramMachine(RuleBasedStateMachine):
    @initialize(mode=st.sampled_from(list(RepaymentMode)))
    def setup(self, mode):
        self.eng = CardProgramEngine()
        self.eng.open_card_account("acct", LIMIT, mode)
        self.now = T0
        self.key = 0
        self.settleable: list[str] = []   # initiated payment ids
        self.returnable: list[str] = []   # settled payment ids

    def k(self) -> str:
        self.key += 1
        return f"k{self.key}"

    @rule(days=st.integers(min_value=0, max_value=20))
    def advance_time(self, days):
        self.now += timedelta(days=days)

    @rule(amount=st.integers(min_value=1, max_value=5_000_00))
    def spend(self, amount):
        a = self.eng.authorize(idempotency_key=self.k(), account_id="acct",
                               amount=amount, now=self.now)
        if a.approved:
            self.eng.clear(idempotency_key=self.k(), account_id="acct",
                           amount=amount, auth_id=a.auth_id, now=self.now)

    @rule(amount=st.integers(min_value=1, max_value=5_000_00))
    def force_post(self, amount):
        self.eng.clear(idempotency_key=self.k(), account_id="acct",
                       amount=amount, auth_id=None, now=self.now)

    @rule()
    def cut(self):
        self.eng.cut_statement(idempotency_key=self.k(), account_id="acct",
                               now=self.now)

    @rule(fraction=st.integers(min_value=1, max_value=100))
    def pay(self, fraction):
        a = self.eng.accounts["acct"]
        open_amt = (sum(s.remaining for s in a.statements.values())
                    + a.unbilled_open)
        amount = open_amt * fraction // 100
        if amount <= 0:
            return
        try:
            p = self.eng.initiate_payment(idempotency_key=self.k(),
                                          account_id="acct", amount=amount,
                                          now=self.now)
            self.settleable.append(p.payment_id)
        except OverpaymentError:
            pass

    @rule(data=st.data())
    def settle(self, data):
        if not self.settleable:
            return
        pid = self.settleable.pop(
            data.draw(st.integers(0, len(self.settleable) - 1)))
        self.eng.settle_payment(idempotency_key=self.k(), payment_id=pid,
                                now=self.now)
        self.returnable.append(pid)

    @rule(data=st.data(), code=st.sampled_from(["R01", "R10"]))
    def bounce_settled(self, data, code):
        if not self.returnable:
            return
        pid = self.returnable.pop(
            data.draw(st.integers(0, len(self.returnable) - 1)))
        self.eng.process_return(idempotency_key=self.k(), payment_id=pid,
                                return_code=code, now=self.now)

    @rule(data=st.data())
    def bounce_unsettled(self, data):
        if not self.settleable:
            return
        pid = self.settleable.pop(
            data.draw(st.integers(0, len(self.settleable) - 1)))
        self.eng.process_return(idempotency_key=self.k(), payment_id=pid,
                                return_code="R02", now=self.now)

    @rule(data=st.data())
    def reverse_hold(self, data):
        a = self.eng.accounts["acct"]
        pending = [x.auth_id for x in a.auths.values()
                   if x.status is AuthStatus.PENDING]
        if not pending:
            return
        self.eng.reverse_auth(idempotency_key=self.k(), account_id="acct",
                              auth_id=data.draw(st.sampled_from(pending)),
                              now=self.now)

    @rule(fraction=st.integers(min_value=1, max_value=100))
    def redeem(self, fraction):
        open_amt = sum(s.remaining
                       for s in self.eng.accounts["acct"].statements.values())
        amount = min(self.eng.rewards_balance("acct"), open_amt) * fraction // 100
        if amount <= 0:
            return
        self.eng.redeem_rewards(idempotency_key=self.k(), account_id="acct",
                                amount=amount, now=self.now)

    @rule()
    def settle_out_to_network(self):
        payable = self.eng.ledger.balance("payable:network")
        if payable <= 0:
            return
        shortfall = payable - self.eng.ledger.balance("cash:settlement")
        if shortfall > 0:
            self.eng.fund_program(idempotency_key=self.k(), amount=shortfall,
                                  now=self.now)
        self.eng.settle_network(idempotency_key=self.k(), now=self.now)

    # ---- invariants, checked after EVERY rule ------------------------------

    @invariant()
    def i1_trial_balance(self):
        assert self.eng.ledger.trial_balance_ok()

    @invariant()
    def i2_receivable_equals_cohorts_plus_unbilled(self):
        a = self.eng.accounts["acct"]
        cohort_open = sum(s.remaining for s in a.statements.values())
        assert (self.eng.receivable_balance("acct")
                == cohort_open + a.unbilled_open)

    @invariant()
    def i3_open_to_buy_identity(self):
        a = self.eng.accounts["acct"]
        holds = sum(x.amount for x in a.auths.values()
                    if x.is_holding(self.now))
        expected = (LIMIT - holds - self.eng.receivable_balance("acct")
                    - a.in_flight_ach)
        assert self.eng.open_to_buy("acct", self.now) == expected

    @invariant()
    def i5_in_transit_matches_in_flight(self):
        assert (self.eng.ledger.balance("ach:in_transit")
                == self.eng.accounts["acct"].in_flight_ach)

    @invariant()
    def i6_rewards_liability_non_negative(self):
        assert self.eng.rewards_balance("acct") >= 0


TestCardProgram = CardProgramMachine.TestCase
TestCardProgram.settings = settings(max_examples=300, stateful_step_count=50,
                                    deadline=None)


# I4: replay determinism, tested as a standalone property --------------------
from hypothesis import given


@given(amount=st.integers(min_value=1, max_value=10_000_00))
def test_i4_replay_is_noop(amount):
    eng = CardProgramEngine()
    eng.open_card_account("acct", LIMIT, RepaymentMode.EARLY_PAY_CASHBACK)
    r1 = eng.authorize(idempotency_key="A", account_id="acct",
                       amount=amount, now=T0)
    n = len(eng.ledger.entries())
    otb = eng.open_to_buy("acct", T0)
    r2 = eng.authorize(idempotency_key="A", account_id="acct",
                       amount=amount, now=T0 + timedelta(days=1))
    assert r1 == r2
    assert len(eng.ledger.entries()) == n
    assert eng.open_to_buy("acct", T0) == otb
