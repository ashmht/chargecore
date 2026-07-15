# Adversarial Review Findings

Discipline: attack the system after building it, fix
what's dangerous, document what's consciously accepted. Two review rounds.

## Round 1 — fixed during build

**F1 — Double reward on split payments (severity: money loss).**
Original design granted a reward at each payment settlement whose allocation
touched a fully-paid statement. Two payments splitting one statement would each
observe `is_paid() == True` at their own settlement and grant 1.75% twice.
Fix: rewards are keyed by *statement* (`_statement_rewards`), granted at most
once. Regression: `test_split_payments_grant_exactly_one_reward...`.

**F2 — Clawback attributed to the wrong payment (severity: money loss).**
If statement S is zeroed by payments A then B, the reward attaches to B's
settlement — but if A bounces, S reopens and the reward must go, even though A
"earned nothing." Fix: clawback iterates the returned payment's *allocations*
and claws any rewarded statement it reopens.

**F3 — Wall-clock time in idempotency payloads.**
`cut_statement` originally fingerprinted the cut timestamp, so a legitimate
retry raised IdempotencyConflict instead of replaying. Fingerprints now contain
business content only; callers use business-period keys (`cut-2026-01`).

## Round 2 — found in critical re-review

**F4 — FIFO tie-break broken by lexicographic IDs (severity: correctness).**
`allocate_fifo` tie-breaks on statement_id, and `"stmt_10" < "stmt_7"` as
strings — two statements cut at the same instant could allocate out of order.
Fix: all engine IDs are zero-padded 8-digit monotonic (`stmt_00000007`), making
string order == creation order. `test_fifo_tiebreak_not_fooled_by_id_lengths`
documents the raw hazard.

**F5 — Cross-account auth reference silently booked (severity: fraud surface).**
A clearing naming an auth owned by a *different* account fell through to the
force-post path and booked against the account in the message. Fix: a global
auth→owner index; mismatches are rejected to the exception queue
(`auth_account_mismatch`). Unknown auth IDs still force-post (processor-
originated clearings are guaranteed).

**F6 — Reward compounding via redemption (severity: money loss).**
Redeem $50 of rewards against a $100 statement, cash-pay the remaining $50
inside the window → reward computed on the full $100 total. Rewards earning
rewards. Fix: statements track `credited` separately; the reward base is
`total − credited` (`Statement.reward_base`). Regression:
`test_rewards_compute_on_base_net_of_credits`.

**F7 — Negative rewards liability on redeem-then-bounce (severity: accounting
corruption). FOUND BY THE STATEFUL FUZZER, not by inspection.** Sequence:
earn cashback → redeem it → the payment that funded the reward returns (R10
can arrive up to 60 days out). Clawback debited the full reward from a
liability that had already been spent, driving it negative and breaking I6.
Fix: clawback is capped at the current rewards balance; the unrecoverable
portion remains in `expense:rewards` as recognized issuer loss. Production
recommendation: vest rewards for a return-window period before they become
redeemable (and accept residual R10 tail risk as a loss line). Regression:
`test_redeem_then_bounce_caps_clawback_at_balance`.

Also in round 2: ledger postings ordered before state mutation in
`settle_payment` (fail-closed if a post raises; production shell wraps command
+ postings in one DB transaction), `returned_at` recorded on intents, and four
new commands — `reverse_auth`, `fund_program`, `settle_network` (refuses to
overdraw program cash), `redeem_rewards` — all driven by new fuzzer rules.

## Round 3 — critical re-review

**R1 — Closed A1: current-cycle spend is now payable.** Prepayments allocate
to a pseudo-cohort (`__unbilled__`) after statements; at cut they carry into
the new statement as already-paid cash and the allocation records are
rewritten onto the real cohort, so later settlements and returns land
correctly. A statement fully prepaid with *settled* money earns its reward at
cut; if a contributing payment is still in flight, its settlement grants
instead — and a bounce means no reward. Prepayments do NOT shrink the reward
base (only rewards redemptions do). Six new scenario tests + fuzzer coverage
(the `pay` rule now targets statements + unbilled; invariant I2 extended).

**F8 — Inconsistent post/mutate ordering in `initiate_payment` (severity:
crash consistency).** `settle_payment` was fixed in round 2 to post the
ledger entry before mutating state; `initiate_payment` still mutated
statements and in-flight totals first. Now consistent: ledger first, state
second, everywhere.

**F9 — Stale allocation records on returned payments (severity: latent
correctness).** A returned payment's allocations stayed in
`_payment_allocations` after being fully unwound. Harmless in rounds 1–2 —
but the new reward-at-cut evaluation walks allocation records to find
contributing payments, and a dead payment's record would wrongly block (or
worse, later corrupt) the grant. Records are now cleared on return.
Regression: `test_prepayment_bounce_before_cut_reopens_unbilled`.

Also: `reverse_auth` wraps domain `ValueError`s in `EngineError` for a
consistent API surface, and the project ships `pyproject.toml` metadata.

## Accepted with eyes open (would fix before production)

**A1 — Unbounded in-memory growth** of auth and idempotency maps; naive
datetimes; O(n) past-due scan per auth. Persistence-layer concerns the
in-memory shell deliberately ignores (DESIGN.md A10).

**A2 — Shared idempotency namespace across command types.** Callers must
namespace keys. Payload fingerprinting converts collisions into loud conflicts
rather than silent corruption, which is the failure mode that matters.

**A3 — Rewards vest instantly** (see F7). The cap-at-balance rule keeps the
books consistent; a vesting window is the right product fix.

## Attacks the system survives

- Replay of every command type mid-stream (I4 + entry-count assertions)
- R01 after credit release with intervening spend → negative open-to-buy,
  ledger balanced (`test_r01_can_drive_open_to_buy_negative`)
- Pre-settlement return (R02) unwinding in-transit funds
- Over-capture beyond 20% tolerance; clearing on expired/reversed auths;
  force posts; cross-account auth references
- Redeem-then-bounce (F7), redemption of unearned/over-receivable amounts,
  redemption-driven reward compounding (F6)
- Prepay-then-bounce, both before and after statement cut
- 300 randomized operation sequences × 50 steps across 9 operation types with
  all invariants asserted after every single step (Hypothesis stateful)
