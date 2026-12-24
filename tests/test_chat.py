"""Tests for the chat.py primitives and tool loop."""

import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from typing import ForwardRef, get_args, get_type_hints

import pytest
from support import INVALID_COUNTS

from llmbroker.chat import (
    _BODY_SNIPPET,
    _parse_completion,
    parse_stream_chunk,
    retry_after_seconds,
)
from llmbroker.direct import DirectResult
from llmbroker.exceptions import InvalidProviderResponseError
from llmbroker.models import RESERVED_BODY_KEYS, Call, LLMConfig, TokenCounts, Usage
from llmbroker.wire.chat_completions import (
    CHAT_COMPLETIONS,
    build_chat_request,
    message_from_response,
    parse_tool_calls,
    parse_usage,
)
from llmbroker.wire.usage import merge_usage

_CONFIG = LLMConfig(
    name="p1",
    base_url="https://api.example.com/v1",
    model="gpt-4o",
    api_key_ref="K",
)


def test_retry_after_seconds_from_header():
    assert retry_after_seconds({"Retry-After": "30"}, 60) == 30


def test_retry_after_seconds_default_when_missing():
    assert retry_after_seconds({}, 60) == 60


def test_retry_after_seconds_default_on_bad_value():
    assert retry_after_seconds({"Retry-After": "soon"}, 45) == 45


def test_retry_after_seconds_http_date():
    when = datetime.now(UTC) + timedelta(seconds=120)
    seconds = retry_after_seconds({"Retry-After": format_datetime(when, usegmt=True)}, 60)
    assert abs(seconds - 120) <= 1


def test_retry_after_seconds_http_date_in_past_floors_at_zero():
    when = datetime.now(UTC) - timedelta(seconds=120)
    assert retry_after_seconds({"Retry-After": format_datetime(when, usegmt=True)}, 60) == 0


def test_build_chat_request_basic():
    url, headers, body = build_chat_request(
        _CONFIG.base_url, _CONFIG.model, "the-key", [{"role": "user", "content": "hi"}]
    )
    assert url == "https://api.example.com/v1/chat/completions"
    assert headers["Authorization"] == "Bearer the-key"
    assert body["model"] == "gpt-4o"
    assert body["messages"] == [{"role": "user", "content": "hi"}]
    assert "tools" not in body
    assert "stream" not in body


def test_build_chat_request_with_tools():
    tools = [{"type": "function", "function": {"name": "f"}}]
    _, _, body = build_chat_request(_CONFIG.base_url, _CONFIG.model, "k", [], tools=tools)
    assert body["tools"] == tools
    assert body["tool_choice"] == "auto"


def test_build_chat_request_stream_flag():
    _, _, body = build_chat_request(_CONFIG.base_url, _CONFIG.model, "k", [], stream=True)
    assert body["stream"] is True
    assert body["stream_options"] == {"include_usage": True}


def test_build_chat_request_params_land_in_body_verbatim():
    _, _, body = build_chat_request(
        _CONFIG.base_url,
        _CONFIG.model,
        "k",
        [{"role": "user", "content": "hi"}],
        params={"temperature": 0, "reasoning_effort": "low", "nested": {"a": [1]}},
    )
    assert body["temperature"] == 0
    assert body["reasoning_effort"] == "low"
    assert body["nested"] == {"a": [1]}
    assert body["model"] == "gpt-4o"
    assert body["messages"] == [{"role": "user", "content": "hi"}]


@pytest.mark.parametrize("key", sorted(RESERVED_BODY_KEYS))
@pytest.mark.parametrize("stream", [False, True])
def test_build_chat_request_reserved_key_raises_naming_it(key, stream):
    with pytest.raises(ValueError, match=repr(key)):
        build_chat_request(
            _CONFIG.base_url,
            _CONFIG.model,
            "k",
            [],
            tools=[{"type": "function", "function": {"name": "f"}}],
            stream=stream,
            params={key: "whatever"},
        )


def test_build_chat_request_tool_choice_is_not_reserved():
    tools = [{"type": "function", "function": {"name": "f"}}]
    _, _, body = build_chat_request(
        _CONFIG.base_url,
        _CONFIG.model,
        "k",
        [],
        tools=tools,
        params={"tool_choice": "required"},
    )
    assert body["tool_choice"] == "required"
    assert body["tools"] == tools


_NEEDS = {"reasoning_effort": "none", "parallel_tool_calls": False}
_A_TOOL = [{"type": "function", "function": {"name": "f"}}]


