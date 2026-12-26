# Agent Refund Idempotency Lab

By Aventure Cloud.

> **Fictional, offline simulation.** Every order, amount, and actor here is
> invented; the payment gateway is a stub. No real money, agent, or payment
> provider is involved. It is **not production software** and nothing is
> deployed.

## Recruiter summary

Give an AI agent a refund tool and the dangerous failure is not a wrong
answer — it is a double refund: the tool succeeds, the response is lost,
the agent retries. This lab makes retries safe. Every refund carries an
idempotency key: same key + same payload replays the original result,
same key + different payload is a conflict, and an ambiguous tool failure
lands in `unknown` until reconciled against the gateway — never blindly
retried as a new refund. Amounts above an auto-approval limit need a named
human approver who is not the actor; a claimed "approved" flag from the
agent is deliberately ignored.

Proof from a real local run: **20 tests pass**, the demo exits 0, and the
evaluation gate prints `EVALUATION GATE: PASS`. In the demo the gateway
moves money then loses the response: first attempt `unknown`, replay stays
`unknown` with no second gateway call, reconcile settles to `succeeded`,
and exactly one charge exists.

## Architecture

```
agent ── request_refund(key, order, amount, actor, approval?)
            |
            1. key seen?  same payload -> replay result (no new charge)
                          different payload -> IdempotencyConflict
            2. validate: known order, positive integer cents,
               cumulative refunds <= amount paid,
               amount > auto limit -> human Approval (approver != actor,
               covers this order and amount); claimed flag ignored
            3. call payment tool (gateway also keys by idempotency key)
                 success            -> succeeded (counted once)
                 fail before charge -> failed (safe retry, same key)
                 fail after charge  -> unknown -> reconcile(key)
                                              asks gateway what happened
            |
        metrics: requests / replays / conflicts / rejected /
                 tool_failures / unknown / succeeded / total refunded
        export_state() / import_state()  <- restart recovery, replay-safe
```

## Evaluation

- The evaluation gate re-checks replay safety, conflict detection,
  approval enforcement, the ignored claimed-approval bypass, and the
  missing-key absent path; it exits non-zero on any regression.
- Metrics are part of the design, not an afterthought: replays, conflicts,
  tool failures, and unknowns are exactly the signals an operator needs to
  see whether agents are retrying safely or money is stuck in `unknown`.

## Failure modes handled

- Lost response after money moved → `unknown` + reconcile, counted once.
- Agent retry storm with the same key → replays, one gateway call.
- Key reuse with a different amount/order → conflict, nothing charged.
- Refund above the auto limit without approval, self-approval, approval
  for the wrong order/amount, or a bare `claimed_approved=True` → rejected.
- Cumulative refunds exceeding the amount paid → rejected.
- Service restart → exported state restores records; replay after restart
  still does not double-refund.

## How to run

Offline, Python standard library only, no network, no deployment:

```bash
python3 -m pytest -q                 # 20 tests
python3 scripts/demo.py              # lost-response refund scenario
python3 scripts/evaluation_gate.py   # prints EVALUATION GATE: PASS
```

Requires Python 3.11+ and pytest for the tests. The lab code itself has
zero third-party dependencies.

## Honest limits

- The gateway is a stub with scripted failure modes; a real PSP integration
  needs webhooks, settlement reports, and durable transactional storage —
  here state is in-memory with a manual export/import.
- No authentication of the actor or approver; identities are strings.
- Single-process simulation: no concurrent-request race testing, locking,
  or distributed idempotency store.
- Policy (limits, approval rules) is illustrative, not financial advice.

## Built vs planned

| Item | Status |
| --- | --- |
| Idempotency keys: replay, conflict, missing-key rejection | Built |
| Limits + human approval with separation of duties | Built |
| Tool-failure states (failed / unknown) + reconcile recovery | Built |
| Restart state export/import, operational metrics | Built |
| 20 tests (allowed / reject / absent / bypass) | Built |
| Real PSP, durable store, auth, concurrency hardening | Planned, not built |
