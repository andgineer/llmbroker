# Plan — each provider is called through its own API

> **Archived.** Closed on 2026-12-10. Provider support shipped in 1.12.0. Echo-words, Dinary and Lexiflux now lock 1.12.1. The handout below describes the upgrade from 1.11.

---

**Status:** released in v1.12.0; dinary is on 1.12.1. What is left is the upgrade of the two
remaining downstream hosts, echo-words and lexiflux.

## Host handout

Installed releases before 1.12.0 read the generation-1 paid catalog, which keeps `gpt` and
`gpt-mini` on GPT-5.6 Sol and Terra and puts `gpt-fast` on GPT-6 Luna with
`reasoning_effort = "none"`, all on chat completions. A host that upgrades reads generation 2,
where the OpenAI aliases go through Responses, and must move `gpt` off effort `none`, because
generation 2's GPT-6.2 refuses it. Measured live on 2026-12-07 (GPT-6 Luna and GPT-6.2 Sol only):

- On `/chat/completions`, GPT-6 Luna refuses function tools unless `reasoning_effort` is `"none"`. Generation 1 carries that parameter; generation 2 calls Luna through Responses, where it needs none.
- GPT-6.2 Sol refuses `reasoning_effort = "none"` on both endpoints. It accepts `low`, `medium`, `high`, `xhigh` and `max`. Astra was not probed, and is expected to behave the same.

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
