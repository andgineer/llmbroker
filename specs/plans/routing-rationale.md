# Why change routing and streaming?

[Implementation stages](routing-reliability.md) · [Mission](../reference/mission.md)

## Evidence and limits

Two fresh Astra 6.3 sessions reviewed revision `49e99c8a7`. The first inspected
architecture and reproduced failures. The second challenged reachability and
severity and independently reproduced eight public defects with local providers.
The existing suite passed on both clocks (2,206 native and 1,706 coarse).
These examples identify gaps in coverage. They do not measure production incidence
or promise a throughput improvement.

The [mission's scale](../reference/mission.md#the-size-of-the-problem) makes
wrong-key withdrawal, lost capacity, misleading errors and incorrect answers
especially expensive. A single stranded slot can remove a provider from a small
installation. The proposed order repairs the observed failures first. Those tests
then constrain the refactoring, and a regression on main can be traced to one
change in responsibility or behavior.

## What failed and what success looks like

| Stage | Evidence at the reviewed revision | Expected outcome |
|---|---|---|
| 1 | A reader inside a stream context waited for cleanup on exit. Cleanup waited for that same reader task. Both handle close and broker shutdown hung. A bare pull missed the cycle. | Closing waits only for work the handle owns, even when the caller has its own cleanup. |
| 2 | Two private 401s removed Alice's key and then the shared key. One delayed private 401 spanning a rebuild also sufficed. Bob lost access across a rebuild while another private key still worked. | Only the credential that paid can be rejected. A late response cannot revoke a replacement or another caller's key. |
| 3 | A single model returned zero-delay 429s 1,024 times before exponentiation overflowed and stranded capacity. With recovery parallelism disabled, B received no request. Default parallel recovery reached B. | A zero delay leaves the next independent caller free to try. The current pass makes progress and a long streak cannot overflow. |
| 4 | A text delta, an explicit error object and a terminal marker yielded partial text as a successful answer with an OK row. | A provider's explicit failure remains visible. Innocuous metadata still passes and ordinary output never switches models mid-answer. |
| 5 | A 30 ms budget took about 253 ms when an immediate 429 had a slow body. | All provider reads obey the same deadline, including diagnostic reads. |
| 6 | A 40 ms test ceiling after text created a 40 ms caller miss and no cooldown, with both an unset and a 300 ms caller budget. | Hosts can distinguish provider failure from their own deadline. Learning receives the correct evidence. |
| 7 | Invalid gzip escaped as a raw decoding error on atomic calls. Streaming reached B but left A available. | Both routes cool the broken endpoint and can use a healthy fallback before output. |
| 8 | After a 400, atomic routing hid the request error on both a real queue expiry and a cooldown known to exceed the budget. The stream preserved the 400. | The host receives enough information to correct its request across both paths. |

### Choices that affect behavior

A key's owner cannot be reconstructed from a cache after an await. Keeping the
paying identity on the attempt costs a small amount of transient state and avoids
any new read, persistent credential identifier or per-user pool. The caller remains
the source of journal scope. See [local availability](../reference/decisions.md#availability-is-not-shared).

A zero retry delay gives permission to try immediately. It gives no useful
waiting interval inside a loop. A per-pass exclusion spends at most one such
failure per model per pass and leaves the provider's cooldown signal intact.
The trade-off is that a provider which would have succeeded on an immediate
second try may wait until another pass or request. A global minimum cooldown
would penalize other callers. Positive cooldowns retain their existing semantics.
The exhaustion re-read remains bounded by the existing routing contract.
This is the proposed new retry policy, separate from the observed overflow.

A deadline carries meaning as well as a time. Inferring its source from whether
text has arrived conflates a provider stall with a caller unwilling to wait longer.
Preserving that distinction protects both the host's error handling and later
selection. The existing [budget rules](../reference/rules/call-path.md) already
specify the intended outcomes. A missing stop reason alone remains acceptable.
An explicit error envelope supplies evidence that silent truncation heuristics lack.

## Why these module boundaries

The reviewed production tree had 11,652 Python lines. Its largest module,
`broker/router.py` (756), combined HTTP lifetime, acquisition, racing, attempt
preparation, cooldown and journal writes. Its streaming adapter supplied 22 fields,
20 of them callbacks. An implementer changing failure handling had to follow
ownership across the router, stream owner and streaming I/O. The callbacks
made it possible to call individual steps without ensuring the others happened.

| Stage | Evidence and decision | How to judge the result |
|---|---|---|
| 9 | Two lane readers existed. Only the owner drove production streams. The other reader's only test cancelled it before it ran. Private aliases hid the actual module boundary. | One production reader remains. The cancellation test still proves the slot returns before startup. |
| 10 | Atomic and streaming attempts both prepare a payer, time the request, release capacity and record the result. Their protection against exceptions began at different points. | One collaborator owns that interval, and fewer independently callable settlement steps cross the streaming boundary. Release happens once even before the first byte. |
| 11 | The atomic route had one caller, which read one item and immediately closed the generator. Generic receipt and remaining-item handling had no consumer. | The return type expresses the single result. Cancellation and loser settlement remain observable in tests. |
| 12 | Both direct clients repeated delta handling, usage merging and empty-answer checks. A provider change could update just one loop. | Each rule is expressed once. Both clients still use their native I/O and close paths. |

**A downgraded case informs stage 10.** A malformed tool call passed directly
to the internal Responses stream left a single slot occupied and the next request
timed out. Public routed streaming builds one text message, so that payload was
unreachable through the reviewed API. It is useful fault injection for the
[slot invariant](../reference/invariants.md), and contributes no ninth public bug.

## Boundaries to preserve

- The pool selects and reserves candidates. The attempt owns its acquired
  capacity once started. The scheduling code remains responsible for a task
  cancelled before startup. A second release can steal another caller's slot.
- Atomic races, recovery streams and explicit stream races have different
  [settlement points](../reference/decisions.md#parallelism-is-explicit-or-recovery-owned).
  Sharing the bookkeeping must leave those choices with each driver. Retained
  [alternatives](../reference/decisions.md#streamed-alternatives-live-until-close)
  and [synchronous pulls](../reference/decisions.md#a-sync-stream-relays-each-pull)
  remain part of the current contract.
- The 623-line broker façade and 609-line synchronous module contain many
  explicit public signatures. Dynamic forwarding would obscure typing and
  discoverability. The model definitions and pool also have coherent roles.
  File length alone gives no reason to fragment them. Keep the stream owner
  focused on scheduling and lifecycle while moving common attempt work out.
- A new interface for each callback, a generic base client, or a universal
  race engine would add more places to trace without resolving an observed
  failure. Favor small concrete collaborators and test behavior at the existing
  public boundaries. Judge success by fewer owners and passing regressions,
  without a file-size or line-reduction quota.

This file records the review at its baseline. Durable rules belong in the
reference files when the corresponding behavior lands. Keep this evidence
with the plan for review.
