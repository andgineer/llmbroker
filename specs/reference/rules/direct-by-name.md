# Direct access and stable aliases

Reaching a host's own model by name, and the paid catalog whose aliases keep
that name current. The free pool is [`model-list.md`](model-list.md). The
cross-cutting rules this file elaborates are in
[`../invariants.md`](../invariants.md).

Application code must not change when a model version changes. A deployment that
follows the curated recommendation for "opus" keeps calling `direct("opus")`
while the catalog moves that alias from one generation to the next; only the
minority that genuinely needs a fixed version pins one.

## The four kinds, and where each is stated

Two axes, both carried by *where the entry is stated* rather than by a field:

| kind | stated by | parameters from |
|---|---|---|
| `pool_preset` | a sync into the registry | our curated preset |
| `pool_custom` | the installation, into its own registry | the installation |
| `direct_preset` | a curated alias passed to `direct=` | our curated paid catalog |
| `direct_custom` | a fully stated config passed to `direct=` | the installation |

The first word is the class — routed anonymously, or reached by name. The second
is who supplied the parameters. Both are legible from the call site, and no
combination outside these four can be written down.

**A model reached by name is declared in code, never stored**
([`../decisions.md`](../decisions.md#a-model-reached-by-name-is-declared-in-code)).
The registry holds pool members only, so the class is not a fact about a stored
row; in the declared form both halves are the type of the argument. Only the
second word is ever recorded, and only on a stored entry, where both values can
occur — that is the one bit the merge partitions on
([`model-list.md`](model-list.md#the-partition-a-sync-touches-only-what-a-sync-wrote),
[`../decisions.md`](../decisions.md#the-kind-of-an-entry-is-not-a-stored-field)).

**Only declared models are reachable directly.** Pointing `direct` at a stored
entry raises `PoolModelError`. The pool is anonymous by design: its members are
reached through the routing methods, which route and learn.

## What a direct call may carry

**A direct call carries the caller's own request parameters, translated only where
the provider's API has the same parameter under another name, and never dropped.** The
caller named the model, so its parameters are the provider's vocabulary and not
llmbroker's: nothing here validates or defaults one, and no
promise is made that a provider honors it — an unsupported parameter is the
caller's error and the provider's own message is the report of it
([`../decisions.md`](../decisions.md#request-parameters-are-a-mapping)). The
request keys the broker builds itself are the exception: passing one is refused,
never merged, because each silently breaks something the caller cannot see. This
is a property of naming the model; what a routed request may carry is
[`call-path.md`](call-path.md)'s.

**A model's own tool parameters ride every request to it that carries tools, and
only those, whichever path reaches it.** They are what a catalog line states its
model needs to accept tools, or what a fully stated config
states for itself, and they sit under the caller's parameters, which win key by
key. They are data about one model, never code keyed by a provider, so the rule
above still holds: nothing here decides what a provider takes
([`../decisions.md`](../decisions.md#a-catalog-line-carries-its-tool-parameters)).
A request without tools carries none of them and keeps the model's own defaults.

**A direct call may carry tools, and the tool loop drives it as it drives a routed
caller.** The loop repeats `chat` over whatever answers it
([`../mission.md`](../mission.md#what-it-is-not)), so a named model is reached through
it without a second loop. Every round is still a direct call: it routes over nothing,
fails over to nothing and journals nothing, and what the loop hands back names no model
— the caller named it. Tools ride a complete reply only; a direct stream carries none.

**A direct stream carries its own token counts, readable however it ended.** It
journals nothing, so the stream itself is the only place they can be found. They
hold what has been reported so far and are final once the answer ends; after an
error, a cancellation or an early close the last report stands. Closing never reads
on to obtain one: the caller closes to stop the provider writing, and draining the
answer would pay for the text it just refused. An answer refused as empty or
unparsable raises, and the error carries what that answer reported spending.

## What the catalog carries

**One line per distinct tier a provider genuinely has, and speed is one of the
axes a tier is distinct on.** A model level with its stronger sibling on quality
and several times quicker to the first token is its own tier, not a redundancy:
an alias is the only way an application can say "the fast one", so a tier the
catalog leaves out is one no host reaches without pinning a version by hand —
which is the failure the catalog exists to prevent
([`../decisions.md`](../decisions.md#speed-is-a-catalog-tier)). How that curation
is carried out is a runbook shipped beside the catalog, not a rule of the
library.

**A catalog line works for every request shape llmbroker offers, tools included,
or it is not listed.** A provider whose newest models take some request shape only
on its own API is called through that API
([`../decisions.md`](../decisions.md#a-provider-speaks-its-own-api)); a line that
fails a shape on every API llmbroker speaks is left out, not listed half-working.

**A line carries the parameters its model needs for tool calls, measured like its
id.** They are a fact about the version the alias points at, so they move with the
alias, and a line states them only from a request that proved them. A malformed
table, or one naming a request key llmbroker builds itself, makes the catalog
invalid. A declaration built from a provider for a model id the catalog does not
list carries none: the catalog vouches only for the lines it lists.

**The curated files are readable by a program, as data**
([`../decisions.md`](../decisions.md#the-curated-catalog-is-readable-without-a-broker)):
a provider's endpoint and key ref are what a declaration for a model the catalog
never listed is built from, and a survey is exactly where such a model must be
reachable. That read is not a registry, is not a second source of pool members —
what it returns is only ever passed back in as a declaration — and never goes to
the network: it takes the copy already on the machine, the wheel's under it, and
moving that copy on stays the sync's job
([`model-list.md`](model-list.md)).

## The alias contract

**A declared model carries two identifiers with disjoint roles.**

- *name* — the full identity, following the convention preset entries already
  use: the provider id, then the model id. It carries the version. For a model
  declared by alias the resolution forms it, because it must change when the
  followed version does.
- *alias* — the eternal handle: what the application passes, and the id of the
  catalog line the declaration follows. It never carries a version.

**Which argument was passed is the followed/pinned switch.** A curated alias is
catalog-managed and a re-resolution rewrites its provider fields. A fully stated
config is entirely the caller's and nothing moves it — a pin needs no syntax of
its own.

**A fully stated config may still carry an alias, and the alias is then a handle,
not a promise of currency.** A declaration built out of a curated catalog row keeps
that row's alias, so the application reaches it by the short name it already uses,
and it is a pin all the same: what follows the catalog is the alias *string* passed
to `direct=`, never a config. The switch stays at the declaration, which is where
the application states it and where a reader of its own configuration sees it — the
call site names a model, it does not decide how that model is kept current
([`../decisions.md`](../decisions.md#an-alias-on-a-pin-is-a-handle)). Uniqueness
holds across both forms, so one string still never means two things in one
installation.

**Declared models are overlaid, never stored**
([`../decisions.md`](../decisions.md#declared-models-are-not-stored)). They are
appended to what `direct()` looks up, and never to what the pool routes over.
Re-resolving instead of persisting is what keeps an alias pointing at the current
model with no sync involved.

**A declared model is re-resolved on the refresh clock, not on every read.**
`direct()` is a request path, so it reads a resolution already made; what moves
that resolution is the catalog underneath it being refreshed. A `direct()` call
ticks that clock and provisions nothing: a host that only calls models by name
makes no other call to carry it, and a pool it never routes over is not built for
it ([`../decisions.md`](../decisions.md#entering-a-broker-provisions-nothing)).
The resolution reads the copy already on the machine wherever there is one, so
provisioning does not wait on the network; where nothing is writable there is no
refresh to move it ([`model-list.md`](model-list.md)), and it stays on what the
first read reached. One refresh costs one resolution however many calls are in
flight when it lands.

**Where the process fetches nothing automatically, neither does this read**
([`model-list.md`](model-list.md)). It takes the copy on the machine, and
failing that the wheel's copy, and the alias stays frozen there until an explicit
sync moves it — the same floor the read already falls to when the network is
unreachable ([`../decisions.md`](../decisions.md#no-automatic-fetch-means-none-at-start-either)).
With neither copy present nothing follows an alias, and every alias declared is
left unresolved with the sync to run, by the rule below.

**The paid catalog carries its own refresh clock.** Every sync reads it on the
way past, and where no model list is synced — a registry a deploy job fills, and a
broker told to sync nothing — the same interval refreshes it on its own, because
otherwise a declared alias would have no clock at all and would sit on the
version the installed release shipped with. Where there is no clock at all, that
is exactly what happens and is what the operator asked for. The catalog is read
only when something actually follows an alias, so an installation with none pays
no second network read.

**A version move is reported once, where it happens.** A re-resolution that
lands a declared alias on a different model id, or on a different
`api_key_ref`, logs one line naming both — the only notice a deployment gets
that `direct("opus")` now answers from a different model. The first resolution
has nothing to compare against and reports none.

**A resolution that works is never lost.** A catalog that cannot be read leaves every
declared model on the resolution already in use, with a warning: a refresh that cannot
see upstream has nothing to say about where any alias points. One that was read and no
longer carries an alias someone declared keeps that one alias answering from the entry
it is already on — where to get its key included, since a catalog that no longer names
a provider says nothing about that either — also with a warning, while every other
declaration follows the catalog just read, so a handle that has never resolved is still
only ever one refresh away from resolving. The wheel's copy is excluded from a
re-resolution outright, since where nothing is writable it would otherwise be the only
fallback left and would move a working alias *backwards*.

**A declaration that has never resolved is that one handle's failure, and nothing
else's** ([`../decisions.md`](../decisions.md#a-declaration-error-stays-with-its-handle)).
An alias the catalog does not carry is carried as an unresolved handle: the call
naming it raises and names the aliases the catalog does carry, since a typo is the
expected failure and the fix is one word. Where the catalog itself could not be read
the first time, every alias declared is unresolved in the same way, and the call naming
one raises the read's own failure instead — there is no list to offer, and the fix is
not in the declaration. Nothing that does not name it fails for it: the pool is
provisioned and routes, the other declarations resolve, and an installation whose only
declaration is a typo is a configured one, so what it is told is the typo and not that
its registry is empty. The handle is reported once where it first fails to resolve, and
is visible in the pool snapshot without making a call. A later refresh whose catalog
carries the alias resolves it.

A declared model whose name or alias is already in the registry raises for the whole
installation, naming both sources — that is the one collision the registry's own
uniqueness rules cannot see, and it is a conflict between two statements the host
itself made, where dropping either one would be picking for it. A declared model
with no key behaves exactly as a keyless stored entry: it exists, and `direct()` on
it reports the missing key.

**A declared model's key is bootstrapped like a stored one.** A key the
environment holds is copied into a writable secrets backend when the declaration
resolves, the same way a sync does it for the list it writes. Without that,
declaring in code would be dead wherever secrets live in a backend rather than
the environment, while the identical stored entry worked — and nothing else
would ever carry that key across, since a declared model is never synced.

**Nothing is learned about a declared model.** A direct call routes over nothing,
journals nothing and is never rated, so a re-resolution has no accumulated verdict
to carry or to reset — what a version change moves is the identity alone.

## Uniqueness

**The two lookup keyspaces are disjoint, and naming one is a version
assertion.** A call names either an alias or a name, never one string that could
be both — so there is no cross-uniqueness rule to enforce, call sites document
themselves, and asking for a model *by name* fails loudly once a re-resolution
has moved the alias on, instead of silently running a newer model. A miss whose
string exists in the other keyspace says so, and one whose string names a pool
member says that instead.

**Aliases are unique across the whole catalog** and permanent: a published alias
never disappears and never renames — a generation change re-points it at the
successor model. A duplicate makes the catalog invalid and is refused.

**A name identifies exactly one entry.** Every store keys on it — a DB
registry's primary key, the live pool's slot map — so a list carrying a name
twice does not raise an ambiguity to resolve later, it loses an entry at the next
sync; that is decided in the one place a list is parsed, so a stored list and
an arriving curated one are held to one judgement. Among declared models the same
holds, and so does uniqueness of aliases: both are checked where the declaration
is overlaid, against each other and against the registry, since a declared model
colliding with a stored one is the one case neither side can see alone.
