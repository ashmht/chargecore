"""ACH repayment intents — pure state machine (A8).

ACH lies to you politely: settlement is provisional. A pull "settles" in ~2
days, we release credit and grant rewards — and an R01 can still arrive days
later and undo the money. The state machine makes the legal transitions
explicit; the engine translates transitions into ledger effects.

    INITIATED --settle--> SETTLED --return(R01..)--> RETURNED
    INITIATED --return (pre-settlement reject, e.g. R02/R03)--> RETURNED
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime
from enum import Enum

from .money import Cents


class PaymentStatus(Enum):
    INITIATED = "initiated"
    SETTLED = "settled"
    RETURNED = "returned"


# the return codes a repayment program actually sees, with semantics we act on
RETURN_CODES = {
    "R01": "insufficient_funds",
    "R02": "account_closed",
    "R03": "no_account",
    "R10": "unauthorized",
    "R29": "corporate_not_authorized",
}


@dataclass(frozen=True)
class PaymentIntent:
    payment_id: str
    account_id: str
    amount: Cents
    idempotency_key: str
    created_at: datetime
    status: PaymentStatus = PaymentStatus.INITIATED
    settled_at: datetime | None = None
    return_code: str | None = None
    returned_at: datetime | None = None


class TransitionError(Exception):
    pass


def settle(intent: PaymentIntent, at: datetime) -> PaymentIntent:
    if intent.status is not PaymentStatus.INITIATED:
        raise TransitionError(f"cannot settle from {intent.status}")
    return replace(intent, status=PaymentStatus.SETTLED, settled_at=at)


def mark_returned(intent: PaymentIntent, code: str, at: datetime) -> PaymentIntent:
    if code not in RETURN_CODES:
        raise TransitionError(f"unknown return code {code}")
    if intent.status is PaymentStatus.RETURNED:
        raise TransitionError("already returned")
    return replace(intent, status=PaymentStatus.RETURNED, return_code=code,
                   returned_at=at)


def was_settled(intent: PaymentIntent) -> bool:
    """True if money had (provisionally) moved — i.e. the return must reverse
    cash and re-open receivables, not just cancel an in-flight pull."""
    return intent.settled_at is not None
