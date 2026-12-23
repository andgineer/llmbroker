# Implementation plans

## Queue

| # | Plan | Readiness | Outcome |
|---|---|---|---|
| 1 | [Release pipeline](release-pipeline.md) | Source-bound | A Pages deployment cannot cancel the tests that gate a package release. |
| 2 | [Retry deadline after a key refresh](host-gaps.md#1-a-callers-budget-holds-across-the-pass-that-follows-a-re-read) | Source-bound | Keep the second completion pass within the caller's original provider budget. |
| 3 | [Synchronous rebuild](host-gaps.md#2-the-synchronous-broker-re-reads-its-keys-on-request) | Source-bound | Let synchronous hosts reload keys through the public API. |
| 4 | [One rebuild per refresh](refresh-rebuild.md) | Source-bound | Avoid reading the installation twice after a successful background sync. |
| 5 | [Rating after a failed write](rating-acknowledgement.md) | Source-bound | Deliver the answer and refuse a rating if its call record was never acknowledged. |
| 6 | [Futile wait](futile-wait.md) | Source-bound after the retry deadline | Return control when every eligible model is cooling beyond the caller's deadline. |
| 7 | [Default secret enumeration](host-gaps.md#3-the-default-secrets-can-say-which-names-they-hold) | Source-bound | Let hosts compose the default secrets resolver with their own stores. |
| 8 | [Catalog compatibility check](catalog-generations.md#batch-1--the-compatibility-check) | Source-bound | Verify candidate catalogs against released readers. |
| 9 | [Catalog upgrade notices](catalog-generations.md#batch-2--upgrade-notices) | Source-bound after the compatibility check | Tell an installed reader when it must upgrade. |
| 10 | [Routing latency bound in snapshots](caller-visibility.md#learned-latency-bound) | Functional | Show hosts the per-model latency bound used by routing. |
| 11 | [Usage on direct streams](caller-visibility.md#usage-on-a-streamed-direct-call) | Functional | Expose provider-reported usage to callers consuming paid streams. |
| 12 | [Direct-call journal](direct-call-journal.md) | Functional | Let a host inspect named-model calls through its broker's journal. |

The order is priority. The retry deadline precedes futile wait, and the catalog compatibility
check precedes upgrade notices. No rows need a joint release. For a functional item, settle
its public contract and tests before handing it to an implementer.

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

A queue row points to a plan or a separately executable section of one. The handoff
follows "Executing a plan" in `CLAUDE.md`. The
[`../reference/invariants.md`](../reference/invariants.md) apply to every row.
