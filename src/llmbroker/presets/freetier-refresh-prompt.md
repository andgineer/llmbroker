# Freetier preset refresh prompt

Standalone runbook. Hand this whole file to an LLM agent with repo access and
web access, or follow it by hand. It regenerates `src/llmbroker/presets/freetier.toml` —
llmbroker's curated free-tier LLM pool — from current public sources.

This file is generation 1, read by every installed release, which ignores keys it
does not know. An `[[llms]]` row carries only `name`, `base_url`, `model`,
`api_key_ref`, `parallel` and `weight` (`tests/test_preset_generations.py` enforces
it); a change an older release would misread needs a new generation's file, which is
a code change, not a refresh.

Background reading before you start (do not skip):

- [`../../../specs/reference/freetier-providers.md`](../../../specs/reference/freetier-providers.md) —
  the rate-limit dimensions, the `effort`/`value` taxonomies, the currently
  curated providers, and the sources list. This is the document you refresh.
- [`../../../specs/reference/rules/model-list.md`](../../../specs/reference/rules/model-list.md) —
  where a curated list comes from and the mirroring rule, which govern how a
  refreshed preset lands on a running deployment. You do not implement this behavior;
  you must not violate its invariants (see Guardrails below, and
  [`../../../specs/reference/invariants.md`](../../../specs/reference/invariants.md)).
The `effort`/`value` buckets are defined in `freetier-providers.md` alone —
llmbroker parses neither, so do not invent new ones.

## 1. Consult the sources

Start from the sources already listed in `freetier-providers.md` and refresh
each one:

- the OpenRouter models/rankings pages — free `:free` models, the
  account-wide shared quota, current quality ranking;
- each currently curated provider's own free-tier docs / rate-limit / status
  page (Groq, Google AI Studio / Gemini, OpenRouter);
- each candidate provider's docs (Cerebras, Mistral La Plateforme, and any
  new candidate you find worth evaluating);
- community trackers that watch free-tier behavior and reliability
  (`cheahjs/free-llm-api-resources` and the other repos listed in the
  Sources section).

Record what you actually read — every number you write down must trace back
to one of these.

## 2. Re-derive the three curated axes

For each candidate provider/model, using the taxonomies fixed in
`freetier-providers.md`:

- **the limit windows** (requests per minute and per day, and any token
  windows) — recorded in `freetier-providers.md` only, since the preset carries
  no limit field. Check whether the limit is per-model or per-account/provider
  (both shapes exist — see the "Rate-limit dimensions" section).
- **`effort`** — how hard the key is to obtain: `oauth < signup < verify <
  console < waitlist`.
- **`value`** — whether the provider exposes at least one genuinely useful
  model and how good it is: `high` / `good` / `niche`, judged from current
  benchmarks/rankings, not from the number of models offered.
- **`weight`** — mandatory on every `[[llms]]` row: the curated prior on the
  quality rating the entry is expected to earn, `0..1` on the same scale as a
  host rating. The router ranks on it until real ratings outweigh it, so a row
  left without one sinks to the bottom of every pool that adopts the refresh.
  Row order carries no priority; the weight is the only thing that does.

  | weight | meaning |
  |---|---|
  | 0.8–1.0 | frontier-class |
  | 0.6–0.8 | strong general-purpose |
  | 0.4–0.6 | usable, clearly behind the leaders |
  | < 0.4 | niche or weak |

  Informed by benchmarks, not equal to any of them — the number predicts how a
  host will rate an ordinary answer. Justify each one from the same sources as
  the axes above.

## 3. Apply the curation rules

- One genuinely useful model per provider — curate, do not pad.
- Drop a model that adds no availability: another entry drawing on the same
  quota *and* the same upstream buys nothing, since there is no quality-aware
  routing to exploit the difference.
- **An aggregator is the exception, and it must be checked, not assumed.** A
  provider that hosts nothing itself (OpenRouter) routes each model to an
  upstream, and a free model usually has exactly one upstream with no fallback
  behind it — so it inherits that upstream's outages whole. Two entries on two
  different upstreams are therefore worth two slots even though they share one
  account-wide quota: onboarding is ranked by effort, so a user may hold that
  key *alone* — precisely because one key reaches many upstreams — and a single
  entry leaves them with no failover at all. Two entries sharing an upstream
  remain worthless. Resolve the upstream per model from
  `https://openrouter.ai/api/v1/models/<author>/<slug>:free/endpoints` (the
  `provider_name` field); never infer it from the model's author, which is a
  different thing.
