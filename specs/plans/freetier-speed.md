# Free-tier speed and quality presets

Implement the approved [refresh procedure](../../src/llmbroker/presets/freetier-refresh-prompt.md)
and three routing views on one broker. Balanced is the default. Keep task-specific
ratings across views. [Review handover](#handover).

## The problem

A host racing several models can still get stuck with a slow fallback when
the faster entries are cooling. Lowering a weight leaves that route eligible.
Other tasks justify waiting longer for a higher-quality answer. A single
admission rule cannot express both preferences.

## Evidence

lexiflux's own call journal (`.llmbroker/store/calls`, 2026-09-24 … 2026-12-16), every
free-pool call it made:

- `groq-gpt-oss-120b`: 122 answered, 9 rate-limited; median 0.6 s, 90% under 1.0 s.
- `google-gemini-3.5-flash-lite`: 84 answered, 4 rate-limited, 5 errors or unavailable;
  median 0.7 s, 90% under 2.1 s.
- `openrouter-nemotron-3-ultra`: 0 answered; 11 lost the race, 2 errors, 1 rate-limited.
- `openrouter-particle-1`: 0 answered; 10 errors.
- `zai-glm-4.7-flash`: 0 answered; 12 lost the race, 8 rate-limited.

echo-words measured the whole answer per model (`spec/decision-llm-backend.md` there):
`gemini-3.5-flash-lite` median 1.6–1.7 s, `groq-gpt-oss-120b` 2.8–3.5 s,
`openrouter-nemotron-3-ultra` 36–57 s (worst 101 s), `openrouter-laguna-s-2.1` 43 s (one
sample), `zai-glm-4.7-flash` 34 s with 31 s before the first token and 1 answer in 8
attempts. It notes that the two slowest carry the highest weights after the primary, so the
first fallback is the slowest choice. lexiflux's installation still carries a stale
`openrouter-laguna-s-2.1` line in `store/disabled.yml` although the preset no longer lists it.

Host observations motivate the work. Only public measurements enter curation.

## Earlier trials

Three fresh Sol 6.2 sessions used the same five starting rows on four keys.
The original target was a median of 3 seconds and a 90th percentile of 10
seconds for about 100 output tokens on a 1,000-token prompt.

| Attempt | Change tested | Independent providers qualified | Review |
|---|---|---:|---|
| 1 | Require public speed evidence and reconcile keys before editing | 0 | Correctly stopped on missing stats. The search missed relevant whole-answer studies. |
| 2 | Add public studies, raw requests, sample filters and percentile checks | 0 | Found paired Groq and Gemini medians. The short timeout left the tail uncertain. |
| 3 | Test conservative bounds from component timings and broaden the replacement search | 0 | Available components mix workloads or count hidden tokens. No valid bound emerged. |

The public samples lacked the required combination of workload, configuration
and completion tails. Time to first text excludes decoding, throughputs can
count hidden tokens, and short study deadlines censor slow answers. All three
runs correctly left the live list alone. A fourth prompt revision could not
supply the missing data. The maintainer chose comparative public evidence
over a private probe or waiting for identical workloads.

## Selection comparison on 19 December 2026

The [reviewed panel](../reference/freetier-benchmarks.csv) contains nine
rankable routes. The [provider reference](../reference/freetier-providers.md#curated-providers)
records sources, exclusions and uncertainty. Means give each selected route
one vote. Rank 1 is best on either axis. Lite and Flash refer to Gemini,
20B and 120B to Groq GPT-OSS, Super and Ultra to NVIDIA via OpenRouter.

| Selection | Result | Providers | Mean quality rank | Mean speed rank |
|---|---|---:|---:|---:|
| Top three by quality | Flash 3.6, Ultra, Super | 2 | 2.22 | 6.00 |
| Top three by speed | Lite 3.1, 20B, Lite 3.5 | 2 | 6.00 | 2.00 |
| Top three by average rank | Lite 3.1, Lite 3.5, Super | 2 | 4.22 | 3.00 |
| Pareto frontier | Lite 3.1, Lite 3.5, Super, Ultra, Flash 3.6 | 2 | 3.27 | 4.40 |
| Top three by worst rank | Lite 3.5, Super, Lite 3.1 | 2 | 4.22 | 3.00 |
| Balanced core | Lite 3.5, Super, 120B | 3 | 4.44 | 4.00 |
| **Balanced with extras** | Lite 3.5, Super, 120B, Lite 3.1, 20B | 3 | 5.40 | 3.00 |
| Fast representatives | Lite 3.1, 20B | 2 | 6.83 | 1.50 |
| **Fast with extras** | Lite 3.1, 20B, Lite 3.5, 120B | 2 | 6.00 | 2.50 |
| Fast representatives forced to three providers | Lite 3.1, 20B, Super | 3 | 5.56 | 2.67 |
| Quality representatives | Flash 3.6, Ultra | 2 | 1.83 | 6.50 |
| **Quality with extras** | Flash 3.6, Ultra, Lite 3.5 | 2 | 2.67 | 5.33 |
| Quality allowing a second model on the same NVIDIA upstream | Flash 3.6, Ultra, Super, Lite 3.5 | 2 | 2.75 | 5.25 |
| Quality representatives forced to three providers | Flash 3.6, Ultra, 120B | 3 | 3.22 | 5.67 |

Super is the only further model in the better half for quality. Adding it to
that view would keep the same two providers and the same OpenRouter upstream.

The first pass stopped at the provider representatives because it had quota
tables without an explanation of counter scope. The [follow-up evidence](../reference/freetier-providers.md#curated-providers)
supports separate model allowances for Google and Groq. The counts above
come from this snapshot. Each refresh recomputes them from the reviewed panel.

## Approved work

1. Apply the [selection rules](../reference/freetier-providers.md#selecting-the-three-views)
   in the runbook. Keep public score inputs, uncertainties, exclusions and
   same-key replacement checks with the evidence.
2. Refresh both files together under the [generation contract](../reference/rules/model-list.md#preset-distribution).
   Keep the flat format in generation one and install view memberships in
   generation two. Remove obsolete rows and orphaned help per file. Preserve stored secrets.
3. Implement the [shared pool decision](../reference/decisions.md#presets-are-views-of-one-pool)
   in synchronous and asynchronous routing, including scoped callers, races,
   streams, retries, health, catalog discovery and CLI.
4. Exercise overlap, failover, refresh, unavailable keys and offline startup.
   Check paid collisions, generations, the built wheel, the printed runbook
   and the docs. Run `invoke pre`, both `invoke test` passes and `invoke downstream`.
   Record the routing contract and catalog distribution rules in the references.

## Handover

**19 December 2026.** Sections 1–4 implemented. The absolute latency
trials above preceded the approved comparison policy. A separate refresh
trial used three fresh Sol 6.2 sessions. Each started with the five rows at
`8589e46ff`, no generation-two file and the same previous benchmark panel.
The output of the third session is installed in the working tree.

### Fresh-session review

| Attempt | Reproduced | Problem found and action |
|---|---|---|
| 1 | Both generations, all memberships | The first draft failed the CLI order check and seven host tests on the released reader. Additional help URLs broke signup checks and new link labels changed provider names. Preserve verified labels and signup URLs. Put policy links in the evidence. |
| 2 | Same selections, original signup links and labels | The flat file passed all three hosts on v1.12.1. The CLI listed keys in ranking order. Preserve first appearances in model rows and run the CLI check early. |
| 3 | Same selections, original signup links, labels and default key order | The focused pytest launcher could not import the repository's scripts. The session verified the corrected `python -m pytest` command with a clean import path. |

Usage limits interrupted the first two sessions after they wrote the drafts.
The review used their saved files and captured test logs. The first session
had also corrected the key order and removed extra URLs, but its remaining
label changes still broke four focused Lexiflux tests on the old reader.
The third run used the revised instructions from the start, apart from the
test launcher correction verified during that session. No fourth run.

An independent calculation on the nine-route panel predicted the same
seven selected models and twelve memberships as the third session. All
three drafts matched the previous manual selection, including the six
flat rows. All preserved incumbents' weights. For new routes the largest
difference in starting weight was 0.05. The initial preference order within
each view remained the same. These are curation judgments. The rank
calculation determines membership only.

**Review outcome.** Catalog membership and released-reader compatibility
converged within three attempts. The remaining upgrade failures below
require a decision about host tests. Repeating the refresh would leave
the same test assumptions in place. Keep the verified selection and
adjust the affected fixtures when those hosts upgrade.

### Routing and catalog review

- The generation-two union has seven models and twelve memberships. The five balanced
  models include all four fast models. Fast keeps all four routes faster
  than the field median. Quality keeps Flash 3.6, Ultra and Lite 3.5.
  Ultra retains its identity, prior and history. Particle-1 disappeared. Z.AI
  lacks comparable direct timings, so generation two omits its row and help.
  A Z.AI-only host needs another key when upgrading.
- `python scripts/rank_freetier.py` calculates the memberships, compares
  representatives with all eligible additions, and checks provider coverage.
  The [refresh instructions](../../src/llmbroker/presets/freetier-refresh-prompt.md)
  include sourcing and verifying the [panel](../reference/freetier-benchmarks.csv).
  A test checks the shipped selections against the calculation.
- Bind `for_preset` or override `preset=` for one call. Failover stays inside
  that view. At the starting priors both balanced and fast choose Lite 3.5
  first. A two-model race in fast or quality can start two Google calls. This
  follows the existing acquisition order. Model breadth adds no provider.
- Implementation choices include view-specific snapshots, a balanced health
  alarm, scope-wide history, strict specialist eligibility, and one sync of
  the union. Upgrade all processes sharing a registry together before refresh.
  A populated registry needs the generation-two file on GitHub `main` or
  in its cache. A package release alone cannot refresh it.
- Generation one now serves six models on four keys. It adds Flash-Lite
  3.1 and GPT-OSS 20B, replaces Ultra with Super on NVIDIA, removes
  Particle-1 after [checking the roster and endpoints](../reference/freetier-providers.md#curated-providers),
  and retains GLM-4.7-Flash for installations with only a Z.AI key. This
  addresses both problems in the drafts. Copying balanced alone lost that
  key. Freezing the previous contents kept a withdrawn route. Tests check
  compatible fields, shared rows, key help and cache isolation.
- The views share one broker and journal. The refresh sessions made no
  inference calls, host edits, paid model changes, secret deletions, commits,
  version bumps or pushes.

### Verification

- `invoke catalog-refresh` reproduced the runbook. Both documentation builds
  passed. The built wheel matched all four source TOMLs byte for byte.
- `invoke pre` passed. `invoke test` passed 2,023 tests on the normal clock
  and 1,532 on the coarse clock with 491 Docker tests deselected, zero failures,
  errors or skips. An early failure exposed a stream retry test double with
  the old callback signature. It now checks the requested preset on retry.
- With v1.10.5, v1.11.1, v1.12.0 and v1.12.1, simulated GitHub responses
  updated each five-row registry to all six flat rows. Each original key
  routed on its own with a simulated provider. Both the original and refreshed
  flat registries upgraded to the seven-row catalog. Each reader requested its
  own URL, matched the draft
  models, weights and help, left the other cache untouched and reported no
  changes on the next sync. Generation two flagged the stored Z.AI key as unused.

| Only key supplied | v1.12.1 refreshed | Balanced | Fast | Quality |
|---|---:|---:|---:|---:|
| Google | 2 | 2 | 2 | 2 |
| Groq | 2 | 2 | 2 | 0 |
| OpenRouter | 1 | 1 | 0 | 1 |
| Z.AI | 1 | 0 | 0 | 0 |

- A simulated model-specific 429 left a second model on the same key
  available. The snapshot reported one provider, with no independent
  provider to fail over to.
- With the built wheel and one simulated endpoint in all three views, three
  concurrent calls produced three distinct journal rows. Each view returned
  all three via `stats()` immediately, with the same ratings. Snapshot metrics
  showed three after rebuild and after reopening the broker.

### Downstream review

`invoke downstream` per host against HEAD (8589e46ff) **failed** with four
unaccepted regressions. Two reflect the removal of Z.AI in generation two. Two
are host tests coupled to the number of entries per key. Type checks had zero
errors before and after on all hosts. Host checkouts and the acceptance list
remain unchanged.

| Host | Baseline | v1.12.1 with refreshed flat file | New broker with views | Upgrade classification |
|---|---:|---:|---:|---|
| dinary | 1,631 passed | 1,631 passed | 1,631 passed | No regression |
| echo-words | 1,441 passed | 1,441 passed | 1,439 passed, 2 failed | Two coupled tests |
| lexiflux | 1,664 passed | 1,664 passed | 1,662 passed, 2 failed | Two assertions affected by the intended removal |

Lexiflux skipped the same 57 tests in each run. The standard comparison
changes broker and data together. To isolate the catalog change, the middle
column used the same host runner in throwaway clones with the v1.12.1
source and only `freetier.toml` replaced. All three host type checks passed
with this combination. The separate sync checks above cover existing
installations. The released reader loads the flat file and the candidate
loads the file with memberships.

Neither host needs to change its runtime calls. The host adjustments concern
the catalog contents.

- echo-words `tests/test_tasks.py::test_documented_keys_follow_the_installed_free_preset`
  now passes because it reads `freetier.toml` by filename even with the
  new broker. It checks generation one. On upgrade, use `curated_pool`
  in a clean home to check the installed default. Align setup examples and
  key documentation with the new default at that time.
- echo-words `tests/test_llmbroker_contract.py::test_an_answer_the_caller_cannot_read_is_rated_down_and_the_same_call_answers_again`
  and `tests/test_llmbroker_contract.py::test_a_stream_overtaken_by_a_whole_answer_gives_the_page_that_answer_and_rates_it`
  both unpack two entries from a fixture that excludes any key serving
  multiple models. Only OpenRouter remains after that filter. Both fail
  before making a call. Select two balanced models in these tests and use
  `disable_llm` on the isolated test broker to exclude the others.
- lexiflux `tests/test_ai_keys.py::test_names_come_from_the_provider_label_or_the_hints_link`
  indexes the removed Z.AI row. Supply a test key with a link to exercise
  the fallback label independently of catalog turnover.
- lexiflux `tests/test_ai_keys.py::test_rows_say_whose_key_it_is_and_carry_only_the_last_4_characters`
  uses the missing Z.AI row as an unset credential. Use the fixture's unset
  Gemini key for that assertion.

The proposed edits passed 24 echo-words tests (all 23 broker contract tests
and the setup documentation test) and all 19 lexiflux key tests in throwaway
clones with the third session's catalog in the candidate wheel. Both patches passed `git apply --check`
against the working host checkouts. These were focused reruns. The unmodified
downstream gate remains red pending host adoption.
