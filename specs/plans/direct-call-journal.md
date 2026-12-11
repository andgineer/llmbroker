# Let a host read broker-issued direct calls in its journal

**Status:** Functional. Independent of the visibility additions and the rating write fix.

Echo-words times paid streams itself because its journal only shows routed calls. The
broker owns a store, but the direct client it constructs currently receives no store or
caller attribution. Decide the public trace and operation inputs, the recorded identity
(alias and resolved model), and how a reader distinguishes direct rows before implementation.

For a broker-issued client, record outcome, duration, caller scope and provider usage when
available. Cover success, provider failure and an interrupted stream on the sync and async
facades. Specify whether duration includes time spent consuming a stream. A write failure
must preserve the provider result. Keep standalone direct clients independent of storage.

Show that direct rows are queryable without provisioning the pool and cannot enter pooled
quality, availability or selection, including after a rebuild and through rating by call ID.
If a storage change is needed, price the schema reset for existing hosts before scheduling it.
A post-call journal cannot enforce a host's pre-call spend limit.

Update the direct-call rule and journal guide with implementation, and run the repository
source-change gate. This feature changes the current direct-client journal contract.
