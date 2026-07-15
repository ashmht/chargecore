# ChargeCore — Net-60 Charge Card Ledger & Billing Engine

A production-grade core for a net-60 business charge card program: authorization lifecycle, double-entry ledger, statement cohorts with 60-day
terms, a repayment-mode policy engine (float / early-pay cashback / points), and
idempotent ACH repayment ingestion with return handling.

## Assumptions (stated up front, deliberately)

**A1. Issuer-processor boundary.** We sit *behind* an issuer processor (Marqeta-style).
Auth requests and clearing records arrive as webhooks/files we do not control. We must
therefore tolerate: clearings without a matching auth (force posts), clearing amounts
that differ from the auth (tips, FX), duplicate delivery of any message.

**A2. Bank-partner boundary.** The sponsor bank owns the actual money movement. Our
ledger is the *program* ledger: receivables, network settlement payable, rewards
liability, and cash mirrors. We are not the bank's general ledger.

**A3. Money is integer minor units (cents).** No floats anywhere in the money path.
Reward math rounds **down** (issuer-favorable, disclosed in cardholder terms).

**A4. Auth holds are memo items.** Authorizations reduce open-to-buy but do NOT post
to the ledger. Only clearings create receivables. This matches how real card programs
account (auths are contingent, not assets).

**A5. Charge card, not revolving credit.** Full statement balance is due 60 days after
statement cut. No interest accrual, no minimum payments. Late = past-due state +
program actions (open-to-buy freeze), not finance charges.

**A6. Payment allocation is FIFO: statement cohorts oldest-first, then
current-cycle (unbilled) spend.** Prepayments against unbilled activity carry
into the statement at cut as already-paid cash (they do NOT reduce the reward
base — only rewards redemptions do). Partial payments are allowed everywhere.

**A7. Repayment mode is chosen per statement at payment time**, evaluated against the
early-pay window (within 10 days of statement cut; a statement fully prepaid
with settled money earns its reward at cut):
  - FLOAT: pay by due date, no reward.
  - EARLY_PAY_CASHBACK: full statement paid inside the window → 1.75% cashback,
    posted as rewards expense / rewards liability.
  - POINTS: full statement paid inside the window → 1.75 pts per dollar (points
    carried as a liability at 1¢/pt redemption value).
  Partial or late payments earn nothing (issuer-conservative; disclosed).
  Two further conservative rules: the reward window is judged by when funds
  *land* (ACH settlement), not initiation; and the reward base is the
  statement total NET of statement credits — redeemed rewards can never
  compound into new rewards.

**A8. ACH is asynchronous and can fail *after* success.** A repayment settles, credit
is released, a reward may be granted — and then an R01 (insufficient funds) return
arrives days later. The system must reverse cash, re-open the receivable, claw back
the reward, and re-consume open-to-buy (which may go negative). This is the single
nastiest flow in the system and is tested explicitly.

**A9. Idempotency everywhere.** Every externally-triggered command carries an
idempotency key. Replays return the original result and produce zero new ledger
entries. Same key + different payload = hard conflict error.

**A10. Single-threaded core.** The pure core is deterministic; the shell is designed
to run behind a per-account serialization point (partition by account_id in a real
deployment — e.g., Kafka key or row lock). Concurrency control is out of scope for
the toy but the seam is explicit.

## Architecture: Functional Core, Imperative Shell (FCIS)

    chargecore/
      money.py        pure   integer money, basis-point math (round-down)
      ledger.py       pure*  append-only double-entry journal (*append is the one effect)
      card.py         pure   auth/clearing decisions as functions of state
      statements.py   pure   cycle cut, cohort building, FIFO allocation, aging
      repayment.py    pure   reward policy: (mode, statement, payment, clock) -> Reward
      ach.py          pure   payment-intent state machine + return-code semantics
      engine.py       shell  orchestration, idempotency store, in-memory repo

All business decisions are pure functions over immutable snapshots; the engine applies
their emitted effects. Every test of a business rule needs zero mocks.

## Chart of accounts (program ledger, issuer perspective)

    ASSET      receivable:{account_id}      cleared spend owed by cardholder
    ASSET      cash:settlement              program cash at sponsor bank
    ASSET      ach:in_transit               initiated, unsettled ACH pulls
    LIABILITY  payable:network              owed to network/merchants for clearings
    LIABILITY  rewards:{account_id}         accrued cashback/points value
    INCOME     income:interchange           interchange earned on clearings
    EXPENSE    expense:rewards              reward cost

Key postings:

    Clearing $X (interchange i):  DR receivable X ....... CR payable:network X−i, CR income:interchange i
    Program funding $F:           DR cash:settlement F ... CR equity:program_capital F
    Network settlement:           DR payable:network ..... CR cash:settlement   (refuses to overdraw cash)
    ACH initiated $P:             DR ach:in_transit P .... CR receivable P   (allocation FIFO)
    ACH settled:                  DR cash:settlement P ... CR ach:in_transit P
    ACH returned (post-settle):   DR receivable P ........ CR cash:settlement P  (reversal, re-ages cohort)
    Cashback granted $R:          DR expense:rewards R ... CR rewards:{acct} R   (R = 1.75% of statement total NET of credits)
    Cashback clawback:            DR rewards:{acct} ...... CR expense:rewards    (capped at rewards balance; shortfall = issuer loss)
    Rewards redemption $D:        DR rewards:{acct} D .... CR receivable D       (statement credit, FIFO; terminal, never reversed)

## Invariants (property-tested with Hypothesis)

    I1. Every journal entry balances; the global trial balance always balances.
    I2. balance(receivable:acct) == Σ unpaid remainder across that account's cohorts.
    I3. open_to_buy == credit_limit − Σ pending auth holds − balance(receivable) at all times
        (may be negative only after a post-settlement ACH return).
    I4. Replaying any command with its original idempotency key changes nothing:
        identical result, identical entry count.
    I5. No ledger amount is ever ≤ 0; no float ever touches money.
    I6. Rewards granted − rewards clawed back == balance(rewards:acct) ≥ 0.

## What I would add before real production (explicitly out of scope)

Postgres persistence with the journal as the source of truth and `SELECT … FOR UPDATE`
per account; an outbox for emitted events; dispute/chargeback lifecycle; multi-currency;
statement PDF generation; reconciliation against processor and bank files (I've built
that muscle at Affirm — recon is where programs die).
