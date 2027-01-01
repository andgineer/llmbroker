# Decisions

Why a contested decision went the way it did. **Open one entry by its anchor —
this file is not meant to be read whole.** The rules themselves live in
[`rules/`](rules/); the ones whose violation is silent are in
[`invariants.md`](invariants.md).

**Before proposing a mechanism, check whether it is already here.** An entry
records the alternative it blocks and the counter-argument the new proposal is
about to hand-wave. If a recorded decision is genuinely wrong now, argue against
the recorded reason explicitly — never re-propose in silence.

**An entry earns a place here only if it names a plausible alternative.** A rule
nobody would dispute needs no defence, and writing one costs every future reader
the tokens to skip it.

---

## Scale

### size-is-part-of-the-mission

The scale llmbroker is for — a handful of endpoints, a few processes, dozens of
end users — is a design input, and coarseness is the default wherever it is
cheap and harmless. Exactness is spent only where an error is destructive.

**Blocks:** a mechanism whose justification is a scale this pool cannot reach;
propagating a change exactly where re-reading everything on a slow clock would
do; reconciling a cache incrementally where dropping it would do; a coordinated
view of the moment across processes; an optimisation whose measured benefit is
one saved call a day.
**Why:** the pool's own arithmetic decides this. Failover already absorbs a
stale fact — the price is one wasted call, paid once by one process, invisible to
the caller — so a mechanism built to save that call buys a fraction of a second a
day and charges a subsystem to be designed, reviewed, kept correct and debugged
forever. Every part of this library that grew past its purpose grew for the same
reason: a worst case the pool cannot produce. The cost is not only volume, it is
a new state to be wrong in, and wrong *silently*, because a mechanism that exists
to make something invisible faster is invisible when it breaks.
**Accepted cost:** another process's edit, another process's cooldown, and a key
an admin has just stored are picked up on a slow clock rather than at once, and
one wasted call may be paid in the meantime. Where the wait would be visible to a
human — an exhausted pool waiting for a key — what shortens it is the exhaustion
itself as a trigger, never a faster clock.

---

## Learning and quality

### learning-from-the-journal

Quality is re-derived from the append-only call journal, and it is the only thing
that is.

**Blocks:** a summaries table with decayed aggregates and per-backend atomic
folds.
**Why:** a Wilson bound over a journal window gives the same verdicts. Decay
("multiply, then add") is not expressible as an atomic increment, so it forces
CAS folds in every backend; and an append-only journal cannot be incremented in
place at all, so the "aggregate from rows" path has to exist regardless. Even
the cheap counter form is not worth a second mechanism.

### a-rating-names-the-call-it-rates

A rating is an appended row carrying a call's id and a score; the model and the
operation it counts toward are read off that call.

**Blocks:** storing the model and operation on the rating itself, so that a rating
naming no call — or naming one the journal no longer holds — still counts.
**Why:** every quality signal a host has is about a specific answer, so a rating
that names no call was never a real shape. Storing the pair on the rating let it
disagree with the call about which model and which operation were rated, with
nothing able to catch it; reading them off the call makes the disagreement
impossible and lets one read answer the whole question, as one row per call. A
rating whose call retention has purged stops counting, and it was already worth
nothing: it landed in a window rebuilt from a tail far shorter than the retention,
so it reached a window that had forgotten everything around it. The journal stays
append-only — no row is ever updated — and the fold is a read-time projection.

Rating the same call twice is the host changing its mind, and the newest verdict
is the one that counts. No claim is made that the case is served well — only that
it cannot corrupt the count: the quality window holds one entry per rated call,
keyed by that call's id, so a second verdict replaces the entry where it stands
instead of adding one. Without that, an answer rated often enough would clear the
minimum-observations guard on its own and demote a model by itself.

**Blocks:** fanning one rating out over every answered call a trace covers.
**Why:** a trace is one request, so the fan-out only ever fires on a host that
reused one — and it serves that host worse than the single rating does. It
multiplies one opinion into several observations, which is the same guard-clearing
the paragraph above exists to prevent, and it spreads a verdict earned by one
answer across models that had nothing to do with it. Resolving to one call keeps
the rating exactly as heavy as the opinion behind it; the host that wants a
specific call already has its id. The lookup is bounded in time for the same
reason a purged call stops counting: the window a rating lands in is rebuilt from
a journal tail far shorter than retention, so a verdict older than that tail
cannot outlive one rebuild, and resolving it would mean scanning a journal to
produce an effect that expires.

### a-rating-requires-an-acknowledged-call

A result may offer a rating only after the store acknowledged its call record.
Finishing an answer and acknowledging its record are separate facts. A failed
write does not discard an answer, cool a model or erase local availability evidence.

**Blocks:** assuming that attempted journaling means successful journaling;
failing an otherwise usable answer because its journal is unavailable; reading
the journal before every live-result rating; retry queues for failed records.
**Why:** a rating without its call cannot be attributed by a later reader.
The receipt already follows settlement and can carry the acknowledgement without
another read. A write that raises has an unknown outcome and is conservatively
unacknowledged. An explicitly non-persistent store may acknowledge acceptance for
session-only learning; this promises acceptance, not crash-proof durability.

### wilson-for-demotion

Demotion requires a minimum count and a Wilson upper bound below the floor.

**Blocks:** a raw mean; tiers with a global verdict.
**Why:** demote only when even the optimistic estimate sits below the floor.
Tiers are not a concept here — selection is a sort, and no global "bad across
everything measured" verdict exists.

### blend-for-ranking

Ordering uses a shrinkage blend of curated weight and observed mean, not the
Wilson bound.

**Blocks:** reusing the demotion bound to order the pool.
**Why:** the bound is deliberately optimistic on thin evidence, so at equal true
quality it sits *lower* for the better-sampled model. The leader would yield to
a barely-tried one, recover, and oscillate.

### curated-priority-not-round-robin

The best available model takes all traffic until it cools.

**Blocks:** round-robin across available models.
**Why:** a request that hits quota exhaustion spills to the next model
transparently. One extra roundtrip at that moment is the price of maximizing
answer quality.

### no-llm-judge

Quality ratings stay host-supplied.

**Blocks:** an LLM scoring the pool's own replies to generate ratings.
**Why:** a host that cares about quality already holds a better signal than a
judge could infer — whether the JSON parsed, whether extraction validated,
whether the user accepted the answer — and the rating API is public for exactly
that. A weaker model judging a stronger one's reply is a poor proxy. It is also
unaffordable where it would be needed: windows are per (model, operation) and
need ten ratings apiece, so a small pool sampling a fraction of its traffic
reaches a verdict slower than its free models are retired upstream, and every
judge call spends the scarce quota the pool exists to conserve.

### no-bandit-machinery

**Blocks:** ε-exploration, usable-rate floors, latency ranking, auto-retirement.
**Why:** a chronically failing model is already effectively disabled by
exponential cooldown; the only thing auto-removed is a dead key.

### silence-cools-and-teaches-ordering

A caller budget expiring before a model produces an answer is two facts: the
model was unavailable to that caller, so it is cooled like another failed
attempt; and it failed to answer within that budget, so the budget is journaled
and teaches ordering. An expiry after the first streamed delta teaches only the
latter. An expiry before the provider was reached teaches neither.

**Blocks:** treating every expiry as only the caller's fault; treating every
expiry as a model failure; making cooldown and latency evidence mutually
exclusive; discarding the latency bound once silence also cools; reading this as
"a slow start is a dead endpoint"; dividing a caller's budget into per-attempt
shares so the call in flight is rescued.
**Why:** to a caller, a model that produces nothing for the whole budget is
indistinguishable from a dead endpoint, and without cooldown the next request
pays the same whole budget. Once output has arrived, the opposite is known: the
model answered and the caller merely stopped waiting for the rest, so cooling it
would withdraw a working model. The recorded bound remains useful after the
short cooldown and on another process, while cooldown protects the immediate
next calls in this process; neither replaces the other.

**The measurement is one caller's and the withdrawal is everyone's.** Silence is
measured against the budget of the caller that met it, while the cooldown removes
the model from the whole process — including a caller whose budget is twice as
long and for whom that model answers well. Two things keep that proportionate,
and both are part of this entry rather than incidental to it: the duration is the
ordinary base, with no timeout-specific value, so a model that merely starts
slowly for a tight budget is back within it; and ordering by the learned bound
continues to hold afterwards, which is the mechanism that is actually budget-aware.
A model whose first delta is simply later than one caller's budget is not withdrawn
from the pool in any lasting sense, and must not be made so by lengthening this.

