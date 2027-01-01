# Routing reliability and simplification

[Rationale](routing-rationale.md) · [Queue](README.md)
· [Invariants](../reference/invariants.md)

Paths are relative to `src/llmbroker/` unless they start with `tests/` or `specs/`.

## Working rules

- `CLAUDE.md` governs execution: activation, gates, downstream, commits and handover.
  One step is one reviewed change. Start the next once CI is green on the previous one.
- A bug fix starts with a failing test. A refactoring starts by checking that existing
  tests pin the behavior, and adds the missing ones first.
- Tests use mock transports, events for interleaving and bounded waits.
- Steps 3 to 7 change no public behavior. If one seems to need it, stop and raise it.
- Decision entries below go into `specs/reference/decisions.md` verbatim, in the same
  change as the behavior.

## 1. Fix the routing bugs

About 35 changed source lines in the prototype. Keep it that small.

**Reject only the key that was used.** `KeyRing.forget` in `broker/keyring.py` takes the
key as well as the ref. A ring withdraws its value only if it equals that key, otherwise
it asks the shared ring the same question. `Router._dispose` passes `resolved_key`.
- `tests/test_callers.py`: two overlapping 401s on a private key leave the shared key
  usable, as does one late 401 after a rebuild. A late 401 for a replaced key leaves the
  replacement alone. A rejected shared key is withdrawn for everyone paying with it.
- Update the direct `forget` calls in `tests/test_keyring.py` and
  `tests/test_rebuild_triggers.py`.

**Bound retries.** In `broker/router.py`, `_capped_wait` never returns less than one
second, and `_backoff` caps its exponent at 32.
- `tests/test_router.py`, `tests/test_wait_budget.py`: a zero, negative or past
  `Retry-After` cools the model and a healthy one answers at once. With one model,
  requests are spaced out. Cover the optimizer on and off, and streaming.
- A seeded streak of 1,100 gives the capped delay, one row and a returned slot.
- Update the cooldown bullets in `specs/reference/rules/selection.md`: a provider delay
  shorter than the floor is raised to it. Add this entry:

```markdown
### a-cooldown-is-never-zero

A failure that cools a model withdraws it for at least a short minimum time, even
where the provider says to retry at once.

**Blocks:** taking a zero or past `Retry-After` literally; remembering per call which
models asked for an immediate retry and skipping them for the rest of that call.
**Why:** backoff multiplies, so a zero delay stays zero however long the streak is,
and one call can hammer the provider in a tight loop. A minimum lets the existing
cooldown and backoff do their work. Tracking exclusions per call adds state to every
route, refill and race to save a wait nobody notices
([`size-is-part-of-the-mission`](#size-is-part-of-the-mission)).
**Accepted cost:** a provider that would have answered an immediate retry is skipped
for that minimum by every caller in the process.
```

**Recognize a provider error inside a stream.** `parse_stream_chunk` in
`wire/chat_completions.py` raises `ValueError` on a non-empty top-level `error`. The
existing wrapper in `chat.py` turns it into the invalid-stream error.
- `tests/test_router_stream.py`: before text the call fails over. After text it raises
  `StreamInterruptedError`, cools the model and writes no `OK` row. A null `error` and
  unrelated metadata pass.
- `tests/test_direct.py`: sync and async raise the typed error. Update the two
  garbage-body tests that expect the "no chunks decoded" wording.
- Add a sentence to "Classifying a failure" in `specs/reference/rules/call-path.md`: an
  error the provider reports inside a 200 stream is a failed answer.

**Tell a provider stall from a spent budget.** In `broker/streaming.py`,
`budgeted_await` raises `BudgetExhaustedError` only when the caller's deadline is the
earlier one, otherwise `TimeoutError`. `stream_deltas` turns the former back into
`TimeoutError` if no text has arrived.
- `tests/test_whole_answer_budget.py`, with a shortened ceiling and a stall after text:
  with no budget or a longer one, raise `StreamInterruptedError`, cool, and record no
  budget miss. With a shorter one, raise `LLMTimeoutError`, record the miss and do not
  cool. Cover a paused reader and a stall before text.

**Bound the error body.** `stream_deltas` reads a non-success body through
`budgeted_await`.
- `tests/test_whole_answer_budget.py`: a blocked 429 body ends at the budget with one row
  and a free slot. A prompt body keeps its status, text and `Retry-After`.

**Fail over on a corrupt body.** `FAILOVER_ERRORS` in `broker/verdict.py` lists
`httpx.RequestError` in place of `httpx.TransportError`.
- `tests/test_transport.py`, `tests/test_router_stream.py`: invalid gzip from A cools A
  and B answers.

**Keep the client error.** `Router._acquire` raises the last client error whatever the
exhaustion reason. `call-path.md` already promises this.
- `tests/test_wait_budget.py`: after a 400, both a busy slot past the budget and a
  cooldown longer than it raise the 400. With no earlier client error the timeout and its
  `retry_at` are unchanged.

## 2. Give a stream one owner

- `broker/result.py`: `StreamHandle` takes the routed stream itself. `anext`, `another`
  and `aclose` delegate. Its own active task, closed flag and cleanup task go away, and
  `closed` reads the source. Closing still notifies the broker, even on failure.
- `broker/stream_owner.py`: `RoutedStream` exposes `closed` and awaits pool provisioning
  at the start of the first pull, inside the task it already owns and can cancel.
