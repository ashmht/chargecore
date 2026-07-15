"""End-to-end walkthrough: spend -> statement -> early-pay cashback -> R01 bounce.

Run: python demo.py
"""
from datetime import datetime, timedelta

from chargecore.engine import CardProgramEngine
from chargecore.money import cents, fmt
from chargecore.repayment import RepaymentMode

T0 = datetime(2026, 1, 1, 9, 0)
d = lambda n: T0 + timedelta(days=n)

eng = CardProgramEngine()
eng.open_card_account("owner_llc", cents(250_000), RepaymentMode.EARLY_PAY_CASHBACK)
print(f"Opened net-60 account, limit {fmt(cents(250_000))}, mode=early-pay cashback\n")

# -- January spend ------------------------------------------------------------
for i, amt in enumerate([cents(42_000), cents(8_500), cents(13_750)], 1):
    a = eng.authorize(idempotency_key=f"a{i}", account_id="owner_llc",
                      amount=amt, now=d(i))
    eng.clear(idempotency_key=f"c{i}", account_id="owner_llc",
              amount=amt, auth_id=a.auth_id, now=d(i))
    print(f"  swipe {fmt(amt)}  ->  open-to-buy {fmt(eng.open_to_buy('owner_llc', d(i)))}")

s = eng.cut_statement(idempotency_key="cut-2026-01", account_id="owner_llc", now=d(31))
stmt = eng.accounts["owner_llc"].statements[s.statement_id]
print(f"\nStatement cut {fmt(s.total)}, due {stmt.due_at:%b %d} (net-60), "
      f"early-pay by {stmt.early_pay_deadline:%b %d}")

# -- early pay, earn 1.75% ------------------------------------------------------
p = eng.initiate_payment(idempotency_key="p1", account_id="owner_llc",
                         amount=s.total, now=d(33))
r = eng.settle_payment(idempotency_key="s1", payment_id=p.payment_id, now=d(35))
print(f"Paid in full on day 35 -> cashback {fmt(r.rewards_granted_value)}, "
      f"open-to-buy {fmt(eng.open_to_buy('owner_llc', d(35)))}")

# -- then the ACH bounces -------------------------------------------------------
eng.process_return(idempotency_key="r1", payment_id=p.payment_id,
                   return_code="R01", now=d(38))
print(f"\nDay 38: R01 return. Receivable reopened "
      f"{fmt(eng.receivable_balance('owner_llc'))}, cashback clawed back "
      f"(rewards balance {fmt(eng.rewards_balance('owner_llc'))}), "
      f"open-to-buy {fmt(eng.open_to_buy('owner_llc', d(38)))}")

print(f"\nTrial balance OK: {eng.ledger.trial_balance_ok()}  |  "
      f"journal entries: {len(eng.ledger.entries())}")
print("\nAging:", {b.label: fmt(b.amount) for b in eng.aging('owner_llc', d(38))})