**What it does not buy is the calls already running.** Two issued together both
meet the same silence, because neither has learned anything when either chose; what
is bought is every call after them. The counter-proposal to expect is dividing the
budget into per-attempt shares so the call in flight is retried inside it, and that
one is refused: it hands each attempt less time than the caller asked for, to reach
a symptom this already removes for every later call. Covering a call in flight by
running a second model beside it is a different mechanism with a different price,
and it is
[`parallelism-is-explicit-or-recovery-owned`](#parallelism-is-explicit-or-recovery-owned).

The evidence rides the journal row rather than pool-local state, so the bound is
one more thing the single tail read derives instead of a second state subsystem
beside it, and it is its own field rather than prose in the error detail, so a
message the library formats stays out of a routing decision.

### parallelism-is-explicit-or-recovery-owned

A routed caller may explicitly request the fastest of several distinct models.
Independently, the pool protects its first post-cooldown recovery attempt with a
parallel ordinary candidate by default. The former spends quota on every call; the
latter spends it only when the pool is rechecking its own negative availability
state. A caller may disable recovery parallelism to conserve quota.

Three settlements follow, and they are not interchangeable. An atomic call settles
on the first complete answer. A stream the pool is racing for its own recovery
settles on the first useful delta, after which no other model may replace it. A
stream the caller explicitly raced settles on the first complete answer as well: its
deltas are exposed as they arrive so the reader is not made to wait, but they are
provisional until a lane finishes, and a lane finishing first elsewhere withdraws
them whole through a typed replacement rather than continuing them.

**Blocks:** racing by issuing several ordinary pool calls; selecting model names at
the host; making every healthy call parallel by default; putting post-cooldown
uncertainty on the caller's critical path by default; treating a superseded lane as
a success or failure; waiting for a complete answer before yielding a parallel
stream; splicing one model's output onto another's; rewriting a lane's own answered
row because a sibling settled the call; removing budget-aware ordering
because parallel routing exists.
**Why:** several ordinary calls may all select the same first model and independently
multiply its cooldown streak. Pool-owned parallelism reserves distinct candidates
and settles every attempt once. A real failure is still availability evidence, while
cancellation only because a sibling answered first proves neither success nor
failure. Explicit fastest-answer routing and recovery protection share machinery
but serve different purposes; budget-bound ordering continues to save quota for
sequential healthy calls.

**Why an explicit stream race does not stop at the first delta.** What the caller
asked for is the fastest *answer*, and time to first token is not that: a lane may
open in a fraction of a second and then stall past the budget, while the lane that
would have finished was cancelled unread the moment the first one spoke. Committing
at the first delta throws away the only work that could still rescue the call, and
the cost of not committing is bounded and visible — a typed replacement the host
must handle, buffering per lane, and quota the caller already agreed to spend. One
interactive host met exactly that: its stream twice committed on a first delta under
1.3 s to a lane that then finished at 11.7 s and 21.3 s, and both of those answers
were ones it rated unfit.

**The bounded preference for the pool's first choice decides what is shown, never
who wins.** A stream may hold the highest-ranked lane's place for a short interval
so the common case does not begin rendering one model and then swap it. The
alternative to name is *extending that preference to the completed race* — waiting
out the interval, or the whole budget, to see whether the preferred model would also
have finished. It is refused: it adds latency after a complete answer is already in
hand, which is the one thing this option exists to remove. Expiry of the interval is
therefore not a timeout and not evidence: it cools nothing, demotes nothing, and is
journaled nowhere.

**How long that interval is by default is a smaller call, and the alternative to name
is a longer one.** On the pool's highest-ranked workhorse first deltas cluster inside
one second — 43 of 51 paced calls, and 90% of a 1,026-start sample — with the knee
just after it: half a second more covers 49 of 51 and 97.9%. Buying that knee would
avoid a few replacements per hundred calls and would hold an already-answering reserve
back by that same half-second on *every* call where the first choice stays silent. The
visible delay is the one a reader feels, so the default sits at the near edge of the
cluster rather than past it, and a caller who wants the ranked preference held longer
raises it — that is what the setting is for.

**Two answered rows under one trace are the price of that, and the handle is what
pays it.** Where both lanes finish, both rows are honest and neither may be
rewritten, so nothing on either says which one the call returned
([`selection.md`](rules/selection.md)). The alternatives to name are *writing the
slower finished lane as superseded*, which would have the journal claim a model was
cancelled when it answered, and *marking authority on the row*, a second truth stored
beside the answer for one lookup's benefit. Neither is worth it: the call already
hands back a handle naming the winner, so that is where a race is rated.

**What this rests on is one host's uncontrolled runs.** No controlled comparison of
settling an explicit stream race on the first complete answer against settling it on
the first delta exists. The argument that would reopen it is a controlled pair from a
host's own harness — the same prompts, one variable moved — comparing completion rate
inside the caller's budget, which model ends up authoritative, host-rated quality,
visible first-delta latency, replacement frequency, whole-answer latency and duplicate
provider usage. Recording every lane's timings, not only the winner's, also replays the
replacement rate at other values of the interval above, which is the one number that
settles its default.

### streamed-alternatives-live-until-close

A streamed handle retains already-open alternatives after its first complete
answer. The host may request another complete answer, and closing the handle
ends the provider work still owned by it. The broker closes its streams before
closing shared resources; a stream context permits earlier release within a
long-lived broker. Only an explicit request for another answer starts further
candidates after the first answer exists.

**Blocks:** cancelling every alternative on the first completion; a retention
flag; host-side rerouting by model name; automatic content validation or a paid
fallback inside the broker.
**Why:** only the host can judge the payload, and its judgement follows the
completion that cancellation would make irreversible. One request already owns
distinct candidates, their budget and their attribution; another ordinary pool
call owns none of that history. The broker supplies the default lifetime boundary;
the host can shorten it by closing an individual stream.
**Accepted cost:** reserve lanes may consume the rest of their output quota,
occupy slots and retain buffered answers until they finish, reach the budget or
are closed. Slow hosts can make this cost material; first-completion cancellation
saves that work but destroys the very alternatives the host needs to inspect.

**Rejected refactoring: separate ordinary and alternative-capable streams.**
Moving continuation behind a second API or an opt-in mode does not remove its
implementation: the retained-lane machinery remains, while another public mode,
branching and test combinations are added. Potential savings in buffered text,
unused provider output and resource lifetime provide no practical benefit worth
that split for this package's intended use. The refactoring is therefore rejected
as unhelpful, not deferred pending measurements. Consolidating duplicated lifecycle
and settlement code while preserving the existing stream contract remains valid; what
would justify it is a cancellation or cleanup defect that the split ownership caused.

---

## The call path

### client-4xx-never-cools

**Blocks:** cooling a model on any 4xx.
**Why:** cooldown exists to stop hammering a model that is unavailable. A 4xx
that is not 429/401/403 means the request itself was rejected, which says
nothing about availability — so the call fails over, excludes the offender for
that call only, and the caller gets the provider's own actionable error rather
than a generic "no model available".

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

### one-error-with-a-reason

"No model available" is one exception class carrying a machine-readable reason
and, when applicable, the earliest expected return.

**Blocks:** a separate exception class per cause.
**Why:** the causes (empty pool, no key, all disabled, all excluded, timeout)
differ in data, not in handling.

### typed-exception-per-failure-state

Failure states a host must tell apart get their own types, and lifecycle
failures root at `RuntimeError`, separately from request errors.

**Blocks:** distinguishing conditions by matching message text.
**Why:** an empty registry is benign and expected; a schema version this release
cannot use is fatal and operator-actionable. Catching them together reports "not
configured yet" when the store is unusable.

### latency-budget-per-call

**Blocks:** a per-model timeout knob.
**Why:** a budget is the caller's, and a per-model number could not compose with
failover once a call spans several models.

### a-budget-is-provider-time-not-wall-clock

For a stream `wait` bounds the whole answer, exactly as it does for a completion,
and it counts only the time the library spent waiting on the provider: the clock is
disarmed across every hand-over and pushed on by what the consumer held.

**Blocks:** a budget that stops binding at the first delta; a separate knob for the
gap between deltas; a wall-clock deadline that counts the reader's own time;
cooling a model because a caller's budget ran out.
**Why:** what a caller asks for is an answer within a time, and chunking is not an
answer — a model that emits one token at once and the rest over a minute has met a
first-token budget while missing everything the caller wanted from it. The reason
the budget once stopped at the first delta was that a slow reader would otherwise
be charged to the model; disarming across the hand-over settles that without
giving up the rest of the answer, and a gap between deltas measures neither the
reader nor the answer. The model did answer, so cooling it would take it from every
other caller over one caller's clock; what it did not do is finish, which is what
the miss bound already records.

### a-stream-reports-what-can-come-back

**Blocks:** reporting a cooling pool to a stream as `excluded`; and making a stream
wait on a cooldown and reopen a tried model so that it fails exactly as `ask` does.
**Why:** a host reads `excluded` as a fault nothing will resolve, so the reason
decided whether it fell back at all — that is the half worth fixing, and it is one
call to the pool. The other half, waiting, asks the lane machinery for a waiver of
at-most-once, a rearmed budget for the one pool re-read, and a boundary for what the
caller has already been handed; three review rounds found one defect in each. A
stream's own answer already carries the moment a candidate returns, so a caller that
wants to wait can, while a caller with a fallback — the case the pool exists beside —
does not pay for a wait it did not ask for.

### a-budget-is-not-slept-out-for-a-known-outcome

**Blocks:** holding a caller for its whole `wait` when every model it could use is
cooling past that deadline; a separate reason value for that early exit; ending early
on a *prediction* — that a model returning shortly before the deadline has no time left
to answer; waiting past the budget for the cooldown; and sending to a cooling model
because the caller cannot wait for it.
**Why:** a cooldown carries the instant it ends and nothing shortens it but that model
answering a call already in flight, so with no such call the outcome of the wait is a
fact, not a forecast. Sleeping it out buys nothing and charges the caller the pool
exists beside — the host with a fallback — its whole budget on every call of an outage,
which is exactly when the fallback is needed. The answer is the one the budget's expiry
would have given, `timeout` with `retry_at`, because the host's question is the same:
come back later, or fall back now. A stream is already told this the same way
([`a-stream-reports-what-can-come-back`](#a-stream-reports-what-can-come-back)). The
line is drawn at proof: how long a model takes to answer is not known the way its
cooldown is, so a model that returns inside the budget is always waited for.
**Accepted cost:** a model or a key that a re-read would have brought in during the
budget is not waited for; the exhaustion itself triggers that re-read, at once rather
than at the deadline. And a host that retries in a tight loop without reading
`retry_at` is no longer slowed by the sleep, as it already is not with a zero budget.

### an-empty-answer-is-a-failure

A 200 carrying a well-formed completion with no text and no tool calls is not an
answer: pooled, it fails over like any malformed response; direct, it raises.

**Blocks:** returning an empty string as a successful answer; leaving the check to
the host; a disposal of its own that fails over without cooling; treating a
tool-call-only reply as empty.
**Why:** the host cannot defend against this without re-implementing failover — by
the time it sees the empty string the call is settled and the pool has moved on,
with candidates that were never tried. One real workload met it on 3 of 14 requests
to one pooled model. Judging *whether there is text* is not judging what the text
says, so nothing here wraps the reply or rates it; and an unusable 200 already has
a surface, which is the one this uses rather than inventing a third.

### an-abnormal-stop-is-a-failure

A pooled reply whose provider reports a stop reason other than a normal one fails
over like a malformed response; the reason is written on the failed row. A length
cut is a normal stop: the answer is returned as it came.

**Blocks:** treating a short reply as cut by its length; failing over on a length
cut; a stop-reason column on every journal row; judging the stop reason of a model
reached by name.
**Why:** a free-tier endpoint was seen handing back a few tokens of a sentence as a
finished answer, and the host cannot recover once the call has settled. The
provider's own stop reason is evidence; a length threshold is a guess that a
legitimately short answer trips. A normal stop leaves an `OK` row, so the reason
on failed rows already tells the two apart without a schema change, which would
cost every database host a dropped store. A length cut is the request's doing: the
pool sends no token cap, so it is an answer longer than the provider's own limit,
and one oversized request judged on it would fail over across the whole pool, or
cool it empty for every unrelated call. The stubs this guards against end with
other reasons, and the host bounds what it shows. A direct caller may set its own
token cap and has no other model to fall back on, so a cut answer is its to keep.
**Accepted cost:** a stub that arrives with a normal stop reason, a length cut
included, still passes as an answer.

### identity-rides-the-object-a-call-returns

Every routed call returns an object naming the model that answered; a stream names
it from the first delta on.

**Blocks:** yielding structured chunk objects instead of text deltas; an
`on_answered=` callback.
**Why:** what answered is a property of the call, not of a delta, so a per-chunk
wrapper charges every consumer per delta for something none reads more than once,
and a callback splits one call's outcome across two places the caller must rejoin.
A stream can carry it earlier than `ask` can: the call id precedes the request and
the model stops moving at the first delta, so who is answering is readable while
the answer is still arriving.

Rating, unlike naming, waits for the end of the answer: a rating appended before
the call's own row would be dropped by a projection that folds the two in one pass
(invariant 1), and the alternatives cost more than the window is worth. Buffering
the rating until the call settles hangs a store write off the path that returns a
model's slot; teaching every store to fold out of order buys a few seconds of
"rate it early" with a slower read of the journal on every call. Refusing it
loudly leaves the one real use — abandoning a stream that went wrong and scoring
it zero — working in the order a host already has to follow, since an abandoned
stream must be closed anyway.

### usage-keeps-the-providers-shape

Three counts have common names across providers and get fields. Everything else a provider
reports stays under its own name and its own parent, and a count it did not report is unknown.

**Why:** providers add breakdowns faster than a library can name them, and the parent carries the
meaning: the same detail name appears under both the input and the output. The alternatives are
*common fields for cached and reasoning tokens*, which would state an equivalence between
providers that they do not promise and still drop the next breakdown; *flattened dotted names*,
a second spelling of the provider's vocabulary that every reader must undo; and *the raw usage
object*, which would let a value no store can hold lose the journal row. Several reports in one
stream are cumulative, so the latest value of each count stands and nothing is summed.

---

## Storage

### availability-is-not-shared

A cooldown, a dead key and a within-call exclusion are one process's findings
about the moment. They live in that process's memory, are written nowhere, and no
process reads another's.

**Blocks:** a state store — protocol, port, dedicated table, reconcile,
short-TTL cache — and the Redis backend whose only role was to host it; reading
other instances' cooldowns out of failing journal rows; the key hash on a call
row that existed to attribute one; a debounced tail read on the call path to pick
any of it up.
**Why:** this reverses an earlier decision, so the recorded reason is answered
rather than dropped. That reason was that a failing row is already written and
already carries what a cooldown needs, so sharing came for free. It did not: the
row was free, but reading it back was not, and the read had to happen often enough
to be worth anything — which turned the journal from a log into the transport for
live state, put a tail read on the funnel every call passes through, and made
"what does this pool think right now" a question with as many answers as there are
processes plus one in storage. What the sharing bought is bounded by the same
argument that was used to justify it: coordination here is advisory, correctness
comes from failover, and staleness costs one wasted roundtrip
([`size-is-part-of-the-mission`](#size-is-part-of-the-mission)). A mechanism whose
own defence is that its subject does not matter much should not be a subsystem.
**Accepted cost:** each process pays its own first failing call against a model
another process has already found to be cooling or dead-keyed — one wasted call
per process per cooldown, absorbed by failover and never seen by the caller.

### aggregates-derived-not-accumulated

**Blocks:** stored counters with day buckets, rotation and subtraction.
**Why:** a sliding window cannot be served by a monotonic counter — old calls
must fall out on their own. Counters mean a second piece of stored state, its
own ageing logic, and an atomic UPDATE on the hot path of every call, and they
must eventually disagree with the journal after a restart, a retention purge, or
across nodes. If read volume ever justifies it, the answer is a TTL cache over
the aggregate, not counters.

### per-status-counts-not-a-failure-rate

**Blocks:** a failure-rate number computed by the library.
**Why:** llmbroker does not decide what counts as a failure, how long a window
should be, or how a model with no calls should read. A number whose meaning is
fixed by the library is wrong for the next consumer.

### store-is-not-logging

**Blocks:** plain-text log-style emission of store events into python logging.
**Why:** the store holds raw material llmbroker reads back, not a human-facing
log. The application logs by its own means.

### host-supplied-fields-earn-the-query-surface

A journal field the library never interprets is still filterable when a host's own
question is asked in its terms.

**Blocks:** keeping `trace_id` stored but unqueryable, on the grounds that
llmbroker itself never routes or learns by it.
**Why:** `scope` is the same shape — host-supplied, uninterpreted — and has been a
filter since the store port existed, so "the library does not read it" was never
the line. The line is whether the field answers a question about the journal, and
one request's attempts are exactly such a question: failover writes a row per
attempt, so without the filter a host rebuilds the set by scanning a tail whose
depth it must guess, and a trace pushed past that depth is indistinguishable from
one that never happened. `store-is-not-logging` does not reach this — it blocks
emitting store events outward into logging, not answering a query over a column
already stored.

### a-driver-may-know-the-domain

A driver holds whatever answers the core's question in one round-trip; the core
holds what is a pure fold over rows already read.

**Blocks:** "record-shaped, not domain-shaped" as the dividing line — keeping
llmbroker's vocabulary out of driver bodies.
**Why:** that line never held. The journal operations only ever receive one table,
and the driver protocol already states the append-only rule and what a quality row
is. It also priced a read wrong: obeying it meant fetching calls and ratings
separately and matching them above the driver — two round-trips and a list of ids
on the wire, or a scan repeated in the file store, to avoid a correlated lookup
each backend performs natively. The line that does work is whether two correct
backends could answer differently: a projection cannot be disagreed about, a
threshold or a window can, so those stay in the core. The one declarative table
description stays the only statement of the schema, but the fold's query names its
columns too, once in the shared SQL renderer and once in each driver that is not
SQL, so renaming one is an edit there as well — and that
description refuses to load when the two disagree, because the divergence is
otherwise per-backend and partly silent: SQL fails on the missing name while a
document store keeps answering off the old one.

### no-schema-migrations

**Blocks:** an `ALTER`-based migration path.
**Why:** create-if-missing plus fail-fast on a version mismatch, with
instructions. Upgrading means dropping the `llmbroker_*` objects. A migration
path is code on all three backends plus a test matrix over version pairs, and
written now it would be written against guessed pairs: the shape a future schema
change takes is exactly what is unknown, and a migration nobody has ever run
against real stored data is not the guarantee it looks like.
**Accepted cost:** an upgrade across a version bump destroys what the store
holds, so it is bounded rather than permanent — the obligation to ship a
migration once an installation's data has to survive is in
[`rules/backends.md`](rules/backends.md#db-schema).

### schema-marker-inside-the-namespace

**Blocks:** using SQLite's `PRAGMA user_version` as the version marker.
**Why:** the file header belongs to the embedding application, which in the
documented shared-file setup owns the whole database. A file left by a release
that stamped the header is adopted once — the marker object is created from that
value and the header handed back.

### no-wal-management

**Blocks:** the SQLite driver choosing a journal mode or a busy timeout of its
own — a `PRAGMA journal_mode=WAL` at schema setup, or a timeout it picks.
**Why:** journal mode is a persistent, file-level property belonging to whoever
owns the file, and the driver receives only a path: it cannot tell a shared file
from a broker-only one, so setting the mode would silently flip a mode that is
not its to choose. Cross-process schema DDL already serializes under the default
busy timeout. **The driver never decides this, and future edits must not make
it.**

The explicit form is a different question and is not decided here: a journal mode
and a busy timeout stated by the host that owns the file are the owner saying so,
not a driver guessing, and the argument above says nothing against them. They are
unbuilt for want of demand — one host has wanted them once and had a working
alternative in separate homes. A second host meeting the same wall is what builds
them.

### scope-is-an-opaque-string

**Blocks:** a typed `user_id`, with per-user registry and learning partitions.
**Why:** storage and protocols know nothing about users; the broker builds the
prefixed ref and owns the personal-to-shared fallback, so secrets backends stay
flat key-value stores with no second dimension. Quota scoping does not depend on
any of it — it follows the hash of the key's value, so identical keys merge into
one quota scope by themselves. A string also avoids a `42` vs `"42"` collision.

### single-source-parameter

**Blocks:** a dedicated backend-bundling layer.
**Why:** registry, store and secrets all derive from one parameter recognized by
its DSN form, with the driver imported lazily. Explicit port arguments remain
for mixed configurations.

---

## The model list

### sync-is-the-only-registry-writer

**Blocks:** a CRUD path (add/update/remove); registry cloning.
**Why:** the registry is a projection of the arriving model list merged with what is
already there. Admin runtime verbs are disable/enable and keys; learning writes
nowhere. A node must never coerce the shared registry to a local copy of its
own — diverging copies would flip-flop it in a cluster.

### unconditional-list-refresh

**Blocks:** a switch that freezes the model list while the process keeps serving
from it; pinning the fetch to the installed version's tag.
**Why:** providers retire free endpoints without notice. The
[curation rules](freetier-providers.md#curation-rules-for-adding-and-removing-entries)
govern each free-tier generation. Pinning to a tag would mean a preset fix
reaches nobody until a release of llmbroker, which is the problem the refresh
exists to remove. The accepted cost: the catalog's default branch is live
configuration everywhere, bounded by requiring `https://` endpoints in a fetched
preset. Switching the *automatic* fetching off is a different act and is offered,
because it moves the fetching rather than ending it
([`no-automatic-fetch-means-none-at-start-either`](#no-automatic-fetch-means-none-at-start-either)).

### a-curated-file-per-reader-generation

**Blocks:** one curated file shared by every release; freezing an older generation's file;
pinning the fetch to a version tag.
**Why:** every installed release fetches the default branch
([`unconditional-list-refresh`](#unconditional-list-refresh)) and ignores keys it does not
know, so a change an old reader misreads — a model reachable only through an API it cannot
speak — breaks it without any upgrade. A generation per reader lets that change land for the
releases that understand it, while the older file keeps taking every change its readers
handle, so they do not decay either.
**Alternative weighed:** a minimum-version field in one shared file. An old reader would
have to understand the field before its first use, and the releases already installed do not.

### no-automatic-fetch-means-none-at-start-either

Turning off the automatic refresh turns off the fetch that fills an empty
registry at the first provision. An installation that has said it does its own
fetching gets an error naming that, not a fetch it forbade.

**Blocks:** keeping the start-fill alive as "just once per process"; a second
switch to control it separately; falling back to the bundled preset to fill a
registry the operator meant to fill itself.
**Why:** "once per process" is not a bound an operator can hold — a serving fleet
restarts, scales out and cycles pods, so a fetch that happens once per process is
a fetch that happens on request traffic, which is exactly what the switch was
thrown to prevent. The failure it produces instead is the good one: it happens at
the first call, names the missing deploy step, and cannot be mistaken for a
network problem. A second switch would let the two be set inconsistently, and
there is no installation that wants a fetch at start but not later — the reason
to forbid one forbids both.
**Accepted cost:** an operator who sets the switch and forgets the deploy step
gets a broker that will not serve. That is the intended outcome; the alternative
is a broker that serves and quietly fetched to do it.

**The paid catalog is the exception, and it is not the registry.** With no
automatic fetching, a declared alias resolves from the cache, then from the
wheel's copy, and the resolution freezes at that copy until the operator syncs
again. An empty registry means nothing can be served at all, and the bundled
preset would answer a question the operator said they would answer; a declared
alias is one model the operator already named, and the wheel's copy is the floor
that same read already falls to whenever the network is unreachable. Refusing
here would only turn "offline because it is forbidden" into a failure that
"offline because it is down" does not produce.

### admin-verdict-in-the-store

**Blocks:** a disabled field on the registry; a sibling-JSON overlay next to the
config.
**Why:** it survives a sync by construction, since a sync only touches the
registry, and it works identically for file and DB sources. It is not a journal
write either — retention would silently erase the verdict.

### zero-config-default

A bare broker runs the curated pool out of the home directory.

**Blocks:** a mandatory config file for everyone; selecting curated pool models
by name.
**Why:** the file used to be required of everyone while carrying a decision for
almost nobody, and now that the model list refreshes itself there is nothing in a
copy to maintain — asking a user to keep one is asking them to hold our state,
and no host names a model-list file at all any more
([`the-model-list-is-not-a-path-a-host-names`](#the-model-list-is-not-a-path-a-host-names)).
Selection by name was rejected with it: free-tier entry names carry the model version and are
rewritten on every bump, so it would need a permanent per-entry handle the
preset does not have and the curator would have to guarantee forever — and the
case is thin, since a model with no key is already inactive.

### nothing-declared-enters-the-pool

**Blocks:** a pool flag on an entry; `direct=` reaching the router.
**Why:** what the pool sells is failover across interchangeable free providers.
A self-hosted endpoint or a company gateway dropped into it by a constructor
argument would be spilled onto by a 429 it has nothing to do with. So pool
membership is not a field — it is "not reached by name" — and a field that is
always another field's negation is a way to disagree with yourself later. Putting
an endpoint of one's own into one's *registry* is a different act, made
deliberately and recorded there
([`a-sync-touches-only-what-a-sync-wrote`](#a-sync-touches-only-what-a-sync-wrote)).

### a-sync-touches-only-what-a-sync-wrote

Every registry entry records whether a sync put it there. A merge partitions on
that record: entries a sync wrote are the ones the arriving model list replaces,
adds to and removes from; an entry the installation stated itself is carried
through untouched, whatever the arriving list says. The default for a new entry
is *not written by a sync*, so anything reaching a registry by any other
route — a driver the host implements, a registry object it hands over, a host's
own mirror call — is protected without doing anything.

**Blocks:** deciding what a merge may remove from where the registry came from,
or from whether the broker was constructed with an object; inferring ownership
from the entry's shape; a per-registry "read-only" flag; a host write path into
the shipped backends' tables.
**Why:** ownership is a property of the entry, not of the backend class or the
constructor call. A host may implement a driver of its own that holds our
curated pool, and may equally hand over a registry object holding entries it
states itself — the construction path predicts nothing. It also makes the mixed
pool statable: the routed pool is whatever the registry states as pool members,
whether it came from the curation, from the host, or from both. The host's side
of that is always the port, never our table: invariant 13 promises nothing about
a column name, so a hand-written row is a deploy script that breaks on an
upgrade with no error to read.
**Accepted cost:** one more fact stored per entry. It rides in the metadata
column that already carries the optional fields, so no schema changes; in the
stored model list the fact is structural already — the file is llmbroker's own
output, so everything in it came from a preset — and the file format does not
change either.

### a-sync-mirrors-what-a-sync-wrote

A sync brings the entries it wrote into line with the arriving curated list,
wholesale: an entry still present is updated, an absent one is removed, a new one
is added. Nothing weighs whether an absent entry might still work.

**Blocks:** a removal rule deciding per entry (is a key present, does the arriving
list still carry that provider, does the journal prove the model dead); reading
the journal during a merge; a parameter declaring refs the merge cannot probe;
report fields stating whether key absence was evidence at all.
**Why:** the court those pieces formed could not do what it was built for. An
installation whose only key belonged to a removed provider ends with a dead pool
either way — if the endpoint is genuinely gone, keeping its entry yields a pool
that fails every call rather than one that reports itself empty. So the only case
the court really protected against was *our own curation mistake*, and that is
cheaper to prevent where curation happens, under the
[removal rules](freetier-providers.md#curation-rules-for-adding-and-removing-entries).
What stays in the library is
the protection that is not a judgement: a sync never touches an entry it did not
write (invariant 22), and a result with no entries over a registry that has some
is refused.
**Accepted cost:** a curation mistake takes a working provider away from every
installation that follows the list, until the next publication corrects it.
Recovery is free and needs no admin act — the key stays in the secrets store,
quality derives from the journal, and a returning entry resurfaces with everything
already learned about it. Meanwhile the removal is not silent: dropping a provider
an installation could reach is exactly what moves the usable-provider count, and
the alarm fires on the transition into one usable provider and into none
([`selection.md`](rules/selection.md)).

### who-builds-the-registry-states-what-it-follows

A broker constructed with no registry, or with a connection string, follows the
curated preset by default: the installation is llmbroker's own and the string
only says where to keep it. A broker handed an already-constructed registry
object must be told what that registry follows — a preset name, or nothing at
all — and refuses to be built otherwise.

**Blocks:** a silent default for a host-supplied registry, in either direction;
deriving the default from the registry's contents; requiring the argument in the
zero-config or connection-string forms.
**Why:** in the object form both silent readings are wrong — a host that wanted
the curation would quietly not get it, and a host that did not would quietly get
its pool mixed with ours. One error message prevents both, and it fires at
construction, where the caller is looking. Deriving the default from what the
registry already holds was rejected for making the same call behave differently
on an empty and a populated database: a host that adds an entry of its own a
year later would silently lose the refresh.
**Accepted cost:** a cluster that constructs its registry object by hand writes
the preset name once in the factory it already has. The connection-string form —
what the docs use for that case — is unaffected.

### an-alias-on-a-pin-is-a-handle

**Blocks:** stripping the alias from a declaration built out of a curated catalog
row, so that a pinned model is reachable only by its generated name.
**Why:** the alias would then be the one thing a host cannot keep when it pins a
curated tier — and pinning one is the ordinary act of benchmarking a version or
holding it through a generation change. It trades a short, stable call site for a
generated provider-and-model string, to remove an ambiguity that was never there:
nothing in the alias keyspace promises currency on its own. What follows the
catalog is the string passed to `direct=`, and the declaration is where a host
states that and where a reader of its configuration sees it
([`rules/direct-by-name.md`](rules/direct-by-name.md#the-alias-contract)). A host
handing over a fully stated config has pinned on purpose; expecting llmbroker to
move it would be the surprising reading, not the natural one.

### a-declaration-error-stays-with-its-handle

**Blocks:** failing provisioning, routing and every `direct()` because one declared
alias cannot be resolved.
**Why:** a typo in one paid alias disabled the free pool and every correct alias, on
every call, although routing never uses a declared model. The error stays as loud
where it matters — the `direct()` naming the handle raises the same message, the log
carries it once, and `snapshot()` shows it — and nothing that does not name it can
fail because of it.

### declared-models-are-not-stored

**Blocks:** persisting a declared model to the registry.
**Why:** it would create two sources of truth for one list — the constructor
call and the stored row — and re-introduce exactly the drift alias-following
exists to prevent. There is also no stored named model to persist it *as*:
declaring in code is the only form
([`a-model-reached-by-name-is-declared-in-code`](#a-model-reached-by-name-is-declared-in-code)).

### the-paid-catalog-is-curated-too

**Blocks:** dropping the curated paid catalog and alias-following, leaving a
host to state every paid model in full for itself.
**Why:** weighed against the volume it costs and kept. An alias is the only
thing that survives a model version bump, so without a curated catalog every
host pins a version and silently runs a retired model until it breaks. The
curation rides the same configuration path as the free model list — unreachable
changes nothing, wrong cannot destroy a working config — so it adds no runtime
dependency, only code.

### speed-is-a-catalog-tier

The catalog carries one line per distinct tier a provider has, and a model level
with its stronger sibling on quality but several times quicker to the first token
is a distinct tier.

**Blocks:** curating the catalog on capability alone; a fixed cap on models per
provider; a tier field, or any second axis, in the file.
**Why:** an alias is the only way an application can ask for "the fast one", so a
tier left out of the catalog is one no host reaches without pinning a version by
hand — the exact failure the catalog exists to prevent
([`the-paid-catalog-is-curated-too`](#the-paid-catalog-is-curated-too)). A count
is only a proxy for not dumping every snapshot, and the runbook states that
exclusion in words instead; as a rule it shuts out a provider's fast tier the
moment its strength tiers fill the count. No second axis is needed to express
any of this: an alias is a name, and the label beside it already says what a
model is for.

### the-curated-catalog-is-readable-without-a-broker

**Blocks:** exposing the curated lists as a broker method, and letting that read
fetch.
**Why:** the reader's first caller is building a declaration to *pass into* a
broker, and a survey harness has no broker at the point it needs a provider's base
url — a method would make the data reachable only after the object it configures
exists. It reads what is already on the machine, and the wheel's copy under that,
for the reason every other read on a program's own path does: nothing goes to the
network on the library's own initiative
([`no-automatic-fetch-means-none-at-start-either`](#no-automatic-fetch-means-none-at-start-either)),
and a read that fetched would put a network call behind an innocuous-looking
enumeration.

### a-model-reached-by-name-is-declared-in-code

A model an application calls by name is stated where that application is
configured: `direct=` takes a curated alias as a string, or a fully stated model
as a config object. The registry holds pool members only. The CLI shows what the
curated catalogs carry and writes nothing.

**Blocks:** a stored entry reachable by name; a section for one in the stored model list; a
command that adds a model to the stored list; a pinned entry written by tooling.
**Why:** the stored form buys one thing — reaching a model by name without
touching application code — and pays for it with an entry class that is
routed-or-named, curated-or-stated, followed-or-pinned in every combination the
storage can express, of which half are meaningless and are held out by rules that
must each be enforced at every write and every read. The declaration form encodes
the same choice in the type of an argument, where an invalid combination cannot
be typed. A deployment that wants the name without a redeploy is asking for
configuration outside its own configuration, which is what a registry entry is
for pool members and is not for a model one line of code calls by name.
**Accepted cost:** an installation that reached a paid model by name after
running one command now writes one line where it constructs the broker, and a
cluster writes it once in the factory it already has. The catalog is still what
supplies the alias, and the CLI still prints it.

### the-kind-of-an-entry-is-not-a-stored-field

One fact is recorded on an entry: whether our curated preset supplied its
parameters. Which class it belongs to — routed, or reached by name — is not, and
neither is the combination of the two. A stored entry is a pool member because a
registry holds nothing else; a declared one is followed or stated by the type of
the argument that declared it.

**Blocks:** a `kind` enum on the entry; **a pair of booleans for class and
source**; a per-entry flag for reachable-by-name.
**Why:** an enum would carry four values of which storage could ever hold two,
and the other two would exist to be validated against — the shape this decision
exists to remove, re-introduced under a better name. The boolean pair is the same
objection arithmetic: the class bit is constant in every row that could hold it,
so it carries no information and buys no filter, because nothing holds routed and
named entries in one collection to filter. What remains is one bit, and it is the
one the merge already partitions on.
**Accepted cost:** a host reading an entry cannot ask it what kind it is. Nothing
does — the pool takes what the registry holds, `direct()` searches what was
declared, and the merge partitions on the one recorded bit.

### the-model-list-file-is-generated-not-authored

There is one model-list file and it is llmbroker's output. A sync renders it in full
and nothing else writes it; nothing invites a human to write in it.

**Blocks:** splitting it into an llmbroker half and a host-owned half; editing it
in place through a style-preserving TOML document library so hand-written
comments survive; refusing to sync a file that carries a comment.
**Why:** the alternatives all exist to protect text a human typed into the file,
and no path puts it there. Both forms a host declares — a model described in full
and a paid-catalog alias — arrive through `direct=` in code, so the file has
exactly one author. Splitting by ownership of the entry was
tried and reversed: it made "is this entry rewritten" a question about which file
an entry is in, but half the host's own models (the alias-following ones) still
lived in the generated half, so it bought comment preservation for some of them
and charged for all of them — a reserved filename, two refusals inside the second
file, uniqueness across the pair, and a rule about which file documents which key
ref that silently deleted key help. A document library would keep every comment
but returns the writer to editing a live file in place, which is the shape this
design left. Refusing on a comment stops a refresh the mission promises is
unconditional, and llmbroker's own curated presets carry comments. The accepted
cost is that a comment or an unknown key does not survive a sync; the note a
command may one day attach to an entry belongs on the entry as data.

### the-model-list-is-not-a-path-a-host-names

A model list reaches an installation as a curated preset name and in no other shape.
That file exists, but only as llmbroker's own storage inside its own
directory: no host passes its path to the broker, and no host hands it to `sync`.
A host that will not follow our curation supplies the whole pool through a
registry object it implements, or fills a database registry itself — and stops
following the curation there, since a registry that follows it is one the
refresh rewrites, host-supplied or not
([`model-list.md`](rules/model-list.md)).

**Blocks:** accepting a `.toml` path as the broker's source; accepting a path or
a registry object as a sync source; keeping the file registry on the public API
so a path stays reachable through it; a read-only file registry; a
freeze/pin knob that stops the refresh.
**Why:** the mission names obtaining a provider key as the *one* irreducible
admin act, and a model-list file a human maintains is a second one. The cost of
keeping the form was never lines of code: while one file is both llmbroker's
output and the host's input, every change to it has to answer *whose file is
this*, and answering that produced a two-file split — a reserved filename, two
refusals inside the second file, uniqueness across the pair — that was then
reversed whole ([`the-model-list-file-is-generated-not-authored`](#the-model-list-file-is-generated-not-authored)).
Removing the form makes the question unaskable. The variants all fail on the
same point: a read-only file registry still has to be written by hand, which is
the administration the mission excludes, and a frozen snapshot decays into
nothing because free endpoints are retired without notice. Keeping the file
registry public would drop the shorthand and keep the shape — the half-measure
this decision exists to stop; it stays importable from its own module as the
port the home model list runs on. Accepting an object source while refusing a path
would preserve one workflow at the cost of the whole point: one source, one
sentence, no second answer to "where can a model list come from".
**Accepted cost:** an organisation that wanted to approve a model list in review and
roll it out from a deploy job loses that workflow — generating a file, reading
its diff in a pull request, and merging it into a database registry. That persona wanted *control over what reaches production*, which
is a different product from a free pool nobody administers; if it returns it
returns as its own decision with a use case behind it, not as a leftover branch.
Moving an installation between backends is unaffected: it is the public
load/mirror pair, two lines in the deploy script that already holds both DSNs.

### the-floor-is-not-seeded-into-the-cache

The wheel's copy of a curated text is a fallback branch, read at the end of the
chain; it is never written into this machine's cache.

**Blocks:** seeding the cache from the bundled copy on first read, so the
precedence collapses to "cache, then network" and the flag that drops the floor
disappears.
**Why:** that flag exists because a read deciding where an entry someone
*already has* should point may not serve a copy older than the repository. Once
the wheel's copy is in the cache it is indistinguishable from one the machine
fetched, so a cold-cache offline sync would re-point stored alias entries
*backwards* to whatever the installed release shipped with — silently, and for
as long as it stayed installed. Keeping that guarantee under seeding needs a
marker on the cache entry and a tri-state read of it, which is more machinery
than the flag it removes. The accepted cost is that the floor stays a branch of
the fallback chain rather than a value in the cache.

### keyinfo-is-a-passthrough

**Blocks:** a closed effort/value vocabulary a preset section must conform to.
**Why:** an unknown value would otherwise be a parse error, and extending the
vocabulary would require a code release. Onboarding order comes from section
order in the file — the preset is already curated.

---

## Surface and shape

### a-key-is-found-not-declared

The pool learns which keys exist by asking the secrets store, on the rebuild it
already makes — never from the host declaring them, and never from a clock of its
own.

**Blocks:** a constructor argument naming the refs an installation expects its
users to hold; a background poll of the secrets store; a short clock re-reading
keys between rebuilds.
**Why:** a declaration is a promise, and it fails badly in both directions —
omitted, the installation is misjudged; naming a ref that is never provisioned,
the pool reports capacity it does not have. The store answers the same question as
a fact, in the one listing a rebuild already takes, and that listing is also what
lets the health measure count a key belonging to a single caller. A clock is
refused for a different reason: while any model still answers, the caller is being
served, and a further key changes nothing until the first stops working — at which
point the pool cannot answer, and that is itself the trigger. Polling would pay
every period for a state change that is free to detect at the one moment it
matters.
**Accepted cost:** a caller's second key waits for the slow clock instead of taking
effect at once, and an installation whose secrets store cannot list what it holds
is measured on its shared keys alone.

### presets-are-views-of-one-pool

**Decision.** Represent a preference for speed or quality by the models eligible
for a call in the same installation. Keep one identity for an endpoint across
views. See [selection](rules/selection.md#routing-views).

**Rejected alternatives.** Separate brokers could share the journal, but each
would reserve its own slots and rediscover failures independently. Giving each
view a separate store also splits ratings for the same model and task. Syncing
several independent lists into one registry would let each refresh remove
the others' entries.

**Accepted cost.** A single catalog must describe overlaps and refresh all views
together. A specialist may have fewer providers and exhaust while another view
still works. A silent fallback would undo the choice the caller made.

### the-broker-is-the-installation-a-caller-is-a-scope

A broker owns the installation: the ports, the pool, everything learned, the slow
clock, the HTTP client. What a request holds is a caller — the scope it writes on
its journal rows and the keys it may pay with, over that one shared pool.

**Blocks:** `scope` as a constructor argument; a broker built per request or per
user; a pool, learner or HTTP client per scope; `scope` as a per-call argument on
the broker.
**Why:** everything a broker owns is installation-global by invariant 16, so a
second broker for a second user duplicates every read and every connection while
duplicating no state that differs. It also breaks what the pool is for: slot
counters are what hold a provider to its `parallel` cap, and one counter per user
is not a cap. It is what makes the four triggers affordable at all — a rebuild per
process per day is nothing, a rebuild per request is a different library. Scope
reaches exactly two things, which key pays and what the journal row is attributed
to, and both are properties of the caller rather than of the installation. Passing
`scope` per call instead would put a key resolution in the middle of every call
signature and leave the pool unable to tell whose key it is holding.
**Accepted cost:** two objects where hosts previously had one.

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

### entering-a-broker-provisions-nothing

**Blocks:** provisioning the pool when a broker's context is entered.
**Why:** three hosts need a broker without a pool — a deploy job that fills an empty
registry, a statistics page reading the journal, and an application that only calls
models by name — and each opens it with the context manager like any other host. A pool
built on entry would charge each of them for one it never routes over: where nothing is
fetched automatically, a raise over the empty registry the job exists to fill; a journal
read that fails where the registry is unusable (invariant 6); and a pool-health error for
a host holding no pool key. Eager failure is one explicit `ensure_pool()` away, and a host
that routes gets the same error from its first call. The refresh clock does not depend on
provisioning: a `direct()` call ticks it, since a declared alias has no other clock.

### no-alerts-api

**Blocks:** a pull-drain events/alerts API with debounce maps and realert
intervals.
**Why:** current state is visible from `snapshot()`'s raw fields plus the
pool-wide counts and the degraded predicate; the few human-actionable events are
log lines. There is no status enum and no priority rule — the UI chooses the
presentation.

### sync-wrapper-on-a-background-thread

**Blocks:** `asyncio.Runner` on the calling thread.
**Why:** `Runner` would serialize calls from multiple threads behind a mutex, so
a multi-threaded synchronous host would queue up its parallel LLM calls. A
background loop gives N threads honest parallelism.

### a-sync-stream-relays-each-pull

A synchronous stream is the async stream read one pull at a time: each delta a thread
asks for is one pull on the broker's loop, handed back when it arrives.

**Blocks:** a task on the loop reading the async stream ahead into a thread-safe queue
the thread drains.
**Why:** relaying each pull keeps the async stream's contract without restating it.
An ordinary stream stays consumer-driven — its budget pauses while the reader holds a
delta, and the provider is not read past what was asked for — and every exception
surfaces at the pull it belongs to, as the very object the async stream raised. A
read-ahead pump makes the pump the consumer instead: the budget pauses for it rather
than for the reader, deltas pile up for a reader that has already gone, and closing
must first stop a second task before the stream itself.
**Accepted cost:** one hand-off between threads per delta — about 60 µs measured
in-process, against about 150 µs the async stream spends on the same delta and the
milliseconds a provider takes between deltas.

### a-synchronous-close-never-waits

Closing a synchronous broker answers every waiting caller, starts the teardown in the
background and returns.

**Blocks:** a close that waits until streams are settled and journaled; a time limit on
such a wait; recognising the threads and moments in which a close must not wait.
**Why:** the wait protects only the rows of answers the close itself interrupts, since a
returned answer is already journaled. Against that it can hang for good, in a signal
handler, in a finalizer, or on a store that waits for the closing thread, and the list of
such places has no end. A limit would only choose how long the host stands still.
**Accepted cost:** a process that exits right after the close may lack those rows, and
open connections end with the process rather than in order. An asynchronous close still
waits: its caller can cancel it, and it blocks no thread.

### a-sync-stream-keeps-its-broker

A synchronous stream, and a caller `for_scope` returns, hold the broker they came
from, so the collector never reaches a broker that one of them can still use. Closing
the broker — its `with` block or `close()` — ends the streams it owns. A broker that
is simply dropped is cleaned up as a backstop that never blocks and promises no row
for an answer still in flight, and interpreter exit runs no teardown.

**Blocks:** a stream that holds only the broker's loop and raises the closed-broker
error once the broker is collected under it; a collector that waits for the
broker's teardown; a teardown run at interpreter exit.
**Why:** a broker collected under a live stream stops a loop a reader is still using,
and every way of telling that reader — raising at its next pull, waking the pull it
is blocked in, refusing the close it makes on leaving `with` — is one more race
against the loop stopping. Holding the broker removes the case instead of answering
it: the collector meets only streams nobody can read, and races no reader. A stream
from a broker nobody else holds reads to its end. The collector must not wait,
because it can fire on any thread, including one holding a lock the teardown needs —
the executor lock that journaling takes is one — and waiting there hangs the
process; so it only starts the teardown on the loop. At exit the executors are
already shut, so a teardown could not journal and would only print a traceback.
**Accepted cost:** a stream left unclosed keeps its broker, the loop thread and the
HTTP client alive until the stream itself is collected, and a broker dropped rather
than closed may lose the journal row of an answer still in flight.

### no-rate-limits

**Blocks:** tracked request/token caps per minute or per day.
**Why:** nothing tracks them anywhere. The per-LLM concurrency cap is the only
knob, and it serializes calls to one model rather than throttling by rate.

### request-parameters-are-a-mapping

**Blocks:** `**kwargs` on a direct call, and letting a caller's parameter
overwrite a request key the broker builds.
**Why:** the direct client already takes `messages=` and `timeout=` of its own, so
`**kwargs` turns a misspelled one into a silently forwarded provider parameter and
leaves no word free for a keyword added later. A mapping keeps the two
vocabularies apart: what is inside it is the provider's, what is beside it is
llmbroker's. The keys the broker builds are refused rather than merged because
each breaks something the caller cannot see — a moved `model` answers as a model
nobody named and reports failures under the wrong one, and a flipped streaming
switch hands the body to the wrong reader. Everything else passes through
untouched: the code does not know which parameters a provider has, and finding
out would be the per-provider translation layer the mission excludes. What a
listed model needs for a tool call is curated data on its catalog line instead
([`a-catalog-line-carries-its-tool-parameters`](#a-catalog-line-carries-its-tool-parameters)).

### a-catalog-line-carries-its-tool-parameters

**Blocks:** a host passing provider parameters so a catalog alias accepts tools; sending
such parameters from code keyed by provider.
**Why:** whether a model accepts tools on its provider's API, and with which parameters, is
a fact about the version an alias points at, so it must move when the alias moves — in the
host it would make application code change with the model version, which the alias
exists to prevent. The code still knows no provider's vocabulary and never touches the
caller's parameters, which win key by key; the catalog states only what it measured for a
line it lists, and only for requests that carry tools, so a plain call keeps the model's
defaults.

### the-pool-takes-named-parameters-one-at-a-time

**Blocks:** the mapping of arbitrary request parameters a direct call takes
([`request-parameters-are-a-mapping`](#request-parameters-are-a-mapping)) being
offered on the routed path as well.
**Why:** a direct call names its model, so an unsupported parameter is the
caller's own error against a provider it chose. The pool's members are
interchangeable only because each is sent the same request, and a mapping makes
the caller the one deciding whether that stays true across a set of endpoints it
never named — a parameter one member takes and another rejects costs a wasted call
per member on every call, and failover cannot absorb what it meets on every
candidate. So a routed parameter is admitted one at a time, by name, and admitting
one means measuring what the curated pool does with it. That measurement is the
price, and it is what the first one paid
([`freetier-providers.md`](freetier-providers.md#schema-constrained-output-measured-2026-09-05)).

---

### a-provider-speaks-its-own-api

**Blocks:** pooling or listing only what a provider serves on chat completions; a per-caller
switch between APIs; a translation spread across the call sites.
**Why:** an alias or a pool entry is a promise that every request shape llmbroker offers
works on it. A provider that moves features to its own API (OpenAI's tools on its newest
models are served only by Responses) would otherwise force the catalog to hold its best
models back, or leave callers a model that fails on tools. The caller-facing shape stays
chat completions, the shape every pooled provider already speaks, so translation is confined
to one module per API and the rest of the call path never sees which wire answered.
**Alternative weighed:** dropping such models from the catalog. It keeps the code smaller and
leaves `gpt` a generation behind for as long as OpenAI keeps tools off chat completions.

## Rejected

Mechanisms weighed and dropped that do not attach to a decision above.

- **Optimizing away the second rebuild on a successful background sync.**
  Revisit if refresh reads measurably affect a host or its backend limits
  ([scale](#size-is-part-of-the-mission)).
- **A release matrix for catalog validation.** The [generation rule](rules/model-list.md#preset-distribution)
  governs each refresh. Revisit automation if the refresh checks miss a change
  that a released reader misinterprets.
- **Catalog upgrade notices.** An installed reader cannot interpret a new notice
  format. Revisit if a supported generation runs out of compatible targets for
  a published alias or the free pool.
- **Exposing the routing latency bound in snapshots.** Today's bound cannot
  explain why a past request went to a particular model. Revisit when a host
  needs to display the live bound itself.
- **Journaling direct calls.** A caller can observe its own stream timing and
  enforce a call limit before sending. Revisit when a host needs to query
  direct calls across requests or restarts.
- **Seeding the registry from a node's own local copy** — a node never coerces
  the shared registry to a copy of its own; the refresh follows the one shared
  upstream, and an explicit sync is what mirrors a vendored file into a database
  registry.
- **A deprecation-tier field** — an entry the curated list drops is removed,
  losing nothing: keys live in the secrets store, quality derives from the
  journal. A model still worth keeping but not worth routing to needs no third
  state either: the curated weight already places it last.
- **A registry-stored learning profile written by llmbroker** — manual blocking
  is an admin verdict in the store; learning writes nowhere.
- **An explicit quality-reset operation** — rehabilitation happens through new
  ratings displacing old ones in the window.
- **A public manual-purge operation** — retention is automatic.
- **A key-deletion path in the secrets protocol** — a key that cannot be
  deleted, because it still pays for direct calls, is the common case, so
  deletion could never be the retirement mechanism. llmbroker reports the
  orphaned ref and a human decides.
- **An exact/mirror flag on sync** — indistinguishable from mirroring configs
  into the registry directly, which already exists as the escape hatch for a
  forced list.
- **"Two callable providers" as a pruning threshold** — a policy constant that
  would discard working free quota. The same number survives only as the
  *degradation* criterion, where it describes the failover feature rather than
  deleting anything.
- **Proving a model dead before removing it**, whether by probing the provider or
  by reading the journal — nothing in a merge weighs an entry's fitness
  ([`a-sync-mirrors-what-a-sync-wrote`](#a-sync-mirrors-what-a-sync-wrote)).
- **A pool marker on a key** (or any field declaring "this key is not for the
  pool") — the state it describes is derivable, and the case it was invented for
  — a key kept for paid direct calls — is served by the unused-key report line.
- **A queue-plus-timer scheduling model** — a slot table with a condition
  variable, and no loop-bound timer state.
- **Latency read off answered rows as a second ordering number** — implemented and
  withdrawn unreleased. Over the miss bound already there it bought one saved
  request per model per window, and it timed a stream by its first delta, which is
  the number a model that starts fast and finishes slowly looks best on. The pool
  it was written for waits 23-42 s before the first token of its slow entry and
  then streams steadily, so the budget covering the whole answer
  ([`a-budget-is-provider-time-not-wall-clock`](#a-budget-is-provider-time-not-wall-clock))
  is what that evidence actually asked for.
- **A caller's bound on the gap between deltas** — same release, same withdrawal.
  A gap measures neither the reader nor the answer, and no gap in the workload
  that motivated it came near a second; what a caller wants bounded is the
  answer, however it arrives.
- **Default request parameters per catalog alias** — an alias would then name a
  mode as well as a model, but the values are provider-specific and move faster
  than a model id, so the catalog would rot faster than its refresh runbook
  carries it, and a default nobody asked for would change every answer a host has
  already measured at the model's own default. What is worth keeping is the
  measurement, and that is prose beside the models.
- **A learned per-model "refuses this request" fact**, beside the disabled map —
  measured and unbuildable, not merely unbuilt. No curated endpoint refuses a
  constrained request; those that will not serve one answer HTTP 200 with an
  ordinary completion, so there is no error to learn from, and telling that answer
  apart from a conforming one needs the caller's schema, which llmbroker never
  reads. The host's own validation feeding a quality rating is the signal that
  does exist, and it is already the pool's ordering mechanism.
- **Sorting models known to accept a schema first** — it rests on the fact above
  and falls with it.
- **A routing-order accessor** — "which model takes the next call", as a field on
  the snapshot or a method on the optimizer. The order is not state the pool
  holds: it is one sort over the entries free at that instant, keyed by the
  operation called and by what is left of the caller's budget, so an honest
  answer takes those arguments and is a dry run of the router rather than a
  reading of it. Under `fastest_of`, recovery cover and a stream's own candidate
  set there is no single order to report at all. What a screen actually asks —
  which model serves the traffic — the journal answers as observed fact, since
  the best available entry takes all of it
  ([`curated-priority-not-round-robin`](#curated-priority-not-round-robin)), and
  the part of the ranking that does not move between calls — demotion, quality
  score, curated weight, registry order — is already on the snapshot and the
  optimizer for a host that wants to present it
  ([`no-alerts-api`](#no-alerts-api)).
- **A reachability check** — a read-only command reporting whether each key reaches
  its model. It is a module, a command and a permanent public function for a one-time
  onboarding act on a handful of providers; what it would find out is written down
  once, in [`freetier-providers.md`](freetier-providers.md).
- **A routing-worth rubric** — measured availability and time-to-answer entering the
  curated weight by formula. It is a rule and a third copy of a rubric to reorder five
  rows; the one endpoint it targets carries the floor weight, stated next to its
  evidence ([`freetier-providers.md`](freetier-providers.md)).
- **A flag saying whether any output reached the reader**, on the stream handle or on
  the error. The host is what forwarded the deltas, so it already holds the answer in
  one line of its own, and a field would restate what its only reader knows.
- **A per-call list of the models a call may use** — it is *selecting model names at
  the host* ([`parallelism-is-explicit-or-recovery-owned`](#parallelism-is-explicit-or-recovery-owned))
  by another door, and it turns a pool into a pin for that call: failover inside the
  list is failover across fewer quotas. A host that trusts one model for one task
  rates the others down for that task, which is what a per-operation score is for, or
  sets their answer aside itself. What would reopen it is a measured wait a reader
  notices while a set-aside answer is being replaced.
- **A rating kept as an updated score on the call row** in the database backends — it
  saves the read-time join and costs the append-only journal: each driver gains a
  mutation, while the file store still has to append and project, so the two shapes
  answer one query by different means
  ([`a-rating-names-the-call-it-rates`](#a-rating-names-the-call-it-rates)). What would
  reopen it is a host measuring a problem reading ratings.
- **A rate-limit streak decay** — shortening the backoff exponent with time rather
  than only on a success. A tight caller budget does drive the exponent up
  ([`../../bench/runs/cooldowns.md`](../../bench/runs/cooldowns.md): 60 → 480 s at a
  25 s budget where 45 s stays flat, and 59 → 1919 s within a day of interactive use),
  but a model out for half an hour empties the pool only if the models behind it
  cannot be reached, and they can
  ([`silence-cools-and-teaches-ordering`](#silence-cools-and-teaches-ordering)). What
  would reopen it is a controlled pair showing a caller missing answers the pool could
  have given.
