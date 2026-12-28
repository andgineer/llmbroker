# Routing reliability and simplification

[Review evidence and rationale](routing-rationale.md) · [Queue](README.md)
· [Invariants](../reference/invariants.md)

One numbered section is one assignment. Start with the first unfinished row.
Paths below are relative to `src/llmbroker/` unless they start with `tests/`.
The review baseline is `49e99c8a7`. Use the current checkout for implementation.

## Protocol for every stage

1. Read the preceding handover and review, check the previous push is green,
   and compare local HEAD with fetched `origin/main`. Preserve unrelated work.
   Before a functional row is assigned, the maintainer or planning agent must
   verify the named seams, tests and reference edits against that green revision,
   update this brief if needed and mark only that row source-bound. Skip work
   already done. Resolve any new contract question before handing off.
2. Read AGENTS.md, the invariants and the linked rules for this stage. Activate
   with `. ./activate.sh` in every shell before running Invoke or pytest.
   Start each fix with a failing focused regression. For a refactor, pin existing
   behavior first. Use local mock transports, events for interleavings and bounded
   test timeouts. Follow the clock slack rule. Cover every new function.
3. Keep the public API, storage schema and optional imports stable. Make only
   this stage's edits. Where a reference edit is specified, land it with the
   behavior. Otherwise the existing rule stands. Keep both planning files.
4. Run `invoke pre` and `invoke test` after each batch with Docker running.
   Require both passes green with no skips. Run `invoke downstream` once on
   the final source diff. Apply the host regression and upgrade-plan rules in
   AGENTS.md. Review the diff and any repair before pushing.
5. In the authorized implementation session, commit just this stage and push
   normally to `main`. No version change, tag, release, hook bypass or force push.
   If main moved, reconcile and repeat the gates on the integrated revision.
   If direct pushes are blocked, report the blocker and keep the next stage closed.
6. Record the pushed SHA. Check **all three push workflows** on that SHA.
   Poll for missing runs, then watch each run to completion. With GitHub CLI use

   ```sh
   sha=$(git rev-parse HEAD)
   gh run list --branch main --event push --commit "$sha" --json databaseId,workflowName,headSha,status,conclusion,url
   gh run watch RUN_ID --exit-status
   ```

   Require success for `CI`, `static source code checks` and `docs`.
   Missing, cancelled or failed runs leave the stage open. Inspect failures,
   repair this stage and recheck all workflows on the new SHA. Rerun a proven
   infrastructure failure on the same SHA. Never substitute another green commit.
7. Stop after that stage. Hand over SHA, workflow links, regression evidence,
   both pass counts, downstream per host, deviations and outstanding risks.
   The next planning pass records the completed SHA in the queue and advances
   one row after review. Preserve prior rows as evidence until maintainer cleanup.

## 1. Close a stream during an active read

- Extend `tests/test_router_stream.py` beside
  `test_broker_close_interrupts_a_stream_operation`. In a task enter
  `async with handle` and iterate. Block the provider after signaling entry.
  From another task close the handle or broker. Cover an initial pull and
  `another()` after a complete answer. Bound the join and clean up on failure.
- In `broker/result.py` make StreamHandle own only the pending operation,
  including lazy start. Cancel and await that operation during close. Keep
  single-operation exclusion, cancellation propagation and shared shielded cleanup.
  Check `broker/stream_owner.py` before adding any additional task there.