- Keep the pool multi-provider. A single-provider or paid-tier preset
  defeats the premise of pooling independent quota buckets.

## 4. Respect the catalog-identity invariants

- **A model bump is a new entry with a new name.** Never change the `model`
  field of an existing `[[llms]]` entry — encode the version in the entry
  name instead (e.g. `groq-llama-3.3-70b` → `groq-llama-4-70b`) so old and
  new versions coexist as distinct entries. A sync refuses an in-place `model`
  change; the deployment's learned evidence under the old name is about the
  old model.
- **When a strictly better sibling replaces an old model, remove the old
  entry.** They usually share one provider quota; leaving both in the preset
  means a still-endorsed old model keeps burning shared quota on worse
  answers. Nobody is stranded by it: the arrival carries the same
  `api_key_ref`, so whoever could call the old entry can call the new one.
- **Removing an entry removes it from every installation that follows this
  preset**, including installations holding a working key for it. A sync mirrors
  the preset and weighs nothing, so a removal is not a recommendation — it is a
  deletion downstream, and for an installation whose only key is that provider's
  it means no pool at all.
- **So remove an entry only when it can no longer be called**: the endpoint is
  withdrawn, or its free tier ended. Never because the model is weak, dated or
  redundant.
- **A model still callable but not worth routing to gets the lowest weight
  instead of a removal.** Weight orders the pool, so installations with better
  providers never reach it, and the one that has nothing else keeps working.
  Reaching for a removal where a low weight would do is the failure mode this
  rule exists against.
- Keep sibling models from one provider in the preset simultaneously only as
  a deliberate decision (genuinely different quota pools, or an aggregator's
  genuinely different upstreams), never as leftovers from a half-finished
  refresh. State which of the two it is in the diff summary.
- **A model either generation of the paid catalog (`paid-catalog.toml`, `paid-catalog.gen2.toml`) lists does not belong in this pool.**
  Pool entries here are named `<provider id>-<model id>`, and a model declared
  from the catalog resolves to a machine-formed name of exactly that shape, so a
  model held by both files collides and a provision refuses it. If the
  model belongs in the free pool, take it out of the catalog instead: the
  endpoint and the `api_key_ref` are the same either way, and the billing tier
  lives in the user's provider account, not in a config field.

## 5. Regenerate the outputs

- Rewrite `src/llmbroker/presets/freetier.toml`: one `[[llms]]` row per curated
  model (with `weight`), one `[keys.<API_KEY_REF>]` sub-table per provider (with
  `effort`, `value`, `help`).
- Update `specs/reference/freetier-providers.md`: the curated-providers
  table, the candidate-providers list, the per-provider notes, the sources
  list, and the refresh date.

## 6. Validate before proposing the change

- Load `src/llmbroker/presets/freetier.toml` through the file registry and
  confirm every row parses, and that every `[keys.*]` section carries an
  `effort`, a `value` and a `help`. The loader validates none of the three — it
  relays them — so this is a check to run, not one to delegate.
- Confirm every `[[llms]]` row carries a `weight` within `[0, 1]`. The parser
  refuses a malformed one, but it accepts a missing one as `0.0` — so this is a
  check to run, not one to rely on the loader for.
- Cross-check both paid catalog generations in `src/llmbroker/presets/`: no `[[llms]]` `name` may equal a
  `<provider id>-<model id>` pair from the catalog.
- `invoke pre` and `python -m pytest` are green.
- Present a diff summary — added / removed / changed models, and the
  sourced reason for each — for human review. Do not commit the change
  yourself; the human decides whether to merge.

## Guardrails

- **Facts only from sources.** Every limit figure and every `effort`/`value`
  value must trace to a cited source captured in `freetier-providers.md`. Never
  guess a number.
- **Curation, not accumulation.** Adding a model requires a value
  justification. The goal is a small, dependable pool.
- **Human-in-the-loop.** Output a reviewed diff, never an unattended commit.
- **Taxonomies are curation convention, not a parsed vocabulary.** llmbroker
  relays whatever a `[keys.REF]` section holds without validating it, so a new
  bucket breaks nothing in code and everything in comparability. Changing the
  `effort`/`value` shapes is a separate change to `freetier-providers.md` — not
  something to do inside a routine refresh.
- **Entry identity is immutable.** Never repoint an existing entry name at a
  different `model`.
