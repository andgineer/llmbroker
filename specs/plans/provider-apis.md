# Plan — each provider is called through its own API

**Status: source-bound on `135242965` plus the uncommitted preset refresh of 2026-12-07.**
Two batches: the wire seam (no behavior change), then the Responses wire and the catalog.

**Queue position:** first. The preset refresh points `gpt` and `gpt-mini` at GPT-6.2 Astra
and GPT-6.2 Sol, which take function tools only through OpenAI's Responses API. That refresh
must not be released without this plan: they ship together.

## The defect

llmbroker speaks only `/chat/completions`. A provider that serves a model's full feature set
only through its own API leaves that model half-working behind an alias: measured
2026-12-07, GPT-6.2 Astra and Sol answer text on chat completions but refuse function tools
under every `reasoning_effort` value. A caller of `direct("gpt", tools=...)` gets a 400. An
alias or a pool entry has to work for every request shape llmbroker offers, whatever model
is behind it.

## The shape

Everything that knows the wire format already lives in `chat.py`, in four places:
`build_chat_request`, `_parse_completion` (message, tool calls, usage, finish reason),
`aiter_chat_chunks`/`iter_chat_chunks` (what makes an SSE object a chunk) and
`parse_stream_chunk`. Above them, llmbroker's own shape is the chat-completions one: messages,
`tool_calls`, `tool` results, `response_format`. That stays the shape every caller uses, on
every API.

A **wire** is one module implementing those four functions against one provider API. The
call path picks the wire from the config, and nothing above the four functions changes.

| | if/else per caller | wire modules (this plan) |
|---|---|---|
| branches added per new API | 5 (direct async/sync chat and stream, router, pool stream) | 0 |
| code added per new API | the same translation, spread over 5 call sites | one module |
| call sites changed | 5, again for every API | 5, once |

A scratch draft of the Responses wire (93 lines) passed live on 2026-12-07: a tool call, the
tool result fed back, the final answer, a stream, and a strict JSON schema.

## Batch 1 — the seam, no behavior change

1. New package `src/llmbroker/wire/` (`__init__.py` empty, per the package rule).
2. `wire/protocol.py`: a `Wire` protocol with four methods:
   - `build_request(base_url, model, api_key, messages, tools, *, stream, params, tool_params) -> (url, headers, body)`
   - `parse_completion(data: Any) -> (content, tool_calls, usage, finish)`, where `finish` is
     normalized to the chat-completions vocabulary (`stop`, `tool_calls`, `length`, anything
     else is abnormal)
   - `is_chunk(obj: dict) -> bool`
   - `parse_stream_chunk(obj: dict) -> (delta, usage, finish)`

   plus `wire_for(api: str) -> Wire`, which raises `ValueError` on an unknown name.
3. `wire/chat_completions.py`: the four format-specific pieces move here from `chat.py`
   unchanged, with their doctests (`build_chat_request`, `message_from_response`,
   `parse_tool_calls`, `parse_usage`, `finish_reason`, `_stream_delta`, the `"choices"` chunk
   test). `chat.py` keeps what is format-neutral: `retry_after_seconds`, `provider_error`,
   `_token_count`, the client helpers, the SSE line reader, the error builders,
   `NORMAL_FINISHES`, `unfinished_answer_error`.
4. `chat.py` call helpers take the wire:
   - `_parse_completion(data, model, wire)` wraps `wire.parse_completion` in the existing
     broad `except` and keeps the empty-answer check.
   - `call_provider` uses `wire_for(config.api)`.
   - `aiter_chat_chunks`/`iter_chat_chunks` take the wire and count `wire.is_chunk(obj)`.
   - `parse_stream_chunk(chunk, model, wire)` wraps `wire.parse_stream_chunk`.
5. `LLMConfig.api: str = "chat"`. `__post_init__` validates it through `wire_for`. It is
   stored in the metadata only when it is not `"chat"`, so existing rows and the plain-pool
   doctests stay byte-identical. It is read back in `from_metadata`.
6. Every place that builds a config passes `api` through:
   - preset/registry rows (`standalone/registry.py`, an optional `api` key per `[[llms]]` row)
   - `model_list_file.py` (written only when not `"chat"`)
   - `CuratedProvider` (`api` per `[[provider]]`, default `"chat"`) into `CuratedModel.declare`
   - an unknown value makes the catalog invalid, the same way a bad `tool_params` does
