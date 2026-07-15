"""Authorization & clearing lifecycle — pure decision functions.

Per DESIGN.md A1/A4:
  - Auths are memo holds against open-to-buy; they never touch the ledger.
  - Clearings are the accounting event. They may arrive without an auth
    (force post), may differ from the auth amount (tip tolerance), and may
    partially capture an auth (remainder is released).
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from enum import Enum

from .money import Cents

AUTH_TTL = timedelta(days=7)          # network auth hold expiry
OVER_CAPTURE_TOLERANCE_BPS = 2_000    # clearing may exceed auth by 20% (tips)


class AuthStatus(Enum):
    PENDING = "pending"
    CAPTURED = "captured"
    REVERSED = "reversed"
    EXPIRED = "expired"


@dataclass(frozen=True)
class Authorization:
    auth_id: str
    account_id: str
    amount: Cents
    created_at: datetime
    status: AuthStatus = AuthStatus.PENDING

    @property
    def expires_at(self) -> datetime:
        return self.created_at + AUTH_TTL

    def is_holding(self, now: datetime) -> bool:
        return self.status is AuthStatus.PENDING and now < self.expires_at


@dataclass(frozen=True)
class AuthDecision:
    approved: bool
    reason: str


def decide_auth(amount: Cents, open_to_buy: Cents,
                account_frozen: bool) -> AuthDecision:
    """Pure auth decision. open_to_buy already nets out holds + receivable."""
    if amount <= 0:
        return AuthDecision(False, "invalid_amount")
    if account_frozen:
        return AuthDecision(False, "account_frozen")
    if amount > open_to_buy:
        return AuthDecision(False, "insufficient_open_to_buy")
    return AuthDecision(True, "approved")


def reverse_hold(auth: Authorization, now: datetime) -> Authorization:
    """Merchant/network releases the hold before capture. Only a live
    PENDING hold can be reversed; anything else is a no-op-worthy conflict
    the caller must surface."""
    if auth.status is not AuthStatus.PENDING:
        raise ValueError(f"cannot reverse auth in {auth.status}")
    return replace(auth, status=AuthStatus.REVERSED)


@dataclass(frozen=True)
class ClearingOutcome:
    accepted: bool
    reason: str
    updated_auth: Authorization | None  # None if force post / no auth


def apply_clearing(amount: Cents, auth: Authorization | None,
                   now: datetime) -> ClearingOutcome:
    """Decide a clearing. Networks can clear without/after an auth, so we
    accept force posts (auth=None) and clearings against expired auths —
    the network guarantees them, we just lose the memo hold accounting.
    Clearings above tolerance vs. a live auth are rejected to the exception
    queue (real world: rep review), not silently accepted."""
    if amount <= 0:
        return ClearingOutcome(False, "invalid_amount", None)
    if auth is None:
        return ClearingOutcome(True, "force_post", None)
    if auth.status is AuthStatus.CAPTURED:
        return ClearingOutcome(False, "auth_already_captured", None)
    if auth.status is AuthStatus.REVERSED or not auth.is_holding(now):
        # hold gone; clearing still stands on its own (network guarantee)
        return ClearingOutcome(True, "cleared_without_hold", None)
    max_capture = auth.amount + (auth.amount * OVER_CAPTURE_TOLERANCE_BPS) // 10_000
    if amount > max_capture:
        return ClearingOutcome(False, "over_capture_tolerance", None)
    return ClearingOutcome(True, "captured",
                           replace(auth, status=AuthStatus.CAPTURED))
