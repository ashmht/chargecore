"""Imperative shell: wires the pure core to the ledger, owns idempotency and
per-account credit state. Every public command takes an idempotency key (A9)
and is safe to replay. In production each command runs inside a per-account
serialization point (A10); in-memory that's trivially true.
"""
from __future__ import annotations

import hashlib
import itertools
import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from . import ach, card, repayment, statements as stmts
from .ledger import AccountType, Ledger, cr, dr
from .money import Cents, bps_of

INTERCHANGE_BPS = 250  # commercial card interchange, simplified flat rate

# ledger account naming ------------------------------------------------------
CASH = "cash:settlement"
IN_TRANSIT = "ach:in_transit"
NETWORK_PAYABLE = "payable:network"
INTERCHANGE_INCOME = "income:interchange"
REWARDS_EXPENSE = "expense:rewards"
PROGRAM_CAPITAL = "equity:program_capital"

# pseudo-cohort id for payments applied to current-cycle (uncut) spend;
# rewritten to the real statement id at cut
UNBILLED = "__unbilled__"


def recv(account_id: str) -> str:
    return f"receivable:{account_id}"


def rewards(account_id: str) -> str:
    return f"rewards:{account_id}"


# errors ----------------------------------------------------------------------
class EngineError(Exception):
    pass


class IdempotencyConflict(EngineError):
    """Same key, different payload — a bug or an attack. Fail loudly."""


class OverpaymentError(EngineError):
    """Payment exceeds total open receivables (charge cards hold no credit
    balances; route to exception queue in production)."""


# results ----------------------------------------------------------------------
@dataclass(frozen=True)
class AuthResult:
    auth_id: str
    approved: bool
    reason: str


@dataclass(frozen=True)
class ClearingResult:
    clearing_id: str
    accepted: bool
    reason: str
    amount: Cents


@dataclass(frozen=True)
class StatementResult:
    statement_id: str | None  # None => nothing to cut
    total: Cents


@dataclass(frozen=True)
class PaymentResult:
    payment_id: str
    status: str
    rewards_granted_value: Cents = 0


@dataclass(frozen=True)
class TransferResult:
    amount: Cents


# account --------------------------------------------------------------------
@dataclass
class CardAccount:
    account_id: str
    credit_limit: Cents
    mode: repayment.RepaymentMode
    auths: dict[str, card.Authorization] = field(default_factory=dict)
    uncut_clearings: list[tuple[str, Cents]] = field(default_factory=list)
    statements: dict[str, stmts.Statement] = field(default_factory=dict)
    in_flight_ach: Cents = 0  # initiated, unsettled repayments
    unbilled_paid: Cents = 0  # prepayments applied to current-cycle spend

    @property
    def unbilled_total(self) -> Cents:
        return sum(amt for _, amt in self.uncut_clearings)

    @property
    def unbilled_open(self) -> Cents:
        return self.unbilled_total - self.unbilled_paid