7. Callers:
   - `direct.py`: both clients take `api: str = "chat"`, and `self._request` binds
     `wire_for(api).build_request`. Stream parsing goes through the wire. `broker/llms.py`
     and `sync.py` pass `api=cfg.api`.
   - `broker/streaming.py`: `stream_attempt` builds through `wire_for(config.api)` and hands
     the wire to `stream_deltas`.
   - `broker/router.py`: no change (`call_provider` reads the config).

Gate after batch 1: `invoke pre`, `invoke test`. No test may change except imports that
followed the moved functions.

## Batch 2 — the Responses wire and the catalog

1. `wire/responses.py`, the `Wire` for `POST {base_url}/responses`:
   - **Request.** `store: false`.
     - `system`/`developer` messages are joined into `instructions`.
     - User and assistant text messages become `input` messages. Content parts:
       `text` → `input_text`, `image_url` → `input_image`.
     - An assistant message with `tool_calls` becomes one `function_call` item per call
       (`call_id`, `name`, `arguments`).
     - A `tool` message becomes `function_call_output` (`call_id`, `output`).
     - Tools are flattened: `{"type": "function", **tool["function"]}`. `tool_choice` is
       `"auto"`.
     - `stream: true` with no `stream_options`.
   - **Parameters llmbroker translates** (the rest are forwarded verbatim):
     - `response_format` `json_schema` → `text.format` `{"type": "json_schema", **json_schema}`
     - `json_object` → `text.format` `{"type": "json_object"}`
     - `max_tokens`/`max_completion_tokens` → `max_output_tokens`
     - `reasoning_effort` → `reasoning.effort`

     `tool_params` land only with tools, under `params`, as today.
   - **Completion.**
     - `output` items of type `message` contribute their `output_text` parts.
     - `function_call` items become chat-shaped tool calls
       (`{"id": call_id, "type": "function", "function": {name, arguments}}`).
     - Usage: `input_tokens` → `prompt_tokens`, `output_tokens` → `completion_tokens`,
       `total_tokens`; any other numeric fields go to `extra`, as on chat.
   - **Finish.**
     - `status: completed` → `tool_calls` when a function call is present, else `stop`.
     - `incomplete` with reason `max_output_tokens` → `length`.
     - Any other incomplete reason, `failed`, or `cancelled` → that word, which
       `unfinished_answer_error` treats as abnormal.
   - **Stream.**
     - `is_chunk`: `type` starts with `response.`.
     - The delta comes from `response.output_text.delta`.
     - Usage and finish come from `response.completed` / `response.incomplete` /
       `response.failed` (their `response` object, mapped as above).
     - A top-level `error` event is an abnormal finish.
2. `paid-catalog.toml`: `api = "responses"` on the OpenAI provider. Probe Luna on Responses
   with tools and no `tool_params`. If it calls the tool, drop its `tool_params` line.
3. `paid-catalog-refresh-prompt.md`:
   - the catalog schema gains the optional provider `api`
   - the tools probe runs through llmbroker itself (`direct(alias)` with one tool)
   - a line that fails the probe is not listed (fail closed, like an unverifiable id)
   - **probes use the cheapest model that shows the behaviour, never a provider's top tier**
4. Tests:
   - `tests/test_wire_responses.py`: request translation for each message kind, parameter
     translation, completion parsing (text, tool calls, both, empty → empty-answer error,
     malformed → invalid body), finish mapping (each status), stream events (delta, terminal
     events with usage, `error` event, a body with no `response.` events → invalid stream).
   - Through the call path, on the fake-provider fixtures `test_direct.py` and
     `test_router.py` already use, a provider speaking Responses:
     - a pooled `chat` with tools
     - a pooled stream
     - a direct `chat` with a two-turn tool loop
     - an abnormal finish failing over to the next model
   - `test_curated.py` / `test_direct_declaration.py`: the OpenAI lines resolve with
     `api == "responses"`, and an unknown `api` makes the catalog invalid.
   - `LLMConfig` doctests: metadata round-trip of a non-default `api`.
5. Live check, once, on GPT-6 Luna and GPT-6.2 Sol only (never Astra): `direct` with a tool
   loop, a stream, and a schema.

## What moves into the specs (batch 2)