- `broker/llms.py`, `broker/router.py`: build the routed stream at once and pass the
  provisioning step in.
- `tests/test_router_stream.py`: inside `async with`, block the provider mid-read, then
  close the handle from another task, and separately the broker. Repeat during
  `another()`. Both tasks finish, the provider closes once and every slot returns.
- Recheck closing before the first pull and during provisioning, repeated close, a
  cancelled closer and the synchronous stream.
- Update the handle construction in `tests/test_answer_recovery.py` and
  `tests/test_rating_by_call.py`.
- Two visible effects, both to be tested and named in the handover: invalid racing options
  raise from `stream()` rather than at the first read, and failed provisioning closes the
  handle as any other failed start does.

## 3. One owner per routed attempt

Do the three parts in this order.

1. **Remove the duplicate lane reader.** Delete `drain_lane` in `broker/streaming.py` and
   the router's private stream aliases. `broker/llms.py` and `tests/test_race.py` import
   from the defining modules. The cancelled-before-start test uses the real stop path and
   still proves that the slot returns and no row is written.
2. **Return a single answer directly.** The atomic attempt becomes a coroutine that
   returns an `AsyncResult` or leaves its verdict. Drop the receipt forwarding, the
   remaining-item loop and the generator closing from the atomic route. Streaming keeps
   its generator.
3. **Extract `broker/attempt.py`.** One class owns an attempt from reservation to journal:
   key lookup, timeout, backoff, success, failure, superseded, spent budget, cooldown and
   the store write. Both routes use it. It replaces the nine settlement callbacks in
   `StreamBackend`. The router keeps the HTTP client, acquisition and the atomic race.

- The protected interval starts when the slot is reserved, so a cancelled key lookup or a
  failed request build returns it. The scheduler still returns the slot of a task
  cancelled before it ran.
- Tests: inject a failure or a cancellation into key lookup, request build, provider I/O
  and settlement. Occupy two slots of one model to catch a double release.
- Run the race, recovery, rating and budget tests after each part.
- Update the ownership text in `specs/reference/rules/call-path.md` if it no longer fits.

## 4. State the call options once

- Add a frozen `CallOptions` for preset, operation, trace id, wait, racing width, recovery
  and response format. Everything below the public methods passes it whole: `AsyncLLMs`,
  `Router`, `RoutedStream` and `RouteCall`. Validation moves onto it. Delete `Router.ask`,
  which has no caller.
- Add a typed async base holding the public methods that `AsyncLLMs` and `AsyncBroker`
  share: `ask`, `chat`, `stream`, `direct`, `record_quality`, `get`, `count`, `snapshot`,
  `calls` and `stats`. Each acts on the caller the subclass supplies: itself, or the
  broker's unscoped one. Do the same for the synchronous `LLMs` and `Broker`.
- Signatures, defaults, docstrings and types stay as they are.
- Extend the signature tests in `tests/test_race.py` to compare both async classes, both
  sync classes, and async with sync.
- A new option then touches six signatures and `CallOptions`. Add this entry:

```markdown
### one-signature-per-public-call

A broker and a caller offer the same calls, so each call is written once in a typed
base they share: one for async, one for sync.

**Blocks:** a broker method that repeats the caller's signature only to forward it;
forwarding through `__getattr__` or `**kwargs`; generating the sync classes.
**Why:** copied option lists have to be edited together, and a missed one silently drops
an option. Dynamic forwarding and generated code remove the copies but cost the host its
autocomplete, its type check or a readable source.
**Accepted cost:** async and sync each keep their own signature, because their return
types differ.
```

## 5. Split the catalog

- `broker/declared.py`: the overlay check, lookup by alias or name, and their messages.
- `broker/health.py`: what a rebuild found out about keys, the health measure, key help,
  and the log lines that fire only on a change. It owns the remembered reporting state.
- `broker/catalog.py` keeps reading the registry, reconciling the pool, writing a merged
  list, seeding keys and the disabled map.
- Move code without changing messages or log levels. Importers point at the new modules,
  with no re-exports. Move the matching tests with it.
- Check that the help lookup order, the single resolution of declared models shared by
  concurrent callers, and the one-line-per-change logging are still tested.

## 6. Share the SQL text

- Add `backends/sql.py` with pure functions that take the table description and a small
  dialect: column types, placeholder style and JSON cast. It renders create table, indexes,
  select, upsert, insert, delete, purge and the journal view with its parameters.
- The drivers keep connections, transactions, value encoding, locking and schema creation.
  The schema-version check becomes one function in `backends/`, used by Mongo too.
- `backends/sql.py` imports no database package.
- Add unit tests of the rendered text and parameters for both dialects, covering a null
  filter and `since`. Then run driver conformance on all three databases.
- A new backend stays one new driver file. Say in `specs/reference/rules/backends.md` that
  a SQL driver supplies its dialect to the shared renderer.

## 7. Share direct stream accounting

- In `direct.py`, the shared report merges usage, notes whether text arrived, adds usage to
  a malformed-response error and makes the empty-answer check. The sync and async loops
  keep their own I/O and closing.
- The report never refers to the stream, so dropping a stream still closes it.
- Parametrize the matching cases in `tests/test_direct.py` over both clients and both
  wires: cumulative usage, empty output, provider error, early close, timeout and partial
  usage after a failure.
