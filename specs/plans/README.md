# Implementation plans

## Queue

The queue is empty.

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