- Both tasks terminate, the provider closes once, the broker drops its handle
  and all slots return. Recheck close before start, repeated close, cancellation
  of a close waiter, lazy provisioning, retained answers and synchronous pulls.
  See [stream lifetime](../reference/decisions.md#streamed-alternatives-live-until-close).

## 2. Reject only the credential used

- In `tests/test_callers.py` warm a shared key and give Alice a private key.
  Hold Alice's request, rebuild, use the shared key successfully, then return
  401 to Alice. Also overlap two private failures with a working fallback.
  Repeat with 403, a rotated private key and a genuinely rejected shared key.
- In `broker/keyring.py`, `broker/route_state.py` and `broker/router.py`
  retain the supplying ring and credential identity through settlement.
  Compare before withdrawing. Preserve caller scope for journal attribution
  when a shared key paid. Keep secrets out of logs, reprs and persisted rows.
- Check Bob and the shared caller before and after rebuild. A replacement
  survives a stale rejection. The same rejected value remains withdrawn.
  Check both routing paths against [selection](../reference/rules/selection.md)
  and [scope](../reference/rules/backends.md#per-user-scoping).

## 3. Bound immediate retries and exponential backoff

- In `tests/test_router.py` and `tests/test_wait_budget.py` use a guarded mock
  that fails the test on extra requests. Return 429 or 503 with zero delay or
  a past HTTP date. Cover one model, a healthy second choice, parallel recovery
  on and off, optimizer on and off, and zero, positive and unset wait.
- In `broker/verdict.py`, `broker/route_state.py` and `broker/router.py`
  exclude a model with a nonpositive effective retry delay for the rest of
  that routing pass, including race refills. Try other eligible models.
  Preserve the existing single exhaustion re-read and original answer deadline.
  With only such exclusions use the existing excluded outcome. A new call
  can try the model immediately. Keep positive cooldown and queue semantics.
- Bound the calculation before an exponent can overflow. Test a seeded streak
  above 1,024 with zero and positive bases. Check the capped delay, one row per
  attempt, no outstanding recovery claim and immediate reuse of a capped slot.
  Exercise streaming too. Preserve the existing first-failure calculation.
- Add the immediate-retry rule to [selection](../reference/rules/selection.md)
  alongside cooldown. Check [parallelism](../reference/decisions.md#parallelism-is-explicit-or-recovery-owned).

## 4. Recognize explicit provider errors in chat streams

- In `tests/test_router_stream.py` send a chat SSE object containing a provider
  error with message and code, followed by `[DONE]`. Test before output and
  after text. Include unrelated metadata, usage-only events and normal stops.
- Recognize an explicit error payload in `wire/chat_completions.py` through
  the existing invalid-stream path in `chat.py`. Keep usage already received.
  Before output fail over. After ordinary output raise StreamInterruptedError,
  cool the model and write no OK row for it. Preserve raced replacement rules.
- Cover sync and async direct streams in `tests/test_direct.py` with the typed
  invalid response. Keep direct stop-reason handling unchanged. See
  [failure classification](../reference/rules/call-path.md#classifying-a-failure).

## 5. Bound streaming error-body reads

- In `tests/test_whole_answer_budget.py` return immediate 429 headers with a
  blocked async body. Assert the budget cancels the read before the test lets
  the body finish. Verify response closure, slot release and one settlement.
- In `broker/streaming.py` apply the same provider and caller deadlines to
  reading a non-success body as to opening it. Keep the status, snippet and
  Retry-After handling for a promptly read body. Check cancellation and a
  healthy fallback while budget remains. See [budgets](../reference/rules/call-path.md).

## 6. Distinguish provider ceiling from caller expiry

- In `tests/test_whole_answer_budget.py` shorten the global ceiling, yield text
  and stall. Cover no caller budget, a longer caller budget and a shorter one.
  Use separated deadlines. Include pre-delta and paused-reader controls.
- In `broker/streaming.py` carry the firing deadline's source through the timed
  await and failure settlement. Recompute after pause or resume. Keep transport
  exceptions distinct from expiration of the library's own timer.
- After output the global ceiling interrupts, cools and records no caller
  budget. Caller expiry raises LLMTimeoutError, records the miss and leaves
  availability intact. Verify usage and receipt state. See
  [provider time](../reference/decisions.md#a-budget-is-provider-time-not-wall-clock).

## 7. Fail over on corrupt HTTP compression

- In `tests/test_transport.py` and `tests/test_router_stream.py` return invalid
  gzip bytes from A and a valid answer from B. Deliver bytes through an async
  response stream so HTTPX performs decoding. Test atomic and streamed calls.
- In `broker/verdict.py` classify HTTPX decoding errors as provider failures.
  Check cooldown and the failed row for A, success for B and no raw decoding
  error. Keep unexpected application exceptions visible. Check interruption
  after exposed text using a stream that raises a decoding error on a later read.

## 8. Preserve client errors through queue timeout

- In `tests/test_wait_budget.py` return 400 from A. In one case hold B's only
  slot past a positive budget. In another return 503 from B with Retry-After
  beyond that budget. Release the held slot in cleanup.
- In `broker/router.py` preserve the last actionable client error on actual
  and provably futile acquisition timeout. Check status and detail, no cooldown
  for A, normal timeout and retry_at without a previous client error, unchanged
  zero-wait handling, and stream parity. See
  [futile waits](../reference/decisions.md#a-budget-is-not-slept-out-for-a-known-outcome).

## 9. Remove the duplicate lane reader and aliases

- Search all importers of Router's private streaming aliases. In
  `tests/test_race.py` exercise cancellation before the first task step with
  a local never-started coroutine and the real stop path. Keep assertions for
  slot return and an empty journal. Exercise actual draining through routed streams.
- Remove the test-only drain in `broker/streaming.py` and its Router alias.
  Import stream types from their defining modules in tests and `broker/llms.py`.
  Verify no stale imports or replacement re-exports. Run race and recovery tests.

## 10. Extract shared attempt ownership

- Pin release and journal counts in `tests/test_router.py`, `tests/test_race.py`
  and `tests/test_router_stream.py`. Inject failure during key lookup, request
  building and provider I/O. Exercise cancellation before start and during
  settlement. Use two occupied slots on one model to detect double release.
- Move common preparation, timeout calculation, payer, backoff, disposition
  and journal acknowledgment from `broker/router.py` into one focused internal
  attempt module. Protect the entire interval after reservation, including
  request construction in `broker/streaming.py`. Keep pre-start release owned
  by the lane driver. Preserve unacknowledged answers and rating refusal.
- Give both paths the same concrete attempt collaborator. Remove corresponding
  callback fields and wiring from StreamBackend. Keep scheduling with the
  router and stream owner. Check no import cycle or second settlement path.
  Update the ownership map in [call path](../reference/rules/call-path.md).

## 11. Simplify single-result routing

- Trace Router.chat through the atomic route, lane and attempt in
  `broker/router.py` and `broker/route_state.py`. Replace the single-result
  generator protocol with a coroutine returning a result or a failed outcome.
  Remove unused atomic receipt forwarding, generic iteration and generator
  close plumbing. Retain the streaming generator and shared deadline handling.
- Preserve cancellation and loser settlement in finally. In `tests/test_race.py`
  and `tests/test_router.py` check single success, all failures, simultaneous
  winners, refill, cancellation, tool-only results, usage, trace and rating
  identity. Check retained stream alternatives in `tests/test_answer_recovery.py`.
  Remove unused callback wiring after checking all callers.

## 12. Share direct stream accounting

- In `direct.py` put usage merging, produced-text tracking, malformed-response
  usage and empty-answer validation in the existing report object. Keep the
  synchronous and asynchronous transport loops, close methods and public types.
- Parameterize equivalent cases in `tests/test_direct.py` for both wires and
  clients. Cover cumulative usage, empty output, explicit errors, early close,
  timeout, caller-owned clients and partial usage after failure. Check collection
  of abandoned streams. Preserve the report's one-way ownership.
