# The call path

What happens between `ask`/`chat`/`stream` and a result, once a candidate model
has been picked. Which model that is belongs to
[`selection.md`](selection.md). The cross-cutting rules this file elaborates are
in [`../invariants.md`](../invariants.md).

There is one pool per process and every caller routes over it, so the per-model
concurrency cap is the installation's: the slot counter that enforces it is the
pool's, and a counter per caller would not be a cap at all
([`decisions.md`](../decisions.md#the-broker-is-the-installation-a-caller-is-a-scope)).
What differs per caller is which models it can pay for — a model whose key that
caller does not hold is not a candidate for it, and the exhaustion reason a caller
sees is computed against its own keys.

## Each provider API is a wire

Every config names the provider API it is called through, and that API's wire
is the only code that knows its format: it builds the request from the one
chat-completions-shaped request a caller writes, and reads the answer, the
stream and the stop reason back into that shape. A new provider API is one
module under `wire/` implementing those four pieces, and nothing above them
changes. Every rule of this file — failure classification, the empty answer,
the abnormal stop, the budgets — applies to an answer whichever wire carried it
([`decisions.md`](../decisions.md#a-provider-speaks-its-own-api)).

## The error contract

When no model can answer, the broker raises `NoLLMAvailableError` carrying a
machine-readable `reason` (empty pool, no resolved key, all disabled, every
candidate excluded for this call, or a genuine timeout) and, when the pool is
only temporarily exhausted, `retry_at` — the earliest time a model is expected
back. The caller gets a result or an exception, never silence.

Lifecycle failures form their own tree rooted at `RuntimeError`, separate from
the request-error tree. The two are different axes, and rooting lifecycle errors
at `RuntimeError` keeps hosts that already catch it around provisioning working
unchanged. A fatal condition carries as attributes the facts a host would
otherwise parse out of the message. Every exception a host may catch is on the
top-level package surface, both trees and both bases, so nothing a caller has to
handle is reached by a submodule path.

## Classifying a failure

**Below the status line, everything is the provider's fault.** A transport
failure of any kind — connect, read, write, protocol, proxy, timeout, or a plain
OS socket error — cools the model down, is journaled, and fails over to the
next. So does an HTTP 200 whose body is not a completion its wire can
parse: undecodable JSON, or a shape with no assistant message, surfacing as
`InvalidProviderResponseError` carrying the model name and a truncated body
snippet. An endpoint answering 200 with garbage misbehaves no less than one
answering 503, so a caller never receives a raw transport or parsing error from
a pool call while another model could still answer. An error the provider reports
inside a 200 stream is a failed answer, whatever text came before it.

**A 200 that parses and says nothing lands there too.** A completion with no text
and no tool calls is the same type on the same surface, because it is the same
fact — a candidate produced nothing usable while others were untried
([`decisions.md`](../decisions.md#an-empty-answer-is-a-failure)). One reading of
an unusable 200 serves both call paths, so the direct client raises on it where
the pool fails over. A reply carrying tool calls and no prose is an answer.

**So is a pooled reply its provider stopped abnormally.** The stop reason the
provider reports is read on every routed answer, streamed or not, and anything but
a normal stop — a content filter, a safety or recitation block, a provider-side
error, an unspecified reason — is the same unusable 200, with the reason on the
failed row ([`decisions.md`](../decisions.md#an-abnormal-stop-is-a-failure)). A
length cut counts as a normal stop and is the answer: the pool sends no token cap,
so it means the answer outgrew the provider's own limit, which the request causes
and every model would repeat; bounding what it shows is the host's. A reply
reporting no reason is taken as finished, since not every provider sends one, and
a later chunk without a reason never erases an earlier one. A model reached by name
is not judged: its caller may cap the answer itself and has no other model to ask.

An unexpected exception is a bug and does reach the caller; a cancelled call
propagates untouched.

**A client request error fails over without cooling anything.** It excludes the
offending model for the rest of that call only — a later request may use it
immediately. When every candidate rejects the request this way, the last
provider error is raised rather than a generic "no LLM available": the fault
is in the request and only the provider's own error is actionable. It also
outranks a `wait` budget that expires later in the same call — an error the
caller can act on beats "the clock ran out".

**What surfaces is llmbroker's own provider-error type, carrying the status and a
body snippet — the same type a direct call raises on the same answer.** One
mapping serves both call paths, so a host catches one hierarchy rather than also
catching the transport library's exceptions, which invariant 20 does not admit as
a contract.

**Malformed means malformed in the answer.** A reported token count that is
negative, or that no 64-bit integer column can hold, is discarded and the answer
returned. Each count is judged alone, at whatever depth the provider nested it, so
its valid siblings stand; a report with no valid count is no report. The reply
is what the caller asked for, so failing the call and cooling the model over an
unusable accounting field would trade a good answer for none — and the discard
is not cosmetic: a count the journal cannot store loses the whole row, and with
it the call the pool needs to learn from. What survives keeps the provider's own
names and nesting ([`../decisions.md`](../decisions.md#usage-keeps-the-providers-shape)).

**A failed attempt's row keeps the token counts it reported.** An answer refused as
unparsable, empty or stopped abnormally, a stream that died and a budget spent mid-answer all
cost the tokens they report. A call that failed over hands back the counts of the
attempt that answered and of no other, so the rows are where a host finds the rest.

## What a routed request may carry

**A routed parameter is admitted one at a time, by name, and admitting one means
measuring what the curated pool does with it**
([`../decisions.md`](../decisions.md#the-pool-takes-named-parameters-one-at-a-time)) —
the pool's members are interchangeable only because the caller's request is the
same for every one of them — a member adds its own tool parameters only to a
request that carries tools ([`direct-by-name.md`](direct-by-name.md)) — and the
arbitrary mapping a model reached by name accepts is therefore not offered here.

**A constrained request is one request like any other.** Every candidate is asked
the same thing, failover included, and what comes back is judged exactly as any
other answer: a reply that ignores the constraint is a successful call, not a
failure to fail over from. Nothing here reads the caller's schema, so there is
nothing else it could be — and the host's own validation, fed back as a quality
rating, is the signal that already orders the pool
([`selection.md`](selection.md)).

## `wait` — the caller's budget for the routing path

It bounds both halves of a call: how long the broker may queue for a slot, and
how long the picked model may take to answer, so a provider that accepts the
connection and then hangs cannot outlive the budget. The pass that follows a
re-read of an exhausted pool runs inside the same budget
([`model-list.md`](model-list.md#the-four-triggers)).

It does **not** bound the broker's own bookkeeping between attempts. Each failed
attempt is journaled before the next starts, so a call failing over across
several models overruns `wait` by the store's write latency. That ordering is
deliberate: an attempt is settled whole — its slot handed back, its cooldown
applied, its row written — before the next candidate is picked, so a failover
never leaves a half-recorded attempt behind it.

- **`None`** (the default) waits as long as at least one model can still come
  back by itself — a cooldown expiring, a capped slot releasing — and raises
  immediately when none ever will (an empty pool, every model keyless, every
  model disabled, every candidate excluded for this call). The in-flight attempt
  then falls back to a single global HTTP ceiling.
- **`0`** means "do not queue", not "answer instantly": every currently-free
  model is tried, no cooldown and no busy slot is waited on, and each attempt
  runs under the global ceiling.
- **Negative** means the budget is already spent: both slot acquisition and the
  attempt short-circuit, and the call raises without opening a request. It needs
  no validation of its own — `0` is the boundary that carries the special
  meaning.

**A positive budget is spent only on a wait that can end inside it.** Where every
model the call could use is cooling past the deadline and none of them is answering
another call, the call ends at once with the answer the budget's expiry would have
given
([`decisions.md`](../decisions.md#a-budget-is-not-slept-out-for-a-known-outcome)).

**For a stream, `wait` bounds the whole answer, measured in provider time.** The
budget covers acquiring a slot, reaching the first delta and everything after it,
so an answer is inside it or not however it was chunked — a model that opens at
once and then takes a minute is no more inside a ten-second budget than one that
says nothing for a minute. What the budget never counts is the consumer: the clock
is disarmed whenever a delta is handed over and pushed on by however long the
reader held it, so processing slowly can no more spend the budget than it can be
blamed for the model. This is the same meaning the budget has for a completion,
which is the point: a caller asks for an answer within a time, not for a first
token within a time.

**What a spent budget says about the model depends on what the model had produced
when it ran out**
([`decisions.md`](../decisions.md#silence-cools-and-teaches-ordering)). Nothing at
all is silence: to that caller the endpoint is indistinguishable from a dead one,
so it is cooled and its streak advances like any other failed attempt. An answer
already arriving is not: the model answered and the caller merely stopped waiting
for the rest, so it is neither cooled nor counted, and cooling it would withdraw a
working model over one caller's setting. A budget already gone before the provider
was opened teaches neither — the model never got its chance.

Every one of them journals a plain `ERROR` row: an expiry is journaled for
visibility, not classified, so there is no status of its own to read it back by.
The two that happened before any output raise `NoLLMAvailableError` with a timeout
reason, and `retry_at` follows the same rule there as everywhere else: it names a
moment only when nothing can serve that caller right now. What ran out is the
caller's clock and not the pool, so while a sibling is free there is no better
moment than this one — but where the silence cooled the last candidate standing,
when it comes back is known and is reported. An expiry mid-answer ends the stream on its own
timeout instead, under *Streaming* below. The global ceiling firing is a different
thing again: no budget was set, so a model that outlives it is genuinely too slow
and cools like a 5xx.

An expiry that reached the provider also teaches ordering; how, and under what
limits, is in [`selection.md`](selection.md).

## More than one model at a time

A routed call may run over several distinct models at once, for two unrelated
reasons, and both are options on the routed surfaces only — a model reached by
name is not a pool ([`direct-by-name.md`](direct-by-name.md)).

**The caller may ask for the fastest of N models.** It reserves up to that many
currently-available entries, in the ordinary order of acquisition
([`selection.md`](selection.md)); a smaller eligible pool simply runs fewer. It
never multiplies the budget: every lane runs against the caller's one deadline,
and invariant 7 still holds — there is no per-model timeout underneath it.

**Separately, the pool covers its own recovery work.** The first attempt on a
model whose cooldown has passed runs beside an ordinary candidate by default, so
uncertainty the pool itself created is not paid for out of the caller's latency.
That protection is opportunistic — it never waits for a second candidate to come
free — and a caller may switch it off where provider quota matters more than
latency ([`decisions.md`](../decisions.md#parallelism-is-explicit-or-recovery-owned)).
Both together add no third lane: whichever is wider is the width, and the
caller does not need to coordinate the two options.

**What settles the call is the first complete answer, except where a stream was
raced by the pool itself.** For a completion that is the first complete valid
answer. For a stream the pool is covering its own recovery with, it is the first
delta, which reaches the consumer immediately and fixes what answered — a lane still
opening is never waited for, and after that point no other model may replace the one
answering. For a stream the caller explicitly raced, deltas still reach the consumer
as they arrive, but they are provisional and the first complete answer settles the
call however it arrived (invariant 18); *Racing a stream* below is where that lives
([`decisions.md`](../decisions.md#parallelism-is-explicit-or-recovery-owned)).

**An atomic call cancels every other lane when its answer completes. A streamed
handle retains its open alternatives until the handle closes.** Cancellation only
because a sibling answered settles neutrally as superseded and teaches nothing. A
lane that had not reached its provider writes no row; its unused slot simply goes
back (invariant 19).

**Supersession is never applied after the fact**, so a lane that had already settled
keeps the row it settled on: a real failure keeps everything the pool learned from it,
and an answer it had already completed keeps its answered row. A race of completions can
therefore leave more than one answered row — its lanes finish independently, and the
driver looks at them only once one of them has. Nothing on a row says which of the two
the call returned, which is why a race is rated through what it hands back rather than
by trace ([`selection.md`](selection.md)).

**A stream's settlement never stands between a delta and the consumer.** Each lane
that leaves its provider settles its own row and slot. The handle waits for that
settlement before returning that lane as a complete answer, while other lanes may
continue beside it. Closing waits for all settlement already under way; a release or
journal row is never cut in half (invariants 8 and 19).

**Failures inside a race are disposed exactly as they are alone**, through the
classification above, and the lane they empty is refilled from a model this call
has not tried, while both the budget and the candidates last.

Racing spends provider quota on answers nobody reads, which is why an ordinary
healthy call stays on one lane.

## Streaming

The routed pool streams as well as it answers: deltas arrive as the provider
produces them, over the same routing, failover and journaling as a pooled call.

**The synchronous broker streams over this same path, not a second one.** A thread
gets the deltas the async stream hands over and the exceptions it raises, each at the
same point, and nothing is read ahead of what the thread asked for, so an ordinary
stream stays consumer-driven for a thread as for a coroutine
([`decisions.md`](../decisions.md#a-sync-stream-relays-each-pull)). Closing it,
leaving its context, or dropping it unclosed closes the stream it reads, so what a
reader abandoned is cancelled at the provider rather than read to its end — which is
what lets a synchronous web server that loses its client stop the answer it was
paying for. A direct model's synchronous stream is a plain generator: closing it or
dropping it closes its own connection to the provider.

**A synchronous stream and a scoped caller keep their broker alive**
([`decisions.md`](../decisions.md#a-sync-stream-keeps-its-broker)), so a stream ends
quietly short of its answer only once it is closed: by its reader, or by closing the
broker. Closing the broker — leaving its `with` block, the normal way, or calling
`close()` — returns at once: it refuses every new call, ends the ones in flight, and
closes the streams and the ports in the background. Nothing waits for that, and a process
that exits first loses the rows of the answers the close cut short; an answer already
returned was journaled before it was
([`decisions.md`](../decisions.md#a-synchronous-close-never-waits)). Closing stays
optional for an ordinary script. A broker that is simply dropped is still cleaned up, as a
backstop: the collector only starts that teardown on the broker's own loop and
returns, so it never blocks the thread it runs on, and it promises no journal row for
an answer still in flight. Interpreter exit runs no teardown at all.

**A streamed call names what answered it**, like every routed call: what it hands
back carries the model and the call id its deltas came from, plus the token counts
once the attempt is over, so a host can attribute or rate the answer without a
journal read — which a non-queryable store would not allow at all
([`decisions.md`](../decisions.md#identity-rides-the-object-a-call-returns)).
A stream that broke after its first delta keeps the name, the call id and whatever
counts had been reported by then, and stays unrateable. One that failed without
ever emitting names nothing and reports nothing: its counts are on its row.

The naming is unset until the call settles on a model, and fixed from then on.
That is the first delta; a stream the consumer walked away from before one arrived
settles when it is closed, which is why the `OK` row that ends it is named too
rather than left anonymous. Earlier it must stay unset: failover may still move,
so any value before that point would name a model that did not answer.

**Rating through what the call handed back is refused until the call is
journaled**, and a stream reaches that point only when its answer ends — closing
an abandoned stream is what ends it. Offering it sooner would let a rating be
appended before the row it names, which invariant 1 forbids.

**An answer whose record the store never acknowledged is delivered and stays
unrateable.** The refusal is `UnknownCallError`, distinct from the error for an
answer that has not ended (invariant 20), and it precedes both the store and
learning. The store's own error reaches neither the caller nor the model's
standing. Each answer of one routed call carries its own acknowledgement, so one
lost record costs the others nothing
([`decisions.md`](../decisions.md#a-rating-requires-an-acknowledged-call)).

**A budget exhausted mid-answer is a miss, not a failure.** The model answered, so
it is not cooled and its streak does not advance; what it did not do is finish,
which is recorded as a budget it did not finish within — the same evidence a
pre-delta expiry leaves, and it reaches ordering the same way
([`selection.md`](selection.md)). The call ends by raising the timeout error,
distinct from a mid-stream death (invariant 20); the deltas already yielded stand,
and no failover follows (invariant 18).

Every failure before the first delta — 429, 5xx, transport, malformed response,
and an attempt that ended without ever producing a delta — cools the model and
moves to the next candidate through the same classification above; there is no
second failure surface for streams. Nothing reached the caller in any of those, so
failover is still open and invariant 18 is untouched: it binds only *past* the
first delta. After the
first delta a mid-stream death cools the model (it misbehaved no less than one
failing earlier) and raises, carrying the model name and the underlying cause;
the deltas already yielded stand. An abnormal stop is known only when the provider
ends the stream, so once text has reached the caller it is such a death — and in a
raced stream, a held failure that a later complete answer replaces.

**Before its first delta a stream commits to the models that can answer it now.** A
model this handle has tried is not reopened and is not waited for, so a stream ends
where a completion would still be queuing. What it reports there is the pool's state
and not that boundary: where the candidates it may no longer open are merely cooling,
it raises the timeout reason carrying `retry_at` — the pair a completion gets for the
same pool — so a host reading the reason to decide whether to fall back is never told
that a pool on its way back is a fault
([`../decisions.md`](../decisions.md#a-stream-reports-what-can-come-back)). `excluded`
keeps the case it names: nothing in the pool can serve this request at all. A budget
spent before any delta carries `retry_at` by the same rule.

Each attempt journals one row, as `chat` does. **A consumer that stops pulling
ends a successful attempt** — the model answered and did nothing wrong, so the
row is `OK`. Abandoning an iterator must never cost a model a *failure*.

### Racing a stream

A caller that asks for the fastest of several models on a stream gets a different
settlement from the one above, and it is the only place in the library where output
already handed over can be taken back. Every lane runs on to a complete answer under
the caller's one budget; the deltas the consumer reads are provisional until one
does. What the pool's own recovery protection does is unchanged — that stays
committed at the first delta, and so does an unraced stream.

**Which lane is shown is decided once, early, and never again.** The pool's
highest-ranked lane holds a short caller-set interval in which to produce a useful
delta of its own; if it does, its output becomes the provisional stream at once. The
interval is half-open — a delta landing on the instant it closes is outside it — so a
caller's zero leaves no privilege at all, whatever the platform's clock resolution. A
reserve that speaks first is consumed and held meanwhile, and becomes the stream
either when the interval closes with the first choice still silent, or the moment
that lane fails, since a lane that will never begin has nothing left to hold back.
Where the interval closes with every lane silent, the next useful delta wins it.
Beyond two lanes the preference belongs to the first choice alone: reserves compete
on when they opened, and this is not a second ranking of the pool.

**The interval is not a timeout and teaches nothing.** It does not bound the answer,
does not cancel, cool, demote or bound a budget, and is journaled nowhere. All it
ends is one lane's claim on being the visible one. It is capped by the answer
deadline where the caller set one, and neither extends nor divides it — every lane
runs against the same deadline, as it does for an atomic race.

**The first complete answer wins, and its identity replaces the provisional one.**
Completion is measured when the provider's stream ends normally with at least one
useful delta, before the row is written, so a slow store cannot make the second
provider to finish look like the first. Where the platform's clock is too coarse to
separate two finishes, that tie goes to the lane being read rather than to the pool's
ranking: an answer that arrived no earlier may not withdraw text the caller has
already seen. Where the winner is the lane being read, its remaining buffered deltas
are handed over and the call ends normally. Where it is another lane, the stream stops
at once and raises the typed replacement carrying that lane's complete answer; the
host discards every provisional delta and uses it instead. A lane that completes
before anything was exposed simply becomes the stream — the caller has nothing to
discard, so no replacement is needed.

**A failure inside a raced stream is not the end of the call it would be alone.** A
hidden lane's failure is disposed of exactly as any other, keeps whatever the pool
learned from it, and the lane it emptied is refilled from a model this call has not
tried. A bug is no exception: however loud it is on a call of its own, here it empties
the lane it hit and nothing else. A failure or a spent budget in the lane being read no
longer ends the call either: it is held, the viable reserves run on, and a later
complete answer replaces the partial text. Only where no lane can complete is a held
failure raised — the one belonging to the text the caller saw, and failing that a bug,
which no change of candidate can route around.

**Consumer speed decides nothing in an explicit race.** Every lane is drained to its
end independently of how fast the reader pulls, so provider completion order is
preserved while the reader holds an earlier delta. An ordinary stream remains
consumer-driven, and its consumer pauses extend the shared deadline for all of that
handle's lanes. Once an answer finishes, it remains readable from memory after the
deadline.

**What the journal records.** Every lane that completes keeps its answered row, and
every real failure keeps its own classification and learning. The initial handle names
and rates only its authoritative answer; each additional complete result has its own
immutable identity, usage and rating callback. Closing settles unfinished hidden lanes
as superseded. Where no answer completed, the visible lane keeps the existing
abandonment contract and settles as the answer the host chose to stop.

### Continuing after a complete answer

The stream handle can return another complete answer from the same routed request.
It first returns completed retained lanes in provider completion order, then waits for
the remaining lanes, and only an explicit continuation request may open an untried
candidate. The initial answer is already consumed and is never returned again.

The candidate set and attempted names belong to the whole handle. A model is tried at
most once, and a later pool refresh cannot admit an endless sequence of new names. The
one pre-output exhaustion refresh may extend the captured set; continuation itself
does not refresh it. Expected exhaustion and expiry return `None` repeatedly, while a
client request error or unexpected fault keeps its existing typed error contract.

A positive `wait` is one deadline for initial routing, host validation and every
continuation. After the first complete answer it runs continuously. Completed buffered
answers remain readable after expiry, but no new provider work starts then. The
existing meanings of an unset, zero or negative `wait` remain unchanged.

**The broker owns its streams, including scoped and unstarted ones.** Normal
iteration and a replacement finish only the initial answer; retained alternatives
remain available. Exiting the broker's context closes its streams and awaits every
row and release already owed before closing HTTP and storage. Shutdown refuses new
streams and interrupts active pulls, continuations and lazy stream provisioning.
Repeated close awaits the same cleanup; cancelling a close waiter does not cancel it.

A separate stream context is optional. In a long-lived broker, `async with
broker.stream(...)` ends that request's retained work earlier, on normal exit or an
error. Keep validation and continuation inside that context when using it. Direct
`aclose()` has the same effect. Closing before the first pull starts no request;
closing a handle releases its buffered answers without losing its settled receipt.
