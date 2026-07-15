"""Repayment-mode policy engine — pure (A7).

The same statement produces different economics depending on how the holder
repays. The reward is a *function of* (mode, statement, payment history, clock),
never state baked into the ledger at spend time — so mode can be chosen at
payment time and clawbacks are trivial to compute.

  FLOAT               pay by due date, no reward (holder keeps 60 days of float)
  EARLY_PAY_CASHBACK  statement fully paid within 10 days of cut -> 1.75% cashback
  POINTS              same window/full-pay rule -> 1.75 pts per $1, carried as a
                      liability at 1 cent per point redemption value

Issuer-conservative rules (disclosed): reward requires the FULL statement paid
inside the window; rounding is down; reward computed on statement total net of credits.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import Enum

from .money import Cents, bps_of
from .statements import Statement

CASHBACK_BPS = 175          # 1.75%
POINTS_PER_DOLLAR_X100 = 175  # 1.75 pts/$, scaled by 100
POINT_REDEMPTION_CENTS = 1    # 1 pt == 1 cent of liability


class RepaymentMode(Enum):
    FLOAT = "float"
    EARLY_PAY_CASHBACK = "early_pay_cashback"
    POINTS = "points"


@dataclass(frozen=True)
class Reward:
    statement_id: str
    mode: RepaymentMode
    cash_value: Cents   # ledger liability impact (cashback amount or points value)
    points: int         # 0 unless POINTS mode


NO_REWARD_MODES = {RepaymentMode.FLOAT}


def compute_reward(mode: RepaymentMode, stmt: Statement,
                   fully_paid_at: datetime | None) -> Reward | None:
    """Reward earned when a statement transitions to fully paid.

    fully_paid_at: settlement time of the payment that zeroed the statement,
    or None if the statement is not yet fully paid. Returns None when no
    reward is due.
    """
    if mode in NO_REWARD_MODES:
        return None
    if fully_paid_at is None or fully_paid_at > stmt.early_pay_deadline:
        return None  # partial/late — no reward (A7)
    if mode is RepaymentMode.EARLY_PAY_CASHBACK:
        cash = bps_of(stmt.reward_base, CASHBACK_BPS)
        if cash == 0:
            return None
        return Reward(stmt.statement_id, mode, cash, 0)
    if mode is RepaymentMode.POINTS:
        # 1.75 pts/$ == 175 pts per 10_000 cents-of-spend*... compute exactly:
        # points = floor(total_cents * 175 / 100 / 100)
        points = (stmt.reward_base * POINTS_PER_DOLLAR_X100) // 10_000
        if points == 0:
            return None
        return Reward(stmt.statement_id, mode, points * POINT_REDEMPTION_CENTS,
                      points)
    raise ValueError(f"unknown mode {mode}")