def test_tool_params_land_with_tools():
    _, _, body = build_chat_request(
        _CONFIG.base_url, _CONFIG.model, "k", [], tools=_A_TOOL, tool_params=_NEEDS
    )
    assert body["reasoning_effort"] == "none"
    assert body["parallel_tool_calls"] is False
    assert body["tools"] == _A_TOOL


@pytest.mark.parametrize("tools", [None, []])
@pytest.mark.parametrize("stream", [False, True])
def test_tool_params_stay_out_of_a_request_without_tools(tools, stream):
    """A plain call keeps the model's own defaults."""
    plain = build_chat_request(_CONFIG.base_url, _CONFIG.model, "k", [], tools=tools, stream=stream)
    with_needs = build_chat_request(
        _CONFIG.base_url, _CONFIG.model, "k", [], tools=tools, stream=stream, tool_params=_NEEDS
    )
    assert with_needs == plain


def test_caller_params_override_tool_params_key_by_key():
    _, _, body = build_chat_request(
        _CONFIG.base_url,
        _CONFIG.model,
        "k",
        [],
        tools=_A_TOOL,
        tool_params=_NEEDS,
        params={"reasoning_effort": "low", "temperature": 0},
    )
    assert body["reasoning_effort"] == "low"
    assert body["parallel_tool_calls"] is False
    assert body["temperature"] == 0


def test_tool_params_may_set_tool_choice_and_the_caller_still_wins():
    _, _, body = build_chat_request(
        _CONFIG.base_url, _CONFIG.model, "k", [], tools=_A_TOOL, tool_params={"tool_choice": "none"}
    )
    assert body["tool_choice"] == "none"
    _, _, body = build_chat_request(
        _CONFIG.base_url,
        _CONFIG.model,
        "k",
        [],
        tools=_A_TOOL,
        tool_params={"tool_choice": "none"},
        params={"tool_choice": "required"},
    )
    assert body["tool_choice"] == "required"


@pytest.mark.parametrize("key", sorted(RESERVED_BODY_KEYS))
@pytest.mark.parametrize("tools", [None, _A_TOOL])
def test_a_reserved_key_in_tool_params_raises_naming_it(key, tools):
    """Refused with or without tools: a model's parameters are wrong on every call."""
    with pytest.raises(ValueError, match=f"{key!r} is built by llmbroker"):
        build_chat_request(
            _CONFIG.base_url, _CONFIG.model, "k", [], tools=tools, tool_params={key: "x"}
        )


@pytest.mark.parametrize("params", [None, {}])
def test_build_chat_request_without_params_is_unchanged(params):
    tools = [{"type": "function", "function": {"name": "f"}}]
    plain = build_chat_request(_CONFIG.base_url, _CONFIG.model, "k", [], tools=tools, stream=True)
    with_params = build_chat_request(
        _CONFIG.base_url, _CONFIG.model, "k", [], tools=tools, stream=True, params=params
    )
    assert with_params == plain


def test_message_from_response():
    data = {"choices": [{"message": {"role": "assistant", "content": "hello"}}]}
    assert message_from_response(data) == {"role": "assistant", "content": "hello"}


def test_parse_usage_full():
    data = {"usage": {"prompt_tokens": 10, "completion_tokens": 20, "total_tokens": 30}}
    u = parse_usage(data)
    assert u is not None
    assert u.prompt_tokens == 10
    assert u.completion_tokens == 20
    assert u.total_tokens == 30
    assert u.extra is None


def test_parse_usage_missing():
    assert parse_usage({}) is None


def test_parse_usage_non_dict():
    assert parse_usage({"usage": "text"}) is None


def test_parse_usage_extra_fields():
    data = {
        "usage": {
            "prompt_tokens": 1,
            "completion_tokens": 2,
            "total_tokens": 3,
            "cache_read_input_tokens": 5,
        }
    }
    u = parse_usage(data)
    assert u is not None
    assert u.extra == {"cache_read_input_tokens": 5}


def test_parse_usage_drops_numbers_no_integer_column_can_hold():
    """`1e400` is valid JSON and decodes to `inf`; `int()` refuses it outright, so
    trusting it turned a good answer into a raw OverflowError for the caller."""
    data = json.loads('{"usage":{"prompt_tokens":1,"cost":1e400,"ratio":NaN,"why":"text"}}')
    u = parse_usage(data)
    assert u is not None
    assert u.prompt_tokens == 1
    assert u.extra is None