class CardProgramEngine:
    def __init__(self) -> None:
        self.ledger = Ledger()
        for acct, typ in [(CASH, AccountType.ASSET),
                          (IN_TRANSIT, AccountType.ASSET),
                          (NETWORK_PAYABLE, AccountType.LIABILITY),
                          (INTERCHANGE_INCOME, AccountType.INCOME),
                          (REWARDS_EXPENSE, AccountType.EXPENSE),
                          (PROGRAM_CAPITAL, AccountType.EQUITY)]:
            self.ledger.open_account(acct, typ)
        self.accounts: dict[str, CardAccount] = {}
        self._auth_owner: dict[str, str] = {}  # auth_id -> account_id (global)
        self.payments: dict[str, ach.PaymentIntent] = {}
        self._payment_allocations: dict[str, list[stmts.Allocation]] = {}
        # reward keyed by STATEMENT, not payment: a statement can be zeroed by
        # several payments (split pay) but must earn exactly one reward, and a
        # return on ANY contributing payment reopens it and claws the reward.
        self._statement_rewards: dict[str, repayment.Reward] = {}
        self._idem: dict[str, tuple[str, Any]] = {}
        self._seq = itertools.count(1)

    def _id(self, prefix: str) -> str:
        """Zero-padded monotonic IDs. FIFO allocation tie-breaks on
        statement_id, and 'stmt_10' < 'stmt_7' lexicographically — padding
        makes string order == creation order (REVIEW.md F4)."""
        return f"{prefix}_{next(self._seq):08d}"

    # -- idempotency --------------------------------------------------------
    def _fingerprint(self, payload: dict) -> str:
        return hashlib.sha256(
            json.dumps(payload, sort_keys=True, default=str).encode()
        ).hexdigest()

    def _idempotent(self, key: str, payload: dict):
        """Returns (replayed_result | None). Raises on payload mismatch."""
        fp = self._fingerprint(payload)
        hit = self._idem.get(key)
        if hit is None:
            return None, fp
        stored_fp, result = hit
        if stored_fp != fp:
            raise IdempotencyConflict(f"key {key} reused with different payload")
        return result, fp

    def _remember(self, key: str, fp: str, result) -> None:
        self._idem[key] = (fp, result)

    # -- account lifecycle ---------------------------------------------------
    def open_card_account(self, account_id: str, credit_limit: Cents,
                          mode: repayment.RepaymentMode) -> CardAccount:
        if account_id in self.accounts:
            raise EngineError(f"account {account_id} exists")
        if credit_limit <= 0:
            raise EngineError("credit limit must be > 0")
        self.ledger.open_account(recv(account_id), AccountType.ASSET)
        self.ledger.open_account(rewards(account_id), AccountType.LIABILITY)
        acct = CardAccount(account_id, credit_limit, mode)
        self.accounts[account_id] = acct
        return acct

    def _acct(self, account_id: str) -> CardAccount:
        try:
            return self.accounts[account_id]
        except KeyError:
            raise EngineError(f"unknown card account {account_id}") from None

    # -- credit state ---------------------------------------------------------
    def open_to_buy(self, account_id: str, now: datetime) -> Cents:
        """limit − live auth holds − receivable − in-flight repayments.
        In-flight ACH does NOT release credit until it settles (A8): a pull
        that hasn't settled is hope, not money."""
        a = self._acct(account_id)
        holds = sum(x.amount for x in a.auths.values() if x.is_holding(now))
        receivable = self.ledger.balance(recv(account_id))
        return a.credit_limit - holds - receivable - a.in_flight_ach

    def is_frozen(self, account_id: str, now: datetime) -> bool:
        a = self._acct(account_id)
        return any(s.is_past_due(now) for s in a.statements.values())

    # -- commands -------------------------------------------------------------
    def authorize(self, *, idempotency_key: str, account_id: str,
                  amount: Cents, now: datetime) -> AuthResult:
        payload = dict(cmd="auth", account_id=account_id, amount=amount)
        replayed, fp = self._idempotent(idempotency_key, payload)
        if replayed is not None:
            return replayed
        a = self._acct(account_id)
        decision = card.decide_auth(amount, self.open_to_buy(account_id, now),
                                    self.is_frozen(account_id, now))
        auth_id = self._id("auth")
        if decision.approved:
            a.auths[auth_id] = card.Authorization(auth_id, account_id, amount, now)
            self._auth_owner[auth_id] = account_id
        result = AuthResult(auth_id, decision.approved, decision.reason)
        self._remember(idempotency_key, fp, result)
        return result

    def clear(self, *, idempotency_key: str, account_id: str, amount: Cents,
              auth_id: str | None, now: datetime) -> ClearingResult:
        payload = dict(cmd="clear", account_id=account_id, amount=amount,
                       auth_id=auth_id)
        replayed, fp = self._idempotent(idempotency_key, payload)
        if replayed is not None:
            return replayed
        a = self._acct(account_id)
        if (auth_id is not None
                and self._auth_owner.get(auth_id, account_id) != account_id):
            # clearing claims an auth that belongs to another account: never
            # book it silently — route to exception queue (REVIEW.md F5)
            result = ClearingResult(self._id("clr"), False,
                                    "auth_account_mismatch", amount)
            self._remember(idempotency_key, fp, result)
            return result
        auth = a.auths.get(auth_id) if auth_id else None
        outcome = card.apply_clearing(amount, auth, now)
        clearing_id = self._id("clr")
        if outcome.accepted:
            if outcome.updated_auth is not None:
                a.auths[outcome.updated_auth.auth_id] = outcome.updated_auth
            interchange = bps_of(amount, INTERCHANGE_BPS)
            self.ledger.post(now, f"clearing {clearing_id} ({outcome.reason})", [
                dr(recv(account_id), amount),
                cr(NETWORK_PAYABLE, amount - interchange),
                *( [cr(INTERCHANGE_INCOME, interchange)] if interchange else [] ),
            ])
            a.uncut_clearings.append((clearing_id, amount))
        result = ClearingResult(clearing_id, outcome.accepted, outcome.reason,
                                amount)
        self._remember(idempotency_key, fp, result)
        return result

    def cut_statement(self, *, idempotency_key: str, account_id: str,
                      now: datetime) -> StatementResult:
        payload = dict(cmd="cut", account_id=account_id)
        replayed, fp = self._idempotent(idempotency_key, payload)
        if replayed is not None:
            return replayed
        a = self._acct(account_id)
        total = a.unbilled_total
        if total == 0:
            result = StatementResult(None, 0)
        else:
            sid = self._id("stmt")
            # prepayments carry into the cohort as already-paid (cash, not
            # credits — prepaying does not shrink the reward base)
            a.statements[sid] = stmts.Statement(sid, account_id, now, total,
                                                paid=a.unbilled_paid)
            a.uncut_clearings.clear()
            a.unbilled_paid = 0
            # rewrite pseudo-cohort allocations onto the real statement so
            # settlements and returns land on the right cohort
            contributing: list[str] = []
            for pid, allocs in self._payment_allocations.items():
                if any(al.statement_id == UNBILLED for al in allocs):
                    self._payment_allocations[pid] = [
                        stmts.Allocation(sid, al.amount)
                        if al.statement_id == UNBILLED else al
                        for al in allocs]
                    contributing.append(pid)
            # fully prepaid at cut by already-settled money -> reward now;
            # if any contributing payment is still in flight, its settlement
            # will grant instead (and a bounce means no reward at all)
            stmt = a.statements[sid]
            if (stmt.is_paid() and sid not in self._statement_rewards
                    and all(self.payments[pid].status is ach.PaymentStatus.SETTLED
                            for pid in contributing)):
                reward = repayment.compute_reward(a.mode, stmt,
                                                  fully_paid_at=now)
                if reward is not None:
                    self._statement_rewards[sid] = reward
                    self.ledger.post(now,
                        f"reward {reward.mode.value} on {sid} (prepaid)", [
                            dr(REWARDS_EXPENSE, reward.cash_value),
                            cr(rewards(account_id), reward.cash_value),
                        ])
            result = StatementResult(sid, total)
        self._remember(idempotency_key, fp, result)
        return result

    def initiate_payment(self, *, idempotency_key: str, account_id: str,
                         amount: Cents, now: datetime) -> PaymentResult:
        payload = dict(cmd="pay", account_id=account_id, amount=amount)
        replayed, fp = self._idempotent(idempotency_key, payload)
        if replayed is not None:
            return replayed
        a = self._acct(account_id)
        if amount <= 0:
            raise EngineError("payment must be > 0")
        allocations, remainder = stmts.allocate_fifo(
            list(a.statements.values()), amount)
        # remainder prepays current-cycle (unbilled) spend — statements are
        # always older, so they absorb first (FIFO extended to the cycle)
        unbilled_take = min(remainder, a.unbilled_open)
        if remainder - unbilled_take > 0:
            raise OverpaymentError(
                f"payment exceeds open receivables by {remainder - unbilled_take}")
        payment_id = self._id("pmt")
        # ledger first, state second (fail closed if the post raises)
        self.ledger.post(now, f"ACH initiated {payment_id}", [
            dr(IN_TRANSIT, amount),
            cr(recv(account_id), amount),
        ])
        if unbilled_take > 0:
            allocations = allocations + [stmts.Allocation(UNBILLED, unbilled_take)]
            a.unbilled_paid += unbilled_take
        intent = ach.PaymentIntent(payment_id, account_id, amount,
                                   idempotency_key, now)
        self.payments[payment_id] = intent
        self._payment_allocations[payment_id] = allocations
        for alloc in allocations:
            if alloc.statement_id != UNBILLED:
                a.statements[alloc.statement_id] = stmts.apply_allocation(
                    a.statements[alloc.statement_id], alloc.amount)
        a.in_flight_ach += amount
        result = PaymentResult(payment_id, "initiated")
        self._remember(idempotency_key, fp, result)
        return result

    def settle_payment(self, *, idempotency_key: str, payment_id: str,
                       now: datetime) -> PaymentResult:
        payload = dict(cmd="settle", payment_id=payment_id)
        replayed, fp = self._idempotent(idempotency_key, payload)
        if replayed is not None:
            return replayed
        intent = self._intent(payment_id)
        intent = ach.settle(intent, now)
        # ledger first, state second: if the post raises, nothing moved
        # (production shell wraps command + postings in one DB transaction)
        self.ledger.post(now, f"ACH settled {payment_id}", [
            dr(CASH, intent.amount),
            cr(IN_TRANSIT, intent.amount),
        ])
        self.payments[payment_id] = intent
        a = self._acct(intent.account_id)
        a.in_flight_ach -= intent.amount
        granted: list[repayment.Reward] = []
        for alloc in self._payment_allocations[payment_id]:
            if alloc.statement_id == UNBILLED:
                continue  # no cohort yet; reward evaluated at cut
            s = a.statements[alloc.statement_id]
            if s.is_paid() and s.statement_id not in self._statement_rewards:
                reward = repayment.compute_reward(a.mode, s, fully_paid_at=now)
                if reward is not None:
                    granted.append(reward)
                    self._statement_rewards[s.statement_id] = reward
                    self.ledger.post(now,
                        f"reward {reward.mode.value} on {s.statement_id}", [
                            dr(REWARDS_EXPENSE, reward.cash_value),
                            cr(rewards(intent.account_id), reward.cash_value),
                        ])
        result = PaymentResult(payment_id, "settled",
                               sum(r.cash_value for r in granted))
        self._remember(idempotency_key, fp, result)
        return result

    def process_return(self, *, idempotency_key: str, payment_id: str,
                       return_code: str, now: datetime) -> PaymentResult:
        payload = dict(cmd="return", payment_id=payment_id, code=return_code)
        replayed, fp = self._idempotent(idempotency_key, payload)
        if replayed is not None:
            return replayed
        intent = self._intent(payment_id)
        post_settlement = ach.was_settled(intent)
        intent = ach.mark_returned(intent, return_code, now)
        self.payments[payment_id] = intent
        a = self._acct(intent.account_id)

        # 1) undo the money
        if post_settlement:
            self.ledger.post(now, f"ACH return {return_code} {payment_id}", [
                dr(recv(intent.account_id), intent.amount),
                cr(CASH, intent.amount),
            ])
        else:
            a.in_flight_ach -= intent.amount
            self.ledger.post(now, f"ACH pre-settle return {return_code} "
                                  f"{payment_id}", [
                dr(recv(intent.account_id), intent.amount),
                cr(IN_TRANSIT, intent.amount),
            ])

        # 2) re-open what this payment had paid down: statement cohorts
        # re-age; unbilled prepayments simply un-apply
        for alloc in self._payment_allocations[payment_id]:
            if alloc.statement_id == UNBILLED:
                a.unbilled_paid -= alloc.amount
            else:
                a.statements[alloc.statement_id] = stmts.reverse_allocation(
                    a.statements[alloc.statement_id], alloc.amount)

        # 3) claw back rewards on every statement this return reopened —
        # even if a *different* payment's settlement technically earned it.
        # Clawback is CAPPED at the current rewards balance: if the holder
        # already redeemed the reward before the funding payment bounced,
        # the shortfall stays in expense:rewards as issuer loss (found by
        # the stateful fuzzer — REVIEW.md F7; production fix is a vesting
        # window on redemption).
        clawed = 0
        for alloc in self._payment_allocations[payment_id]:
            reward = self._statement_rewards.pop(alloc.statement_id, None)
            if reward is not None:
                recoverable = min(reward.cash_value,
                                  self.rewards_balance(intent.account_id))
                if recoverable > 0:
                    self.ledger.post(now,
                        f"reward clawback {reward.statement_id}", [
                            dr(rewards(intent.account_id), recoverable),
                            cr(REWARDS_EXPENSE, recoverable),
                        ])
                    clawed += recoverable

        # 4) a returned payment's allocations are fully unwound: drop the
        # records so a later statement cut never treats this dead payment as
        # a contributor (stale records would wrongly block or corrupt the
        # reward-at-cut evaluation — REVIEW.md F9)
        self._payment_allocations[payment_id] = []

        result = PaymentResult(payment_id, f"returned:{return_code}", -clawed)
        self._remember(idempotency_key, fp, result)
        return result

    def reverse_auth(self, *, idempotency_key: str, account_id: str,
                     auth_id: str, now: datetime) -> AuthResult:
        """Merchant/network releases a hold before capture; open-to-buy is
        restored immediately."""
        payload = dict(cmd="reverse_auth", account_id=account_id,
                       auth_id=auth_id)
        replayed, fp = self._idempotent(idempotency_key, payload)
        if replayed is not None:
            return replayed
        a = self._acct(account_id)
        auth = a.auths.get(auth_id)
        if auth is None:
            raise EngineError(f"unknown auth {auth_id} on {account_id}")
        try:
            a.auths[auth_id] = card.reverse_hold(auth, now)
        except ValueError as e:
            raise EngineError(str(e)) from None
        result = AuthResult(auth_id, True, "reversed")
        self._remember(idempotency_key, fp, result)
        return result

    def fund_program(self, *, idempotency_key: str, amount: Cents,
                     now: datetime) -> TransferResult:
        """Capital into the program's settlement account (DR cash / CR equity).
        Network settlement is funded from here — this is the seam where a real
        program plugs in warehouse lines / receivable sales."""
        payload = dict(cmd="fund", amount=amount)
        replayed, fp = self._idempotent(idempotency_key, payload)
        if replayed is not None:
            return replayed
        if amount <= 0:
            raise EngineError("funding must be > 0")
        self.ledger.post(now, "program funding", [
            dr(CASH, amount),
            cr(PROGRAM_CAPITAL, amount),
        ])
        result = TransferResult(amount)
        self._remember(idempotency_key, fp, result)
        return result

    def settle_network(self, *, idempotency_key: str,
                       now: datetime) -> TransferResult:
        """Pay accumulated clearings out to the network (DR payable / CR cash).
        Refuses to overdraw program cash — fund first (fail closed rather
        than book a negative cash position)."""
        payload = dict(cmd="settle_network")
        replayed, fp = self._idempotent(idempotency_key, payload)
        if replayed is not None:
            return replayed
        payable = self.ledger.balance(NETWORK_PAYABLE)
        if payable > 0:
            if self.ledger.balance(CASH) < payable:
                raise EngineError("insufficient program cash; fund_program first")
            self.ledger.post(now, "network settlement", [
                dr(NETWORK_PAYABLE, payable),
                cr(CASH, payable),
            ])
        result = TransferResult(payable)
        self._remember(idempotency_key, fp, result)
        return result

    def redeem_rewards(self, *, idempotency_key: str, account_id: str,
                       amount: Cents, now: datetime) -> TransferResult:
        """Redeem accrued rewards as a statement credit: rewards liability
        pays down the receivable, FIFO like a payment. Redemptions never
        trigger rewards (no reward-on-reward compounding) and are terminal —
        an ACH return cannot reverse a redemption."""
        payload = dict(cmd="redeem", account_id=account_id, amount=amount)
        replayed, fp = self._idempotent(idempotency_key, payload)
        if replayed is not None:
            return replayed
        a = self._acct(account_id)
        if amount <= 0:
            raise EngineError("redemption must be > 0")
        if amount > self.rewards_balance(account_id):
            raise EngineError("redemption exceeds rewards balance")
        allocations, remainder = stmts.allocate_fifo(
            list(a.statements.values()), amount)
        if remainder > 0:
            raise OverpaymentError(
                f"redemption exceeds open receivables by {remainder}")
        self.ledger.post(now, f"rewards redemption {account_id}", [
            dr(rewards(account_id), amount),
            cr(recv(account_id), amount),
        ])
        for alloc in allocations:
            a.statements[alloc.statement_id] = stmts.apply_credit(
                a.statements[alloc.statement_id], alloc.amount)
        result = TransferResult(amount)
        self._remember(idempotency_key, fp, result)
        return result

    # -- reads -----------------------------------------------------------------
    def _intent(self, payment_id: str) -> ach.PaymentIntent:
        try:
            return self.payments[payment_id]
        except KeyError:
            raise EngineError(f"unknown payment {payment_id}") from None

    def receivable_balance(self, account_id: str) -> Cents:
        return self.ledger.balance(recv(account_id))

    def rewards_balance(self, account_id: str) -> Cents:
        return self.ledger.balance(rewards(account_id))

    def aging(self, account_id: str, now: datetime):
        return stmts.age_receivables(
            list(self._acct(account_id).statements.values()), now)
