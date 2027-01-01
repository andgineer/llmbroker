# Why change routing and streaming?

[Steps](routing-reliability.md) · [Queue](README.md) · [Mission](../reference/mission.md)

The goal is simpler code: one owner per responsibility, no copied logic, no module
mixing unrelated jobs. Bugs go first, because their regression tests then guard the
refactoring.

## The bugs

Each was reproduced through the public API at `49e99c8a7` with local mock providers.
They show what can happen, not how often it does.

| Step | What happened | Weight |
|---|---|---|
| 1 | Two overlapping 401s on Alice's own key rejected the shared key too, for every caller. | High |
| 1 | One model answering 429 with `Retry-After: 0` got 1,024 requests in 0.2 s. Then the backoff power overflowed, a raw `OverflowError` reached the caller and the slot was never returned. A long streak with a positive delay overflows the same way. | High |
| 1 | Text, then an error object, then `[DONE]` was returned as a complete answer with an `OK` row. | High |
| 1 | With the HTTP ceiling cut to 0.2 s, a provider that stalled after its first text raised the caller's own timeout, was not cooled, and left a budget miss, with no `wait` and with a longer one. | Medium |
| 1 | After a 400, a cooldown longer than `wait` raised "timeout" from `ask`. `stream` raised the 400. | Medium |
| 1 | A slow 429 body held a 0.1 s budget for 1 s. | Low |
| 1 | A corrupt gzip body raised `DecodingError` from `ask` with a healthy model untried. | Low |
| 2 | Closing a stream while a task read it inside `async with` hung both tasks. | High |
| 3 | A call cancelled while re-reading its key, just after its slot was reserved, kept the slot for good. This needed forced timing. | Low |

The two low bugs in step 1 stay because each is a one-line fix.

**Prototype result.** Steps 1 and 2 were tried in a scratch copy. Every reproduction
for them then behaved correctly. Of the non-Docker tests on the native clock, 15
failed: 7 call the key-rejection method with its old signature, 2 expect the old
error wording, and 6 build a stream handle from the start function that step 2
removes. The Docker tests, the coarse-clock pass and `invoke downstream` were not run.

## The structure

| Step | What is there | What changes |
|---|---|---|
| 2 | The public handle and the routed stream behind it both track the active read, refuse a second one and own a cleanup task. The hang comes from the handle cancelling the reader's own task. | The routed stream is the only owner. |
| 3 | `router.py` (756 lines) holds the HTTP client, acquisition, racing, attempt settlement and the journal. Streaming reaches it through 22 fields. A single answer travels through a generator read once. | Settlement gets its own module, and a single answer is a plain return. |
| 4 | The call options are written out in 19 signatures. `AsyncBroker` and `Broker` add 243 lines that only delegate. | One typed signature per method, async and sync. |
| 5 | `catalog.py` (465 lines) syncs the pool, looks up declared models, finds key help and logs health changes. | Three focused modules. |
| 6 | 109 non-blank lines are identical in the SQLite and Postgres drivers. | One renderer for the SQL text. |
| 7 | Both direct clients repeat usage merging and the empty-answer check. | The object they share holds both rules. |

## What stays as it is

- `models.py` and `pool.py` are long and each has one job. Length alone is no reason
  to split a module.
- `stream_owner.py` is judged again after step 3. Its two delivery modes share most of
  their state, so splitting them today would only spread it.
- Sync and async transport loops stay separate. Merging them would hide native I/O
  behind an abstraction that saves a few lines.
- No generic base client, universal race engine or interface per callback.

Success means fewer owners and fewer copies with the same behavior. There is no
line-count target.
