# Rebuild the pool once per background refresh

**Status:** Source-bound on `6e3ce7442`. Independent of routing, ratings and journal format.

With a pool preset configured, a successful background `Refresher._attempt` calls
`sync`, which rebuilds the pool, then calls `_rebuild_pool` again. That repeats the
registry, secret and journal reads for the same refresh.

1. In `broker/refresher.py`, give a background check one rebuild on success, refusal
   or fetch failure. Preserve the explicit pool sync's rebuild and error propagation,
   the paid-only refresh, startup fill, stamps and scheduling. Keep the public API.
2. In `tests/test_rebuild_triggers.py`, count rebuilds on changed and unchanged input,
   refusal and fetch failure; verify startup avoids a redundant fill and explicit sync
   still reports errors. Exercise the background path with a preset and with aliases only.
3. Run the repository source-change gate. The existing four rebuild triggers still apply.
