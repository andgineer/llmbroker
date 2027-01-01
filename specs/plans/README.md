# Implementation plans

## Queue

| # | Step | Kind | Outcome |
|---|---|---|---|
| 1 | [Fix the routing bugs](routing-reliability.md#1-fix-the-routing-bugs) | bug fixes | Right key, bounded retries, honest errors |
| 2 | [Give a stream one owner](routing-reliability.md#2-give-a-stream-one-owner) | bug fix by simplification | Shutdown never hangs |
| 3 | [One owner per routed attempt](routing-reliability.md#3-one-owner-per-routed-attempt) | refactoring | `router.py` split by responsibility |
| 4 | [State the call options once](routing-reliability.md#4-state-the-call-options-once) | refactoring | 19 option lists become 6 signatures and one value |
| 5 | [Split the catalog](routing-reliability.md#5-split-the-catalog) | refactoring | Pool sync, lookup and reporting apart |
| 6 | [Share the SQL text](routing-reliability.md#6-share-the-sql-text) | refactoring | One SQL renderer for two drivers |
| 7 | [Share direct stream accounting](routing-reliability.md#7-share-direct-stream-accounting) | refactoring | Each stream rule written once |

Take the first row. Every step stands alone and none needs a joint release. The
[working rules](routing-reliability.md#working-rules) apply to each, and the
[rationale](routing-rationale.md) holds the evidence.

Steps 1 and 2 were prototyped against the current code. Before starting a later
step, check its named code against what the earlier steps left behind, and drop
whatever is already done.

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