def test_parse_usage_drops_counts_past_a_64_bit_column():
    """The same hole one step further in: `1e400` is caught by `isfinite`, but a
    plain 30-digit integer is finite and still overflows the journal's column —
    the row is then lost on insert, silently, with the answer already returned."""
    data = json.loads('{"usage":{"prompt_tokens":' + "9" * 30 + ',"completion_tokens":4}}')
    u = parse_usage(data)
    assert u is not None
    assert u.prompt_tokens is None
    assert u.completion_tokens == 4


def test_parse_usage_keeps_the_largest_count_a_column_can_hold():
    data = {"usage": {"prompt_tokens": 2**63 - 1, "completion_tokens": 2**63}}
    u = parse_usage(data)
    assert u is not None
    assert u.prompt_tokens == 2**63 - 1
    assert u.completion_tokens is None


def test_parse_usage_keeps_a_good_answer_when_only_the_counts_are_junk():
    """No valid count is no usage: the call and every store say the same `None`."""
    data = json.loads('{"choices":[{"message":{"content":"hi"}}],"usage":{"cost":1e400}}')
    content, tool_calls, usage, _ = _parse_completion(data, "m", CHAT_COMPLETIONS)
    assert content == "hi"
    assert tool_calls is None
    assert usage is None


def test_parse_usage_keeps_flat_and_nested_counts_under_the_providers_names():
    data = {
        "usage": {
            "prompt_tokens": 10,
            "completion_tokens": 0,
            "total_tokens": 10,
            "cached": 0,
            "prompt_tokens_details": {"cached_tokens": 4, "audio_tokens": 0},
            "completion_tokens_details": {"reasoning_tokens": 3, "audio_tokens": 2},
        }
    }
    assert parse_usage(data) == Usage(
        prompt_tokens=10,
        completion_tokens=0,
        total_tokens=10,
        extra={
            "cached": 0,
            "prompt_tokens_details": {"cached_tokens": 4, "audio_tokens": 0},
            "completion_tokens_details": {"reasoning_tokens": 3, "audio_tokens": 2},
        },
    )


@pytest.mark.parametrize(
    ("usage", "expected"),
    [
        ({"prompt_tokens": 3}, Usage(prompt_tokens=3)),
        ({"details": {"cached": 1}}, Usage(extra={"details": {"cached": 1}})),
        (None, None),
        ({}, None),
        ({"details": {"cached": None, "deeper": {}}}, None),
    ],
)
def test_parse_usage_leaves_what_was_not_reported_unknown(usage, expected):
    assert parse_usage({"usage": usage}) == expected


@pytest.mark.parametrize("bad", INVALID_COUNTS)
def test_parse_usage_drops_an_invalid_count_alone(bad):
    data = {
        "usage": {
            "prompt_tokens": bad,
            "completion_tokens": 2,
            "junk": bad,
            "details": {"junk": bad, "good": 1},
            "only_junk": {"junk": bad},
        }
    }
    assert parse_usage(data) == Usage(completion_tokens=2, extra={"details": {"good": 1}})


# Escaped, because the Allure writer cannot encode a lone surrogate as a test parameter.
@pytest.mark.parametrize("escaped", [r"nul\u0000", r"line\nbreak", r"\ud800"])
def test_parse_usage_drops_a_name_no_store_can_hold(escaped):
    name = json.loads(f'"{escaped}"')
    data = {"usage": {name: 1, "good": 2, "details": {name: {"x": 1}, "good": 3}}}
    assert parse_usage(data) == Usage(extra={"good": 2, "details": {"good": 3}})


def _nested(levels: int) -> dict:
    counts: dict = {"n": 1}
    for _ in range(levels - 1):
        counts = {"n": 1, "deeper": counts}
    return counts


def test_parse_usage_bounds_the_nesting_it_keeps():
    """Hostile depth raised `RecursionError` out of an answer that was itself fine."""
    assert parse_usage({"usage": _nested(8)}) == Usage(extra=_nested(8))
    assert parse_usage({"usage": _nested(9)}) == Usage(extra=_nested(8))
    assert parse_usage({"usage": _nested(100_000)}) == Usage(extra=_nested(8))


def _parts(hint):
    yield hint
    for part in get_args(hint):
        yield from _parts(part)


@pytest.mark.parametrize("dto", [Usage, Call, DirectResult])
def test_a_host_can_build_a_schema_from_the_usage_types(dto):
    """A reference left unresolved in a type alias sends pydantic into endless recursion."""
    for hint in get_type_hints(dto).values():
        assert not [part for part in _parts(hint) if isinstance(part, ForwardRef | str)]
    assert not [part for part in _parts(TokenCounts) if isinstance(part, ForwardRef | str)]