- `mission.md`: the boundary "Only OpenAI-compatible endpoints are pooled" becomes:
  **"One request shape, any provider API.** A caller writes one chat-completions-shaped
  request; llmbroker speaks each provider's own API to serve it, so a model's features do not
  depend on which wire its provider prefers. Breadth of provider catalogs is the neighbouring
  product's offer, not ours."
- `rules/call-path.md`: one paragraph of map. Each config names its wire; a new provider API
  is one module under `wire/` implementing the four functions, and every rule of the call
  path (failure classification, empty answer, abnormal stop, budgets) applies to its answers
  unchanged. Replace "not an OpenAI-compatible chat completion" with "not a completion its
  wire can parse".
- `rules/direct-by-name.md`: a catalog line works for every request shape llmbroker offers,
  tools included, or it is not listed.
- `decisions.md`: remove "translating to a provider's non-chat API" from the **Blocks** of
  `a-catalog-line-carries-its-tool-parameters`, and add this entry under "Surface and shape":

```markdown
### a-provider-speaks-its-own-api

**Blocks:** pooling or listing only what a provider serves on chat completions; a per-caller
switch between APIs; a translation spread across the call sites.
**Why:** an alias or a pool entry is a promise that every request shape llmbroker offers
works on it. A provider that moves features to its own API (OpenAI's tools on its newest
models are served only by Responses) would otherwise force the catalog to hold its best
models back, or leave callers a model that fails on tools. The caller-facing shape stays
chat completions, the shape every pooled provider already speaks, so translation is confined
to one module per API and the rest of the call path never sees which wire answered.
**Alternative weighed:** dropping such models from the catalog. It keeps the code smaller and
leaves `gpt` a generation behind for as long as OpenAI keeps tools off chat completions.
```

- `docs/src/en/direct.md` and `docs/src/ru/direct.md`: the tool-parameters passage drops
  `gpt` and `gpt-mini` from its example. The `base_url` comment "any OpenAI-compatible
  endpoint" becomes "the provider's endpoint". `docs/src/en/usage.md:288` is reworded the
  same way.

## Not in this plan

- Anthropic's native Messages API. Its OpenAI-compatible endpoint serves tools today. It is
  one more wire module when a measured gap appears.
- Streaming tool calls: a stream carries none on either wire, as today.

## Gate

