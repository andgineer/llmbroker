# A rating requires an acknowledged call

**Status:** Source-bound on `6e3ce7442`. Independent of stream ownership and storage format.

In `broker/router.py`, `_log_call` catches a failed store write. A completed result
still carries a rateable receipt. If the subsequent rating write succeeds, the journal
can contain a rating with no call. A host must still receive the answer it paid for.

## Work and acceptance

1. Propagate store acknowledgement from the router to the winning receipt in
   `broker/result.py`, including streamed, replacement and additional answers. Preserve
   identity, text and usage after a failed write. A normal store return acknowledges
   the call, including for non-persistent stores. Never retry an ambiguous write.
2. Refuse rating a completed, unacknowledged result with `UnknownCallError` before
   recording quality or teaching the optimizer. Keep the unfinished-result error,
   availability observations and slot release behavior. Preserve the public store ports.
3. In `test_rating_by_call.py` and `test_answer_recovery.py` cover blocked, failed and
   successful call writes, a failed rating write, retained alternatives and a store
   without a read path. Check both returned answers and the absence of orphan ratings
   or optimizer updates. A store error must neither penalize the provider nor hold a slot.
4. Clarify the receipt guarantee in invariant 1 and link to it from the rating guide.
   Add the following decision with implementation. Run the repository source-change gate.

### a-rating-requires-an-acknowledged-call

> A result may offer a rating only after the store acknowledged its call record.
> Finishing an answer and acknowledging its record are separate facts. A failed
> write does not discard an answer, cool a model or erase local availability evidence.
>
> **Blocks:** assuming that attempted journaling means successful journaling;
> failing an otherwise usable answer because its journal is unavailable; reading
> the journal before every live-result rating; retry queues for failed records.
> **Why:** a rating without its call cannot be attributed by a later reader.
> The receipt already follows settlement and can carry the acknowledgement without
> another read. A write that raises has an unknown outcome and is conservatively
> unacknowledged. An explicitly non-persistent store may acknowledge acceptance for
> session-only learning; this promises acceptance, not crash-proof durability.
