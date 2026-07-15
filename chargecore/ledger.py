"""Append-only double-entry journal.

Rules enforced at the door (fail closed):
  - every entry has >= 2 postings and debits == credits (I1)
  - every posting amount is strictly positive (I5)
  - accounts must be opened before use; account type fixes its normal balance
  - entries are immutable once posted; corrections are new reversing entries
"""
from __future__ import annotations

import itertools
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Iterable

from .money import Cents


class AccountType(Enum):
    ASSET = "asset"
    LIABILITY = "liability"
    EQUITY = "equity"
    INCOME = "income"
    EXPENSE = "expense"


# debit-normal account types: a debit increases the balance
_DEBIT_NORMAL = {AccountType.ASSET, AccountType.EXPENSE}


class Direction(Enum):
    DEBIT = "debit"
    CREDIT = "credit"


@dataclass(frozen=True)
class Posting:
    account_id: str
    direction: Direction
    amount: Cents  # strictly positive

    def __post_init__(self) -> None:
        if self.amount <= 0:
            raise ValueError(f"posting amount must be > 0, got {self.amount}")


@dataclass(frozen=True)
class JournalEntry:
    entry_id: int
    ts: datetime
    description: str
    postings: tuple[Posting, ...]


class LedgerError(Exception):
    pass


class Ledger:
    """In-memory journal. In production this is a Postgres table with an
    append-only constraint; the API surface is identical (see DESIGN.md)."""

    def __init__(self) -> None:
        self._accounts: dict[str, AccountType] = {}
        self._entries: list[JournalEntry] = []
        self._balances: dict[str, Cents] = {}  # signed, normal-balance-positive
        self._seq = itertools.count(1)

    # -- accounts ----------------------------------------------------------
    def open_account(self, account_id: str, account_type: AccountType) -> None:
        existing = self._accounts.get(account_id)
        if existing is not None and existing is not account_type:
            raise LedgerError(f"account {account_id} already open as {existing}")
        self._accounts[account_id] = account_type
        self._balances.setdefault(account_id, 0)

    def account_type(self, account_id: str) -> AccountType:
        try:
            return self._accounts[account_id]
        except KeyError:
            raise LedgerError(f"unknown account {account_id}") from None

    # -- posting -----------------------------------------------------------
    def post(self, ts: datetime, description: str,
             postings: Iterable[Posting]) -> JournalEntry:
        ps = tuple(postings)
        if len(ps) < 2:
            raise LedgerError("entry needs at least 2 postings")
        debits = sum(p.amount for p in ps if p.direction is Direction.DEBIT)
        credits = sum(p.amount for p in ps if p.direction is Direction.CREDIT)
        if debits != credits:
            raise LedgerError(f"unbalanced entry: DR {debits} != CR {credits}")
        for p in ps:
            if p.account_id not in self._accounts:
                raise LedgerError(f"unknown account {p.account_id}")

        entry = JournalEntry(next(self._seq), ts, description, ps)
        self._entries.append(entry)
        for p in ps:
            self._balances[p.account_id] += self._signed_delta(p)
        return entry

    def _signed_delta(self, p: Posting) -> Cents:
        debit_normal = self._accounts[p.account_id] in _DEBIT_NORMAL
        if (p.direction is Direction.DEBIT) == debit_normal:
            return p.amount
        return -p.amount

    # -- reads ---------------------------------------------------------------
    def balance(self, account_id: str) -> Cents:
        """Balance in the account's *normal* direction (asset debit-positive,
        liability credit-positive, etc.). May be negative (contra state)."""
        if account_id not in self._accounts:
            raise LedgerError(f"unknown account {account_id}")
        return self._balances[account_id]

    def entries(self) -> tuple[JournalEntry, ...]:
        return tuple(self._entries)

    def trial_balance_ok(self) -> bool:
        """Global check: Σ signed asset+expense == Σ signed liability+equity+income."""
        dr = sum(b for a, b in self._balances.items()
                 if self._accounts[a] in _DEBIT_NORMAL)
        cr = sum(b for a, b in self._balances.items()
                 if self._accounts[a] not in _DEBIT_NORMAL)
        return dr == cr


# posting helpers ------------------------------------------------------------
def dr(account_id: str, amount: Cents) -> Posting:
    return Posting(account_id, Direction.DEBIT, amount)


def cr(account_id: str, amount: Cents) -> Posting:
    return Posting(account_id, Direction.CREDIT, amount)
