# Plan — two things a host had to build around the library

**Status: source-bound on `7daec8c3c`.** Two independent items, each a workaround
read in a host's source on 2026-11-12. One batch each; neither depends on the other.

The [queue](README.md#queue) schedules the two items separately.

## 1. The synchronous broker re-reads its keys on request

**Now.** `AsyncBroker.rebuild()` is public; `Broker` (`sync.py`) passes through `sync`,
`snapshot`, `ensure_pool`, `disable_llm`, `enable_llm` and not `rebuild`.

**Evidence.** lexiflux subclasses `Broker` and calls `self._run(self._async.rebuild())`
(`lexiflux/language/broker.py`, `RebuildableBroker`) so a key a user has just saved takes
effect at once.

**Do.** Add `Broker.rebuild()` delegating like its neighbours.

**Tests** (`tests/test_sync.py`): a key added to a `DictSecrets` after the pool was
provisioned is not paid with until `broker.rebuild()`, and is after it.

**Specs.** Nothing: the four rebuild triggers are unchanged, and a host calling `rebuild`
is the same act on either facade. `docs/src/en/usage.md` names it where `sync` is described
for the synchronous broker.

## 2. The default secrets can say which names they hold

**Now.** `Secrets` (`standalone/secrets.py`) resolves one ref at a time and cannot list.
`rules/backends.md` records that as sufficient because an environment read is free and "an
installation that gives its users keys of their own keeps them in a store".

**That combination does arise.** A host keeping its users' keys in its own database and the
server's in the environment writes one secrets object over both, and must answer the listing
for both halves. Without a listing on `Secrets` it re-reads the environment and `.env`
itself, through the internal `parse_env_file`:
- lexiflux — `server_refs()` in `lexiflux/language/broker.py`, feeding its own `refs()`;
- dinary — `chat_key_available()` in `src/dinary_analytics/llm.py`, re-stating the blank-value
  rule in a comment so it stays in step.

**Do.** Give `Secrets` `refs(prefix="")`: every name with a non-blank value in the
environment or, behind it, the env file — exactly the names `resolve` would answer for.
It thereby satisfies `EnumerableSecretsProtocol`, so a broker over it takes one listing per
rebuild like any other enumerable store. `DictSecrets` gets the same method, so the two
zero-dependency resolvers behave alike.

**Tests** (`tests/test_env_file_secrets.py`, `tests/test_secrets.py`): a blank export and a
bare `KEY=` line are not listed; an environment value hides the file's; a file changed on
disk is re-read; the prefix filters; for every listed name `resolve` succeeds and for an
unlisted one it raises. `tests/test_rebuild_triggers.py`: a broker over `Secrets` enumerates
once per rebuild and resolves the same keys as before.

**Specs.** `rules/backends.md`, the listing paragraph: the environment-backed resolver lists
too, and the reason is composition, not read cost. Remove the sentence that the combination
does not arise; `rules/selection.md` keeps its statement for a store that cannot list.

## Out of scope

- A per-call list of the models a call may use. One host records wanting it and defers it
  itself until the extra wait is noticed in use.
- Any change to when the exhaustion re-read fires.

## Gate

`. ./activate.sh`, then `invoke pre` and `invoke test` after each item, and `invoke
downstream` once at the end. No version bump, no commit.

The handover names the workarounds the host can remove: Lexiflux's broker subclass and
environment listing, and Dinary's own env-file read.
