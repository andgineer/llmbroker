# Show callers the usage and routing evidence the broker already holds

**Status:** Functional. These two additions can be designed, reviewed and released
independently against the current API. Neither requires changes to routing policy or storage.

## Usage on a streamed direct call

A caller awaiting a direct completion gets the provider's usage. The sync and async direct
stream clients parse the chunks and yield text, discarding usage. Echo-words and Lexiflux
both stream paid answers. Expose the provider's final usage while preserving text iteration.
Specify how callers read usage at completion and after early closure. Test both provider
wire formats, both client facades, missing usage and cancellation. Report only what the
provider supplied. No token accounting or price calculation is required.

## Learned latency bound

The pool uses a recent missed budget to order models for a tight caller deadline. A host
can read cooldowns from its snapshot but cannot see this bound. Expose the effective
per-model bound to a snapshot reader, with explicit units and absence semantics. Verify
a recorded miss, expiry or clearing, and a rebuild from journal evidence. Reading it must
agree with what routing currently uses. Echo-words can use this to explain a slow fallback.

Bind each change to its public type, tests and user guide before implementation. A general
latency summary can wait for a concrete host query; routed call rows already expose duration.
Direct-call history has its [own plan](direct-call-journal.md). Run the repository source-change
gate for each implemented item.
