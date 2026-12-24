# Preserve provider-reported token usage

**Status:** Functional. Settle the public representation, stream lifecycle, tests
and guide changes before implementation.

Echo-words and Lexiflux read provider events themselves in their benchmarks to
recover usage on direct streams. Echo-words also compares reasoning tokens.
Dinary's receipt replay uses totals from direct results and routed journal rows.

## What callers need

- Let synchronous and asynchronous direct callers iterate text as today and
  read the usage for that stream, including a final event with no text. Keep
  concurrent streams on one client independent.
- Preserve every valid token count the provider supplies on direct and pooled
  calls, streamed or complete. Keep the familiar input, output and total counts
  and provider-specific breakdowns, including nested cache and reasoning counts.
  Keep each detail associated with its parent, even when names repeat.
- Preserve the same detail when a routed call is read back from the journal.
  Keep usage attributable to the individual attempt. Direct callers need access
  to their own result without a store.
- Request usage wherever the provider API supports it. Leave missing counts
  unknown and preserve reported zeros. Never invent totals, estimate spend or
  discard a usable answer because a usage field is malformed.

## Acceptance evidence

Exercise Chat Completions and Responses with equivalent fixtures. Cover both
client facades, nested and flat counts together, partial reports, repeated
cumulative counts, absent usage, invalid values and journal round trips.
Verify that later stream events neither erase earlier detail nor double-count
it. Specify what remains readable after interruption, cancellation or early
close, including closure before the provider sends usage. Closing must never
drain the stream to obtain a report.

Document how to read counts and their scope. Run the repository source-change gate.
