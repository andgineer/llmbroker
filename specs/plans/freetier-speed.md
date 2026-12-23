# Free-tier presets: echo-words adoption

echo-words locks llmbroker 1.12.1. Its runtime calls need no change on upgrade. Its tests
and key documentation do, because the
[routing views](../reference/rules/selection.md#routing-views) changed the catalog contents.

- `tests/test_tasks.py::test_documented_keys_follow_the_installed_free_preset`
  passes on the new release only because it reads `freetier.toml` by filename, which is
  generation one. Use `curated_pool` in a clean home to check the installed default.
  Align the setup examples and key documentation with that default, which has no Z.AI key.
- `tests/test_llmbroker_contract.py::test_an_answer_the_caller_cannot_read_is_rated_down_and_the_same_call_answers_again`
  and `tests/test_llmbroker_contract.py::test_a_stream_overtaken_by_a_whole_answer_gives_the_page_that_answer_and_rates_it`
  both unpack two entries from a fixture that excludes any key serving
  multiple models. Only OpenRouter remains after that filter. Both fail
  before making a call. Select two balanced models in these tests and use
  `disable_llm` on the isolated test broker to exclude the others.
