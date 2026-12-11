# Implementation plans

## Queue

| # | Plan | Readiness | Outcome |
|---|---|---|---|
| 1 | [Release pipeline](release-pipeline.md) | Source-bound | A Pages deployment cannot cancel the tests that gate a package release. |
| 2 | [Host gaps](host-gaps.md) | Source-bound | Bound a retry after a key refresh, expose synchronous rebuild, and list default secret names. Each item can ship separately. |
| 3 | [Futile wait](futile-wait.md) | Source-bound after host gaps item 1 | Return control when every eligible model is cooling beyond the caller's deadline. |
| 4 | [Rating after a failed write](rating-acknowledgement.md) | Source-bound | Deliver the answer and refuse a rating if its call record was never acknowledged. |
| 5 | [Catalog generations](catalog-generations.md) | Source-bound | Tell an installed reader when it must upgrade and verify the catalog against released readers. |
| 6 | [One rebuild per refresh](refresh-rebuild.md) | Source-bound | Avoid reading the installation twice after a successful background sync. |
| 7 | [Caller visibility](caller-visibility.md) | Functional | Expose provider usage on direct streams and the current routing latency bound. Each can ship separately. |
| 8 | [Direct-call journal](direct-call-journal.md) | Functional | Let a host inspect named-model calls through its broker's journal. |

The order is priority. The only dependency between rows is the retry deadline in host gaps
item 1 before futile wait. No rows need a joint release. For a functional item, settle its
public contract and tests before handing it to an implementer.

Provider APIs shipped and all three hosts have upgraded. The [host handout](../archive/provider-apis.md)
and [original architecture proposal](../archive/architecture-simplification.md) are archived.
Revisit stream ownership if a cancellation or cleanup defect needs it. Revisit database
rating storage if a host measures a problem reading ratings. Charging reader pauses to a
stream's budget would change the [existing deadline contract](../reference/decisions.md#a-budget-is-provider-time-not-wall-clock).

## Detail horizon

The queue is ordered work, not a set of implementation briefs that may be handed to
several executors at once. Only a **source-bound** row is executable. A **functional**
row preserves the problem, boundary and evidence, but deliberately leaves names,
signatures and test placement open until the item is selected for implementation.

Concretization is rolling:

1. Before handing off the first row, bind it to the current modules, call paths,
   tests and spec edits. That binding lives in the plan itself.
2. After its implementation and review, read its `Handover`, inspect the new source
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

A queued plan is a row in this file and a file beside it. How one is executed lives in `CLAUDE.md`
under "Executing a plan", and the rules binding on every plan live in
[`../reference/invariants.md`](../reference/invariants.md), which is loaded for every task. Neither
is restated here.
