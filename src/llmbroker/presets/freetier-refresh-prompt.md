# Freetier preset refresh prompt

Refresh **all supported free-tier generations together**. Work at the repository root
with public web access. Read [invariants](../../../specs/reference/invariants.md),
[provider evidence and selection rules](../../../specs/reference/freetier-providers.md#selecting-the-three-views)
and the [mirror rule](../../../specs/reference/rules/model-list.md#the-mirror-a-sync-brings-its-own-entries-into-line).
Run `. ./activate.sh` before each shell session that uses Invoke or pytest.
Never use credentials, probe inference, change a host, bump the version or commit.

## 1. Record the starting catalogs

Readers fetch their own file from GitHub `main` on refresh without a package
upgrade. Save the current rows, weights, keys and help from both files under
`src/llmbroker/presets/`. Include any additional supported generations.

| File | Reader | Shape |
|---|---|---|
| `freetier.toml` | v1.12.1 and earlier | One flat pool. Only `name`, `base_url`, `model`, `api_key_ref`, `weight` and optional `parallel` on a row. |
| `freetier.gen2.toml` | Reader with routing views | One pool with explicit `presets` memberships. |

When introducing a generation, the new file may not yet exist. Record
its absence and create it from the reviewed selection. Use the previous
generation as the baseline for identities, priors, key help and upgrades.
An existing file that failed to download is a different case. Investigate
the failure before changing its entries.

Check both paid catalogs for name conflicts. Work on drafts until each
reader can use its proposed file. Track incumbents unique to older files.

Inventory the current [provider sources](../../../specs/reference/freetier-providers.md#sources).
Check production status, standing free access, general text support, OpenAI
compatibility, exact IDs, key signup, data use and quota scope. Look for new
providers and siblings. For OpenRouter enumerate fixed `:free` IDs in the
[roster](https://openrouter.ai/api/v1/models), then check the public
`/api/v1/models/{author}/{id}:free/endpoints` list for the actual upstream.
Confirm a withdrawal with both. Recheck discrepancies before retiring a route.
Treat a broken source as an outage, never as proof of withdrawal.

For **every** provider with multiple candidates, look up the scope of its
free limits independently of their values. Search provider docs, support
replies and published change notices for per-model counters, shared families,
alias groups and account caps. Record the applicable date, citation and
confidence. A project or organization can have a separate allowance per model.
Check explicit exceptions and shared limits before counting an extra. Use the
[quota evidence rule](../../../specs/reference/freetier-providers.md#selecting-the-three-views)
even when the provider's pricing table lists identical numbers.

## 2. Build one comparison table

Date the snapshot in UTC. List every candidate and incumbent, including exclusions
and why. Attach links, dates, sample counts, successes, validation failures,
timeouts, reasoning mode and workload where reported. Distinguish the exact free
endpoint from another provider serving the same model.

- Gather several public quality tasks from independent evaluators. Check
  [Artificial Analysis](https://artificialanalysis.ai/leaderboards/models),
  [OpenRouter](https://openrouter.ai/models), Vals and model cards. Identify
  republished results. Use a common task panel across the ranked candidates.
- Prefer repeated whole-answer timings on the actual free routes. Start with
  [FreeLLM Radar](https://freellmradar.com/leaderboard.json), then look for
  independent published comparisons, including studies outside the dashboard.
  Use the same reference route within each workload when joining studies.
  Preserve the numerator and denominator. Flag small and censored samples.
- Cross-check with OpenRouter's per-upstream latency and output rate, provider
  reports and a second independent benchmark. Label paid proxies. Neither
  first-token latency nor tokens per second gives a whole-answer deadline.
  Keep unknowns explicit. Never impose an absolute speed cutoff.

## 3. Compute and review each view

Copy [the benchmark CSV](../../../specs/reference/freetier-benchmarks.csv) to
a draft and replace the inputs with this refresh's verified evidence. Follow
[the input instructions](../../../specs/reference/freetier-providers.md#reproducing-a-refresh).
Run `python scripts/rank_freetier.py path/to/draft.csv`. The script calculates
memberships and compares model and provider counts. It never contacts a provider
or edits the catalog.

Apply the [selection rules](../../../specs/reference/freetier-providers.md#selecting-the-three-views)
to the same field. Show unrounded calculations before rounding for display.
Compute each view independently. Mark the balanced provider core first.
Walk **all** remaining eligible routes, including siblings and models already
selected for another view. Never stop at last refresh's model counts.

For each view compare the provider representatives alone with the full result.
Show the ordered shortlist, each addition and exclusion with its quota evidence,
distinct provider count, mean ranks and key changes. Output one row per endpoint
with all its memberships. Check which models lead a fresh installation by weight
and whether a two-model race could use one provider twice. Check the results
with a second speed source or plausible orderings for uncertain routes.
Omit each quality task in turn.
Explain any changed winners. Preserve an eligible incumbent where conflicting
evidence cannot resolve a close call.

Apply the [curation rules](../../../specs/reference/freetier-providers.md#curation-rules-for-adding-and-removing-entries)
before editing. If any view fails, keep all shipped outputs unchanged. Report
the missing evidence or providers and what would allow another attempt.

## 4. Update every generation from the same evidence

- Write the union to `freetier.gen2.toml` with one row per endpoint and every
  eligible view in `presets`. Preserve unchanged identities. Use a new name for
  a different model. Include one quality weight per row and one help table per
  used key with current signup, effort, value and data-use guidance.
- Refresh `freetier.toml` with the compatible balanced rows, omitting
  `presets`. Keep their identities, endpoints, key references, weights and
  help consistent. Exclude specialist-only additions. If a model requires
  an API the old reader cannot call, find a compatible alternative on that
  key. Stripping an essential field would silently change the request.
- Recheck each key previously served by the flat file. Apply the
  [flat-pool rule](../../../specs/reference/freetier-providers.md#curation-rules-for-adding-and-removing-entries)
  to any key the new default would drop. Record the replacement, retained
  fallback or verified withdrawal. Revisit these exceptions every refresh.
- Remove withdrawn routes from every affected generation. Rebuild help from
  the keys used in each file separately. Leave stored secrets alone.
- **Preserve the signup link contract.** Hosts can derive provider names
  from the first Markdown label and treat every URL in help as a signup
  link. Compare each retained key with its starting help, including keys
  carried into a new generation. Keep its verified signup URL and label
  exactly as written. Change them only for a verified provider change and
  report the impact. For a new key use a short provider name linked to its
  signup page. Keep data-use warnings in plain text. Put supporting links
  to privacy policies, terms and settings in the evidence document.
- **Keep the CLI's provider order.** The `env` command lists distinct keys
  in order of first occurrence in the eligible `[[llms]]` rows. Reordering
  the `[keys]` tables alone has no effect. Benchmark rank determines
  membership. Use the previous row order for presentation. Keep surviving
  keys in their original relative order, placing a replacement in the old
  provider's position. Append genuinely new keys. When creating a generation,
  inherit the flat file's order for shared keys. List default rows before
  specialist-only additions. Check the flat pool and each view separately.
- Install the reviewed draft as `specs/reference/freetier-benchmarks.csv`.
  Replace the dated evidence in `specs/reference/freetier-providers.md` with
  sources, raw inputs, ranking, exclusions, limits, uncertainty and rationale for
  weight changes. Keep historical measurements separate. Review single-key impact.

## 5. Verify and hand over

Re-run `python scripts/rank_freetier.py` on the installed panel. From the
repository root with the environment activated, run the focused checks.

```bash
python -m pytest -q tests/test_cli_env.py tests/test_preset_generations.py tests/test_freetier_ranking.py
```

Resolve any draft problems before the full checks. Run `invoke pre`,
`invoke test` (both clocks) and `invoke downstream`. The preset tests
exercise the local files offline.
Compare each output with its draft and its previous version. Check IDs, paid
collisions, help, weights, memberships, independent providers and the effect
on users of each key alone. Verify the CLI's key and model lists offline.
For each retained key compare the ordered signup labels and all URLs in
the old and new help. Resolve accidental differences before running host
tests. Check that common keys have the same guidance across generations.

Check reader compatibility separately from changes in the provider roster.
In an isolated temporary home for each supported reader, populate its `presets/`
cache with both files. Verify the URL fetched and the cache written by each
reader using local responses. First sync the previous file, then the draft,
then the draft again. Compare v1.12.1's `curated_pool(home=...)` and installed
rows with the **refreshed flat draft**, including weights and help. Check the
current reader against balanced, fast and quality separately. Verify removals,
single-key routing with simulated answers, an idempotent second sync and an
untouched cache for the other generation. A successful parse alone is insufficient.

For downstream failures, distinguish a file an older reader misreads from a
host pinning a removed key in sample configuration, documentation or tests.
Repeat affected tests in disposable host checkouts with the released reader
and only its flat catalog replaced. A regression in that combination affects
installed users without a broker upgrade. Check the help as well as the
models. Record affected hosts and the exact assertions. Do not change the hosts.

Report results per host and reader, differences from each starting file
by key and view, uncertainties and readiness for review. Explain which
installations pick up the change when it reaches `main`. Do not push.