def test_merge_usage_takes_the_later_value_of_each_count_and_never_adds():
    earlier = Usage(
        prompt_tokens=5,
        completion_tokens=1,
        extra={"flat": 1, "details": {"cached": 4, "reasoning": 1}},
    )
    later = Usage(
        completion_tokens=3,
        total_tokens=8,
        extra={"details": {"reasoning": 2}, "zero": 0},
    )
    before = deepcopy((earlier, later))

    assert merge_usage(earlier, later) == Usage(
        prompt_tokens=5,
        completion_tokens=3,
        total_tokens=8,
        extra={"flat": 1, "details": {"cached": 4, "reasoning": 2}, "zero": 0},
    )
    assert (earlier, later) == before
    assert merge_usage(earlier, earlier) == earlier


def test_merge_usage_with_nothing_on_one_side():
    usage = Usage(prompt_tokens=5)
    assert merge_usage(None, None) is None
    assert merge_usage(usage, None) == merge_usage(None, usage) == usage


def test_merge_usage_lets_a_zero_replace_an_earlier_count():
    assert merge_usage(Usage(prompt_tokens=5), Usage(prompt_tokens=0)) == Usage(prompt_tokens=0)


def test_merge_usage_takes_the_later_shape_where_a_name_changes_it():
    flat, nested = Usage(extra={"cached": 5}), Usage(extra={"cached": {"text": 2}})
    assert merge_usage(flat, nested) == nested
    assert merge_usage(nested, flat) == flat


def test_any_parse_failure_becomes_an_invalid_provider_response():
    """The backstop: enumerating exception types is what let `1e400` through, so
    whatever the next unmapped body raises must still surface as failover-able."""

    class Hostile(dict):
        def __getitem__(self, key):
            raise ValueError("provider body from hell")

    with pytest.raises(InvalidProviderResponseError) as exc_info:
        _parse_completion(Hostile(), "m", CHAT_COMPLETIONS)
    assert exc_info.value.model == "m"


_MALFORMED_CHUNKS = [
    {"choices": [{"delta": None}]},
    {"choices": [None]},
    {"choices": ["x"]},
    {"choices": {"delta": {"content": "hi"}}},
]


def test_parse_stream_chunk_returns_the_delta_and_the_usage():
    chunk = {"choices": [{"delta": {"content": "Hi"}}], "usage": {"total_tokens": 3}}
    delta, usage, _ = parse_stream_chunk(chunk, "m", CHAT_COMPLETIONS)
    assert delta == "Hi"
    assert usage is not None and usage.total_tokens == 3


def test_parse_stream_chunk_on_a_usage_only_chunk():
    delta, usage, _ = parse_stream_chunk(
        {"choices": [], "usage": {"total_tokens": 7}}, "m", CHAT_COMPLETIONS
    )
    assert delta == ""
    assert usage is not None and usage.total_tokens == 7


@pytest.mark.parametrize(
    "chunk",
    _MALFORMED_CHUNKS,
    ids=["delta-null", "choice-null", "choice-not-an-object", "choices-not-a-list"],
)
def test_parse_stream_chunk_on_a_malformed_shape_is_an_invalid_provider_response(chunk):
    with pytest.raises(InvalidProviderResponseError) as exc_info:
        parse_stream_chunk(chunk, "m", CHAT_COMPLETIONS)
    err = exc_info.value
    assert err.model == "m"
    assert err.detail == str(chunk)
    assert err.__cause__ is not None


def test_parse_stream_chunk_truncates_a_long_malformed_chunk():
    chunk = {"choices": [{"delta": None}], "pad": "x" * (_BODY_SNIPPET * 2)}
    with pytest.raises(InvalidProviderResponseError) as exc_info:
        parse_stream_chunk(chunk, "m", CHAT_COMPLETIONS)
    assert len(exc_info.value.detail or "") == _BODY_SNIPPET


def test_parse_tool_calls_present():
    calls = [{"id": "c1", "function": {"name": "f", "arguments": "{}"}}]
    assert parse_tool_calls({"tool_calls": calls}) == calls


def test_parse_tool_calls_absent():
    assert parse_tool_calls({}) is None


def test_parse_tool_calls_empty_list():
    assert parse_tool_calls({"tool_calls": []}) is None
