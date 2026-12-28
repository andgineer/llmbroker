# Implementation plans

## Queue

| # | Plan | Readiness | Outcome |
|---|---|---|---|
| 1 | [Close a stream during an active read](routing-reliability.md#1-close-a-stream-during-an-active-read) | source-bound | Deadlock-free shutdown |
| 2 | [Reject only the credential used](routing-reliability.md#2-reject-only-the-credential-used) | functional | Isolated credential rejection |
| 3 | [Bound immediate retries and exponential backoff](routing-reliability.md#3-bound-immediate-retries-and-exponential-backoff) | functional | Bounded retries and safe backoff |
| 4 | [Recognize explicit provider errors in chat streams](routing-reliability.md#4-recognize-explicit-provider-errors-in-chat-streams) | functional | No silent partial success |
| 5 | [Bound streaming error-body reads](routing-reliability.md#5-bound-streaming-error-body-reads) | functional | Bounded error reads |
| 6 | [Distinguish provider ceiling from caller expiry](routing-reliability.md#6-distinguish-provider-ceiling-from-caller-expiry) | functional | Correct timeout attribution |
| 7 | [Fail over on corrupt HTTP compression](routing-reliability.md#7-fail-over-on-corrupt-http-compression) | functional | Consistent decoding failover |
| 8 | [Preserve client errors through queue timeout](routing-reliability.md#8-preserve-client-errors-through-queue-timeout) | functional | Actionable request errors |
| 9 | [Remove the duplicate lane reader and aliases](routing-reliability.md#9-remove-the-duplicate-lane-reader-and-aliases) | functional | One lane reader |
| 10 | [Extract shared attempt ownership](routing-reliability.md#10-extract-shared-attempt-ownership) | functional | One owner for attempt settlement |
| 11 | [Simplify single-result routing](routing-reliability.md#11-simplify-single-result-routing) | functional | Single-result atomic path |
| 12 | [Share direct stream accounting](routing-reliability.md#12-share-direct-stream-accounting) | functional | Shared direct response handling |

Read the [stage protocol](routing-reliability.md#protocol-for-every-stage) before
assignment. Each row has its own push and green CI gate. The
[review rationale](routing-rationale.md) records the evidence and trade-offs.

The order is priority. No rows need a joint release. For a functional item, settle
its public contract and tests before handing it to an implementer.

## Detail horizon

The queue is ordered work, not a set of implementation briefs that may be handed to
several executors at once. Only a **source-bound** row is executable. A **functional**
row preserves the problem, boundary and evidence, but deliberately leaves names,
signatures and test placement open until the item is selected for implementation.

Concretization is rolling:

1. Before handing off the first row, bind it to the current modules, call paths,
   tests and spec edits. That binding lives in the plan itself.
2. After its implementation and review, read its handover, inspect the new source
   and re-evaluate the rest of the queue. Remove work the code already did, split or
   combine items whose seams moved, and only then make the next row source-bound.
3. A later row that is already source-bound is still revalidated, not rewritten in
   advance. If its named surface still exists and the preceding diff did not change
   its assumptions, the revalidation is a small check rather than a new planning
   pass.
4. Hand off one source-bound row at a time. Do not ask an executor to fill in a
   functional row while implementing it: the unresolved public shape is planning
   work, and discovering it inside the implementation diff makes review impossible.

This keeps durable detail now — dependencies, outcome, exclusions and acceptance
evidence — while postponing volatile detail: private helper names, exact signatures
and test locations beyond the next implementation boundary.

## What does not belong here

This directory holds work that is going to be done, and nothing else. Every new plan is
checked against one failure mode first: a mechanism sized for a problem this pool does not
have ([`../reference/mission.md`](../reference/mission.md#the-size-of-the-problem)). An idea
that fails it, or that waits on evidence nobody is gathering, is not parked here: it is
recorded once, with what would reopen it, in
[`../reference/decisions.md`](../reference/decisions.md#rejected), and has no file and no row.

A queue row points to a plan or a separately executable section of one. The handoff
follows "Executing a plan" in `CLAUDE.md`. The
[`../reference/invariants.md`](../reference/invariants.md) apply to every row.
