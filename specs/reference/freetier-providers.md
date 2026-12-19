# Free-tier LLM provider landscape

The curated knowledge llmbroker ships about the free LLM endpoints it pools. The
free-tier TOMLs in `src/llmbroker/presets/` are the source of truth for the values
that drive routing; this document records the surrounding knowledge — what the
limit dimensions mean, how the `effort` and `value` axes are defined, and where
to re-check the numbers when they drift.

Free-tier numbers change often. Treat the figures here as catalog-build-time
snapshots, not contracts. They are curated manually from public sources, not
from telemetry or crowdsourcing — the install base is too small for
crowdsourced numbers to be representative, and there is no live-stats
pipeline — so refreshing this document is a periodic, human-reviewed
maintenance action, done by following
[`../../src/llmbroker/presets/freetier-refresh-prompt.md`](../../src/llmbroker/presets/freetier-refresh-prompt.md)
(`invoke catalog-refresh` prints it).

---

## Rate-limit dimensions

Providers can limit requests per minute (RPM) and per day (RPD), tokens per
minute (TPM) and per day (TPD), or concurrent requests. These limits can differ
by model, organization, account and project. Creating another key in the same
account may buy no more capacity. An aggregator can have separate upstreams
behind one shared account allowance. Check both constraints.

These figures inform curation and onboarding. Runtime backoff follows the
[provider response](rules/selection.md#cooldown-trust-the-provider).

---

## Effort axis

How hard the key is to obtain, ordered easiest-first. The ordering doubles as the
onboarding sort key.

| Bucket | Meaning |
|---|---|
| `oauth` | Sign in with an account the user almost certainly already has (Google), then create a key. No new account, no card, no phone. |
| `signup` | Create a new dedicated account (email or OAuth). No card, no phone. |
| `verify` | New account that additionally requires phone/card verification and/or opting into data-training. |
| `console` | Key/billing/free-tier buried in a complex cloud console (AWS Bedrock, Google Cloud / Vertex AI). |
| `waitlist` | Access gated behind approval or a waitlist. |

The current catalog uses only `oauth` and `signup`; the rest are defined so
future entries sort correctly.

---

## Value axis

How good the best model the key unlocks is — the payoff for the effort. Onboarding
guidance for the human only; **not** a routing signal (quantity is irrelevant — a
provider may expose ten models yet only one is genuinely usable).

| Level | Meaning |
|---|---|
| `high` | Frontier-class general model. |
| `good` | Capable general-purpose model. |
| `niche` | Useful only for specific tasks. |

---

## Weight axis

Unlike `effort` and `value`, which are onboarding guidance for a human, `weight`
is read by the router: it is the curated prior on the quality rating an entry is
expected to earn, on the same `0..1` scale as a host rating, and it sets where the
entry starts in the pool until an installation's own ratings replace it entirely
(see "Order of acquisition" in [`rules/selection.md`](rules/selection.md)). Every `[[llms]]` row carries
one — an entry without a weight starts at the bottom of the pool, which is a
silent curation failure.

| weight | meaning |
|---|---|
| 0.8–1.0 | frontier-class |
| 0.6–0.8 | strong general-purpose |
| 0.4–0.6 | usable, clearly behind the leaders |
| < 0.4 | niche or weak |

Weight predicts an ordinary host rating. Public benchmarks inform that estimate.
Speed affects which views a model joins. A paid catalog entry needs no weight.

## Selecting the three views

Compare fixed, generally available, free text routes with compatible APIs.
Require repeated public timings on the actual free route and a common panel of
quality tasks. Record failures separately. If valid replies do not outnumber
invalid and failed attempts, seek corroboration before ranking that route.
Unknown performance stays unknown. A missing dashboard reading says nothing
about whether a provider withdrew a model.

1. Rank each quality task from highest to lowest, giving ties their average
   position. Average those ranks to get **Q**. Count a task once even when
   several sites publish the same measurement.
2. Compare median whole-answer times within each study. Across studies divide
   by the median for the same reference route on that workload. Rank the ratios
   from lowest to highest, using midranks for ties, to get **S**. Cross-study
   order is an estimate. Report disagreements and sensitivity to the assumptions.
3. **Balanced** sorts ascending by the worse of Q and S, then their sum, then S,
   then stable route ID. Take the first representative of each independent
   provider until three are covered or the field runs out. Walk the remainder
   in that order. Include every useful addition with S below the field median,
   without a count cap.
4. **Fast** keeps S strictly below its median and sorts by S, Q, ID.
   **Quality** keeps Q strictly below its median and sorts by Q, S, ID.
   Keep each provider's leading eligible route and every useful addition.
   Never fill a specialist place with a candidate outside that half.
5. A useful addition brings separate model quota or a distinct verified
   aggregator upstream within the view. Look for an explicit description
   of the counters in provider documentation, support answers, or a published
   change notice corroborated by the current limits and independent reporting.
   Matching figures alone do not establish whether quotas are shared. Recheck
   aliases, family limits and exceptions. Count one provider per key even if
   several models qualify. Evaluate views independently, allowing overlap.

These rankings decide membership at refresh time. [Runtime selection](rules/selection.md#order-of-acquisition)
uses the ordinary quality prior, operation history and availability within a view.
A caller with a deadline still sets its own budget.

### Reproducing a refresh

Run `python scripts/rank_freetier.py` from the repository root. Pass a draft
CSV path to preview new results without changing the reviewed [panel](freetier-benchmarks.csv).
Only include candidates with comparable measurements. Keep rejected candidates
and their reasons alongside the evidence below.

- Use the stable route name and the provider's key reference. Each provider
  counts once in the core and in the provider coverage check.
- Within a provider, use one `capacity` label for models sharing an allowance.
  Use separate labels only with the evidence above. For an aggregator use the
  verified upstream. For uncertain sharing, group affected routes together.
  Never use two labels for aliases of the same model.
- Enter the whole-answer median and the reference route's median in seconds,
  measured in the same study. Use the same reference route across studies.
  Every following column is a common quality task, higher is better. Keep the
  units consistent within each column. To test sensitivity, omit one task
  column in a draft copy.
- The tool reports exact ranks, each view's membership, and the effect of
  admitting extras. It checks the provider floor. The catalog test compares
  the reviewed result with the memberships shipped. Review availability,
  quota evidence, weights and signup help separately.

## Curated providers

### Snapshot of 19 December 2026 (UTC)

Seven of the nine comparable routes earned at least one membership. The flat
file includes all five balanced routes and one Z.AI fallback for users who only
have that key. The generation-two file is new and installs the seven-route union.

| View | Provider representatives, in selection order | Additional independent quota | Providers | Mean Q/S, representatives | Mean Q/S, full view |
|---|---|---|---:|---|---|
| Balanced | Gemini 3.5 Flash-Lite, Super VL, GPT-OSS 120B | Gemini 3.1 Flash-Lite, GPT-OSS 20B | 3 | 40/9, 4 | 27/5, 3 |
| Fast | Gemini 3.1 Flash-Lite, GPT-OSS 20B | Gemini 3.5 Flash-Lite, GPT-OSS 120B | 2 | 41/6, 3/2 | 6, 5/2 |
| Quality | Gemini 3.6 Flash, Nemotron Ultra | Gemini 3.5 Flash-Lite | 2 | 11/6, 13/2 | 8/3, 16/3 |

### Ranked evidence

Task scores are percentages. Q and S are exact. The speed median is 5 and the
quality median is 16/3. The ratio is the exact quotient of the published
medians in the checked-in CSV. The table is in balanced shortlist order,
before reserving provider places.

| Route | GPQA Diamond | HLE | AA-LCR | Q | S | Membership |
|---|---:|---:|---:|---:|---:|---|
| [Gemini 3.5 Flash-Lite](https://openrouter.ai/google/gemini-3.5-flash-lite) | 83.8 | 18.8 | 76.0 | 13/3 | 3 | Balanced core, fast, quality |
| [Nemotron 3.5 Super VL](https://openrouter.ai/nvidia/nemotron-3.5-super-vl) | 89.52 | 30.7 | 69.0 | 3 | 5 | Balanced core |
| [Gemini 3.1 Flash-Lite](https://armes.ai/docs/models/google/gemini-3-1-flash-lite) | 81.1 | 17.2 | 74.3 | 16/3 | 1 | Balanced, fast |
| [Nemotron 3 Ultra](https://openrouter.ai/nvidia/nemotron-3-ultra-550b-a55b:free) | 86.7 | 28.4 | 79.3 | 8/3 | 6 | Quality |
| [GPT-OSS 120B](https://openrouter.ai/openai/gpt-oss-120b) | 78.2 | 19.6 | 52.0 | 6 | 4 | Balanced core, fast |
| [Gemini 3.6 Flash](https://openrouter.ai/google/gemini-3.6-flash) | 92.8 | 40.8 | 80.0 | 1 | 7 | Quality |
| [Gemma 4 26B, Google direct](https://openrouter.ai/google/gemma-4-26b-a4b-it?view=api) | 79.2 | 19.3 | 65.7 | 17/3 | 8 | Below both specialist cuts, too slow for balanced extras |
| [GPT-OSS 20B](https://openrouter.ai/openai/gpt-oss-20b) | 68.8 | 11.0 | 34.7 | 25/3 | 2 | Balanced, fast |
| [Nemotron Nano Omni](https://openrouter.ai/nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free) | 46.9 | 4.8 | 39.7 | 26/3 | 9 | Below both specialist cuts, too slow for balanced extras |

Balanced reserves the three provider representatives first, allowing both
fast siblings to add capacity. Fast consists of 3.1 Flash-Lite, GPT-OSS 20B,
3.5 Flash-Lite and GPT-OSS 120B in speed order. Super is at the median. Quality
starts with 3.6 Flash, then Ultra, Super and 3.5 Flash-Lite in rank order.
Ultra takes the one NVIDIA place, leaving 3.5 Flash-Lite as the second Google
allowance. Groq's best Q is 6, outside the quality half.

Quality is primarily [Artificial Analysis](https://artificialanalysis.ai/leaderboards/models)
via the linked model pages, counted once across republications. Exceptions
are [NVIDIA's Super VL BF16 GPQA result](https://huggingface.co/nvidia/NVIDIA-Nemotron-3.5-Super-VL-120B-A12B-BF16/blob/main/README.md)
and [Vals GPQA for Gemini 3.1 Flash-Lite](https://themodelindex.org/compare/gemini-3-1-flash-lite-vs-gemini-3-5-flash-lite/).
The latter uses historical AA HLE and AA-LCR scores, also
[published for the preview](https://graysoft.dev/benchmarks/google-gemini-3-1-flash-lite-preview.html).
These are model-level proxies. GPT-OSS and 3.6 Flash scores use high reasoning
effort, and the Gemma and Ultra scores use reasoning. Public endpoints may
have different settings, and benchmark sample counts vary by task and source.

**Completion timing.** [FreeLLM Radar](https://freellmradar.com/leaderboard.json)
at 09:07 UTC supplied the 7.6045 s direct 3.5 Flash-Lite reference. Matched
medians were 3.2645 s for 3.1 Flash-Lite, 21.516 s for Super, 32.222 s for
Ultra, 37.926 s for 3.6 Flash, 42.255 s for Google Gemma 26B and 45.1115 s
for Nano Omni. The published valid fractions were 100%, 87.5%, 87.5%, 66.7%,
60% and 75%, respectively. The reference had 100%. Radar documents a
[rolling window of up to eight runs](https://freellmradar.com/about) with
a 60 s timeout and output validation. Fractions of 87.5% and 75% are consistent
with 7/8 and 6/8. The feed does not expose exact attempt counts for these rows.
The 66.7% and 60% samples are smaller than eight if the documented window applies.
Flash 3.6 and Gemma last failed by timeout. Median time is conditional on an
answer and cannot establish a deadline.

Groq was absent from Radar. The
[public Drift Monitor baseline](https://github.com/manojamaravadhi/llm-drift-monitor/blob/main/data/results.db)
on November 3 gives GPT-OSS 20B and direct Gemini 3.5 Flash-Lite whole-answer
medians of 0.6758162915939465 and 1.2495667500188574 s, respectively, across
144 uncached, error-free responses per route (48 prompts repeated three
times). [Pandey et al., Table I](https://ijrpr.com/uploads/V7ISSUE12/IJRPR74066.pdf#page=4)
give 1.549 and 1.387 s for GPT-OSS 120B and the same Gemini reference on
short interview feedback, with 10/10 and 8/10 successful replies and 8 s
censoring (November 15–16). Their shorter introduction task reverses the
relative order (0.6525/1.2145 s, both 10/10). Provider evidence from
[Groq](https://console.groq.com/docs/models) and a
[separate December evaluation](https://tiffena.me/blog/ai-infrastructure/evaluating-first-principles-ai-agent-pydantic-evals-logfire/)
support fast generation. The latter reports averages across 59 Groq and 66
Google calls, potentially including paid traffic and different reasoning settings.

[Teamday](https://www.teamday.ai/blog/free-openrouter-models-benchmark-2026)
observed 20/20 valid replies each for Super and Ultra, with workload-normalized
output rates of 106 and 29 tokens/s (October 28–November 6), supporting
Super's speed advantage. OpenRouter's live endpoint response exposed uptime
but carried null latency and output-rate fields for both. The model pages
reported 24-hour successful inference availability of 83.20% for
[Super](https://openrouter.ai/nvidia/nemotron-3.5-super-vl:free) and 97.40%
for [Ultra](https://openrouter.ai/nvidia/nemotron-3-ultra-550b-a55b:free).
Whole-answer medians favor Super on the observed workload and Ultra has
higher availability in that OpenRouter window.

The fast-half boundary depends on two Groq ratios from different workloads.
Of 72 placements for the Groq siblings holding the other routes in order,
28 preserve balanced, 12 preserve fast and 72 preserve quality. Both E1
variants leave both Groq routes in the fastest four, and all 12 such
placements preserve every membership. The placement counts carry no
probability estimate. Dropping either GPQA or HLE preserves all memberships.
Dropping AA-LCR changes the NVIDIA quality choice from Ultra to Super.
Ultra keeps the place on the full panel and had higher recent availability.

### Quotas, eligibility and key effects

- Google applies [limits per project](https://aistudio.google.com/docs/rate-limits)
  and distinguishes model quotas from shared tools such as Gemini Search
  grounding. The [support thread on sharing](https://discuss.ai.google.dev/t/does-gemini-api-free-tier-have-a-shared-quota-across-models/184308)
  and [report of a model continuing past a sibling limit](https://discuss.ai.google.dev/t/429-resource-exhausted-error-when-using-gemini-3-5-3-7-api-despite-available-credits/179243)
  support separate text allowances with moderate confidence. The stable 3.1
  Flash-Lite still has free service and a published May 7, 2027 shutdown date.
  Google may use free-tier data to improve products, subject to regional terms.
  [Pricing](https://aistudio.google.com/docs/pricing),
  [OpenAI-compatible API](https://aistudio.google.com/docs/openai),
  [retirements](https://aistudio.google.com/docs/deprecations),
  [terms](https://aistudio.google.com/docs/terms).
- Groq lists GPT-OSS 120B and 20B as production text models on its
  [OpenAI-compatible API](https://console.groq.com/docs/openai). Both have
  10 RPM, 100 RPD, 8K TPM and 200K TPD in the December 19 free table. The
  organization owns the limits. The [December 14 change account](https://note.com/zeroyen_ai_lab/n/nf81f8fd74194?hl=en)
  quotes per-model limits and [independent reporting](https://www.activepieces.com/blog/groq-rate-limits-current-numbers-and-how-to-fix-429)
  corroborates separate counters. Use moderate confidence because the change
  notice is secondhand and organizations can differ. If the counters are
  shared, balanced loses 20B and fast loses 120B but both retain their
  providers. Groq can retain some inference data for operational or abuse
  review. [Production models](https://console.groq.com/docs/models),
  [limits](https://console.groq.com/docs/rate-limits),
  [data controls](https://console.groq.com/docs/your-data).
- OpenRouter's [free-route allowance](https://openrouter.ai/docs/api/reference/limits)
  is shared across one account, with a documented 20 RPM and 50 RPD without
  purchases, or a higher daily limit of 1,000 for eligible accounts. Public
  endpoint lists identified NVIDIA for
  [Super](https://openrouter.ai/api/v1/models/nvidia/nemotron-3.5-super-vl:free/endpoints),
  [Ultra](https://openrouter.ai/api/v1/models/nvidia/nemotron-3-ultra-550b-a55b:free/endpoints)
  and Nano Omni on December 19. Their endpoint uptime snapshots were 96.7%,
  100% and 0%. Radar and Teamday show successful Nano runs at other times.
  Super replaces Ultra for balanced and the flat pool. Ultra stays in quality.
  Particle-1 left both the [roster](https://openrouter.ai/api/v1/models)
  and the [endpoint list](https://openrouter.ai/api/v1/models/particle-ai/particle-1:free/endpoints).
  An OpenRouter-only installation now has one NVIDIA route in balanced or
  quality and zero in fast. Provider data collection can apply to free routes.
  [Privacy settings](https://openrouter.ai/docs/guides/privacy/data-collection).
- Z.AI still documents free GLM-4.7-Flash, 4.5-Flash and 4.6V-Flash and
  [OpenAI-compatible chat](https://docs.z.ai/api-reference/introduction).
  The [account limits console](https://z.ai/manage-apikey/rate-limits) is
  sign-in gated. No public evidence established separate model counters or a
  comparable direct latency panel for these IDs. GLM-4.7-Flash retains its 0.1
  fallback in the flat file. A Z.AI-only installation has no routed models
  after upgrading to the generation-two reader and syncing, so it needs a
  ranked provider key to keep routing. [Pricing](https://docs.z.ai/guides/overview/pricing),
  [December 5 API data terms](https://docs.z.ai/legal-agreement/privacy-policy).

All existing priors are preserved. The new priors are 0.83 for Gemini 3.6
Flash (first across the panel), 0.72 for Super VL (close to Ultra across
tasks), 0.65 for Gemini 3.1 Flash-Lite (below 3.5 Flash-Lite's 0.75), and
0.44 for GPT-OSS 20B (below 120B's 0.55). Runtime starts with 3.5 Flash-Lite
in balanced and fast and 3.6 Flash in quality. Fresh races taking the top
two available priors can take both lanes from Google in fast and quality.
Balanced and flat start with a Google and an OpenRouter row when both are
available. A Google-only key routes in every view. Groq alone routes in
balanced and fast, while OpenRouter alone routes in balanced and quality.

### Other candidates

The [OpenRouter roster](https://openrouter.ai/api/v1/models) returned 14 free
IDs. The endpoint list for every ID was checked, including the aliases.
The public Radar snapshot used for rankings also exposed Google and NVIDIA
direct routes. Routes outside the ranked panel follow.

| Routes | December 19 evidence and reason |
|---|---|
| OpenRouter INTELLECT-4 | PrimeIntellect MXFP8. Radar reported 14.593 s and 100% valid, with an undisclosed sample size on a new route. [Prime's release](https://www.primeintellect.ai/blog/intellect-4) and [report](https://www.primeintellect.ai/papers/intellect-4.pdf#page=24) use its own agent harness and a different HLE-Diamond task. No comparable common-task panel was found, so there is no Q. |
| OpenRouter Flint v1.1 and GLM 5.3 | Recursive and Decart upstreams, respectively. Radar valid rate 0% with latest failures timeout and quota. |
| OpenRouter Gemma 4 26B and 31B | Google AI Studio upstream. Radar 0% for each, last failures quota. Teamday 0/20 each. The ranked Gemma row uses Google's separate direct route. |
| OpenRouter LFM-3 1.7B and Nemotron Lightning | Liquid and NVIDIA upstreams. Radar 20% and 37.5% valid. LFM most recently returned an empty answer, and Lightning failed all seven Teamday JSON checks. |
| OpenRouter ScaleDown ToolCall and ToolCall Fast | ScaleDown upstream. Tool specialists. Both had 0% valid and a recent HTTP 4xx. |
| OpenRouter aliases Flint Latest and GLM Latest | Moving IDs, with empty fixed-ID endpoint lists. GLM Latest's Radar results do not establish direct Z.AI performance. |
| Google 3.5 Flash, 2.5 Flash, and moving Flash aliases | Provider redirects 3.5 Flash to 3.6 Flash and 2.5 Flash to 3.5 Flash-Lite. Moving aliases add no fixed model identity or verified separate allowance. |
| Google 3 Flash Preview and 3.1 Flash-Lite Preview | Preview only. The 3.1 preview is listed as retired despite a recent Radar response under that ID. |
| Google 3.7 Flash, 3.8 Flash, Hydrogen, Helium and Gemma 4 31B | Radar valid rates were 25%, 40%, 16.7%, 50% and 20%, respectively. The alias `gemini-helium` had 0% valid. Gemini 3.8 also conflicts with a paid catalog name. |
| Google 2.5 Flash-Lite | Access requires prior Gemini 2.5 usage, per the deprecation notice. No comparable direct timing series found. |
| Z.AI GLM-4.7-Flash, 4.5-Flash and 4.6V-Flash | No comparable direct free timing series. GLM-4.7-Flash remains the flat exception. |

The following dated measurements are historical context only.

---

## What one real workload met (measured 2026-08-17)

The figures above are curated from public sources. This section is the other
kind of knowledge: what a single application actually met when it drove the
pool hard, on one key per provider, in one afternoon. It is one workload on one
day, not a contract and not telemetry — but it is the only place here where the
numbers come from calls rather than from documentation, and it is what makes
the pool's *practical* ceiling visible, which no published RPM does.

The workload: a vocabulary tool sending one prompt of ~1.2K tokens and reading
back ~800, streamed.

**A burst exhausts the best model in about a minute.** Four requests in flight,
120 requests over seven minutes. The highest-weighted model answered the first
14, then cooled; over the whole run it took 83, and the rest spilled down the
list — 30, 3 and 1 to the three siblings. Three requests found nothing free
within a 45-second budget and failed. Every one of the 16 cooldowns used the
flat base: **not one provider sent a `Retry-After`**, so the published RPM
figures are the only warning a host gets, and the router is guessing the wait
every time.

**Paced, the same pool never cools at all.** One request at a time, five seconds
apart, 20 requests: zero cooldowns, zero failover, the highest-weighted model
answered all 20. The gap between this and the burst above is the whole story of
what the free tier is for.

**Sustained through one key, the practical rate is ~15 requests a minute.** Two
in flight with four seconds of pacing, 120 requests, no failures — but only
because the caller retried on 429 with backoff. That is the ceiling of a single
free key for a single model, and it is a *per-minute* ceiling: no daily cap was
reached in any run.

**The pool's latency spread is about thirtyfold, and weight does not encode
it.** Median whole answer, per model that actually answered: 1.6–1.7 s for the
highest-weighted one, 2.8–3.5 s for the fastest sibling, 36–57 s (worst
observed 101 s) and 43 s for the two that carry the *second and third* highest
weights. So a host whose first choice cools does not degrade gently — its
answers get an order of magnitude slower, while the fastest alternative sorts
last. Anyone pooling for an interactive workload should read the weights as
what they are, a quality prior, and expect no help with latency.

**The slow models spend that time before the first token, not between tokens.**
For the slowest entry the median wait to the first token was 23 s paced and 42 s
under burst, and the worst single answer spent 88 of its 101 seconds there; once
text starts it arrives steadily, about 0.05 s per token, and no streaming phase
in any run exceeded 32 s. The fast entries open in well under a second. So a
first-token budget separates this pool almost as well as a whole-answer budget
would, while a bound on the *gap between* tokens separates nothing: no gap
observed anywhere in the run came close to a second.

**An empty completion is not hypothetical.** One model returned a well-shaped
answer carrying no text at all on 3 of 14 requests for one language, in under a
second each. Hosts that treat "no error" as "usable answer" will ship those
straight through.

**The Z.AI entry works through the pool — and is still unusable for an
interactive caller.** Driven with that key alone, so routing had exactly one
candidate, it answered 1 request in 8: a complete, well-formed answer naming
itself on the handle, so nothing about the endpoint's shape troubles the router.
The 429s were classified as rate limits, the cooldown grew 60 → 120 → 240 → 480
seconds exactly as documented, and the pool reported itself degraded and
under-provisioned throughout. What makes it unusable is the other number: when it
did answer, **the first token arrived after 31 seconds**. `glm-4.7-flash` is a
reasoning model, and it thinks for half a minute before it says anything. So even
a perfectly available Z.AI would miss a first-content budget of a few seconds by
sixfold. What carries the entry at the floor weight is the availability, not the
latency: one answer in eight makes it the last candidate wherever another key
exists, and it stays in the list because where no other key exists it is the pool.

**Z.AI's free tier is oversubscribed enough to be unreliable.** Its 429 carries
code 1305, "the service may be temporarily overloaded", and no `Retry-After`;
availability swung from 2 answers in 6 attempts to 26 consecutive refusals
within the same hour, for short prompts and real ones alike. Two traps worth
knowing: the free flash model does **not** appear in that key's `/models`
listing, so the listing is not a reachability check; and the paid models on the
same key answer `1113 Insufficient balance`, which reads like an account
problem and is not one.

---

## Schema-constrained output, measured (2026-09-05)

Every curated entry was asked the same question twice over: once with
`response_format` in the strict `json_schema` shape carrying a two-field schema,
once with the weaker `json_object` shape. Four answers per model per shape, one
key per provider, retried past a busy endpoint so a 429 never counts as an
opinion about the parameter.

| model | shape | conforms | wrong shape | not JSON | refused | unavailable |
|---|---|---|---|---|---|---|
| groq-gpt-oss-120b | json_schema | 4 | 0 | 0 | 0 | 0 |
| groq-gpt-oss-120b | json_object | 0 | 4 | 0 | 0 | 0 |
| openrouter-nemotron-3-ultra | json_schema | 4 | 0 | 0 | 0 | 0 |
| openrouter-nemotron-3-ultra | json_object | 0 | 4 | 0 | 0 | 0 |
| openrouter-laguna-s-2.1 | json_schema | 0 | 1 | 3 | 0 | 0 |
| openrouter-laguna-s-2.1 | json_object | 0 | 0 | 4 | 0 | 0 |
| google-gemini-3.5-flash-lite | json_schema | 4 | 0 | 0 | 0 | 0 |
| google-gemini-3.5-flash-lite | json_object | 0 | 4 | 0 | 0 | 0 |
| zai-glm-4.7-flash | json_schema | 0 | 0 | 3 | 0 | 1 |
| zai-glm-4.7-flash | json_object | 0 | 2 | 0 | 0 | 2 |

**Nothing refuses the parameter.** Not one of the 40 calls came back as a client
error naming `response_format`. Every endpoint takes it, answers HTTP 200, and
looks from the outside exactly like an endpoint that honored it.

**Three of the five honor the strict shape, and they are the three a pool would
route to first.** Groq, the Nvidia-backed OpenRouter entry and Gemini returned the
schema's own field names, the right types, and no decoration, on every attempt.

**Two accept it and ignore it completely.** The Poolside OpenRouter entry and the
Z.AI entry answer with field names of their own invention, usually wrapped in a
markdown code fence, whether the strict shape was asked for or the weaker one. The
fence is the tell that no server-side constraint was applied at all.

The Poolside entry is no longer in the list. The second OpenRouter entry,
Particle-1, returned the strict schema's own fields on every call made while
curating it (2026-12-07), so the one curated entry that ignores the schema is
Z.AI's.

**The weaker shape constrains nothing worth having.** Every model that answered
under `json_object` produced JSON, and every one of them chose its own field
names, so it says only "this is JSON" — which the prompt could have asked for.

**What follows for routing.** A model that ignores a schema is indistinguishable
from one that honors it without validating the answer against the caller's own
schema, and only the caller holds its meaning. So there is no error for a router
to learn from here, and a schema-constrained request routed over this pool lands
on a model that ignores it one time in five. The signal that does exist is the
host's: it validates, and a failed validation is exactly the quality rating the
pool already learns from, per (model, operation).

---

## Curation rules for adding and removing entries

Apply these rules to [each supported generation](rules/model-list.md#preset-distribution).

- **Flat pool.** Include every compatible balanced route. Exclude specialist-only
  additions. If a previously supported key would lose its last route, seek
  a compatible replacement or retain one callable free fallback at low
  weight with its key help. Recheck that fallback every time. Remove it
  when a ranked replacement serves the key or free service ends. A lack
  of benchmark evidence alone cannot establish withdrawal.
- **Ranked views.** Re-evaluate incumbents and replacements together. A withdrawn, unsupported,
  unreliable, insufficiently evidenced or outranked route can leave a view.
  Record the reason. Seek a qualified replacement using the same key.
- Use [one identity per model](invariants.md) across all views. Changing a
  model requires a new name. Reject collisions with either paid catalog.
- Remove a ranked row when it leaves its last view. Remove onboarding help
  in each file when its last row on a key leaves. A single-key installation can lose routing
  after sync. Preserve its stored secret and disclose the impact.
- Require at least two independent providers in **each** view.
  If the proposed list falls short, hold the refresh and report the gap.

## Candidate providers (not yet in the catalog)

[Cerebras](https://inference-docs.cerebras.ai/support/rate-limits) offers expiring
trial credit. [Mistral](https://docs.mistral.ai/admin/billing-usage/usage-limits/)
excludes inference from its new-user free plan. [NVIDIA](https://docs.api.nvidia.com/nim/docs/product)
offers development access. [Cloudflare](https://developers.cloudflare.com/workers-ai/configuration/open-ai-compatibility/)
requires an account-specific URL. [SambaNova](https://docs.sambanova.ai/docs/en/models/rate-limits)
offers GPT-OSS 120B and Gemma 4 31B with free limits but categorizes both as
evaluation-only previews. [Cohere](https://docs.cohere.com/docs/rate-limits)
restricts free trial keys to evaluation. Recheck these constraints on each refresh.

## Sources

Verify terms and quotas with the providers. Start with [Groq models](https://console.groq.com/docs/models)
and [limits](https://console.groq.com/docs/rate-limits), [OpenRouter free IDs](https://openrouter.ai/api/v1/models)
and [limits](https://openrouter.ai/docs/api/reference/limits), [Google pricing](https://aistudio.google.com/docs/pricing),
[retirements](https://aistudio.google.com/docs/deprecations) and [project limits](https://aistudio.google.com/docs/rate-limits),
and [Z.AI pricing](https://docs.z.ai/guides/overview/pricing) and [API](https://docs.z.ai/api-reference/introduction).
For each OpenRouter ID check its free endpoint list and upstream.

Use [community lists](https://github.com/mnfst/awesome-free-llm-apis) to discover
candidates and the [ranked evidence](#ranked-evidence) to locate independent
measurements. Check dates and identities before reusing a result.
