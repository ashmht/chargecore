"""Statement cohorts and net-60 terms — pure.

A statement is a cohort of clearings between two cut dates. Full cohort balance
is due 60 days after cut (A5). Payments allocate FIFO by cohort (A6); an ACH
return re-opens the cohort it had paid down (A8).
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta

from .money import Cents

NET_TERMS = timedelta(days=60)
EARLY_PAY_WINDOW = timedelta(days=10)


@dataclass(frozen=True)
class Statement:
    statement_id: str
    account_id: str
    cut_at: datetime
    total: Cents          # sum of cohort clearings; immutable
    paid: Cents = 0       # cumulative settled payments + credits allocated here
    credited: Cents = 0   # portion of `paid` that came from statement credits
                          # (rewards redemptions) rather than real money

    @property
    def reward_base(self) -> Cents:
        """Reward-eligible amount: statement total net of credits. Prevents
        rewards from earning rewards (REVIEW.md F6)."""
        return self.total - self.credited

    @property
    def due_at(self) -> datetime:
        return self.cut_at + NET_TERMS

    @property
    def early_pay_deadline(self) -> datetime:
        return self.cut_at + EARLY_PAY_WINDOW

    @property
    def remaining(self) -> Cents:
        return self.total - self.paid

    def is_paid(self) -> bool:
        return self.remaining <= 0

    def is_past_due(self, now: datetime) -> bool:
        return not self.is_paid() and now > self.due_at


@dataclass(frozen=True)
class Allocation:
    statement_id: str
    amount: Cents


def allocate_fifo(statements: list[Statement],
                  amount: Cents) -> tuple[list[Allocation], Cents]:
    """Allocate a payment FIFO across unpaid statements (oldest cut first).
    Returns (allocations, unallocated_remainder). The shell applies any
    remainder to current-cycle (unbilled) spend; beyond that it rejects (a
    charge card holds no credit balances)."""
    if amount <= 0:
        raise ValueError("allocation amount must be > 0")
    allocations: list[Allocation] = []
    left = amount
    for stmt in sorted(statements, key=lambda s: (s.cut_at, s.statement_id)):
        if left == 0:
            break
        open_amt = stmt.remaining
        if open_amt <= 0:
            continue
        take = min(left, open_amt)
        allocations.append(Allocation(stmt.statement_id, take))
        left -= take
    return allocations, left


def apply_allocation(stmt: Statement, amount: Cents) -> Statement:
    if amount <= 0 or amount > stmt.remaining:
        raise ValueError("allocation exceeds remaining or is non-positive")
    return replace(stmt, paid=stmt.paid + amount)


def apply_credit(stmt: Statement, amount: Cents) -> Statement:
    """A statement credit (rewards redemption): pays the cohort down like a
    payment, but is excluded from the reward base and is never reversed."""
    if amount <= 0 or amount > stmt.remaining:
        raise ValueError("credit exceeds remaining or is non-positive")
    return replace(stmt, paid=stmt.paid + amount,
                   credited=stmt.credited + amount)


def reverse_allocation(stmt: Statement, amount: Cents) -> Statement:
    """ACH return: undo a prior allocation, re-opening the cohort."""
    if amount <= 0 or amount > stmt.paid:
        raise ValueError("reversal exceeds paid amount or is non-positive")
    return replace(stmt, paid=stmt.paid - amount)


@dataclass(frozen=True)
class AgingBucket:
    label: str
    amount: Cents


def age_receivables(statements: list[Statement], now: datetime) -> list[AgingBucket]:
    """Current / 1-30 / 31-60 / 60+ days past due."""
    buckets = {"current": 0, "1-30": 0, "31-60": 0, "60+": 0}
    for s in statements:
        r = s.remaining
        if r <= 0:
            continue
        if now <= s.due_at:
            buckets["current"] += r
        else:
            days = (now - s.due_at).days
            key = "1-30" if days <= 30 else "31-60" if days <= 60 else "60+"
            buckets[key] += r
    return [AgingBucket(k, v) for k, v in buckets.items()]