`invoke pre`, `invoke test` (both passes), and `invoke downstream` at the end. The downstream
hosts call `gpt-fast` (dinary, with tools) and `gpt` (echo-words' bench judge), so both are
covered.

## Handover

### Sections done

- **Batch 1** — all seven steps. `wire/` package (empty `__init__.py`), the `Wire` protocol and
  `wire_for`, the chat-completions wire, `chat.py` call helpers taking the wire, `LLMConfig.api`
  (stored only when not `"chat"`, read back with `from_metadata`), `api` through the registry
  file rows, the model list file, `CuratedProvider`, both direct clients, `broker/llms.py`,
  `sync.py` and `broker/streaming.py`. The gate was green after the batch with behavior unchanged.
- **Batch 2** — all five steps. `wire/responses.py`, `api = "responses"` on the OpenAI provider,
  the refresh-prompt rewrite, the tests, and the live check. The spec and doc edits listed under
  "What moves into the specs" all landed.

### Done differently from the plan, and why

- **`_token_count`/`parse_usage` did not stay in `chat.py`.** `chat.py` imports `wire_for`, and
  the wires need the token-count reduction, so keeping it in `chat.py` would make an import
  cycle. It moved to `wire/usage.py` as `token_count` plus `usage_from(raw, prompt=, completion=)`.
  Both wires share it, and the chat wire's `parse_usage` is now a one-line call to it.
- **The valid API names live in `models.py`** (`PROVIDER_APIS`, `DEFAULT_API`, `check_api`), not
  only in `wire_for`. The wires import `models.py` (for `Usage` and `check_request_params`), so
  `LLMConfig.__post_init__` cannot import `wire_for` without a cycle. `wire_for` calls `check_api`,
  so both use one error message.
- **`_parse_completion`, `parse_stream_chunk`, `aiter_chat_chunks`/`iter_chat_chunks` and
  `completion_from_response` take the wire as a required argument, with no default.** That
  changed the call lines in `tests/test_chat.py`, not only its imports, and goes slightly beyond
  "imports only" for batch 1. A default would have let a future call site silently parse a
  Responses body as chat.
- **`CuratedProvider.declare(model)` carries the provider's `api` too**, not only
  `CuratedModel.declare`. The wire is a property of the provider, so a declaration for an
  unlisted OpenAI model has to go through Responses as well.
- **An assistant turn's `text` parts become `output_text`, not `input_text`.** Responses refuses
  `input_text` on an assistant message. User and other roles get `input_text` as planned.
- **Small Responses translations the plan did not list:** a chat-shaped
  `tool_choice: {"type":"function","function":{...}}` is flattened the way tools are, and `input`
  and `instructions` in `params`/`tool_params` are refused like the chat wire's reserved keys,
  because each would silently replace the conversation.
- **Error wording in `chat.py`:** "not an OpenAI-compatible chat completion/SSE stream" became
  "not a completion/an SSE stream its wire can parse", and the empty-answer message dropped
  "chat". The stream detail "no chat-completion chunks decoded" was kept: seven existing tests
  assert it.
- **No OpenAI line has `tool_params` any more.** Luna passed the tools probe on Responses without
  them (step 2), so its line was removed. With no shipped line left carrying `tool_params`, the
  two `test_tool_loop.py` tests that drove the shipped `gpt-fast` line's `tool_params` now use a
  catalog written into the test's home with an `acme-fast` line carrying them. They test the same
  rule. The docs' tool-parameters passage became generic, and also says that the OpenAI aliases
  go through Responses.
- **Refresh prompt, "never a provider's top tier":** the probe rule says to probe the cheaper
  siblings. The flagship takes the verdict of its cheapest sibling on the same API and is reported
  as not probed. That squares the rule with "a line that fails the probe is not listed".
- **Catalog labels:** the "(no function tools on chat completions)" suffixes on `gpt` and
  `gpt-mini` were dropped, because the aliases now take tools.
- **A stored `api` this version does not know** falls back to `"chat"` with a warning in
  `from_metadata`, the same way a stored weight is clamped. A registry-file row or a catalog
  provider with an unknown `api` raises, because a human wrote it.

### Deliberately left out

- Anthropic's Messages API and streamed tool calls, as the plan says.
- The `usage.extra` of a Responses answer drops the nested `*_details` objects (only numeric
  top-level fields are kept, the same as on chat).

### Gate

- Batch 1: `invoke pre` green; `invoke test` 1897 passed, then 1406 passed / 491 deselected
  (coarse-clock pass), 0 failed, 0 skipped.
- Batch 2 (final): `invoke pre` green (ruff, ruff-format, docstring/comment length, pyrefly);
  `invoke test` 1969 passed, then 1478 passed / 491 deselected, 0 failed, 0 skipped. The only
  warnings are testcontainers deprecation warnings.
- `invoke downstream` (baseline HEAD `135242965`, candidate is the working tree). There are no
  type-check regressions on any host. Every test regression is classified below, and none is an
  llmbroker defect.
  - **dinary** (1604 → 1601 passed, 3 failed): `tests/analytics/test_llm_contract.py::
    test_a_chat_turn_runs_its_tools_on_the_chat_model` and both cases of
    `test_a_provider_failure_reaches_the_user_as_text`. **Intended change.** The host's fake
    provider in `tests/_llmbroker_support.py` answers 404 to any path other than
    `/chat/completions`, and `gpt-fast` now posts to `/responses`. Host change: the fake serves
    `/responses` with Responses-shaped bodies for OpenAI aliases (an `output` list, a `status`,
    and `function_call` items for tool calls), or the test pins a chat-API declaration.
  - **echo-words** (1410 → 1388 passed, 8 failed, 1 error):
    - `tests/test_tier_screen.py` (collection error): **host code coupled to llmbroker
      internals.** `experiments/tier_screen.py` imports `build_chat_request` from
      `llmbroker.chat`. It now lives in `llmbroker.wire.chat_completions`, and
      `aiter_chat_chunks`/`parse_stream_chunk` now take a wire argument
      (`wire_for(cfg.api)` from `llmbroker.wire.protocol`). Host change: update the import and
      the calls.
    - Eight `tests/test_llmbroker_contract.py` tests (paid alias streams; deeper-article request
      parameters; three `paid provider that fails` cases; pool steps up to paid; both
      `paid-step-and-pool` orderings): **intended change.** The host's fake asserts the path ends
      in `/chat/completions`, and the paid OpenAI alias now posts to `/v1/responses`. Host change:
      the fake handles `/responses` with Responses-shaped SSE and JSON bodies. The
      request-parameter test asserts in Responses vocabulary (`reasoning.effort`,
      `max_output_tokens`, `text.format`).
  - **lexiflux** (1007 → 1003 passed, 4 failed; 19 skipped on both sides):
    `tests/test_llmbroker_contract.py::test_a_paid_article_streams_from_its_catalog_model_with_its_knobs`,
    `test_a_saved_or_cleared_key_takes_effect_on_the_next_call`,
    `test_a_refused_key_on_a_paid_model_names_whose_key_it_was` and
    `test_an_undecryptable_own_key_counts_as_not_set`. **Intended change, same cause.** The
    host's `Wire` fake asserts `/chat/completions` and speaks chat-shaped SSE, so the request to
    `/responses` never reaches its auth and reply logic. Host change: the fake serves
    `/responses` in Responses shape for the `gpt*` aliases.

### Live check (2026-12-07, GPT-6 Luna and GPT-6.2 Sol only; 8 calls in total)

Through `DirectClient` built from the edited catalog's `CuratedModel.declare()` (`api =
"responses"`):

- **GPT-6 Luna, no `tool_params`:** the tool call `add(17, 25)` came back, the tool result went
  back, and the final answer was "42". The stream returned "pong". The strict JSON schema returned
  `{"city":"Paris"}`. Its `tool_params` line was then removed.
- **GPT-6.2 Sol:** the tool call, the result fed back, and the answer "17 + 25 = 42."; the stream
  returned "pong"; the strict schema returned `{"city":"Paris"}`.
- Astra was not called.

### Fix batch 1

- **Responses wire:** the chat-level `verbosity` parameter now goes out as `text.verbosity`. It
  is merged with the `text.format` that comes from `response_format`, and neither overwrites the
  other.
  - `text` and `reasoning` are merged key by key across `tool_params` and `params`, and a key in
    `params` wins, as it already did for top-level keys.
  - A caller's own `text` or `reasoning` table is merged too, and the caller's dict is never
    modified.
  - Going beyond the request: `reasoning` merges the same way as `text`, so a raw `reasoning`
    table and `reasoning_effort` no longer overwrite each other.
- **Tests** (`tests/test_wire_responses.py`), all new:
  - verbosity on its own;
  - verbosity together with a `json_schema` response format, in both orders;
  - `tool_params` and `params` merged with `params` winning;
  - a caller's `text` table merged without being modified;
  - one direct call on the fake provider whose outgoing body carries `text.verbosity` and no
    top-level `verbosity`.
- **Docs** (`docs/src/en|ru/direct.md`, "Request parameters"):
  - `params` are written in chat-completions form. llmbroker translates the ones the provider's
    API has under another name (token limit, reasoning effort, response format, verbosity,
    `tool_choice`) and forwards the rest. A parameter the API does not have (`seed`, `stop` on
    OpenAI's Responses models) is rejected by the provider, never dropped.
  - `seed` in the example list became `max_tokens`.
  - `input`/`instructions` were added to the refused keys "on lines served through Responses".
  - `docs/src/en|ru/usage.md`: the "unchanged / as written" wording about `response_format`
    became "in the form you wrote it". `tools.md` makes no such claim.
- **Spec** (`specs/reference/rules/direct-by-name.md`): "forwards the caller's own request
  parameters untouched" became: parameters are translated only where the provider's API has the
  same parameter under another name, and never dropped. `call-path.md` made no such claim and is
  unchanged.
- **Gate:** `invoke pre` green. `invoke test`: 1974 passed, then 1483 passed and 491 deselected
  in the coarse-clock pass, 0 failed, 0 skipped. `invoke downstream` was not rerun, because only
  the Responses parameter translation, docs and spec changed.

### Fix batch 2

- **Responses wire:** a non-object `text` or `reasoning` in `params` or `tool_params` raises `ValueError` before the request is built. Before this, a merge into it raised a raw `TypeError`, or the merge silently overwrote a translated `verbosity`/`reasoning_effort`. Responses requires both to be objects, so the call could never succeed.
- **Tests:** `test_a_non_object_nested_parameter_is_refused_not_dropped` covers both orders, both parameter sources, and a bare non-object value.
- **Docs (en/ru):** in `direct.md`, "never drops a key" became "never silently drops a setting", and the object requirement is stated. In `usage.md`, "does not inspect it" became "does not check the schema itself", since the Responses wire does read the format's type.

### Batch 3 — generation-suffixed paid catalog

- **A generation per curated file.** `broker/presets.py` holds the one mapping from preset
  name to generation (`_GENERATIONS`) and `preset_file_name(name)`. The fetch URL, the wheel's
  copy and the `<home>/presets/` cache all resolve through it. This release reads
  `paid-catalog.gen2.toml`, while `freetier` and any other name stay at generation 1
  (`<name>.toml`). Preset names (`PAID_CATALOG`, the CLI, `PRESET_NAME_RE`) and error messages
  are unchanged. A cache written by an earlier release under `paid-catalog.toml` is not read;
  the first refresh fetches generation 2, and until then the wheel's copy is the floor. The
  wheel ships both files, which I checked with `uv build`.
- **The two files:**
  - `presets/paid-catalog.gen2.toml` is the full refresh, including `api = "responses"`.
  - `presets/paid-catalog.toml` (generation 1) is the refresh minus what HEAD-era readers
    misread. It has no `api` key. `gpt` and `gpt-mini` stay on GPT-5.6 Sol and Terra with
    their `tool_params`. `gpt-fast` moves to `gpt-6-luna` with
    `tool_params = { reasoning_effort = "none" }`. All non-OpenAI changes (Anthropic, Gemini,
    xAI, DeepSeek, Mistral, dates, labels) are in both files.
  - Each file has a one-line header comment naming its generation.
- **Refresh prompts.** `paid-catalog-refresh-prompt.md` regenerates both generations in one
  pass. Generation 2 gets every change. Generation 1 gets only the keys HEAD-era readers know,
  its models must work on chat completions with `tool_params`, and its tools probe runs on
  `/chat/completions`. `freetier-refresh-prompt.md` states that `freetier.toml` is
  generation 1 with the same key restriction, and cross-checks both paid generations.
- **Tests.**
  - New `tests/test_preset_generations.py`: the name-to-file mapping; the wheel copy is
    generation 2; the fetch URL and the cache path use the generation's file; the key guard
    (every key in the generation-1 paid catalog and in `freetier.toml` is in the
    `135242965`-era key set); and both paid generations carry the same aliases.
  - Tests that write a paid catalog into a home cache now write `paid-catalog.gen2.toml`:
    `test_tool_loop.py`, `test_direct_declaration.py`, `test_curated.py`,
    `test_no_automatic_fetch.py`, and `test_presets.py`, whose cache helper now resolves
    through `preset_file_name`.
- **Specs.** `rules/model-list.md`, "Preset distribution", has the generation rule.
  `decisions.md` has `a-curated-file-per-reader-generation` under "The model list", linked to
  `unconditional-list-refresh`.
- **Old-release load (one-off, not committed).** In throwaway venvs, PyPI releases 1.10.5,
  1.11.0 and 1.11.1 each read generation 1 through `llmbroker.curated_paid(home=...)` with no
  error and the same output: 14 lines; `gpt` → `openai-gpt-5.6-sol`, `gpt-mini` →
  `openai-gpt-5.6-terra` (both `reasoning_effort = "none"`), `gpt-fast` → `openai-gpt-6-luna`
  (`reasoning_effort = "none"`), and every other alias on its refreshed model. Each also read
  the working-tree `freetier.toml`: 5 entries.
- **Gate.** `invoke pre` green. `invoke test`: 1991 passed, then 1500 passed and 491
  deselected, 0 failed, 0 skipped.
- **`invoke downstream`.** The baseline is HEAD `135242965` and the candidate is the working
  tree, which is an upgrade to this release. The regressions are the same as in batch 2, with
  the same classification; there is no type-check regression.
  - dinary: 3 failed (the fake does not serve `/responses`).
  - echo-words: 8 failed in `test_llmbroker_contract.py`, plus the `test_tier_screen.py`
    collection error caused by the moved `build_chat_request`.
  - lexiflux: 4 failed (the fake does not serve `/responses`).
  - The runner marks echo-words as a setup failure because its pytest aborts at interpreter
    exit (signal 6, libc++ `recursive_mutex`) after printing its summary. On a rerun of
    `--host echo-words`, the **baseline** run aborted the same way after 1410 passed, so the
    abort is a host-side teardown flake, not this change.
- **What an installed release fetches does not regress.** In the kept host checkouts I
  installed each host's own pinned release and replaced its bundled presets with the
  working-tree generation-1 `paid-catalog.toml` and `freetier.toml`, which is what that
  release would fetch from `main`. The host tests read that bundled copy.
  - dinary on 1.10.5: 1604 passed (the 3 tests above pass).
  - echo-words on 1.11.1: 1410 passed.
  - lexiflux on 1.11.0: 1007 passed, 19 skipped.
  - So every downstream failure appears only on the upgrade.

### Host handout

Pushing this release's presets to `main` breaks no installed release: 1.10.5, 1.11.0 and 1.11.1 read the generation-1 paid catalog, which keeps `gpt` and `gpt-mini` on GPT-5.6 Sol and Terra and puts `gpt-fast` on GPT-6 Luna with `reasoning_effort = "none"`, all on chat completions (batch 3). The changes below apply when each host upgrades to this release and so reads generation 2: dinary's test fake must serve `/responses`, and echo-words and lexiflux must move `gpt` off effort `none`, because generation 2's GPT-6.2 refuses it. Measured live on 2026-12-07 (GPT-6 Luna and GPT-6.2 Sol only):

- On `/chat/completions`, GPT-6 Luna refuses function tools unless `reasoning_effort` is `"none"`. Generation 1 carries that parameter; generation 2 calls Luna through Responses, where it needs none.
- GPT-6.2 Sol refuses `reasoning_effort = "none"` on both endpoints. It accepts `low`, `medium`, `high`, `xhigh` and `max`. Astra was not probed, and is expected to behave the same.

**dinary** (pins `llmbroker[sqlite]==1.10.5`)
- Installed 1.10.5: the analytics chat (`dinary_analytics/llm.py`, `gpt-fast` with `run_tool_loop`) keeps working, because generation 1 sends GPT-6 Luna effort `none`.
- On upgrade: `gpt-fast` goes through Responses, where tools work without parameters. No code change.
- Tests: `tests/_llmbroker_support.py` must serve `/responses` with Responses-shaped bodies (`output` items, `status`, `usage.input_tokens`/`output_tokens`). This fixes `test_a_chat_turn_runs_its_tools_on_the_chat_model` and both cases of `test_a_provider_failure_reaches_the_user_as_text`.

**echo-words** (`llmbroker>=1.11.1`)
- Breaks on upgrade (installed 1.11.1 keeps `gpt` on GPT-5.6 Sol): detail answers (`config.py`, `detail_model = "gpt"` with `detail_params = {"reasoning_effort": "none", ...}`).
- Fix: change the effort to a value GPT-6.2 accepts (`low` is the fastest), and re-measure latency, since the parameters were tuned on GPT-5.6. `service_tier = "priority"` is accepted.
- Unaffected: streaming answers (`gpt-fast`, text, no effort).
- After upgrading:
  - `experiments/tier_screen.py` imports `build_chat_request` from `llmbroker.wire.chat_completions`, and passes `wire_for(cfg.api)` to `aiter_chat_chunks`/`parse_stream_chunk`. Its GPT-5.6 arms and prices are stale.
  - `tests/test_tier_screen.py` collects again.
  - The 8 tests in `tests/test_llmbroker_contract.py` need a fake that serves `/responses`. The request-parameter test asserts `reasoning.effort`, `max_output_tokens` and `text.format`.

**lexiflux** (pins `llmbroker==1.11.0` in all three requirements files)
- Breaks on upgrade (installed 1.11.0 keeps `gpt` on GPT-5.6 Sol): the default model (`DEFAULT_AI_MODEL = "gpt"`, effort `EFFORT_NONE` in `ai_models.py` and `language_preferences_default.py`). Every reader action on the default model gets a 400.
- Fix: offer `gpt` with `low` (drop `none` from the knobs it validates for `gpt`). Stored user preferences holding `none` for `gpt` need the same mapping.
- Labels: `ai_models.py` labels `gpt`/`gpt-fast` as "GPT-5.6 Sol"/"GPT-5.6 Luna". They are now GPT-6.2 Astra and GPT-6 Luna.
- Unaffected: `gpt-fast` with `low`.
- After upgrading: 4 tests in `tests/test_llmbroker_contract.py` (paid article stream, saved/cleared key, refused key, undecryptable key) need their fake to serve `/responses` in Responses shape.
