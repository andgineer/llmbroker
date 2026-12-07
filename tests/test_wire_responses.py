"""The Responses wire: translation both ways, and a provider speaking it on every call path."""

import asyncio
import json
from contextlib import aclosing

import httpx
import pytest
from support import make_ring

from llmbroker.broker.pool import LLMPool
from llmbroker.broker.result import CallReceipt
from llmbroker.broker.router import Router
from llmbroker.chat import _parse_completion, aiter_chat_chunks, parse_stream_chunk
from llmbroker.direct import AsyncDirectClient, DirectClient
from llmbroker.exceptions import InvalidProviderResponseError
from llmbroker.models import CallStatus, LLMConfig
from llmbroker.tool_loop import execute_tool_calls
from llmbroker.wire.protocol import wire_for
from llmbroker.wire.responses import RESPONSES, build_request

_TOOLS = [
    {
        "type": "function",
        "function": {"name": "add", "description": "Add", "parameters": {"type": "object"}},
    },
]
_CALL = {"type": "function_call", "call_id": "c1", "name": "add", "arguments": '{"a":1}'}


def _message(text: str) -> dict:
    return {
        "type": "message",
        "role": "assistant",
        "content": [{"type": "output_text", "text": text}],
    }


def _response(*output: dict, status: str = "completed", **extra) -> dict:
    return {"status": status, "output": list(output), **extra}


# --------------------------------------------------------------------------- #
# request translation
# --------------------------------------------------------------------------- #


def _body(messages, tools=None, **kwargs) -> dict:
    return build_request("https://x/v1", "m", "k", messages, tools, **kwargs)[2]


def test_the_request_goes_to_responses_with_the_key_and_stores_nothing():
    url, headers, body = build_request("https://x/v1", "m", "k", [])
    assert url == "https://x/v1/responses"
    assert headers == {"Authorization": "Bearer k"}
    assert body == {"model": "m", "input": [], "store": False}


def test_system_and_developer_messages_are_joined_into_instructions():
    body = _body(
        [
            {"role": "system", "content": "one"},
            {"role": "developer", "content": [{"type": "text", "text": "two"}]},
            {"role": "user", "content": "hi"},
        ],
    )
    assert body["instructions"] == "one\n\ntwo"
    assert body["input"] == [{"role": "user", "content": "hi"}]


def test_content_parts_become_input_parts_and_an_assistant_turn_its_output():
    body = _body(
        [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "what is this"},
                    {"type": "image_url", "image_url": {"url": "https://i/x.png", "detail": "low"}},
                ],
            },
            {"role": "assistant", "content": [{"type": "text", "text": "a cat"}]},
            {"role": "assistant", "content": "plain"},
        ],
    )
    assert body["input"] == [
        {
            "role": "user",
            "content": [
                {"type": "input_text", "text": "what is this"},
                {"type": "input_image", "image_url": "https://i/x.png", "detail": "low"},
            ],
        },
        {"role": "assistant", "content": [{"type": "output_text", "text": "a cat"}]},
        {"role": "assistant", "content": "plain"},
    ]


def test_an_assistant_tool_call_turn_and_its_result_become_function_call_items():
    calls = [
        {"id": "c1", "type": "function", "function": {"name": "add", "arguments": '{"a":1}'}},
        {"id": "c2", "type": "function", "function": {"name": "add", "arguments": '{"a":2}'}},
    ]
    body = _body(
        [
            {"role": "assistant", "content": None, "tool_calls": calls},
            {"role": "tool", "tool_call_id": "c1", "content": "1"},
        ],
    )
    assert body["input"] == [
        {"type": "function_call", "call_id": "c1", "name": "add", "arguments": '{"a":1}'},
        {"type": "function_call", "call_id": "c2", "name": "add", "arguments": '{"a":2}'},
        {"type": "function_call_output", "call_id": "c1", "output": "1"},
    ]


def test_an_assistant_turn_with_text_and_tool_calls_keeps_both():
    call = {"id": "c1", "type": "function", "function": {"name": "add", "arguments": "{}"}}
    body = _body([{"role": "assistant", "content": "let me add", "tool_calls": [call]}])
    assert body["input"] == [
        {"role": "assistant", "content": "let me add"},
        {"type": "function_call", "call_id": "c1", "name": "add", "arguments": "{}"},
    ]


def test_tools_are_flattened_and_chosen_automatically():
    body = _body([], _TOOLS)
    assert body["tools"] == [
        {"type": "function", "name": "add", "description": "Add", "parameters": {"type": "object"}},
    ]
    assert body["tool_choice"] == "auto"


def test_a_stream_sets_the_flag_and_no_stream_options():
    body = _body([], stream=True)
    assert body["stream"] is True
    assert "stream_options" not in body


@pytest.mark.parametrize(
    ("params", "expected"),
    [
        (
            {
                "response_format": {
                    "type": "json_schema",
                    "json_schema": {"name": "c", "strict": True},
                }
            },
            {"text": {"format": {"type": "json_schema", "name": "c", "strict": True}}},
        ),
        (
            {"response_format": {"type": "json_object"}},
            {"text": {"format": {"type": "json_object"}}},
        ),
        ({"max_tokens": 50}, {"max_output_tokens": 50}),
        ({"max_completion_tokens": 60}, {"max_output_tokens": 60}),
        ({"reasoning_effort": "low"}, {"reasoning": {"effort": "low"}}),
        ({"temperature": 0.2}, {"temperature": 0.2}),
        (
            {"tool_choice": {"type": "function", "function": {"name": "add"}}},
            {"tool_choice": {"type": "function", "name": "add"}},
        ),
    ],
    ids=[
        "json_schema",
        "json_object",
        "max_tokens",
        "max_completion_tokens",
        "effort",
        "other",
        "tool_choice",
    ],
)
def test_chat_parameters_are_translated_and_the_rest_forwarded(params, expected):
    body = _body([], params=params)
    for key, value in expected.items():
        assert body[key] == value
    assert not set(params) - set(expected) & set(body)


def test_verbosity_lands_under_text():
    assert _body([], params={"verbosity": "low"})["text"] == {"verbosity": "low"}


def test_verbosity_and_a_response_format_share_text_and_neither_overwrites_the_other():
    schema = {"type": "json_schema", "json_schema": {"name": "c", "strict": True}}
    expected = {"format": {"type": "json_schema", "name": "c", "strict": True}, "verbosity": "low"}
    together = _body([], params={"response_format": schema, "verbosity": "low"})
    reversed_order = _body([], params={"verbosity": "low", "response_format": schema})
    assert together["text"] == reversed_order["text"] == expected


def test_text_from_tool_params_and_params_merges_with_params_winning_key_by_key():
    body = _body(
        [],
        _TOOLS,
        tool_params={"verbosity": "low", "reasoning_effort": "none"},
        params={"verbosity": "high", "response_format": {"type": "json_object"}},
    )
    assert body["text"] == {"verbosity": "high", "format": {"type": "json_object"}}
    assert body["reasoning"] == {"effort": "none"}


def test_a_callers_own_text_table_is_merged_and_not_mutated():
    own = {"verbosity": "medium"}
    body = _body([], params={"text": own, "response_format": {"type": "json_object"}})
    assert body["text"] == {"verbosity": "medium", "format": {"type": "json_object"}}
    assert own == {"verbosity": "medium"}


def test_tool_params_land_only_with_tools_and_are_translated():
    needs = {"reasoning_effort": "none"}
    assert "reasoning" not in _body([], tool_params=needs)
    assert _body([], _TOOLS, tool_params=needs)["reasoning"] == {"effort": "none"}


@pytest.mark.parametrize("key", ["model", "tools", "stream", "input", "instructions"])
def test_a_key_the_wire_builds_is_refused(key):
    with pytest.raises(ValueError, match=f"'{key}' is built by llmbroker"):
        _body([], params={key: "x"})


@pytest.mark.parametrize(
    "params",
    [
        {"text": "plain", "verbosity": "low"},
        {"verbosity": "low", "text": "plain"},
        {"reasoning": "x", "reasoning_effort": "low"},
        {"reasoning": "x"},
    ],
)
@pytest.mark.parametrize("where", ["params", "tool_params"])
def test_a_non_object_nested_parameter_is_refused_not_dropped(params, where):
    with pytest.raises(ValueError, match="must be an object on this API"):
        _body([], _TOOLS, **{where: params})


# --------------------------------------------------------------------------- #
# completion parsing
# --------------------------------------------------------------------------- #


def test_a_text_answer_parses_with_its_usage():
    data = _response(
        _message("hel"),
        _message("lo"),
        usage={"input_tokens": 3, "output_tokens": 4, "total_tokens": 7, "reasoning": 2},
    )
    content, calls, usage, finish = RESPONSES.parse_completion(data)
    assert (content, calls, finish) == ("hello", None, "stop")
    assert usage is not None
    assert (usage.prompt_tokens, usage.completion_tokens, usage.total_tokens) == (3, 4, 7)
    assert usage.extra == {"reasoning": 2}


def test_function_calls_parse_as_chat_shaped_tool_calls():
    content, calls, _, finish = RESPONSES.parse_completion(_response(_CALL))
    assert content == ""
    assert calls == [
        {"id": "c1", "type": "function", "function": {"name": "add", "arguments": '{"a":1}'}},
    ]
    assert finish == "tool_calls"


def test_text_and_function_calls_parse_together():
    content, calls, _, finish = RESPONSES.parse_completion(_response(_message("adding"), _CALL))
    assert content == "adding"
    assert calls is not None and len(calls) == 1
    assert finish == "tool_calls"


def test_an_empty_answer_is_the_empty_answer_error():
    with pytest.raises(InvalidProviderResponseError, match="no text and no tool calls"):
        _parse_completion(_response({"type": "reasoning", "summary": []}), "m", RESPONSES)


@pytest.mark.parametrize(
    "data",
    [
        {"choices": []},
        {"output": "x"},
        {"output": [None]},
        "nope",
        {"output": [{"type": "function_call"}]},
    ],
    ids=[
        "chat-body",
        "output-not-a-list",
        "item-not-an-object",
        "not-an-object",
        "call-without-id",
    ],
)
def test_a_malformed_body_is_an_invalid_provider_response(data):
    with pytest.raises(InvalidProviderResponseError, match="HTTP 200 body"):
        _parse_completion(data, "m", RESPONSES)


@pytest.mark.parametrize(
    ("status", "details", "finish"),
    [
        ("completed", None, "stop"),
        ("incomplete", {"reason": "max_output_tokens"}, "length"),
        ("incomplete", {"reason": "content_filter"}, "content_filter"),
        ("incomplete", None, "incomplete"),
        ("failed", None, "failed"),
        ("cancelled", None, "cancelled"),
    ],
)
def test_each_status_maps_to_a_finish(status, details, finish):
    data = _response(_message("x"), status=status, incomplete_details=details)
    assert RESPONSES.parse_completion(data)[3] == finish


# --------------------------------------------------------------------------- #
# stream events
# --------------------------------------------------------------------------- #


def _event(kind: str, **fields) -> dict:
    return {"type": kind, **fields}


def _sse(*events: dict) -> bytes:
    return b"".join(
        b"event: " + e["type"].encode() + b"\ndata: " + json.dumps(e).encode() + b"\n\n"
        for e in events
    )


def _stream_body(*deltas: str, terminal: str = "response.completed", status="completed") -> bytes:
    events = [_event("response.created", response={"status": "in_progress", "output": []})]
    events += [_event("response.output_text.delta", delta=d) for d in deltas]
    usage = {"input_tokens": 2, "output_tokens": 3, "total_tokens": 5}
    events.append(
        _event(terminal, response=_response(_message("".join(deltas)), status=status, usage=usage))
    )
    return _sse(*events)


def test_a_text_delta_event_carries_the_delta():
    assert parse_stream_chunk(_event("response.output_text.delta", delta="Hi"), "m", RESPONSES) == (
        "Hi",
        None,
        None,
    )


@pytest.mark.parametrize(
    ("terminal", "status", "details", "finish"),
    [
        ("response.completed", "completed", None, "stop"),
        ("response.incomplete", "incomplete", {"reason": "max_output_tokens"}, "length"),
        ("response.failed", "failed", None, "failed"),
    ],
)
def test_a_terminal_event_carries_the_usage_and_the_finish(terminal, status, details, finish):
    response = _response(status=status, incomplete_details=details, usage={"total_tokens": 9})
    delta, usage, reason = parse_stream_chunk(_event(terminal, response=response), "m", RESPONSES)
    assert delta == ""
    assert usage is not None and usage.total_tokens == 9
    assert reason == finish


def test_an_error_event_is_an_abnormal_finish():
    assert parse_stream_chunk(_event("error", message="overloaded"), "m", RESPONSES) == (
        "",
        None,
        "error",
    )


def test_other_events_carry_nothing():
    assert parse_stream_chunk(_event("response.in_progress"), "m", RESPONSES) == ("", None, None)


def test_a_malformed_terminal_event_is_an_invalid_provider_response():
    with pytest.raises(InvalidProviderResponseError, match="SSE stream"):
        parse_stream_chunk(_event("response.completed", response=None), "m", RESPONSES)


def test_a_body_with_no_response_events_is_not_a_stream():
    body = b'data: {"choices": [{"delta": {"content": "hi"}}]}\n\ndata: [DONE]\n\n'
    resp = httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})

    async def run():
        async with aclosing(aiter_chat_chunks(resp, "m", RESPONSES)) as chunks:
            return [c async for c in chunks]

    with pytest.raises(InvalidProviderResponseError, match="SSE stream"):
        asyncio.run(run())


def test_wire_for_names_the_responses_wire():
    assert wire_for("responses") is RESPONSES


# --------------------------------------------------------------------------- #
# through the call path
# --------------------------------------------------------------------------- #


def _cfg(name: str, api: str = "responses") -> LLMConfig:
    return LLMConfig(name=name, base_url=f"https://{name}/v1", model="m", api_key_ref="K", api=api)


class _RecordingStore:
    def __init__(self) -> None:
        self.calls: list = []

    async def record(self, call):
        self.calls.append(call)

    async def record_quality(self, call_id, score, *, scope=None):
        pass


async def _router(store, *cfgs: LLMConfig, handler) -> Router:
    pool = LLMPool()
    for cfg in cfgs:
        await pool.add(cfg)
    router = Router(pool, store)
    router._http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=5.0)
    return router


def test_a_pooled_chat_with_tools_speaks_responses():
    seen: list[tuple[str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((str(request.url), json.loads(request.content)))
        return httpx.Response(200, json=_response(_CALL, usage={"total_tokens": 4}))

    async def run():
        router = await _router(_RecordingStore(), _cfg("a"), handler=handler)
        try:
            return await router.chat(
                make_ring(),
                [{"role": "system", "content": "s"}, {"role": "user", "content": "1+?"}],
                tools=_TOOLS,
            )
        finally:
            await router.aclose()

    result = asyncio.run(run())
    url, body = seen[0]
    assert url == "https://a/v1/responses"
    assert body["instructions"] == "s"
    assert body["tools"][0]["name"] == "add"
    assert result.tool_calls == [
        {"id": "c1", "type": "function", "function": {"name": "add", "arguments": '{"a":1}'}},
    ]
    assert result.usage is not None and result.usage.total_tokens == 4


def test_a_pooled_stream_speaks_responses():
    def handler(request: httpx.Request) -> httpx.Response:
        assert json.loads(request.content)["stream"] is True
        return httpx.Response(
            200, content=_stream_body("Hel", "lo"), headers={"content-type": "text/event-stream"}
        )

    async def run():
        store = _RecordingStore()
        router = await _router(store, _cfg("a"), handler=handler)
        receipt = CallReceipt()
        routed = router.stream(make_ring(), [{"role": "user", "content": "hi"}], receipt)
        try:
            async with aclosing(routed) as deltas:
                return [d async for d in deltas], receipt, store
        finally:
            await router.aclose()

    deltas, receipt, store = asyncio.run(run())
    assert deltas == ["Hel", "lo"]
    assert receipt.usage is not None and receipt.usage.total_tokens == 5
    assert [c.status for c in store.calls] == [CallStatus.OK]


def test_an_abnormal_finish_on_responses_fails_over_to_the_next_model():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "a":
            details = {"reason": "content_filter"}
            return httpx.Response(
                200,
                json=_response(_message("cut"), status="incomplete", incomplete_details=details),
            )
        return httpx.Response(200, json={"choices": [{"message": {"content": "from b"}}]})

    async def run():
        store = _RecordingStore()
        router = await _router(store, _cfg("a"), _cfg("b", api="chat"), handler=handler)
        try:
            return await router.chat(make_ring(), [{"role": "user", "content": "hi"}]), store
        finally:
            await router.aclose()

    result, store = asyncio.run(run())
    assert result.text == "from b"
    failed = [c for c in store.calls if c.status != CallStatus.OK]
    assert [c.llm_name for c in failed] == ["a"]
    assert "finish_reason=content_filter" in (failed[0].error_detail or "")


def _tool_loop_handler(bodies: list[dict]):
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        bodies.append(body)
        if any(item.get("type") == "function_call_output" for item in body["input"]):
            return httpx.Response(200, json=_response(_message("2")))
        return httpx.Response(200, json=_response(_CALL))

    return handler


def _assert_two_turn_loop(bodies: list[dict], answer: str) -> None:
    assert answer == "2"
    assert bodies[1]["input"][1:] == [
        {"type": "function_call", "call_id": "c1", "name": "add", "arguments": '{"a":1}'},
        {"type": "function_call_output", "call_id": "c1", "output": "2"},
    ]


def test_a_direct_chat_runs_a_two_turn_tool_loop_on_responses():
    bodies: list[dict] = []
    transport = httpx.MockTransport(_tool_loop_handler(bodies))

    async def run():
        async with AsyncDirectClient(
            base_url="https://x/v1",
            model="m",
            api_key="k",
            client=httpx.AsyncClient(transport=transport),
            api="responses",
        ) as client:
            convo = [{"role": "user", "content": "1+1?"}]
            first = await client.chat(convo, tools=_TOOLS)
            assert first.tool_calls is not None
            convo.append({"role": "assistant", "content": None, "tool_calls": first.tool_calls})
            convo.extend(execute_tool_calls(first.tool_calls, {"add": lambda a: a + 1}))
            return (await client.chat(convo, tools=_TOOLS)).text

    _assert_two_turn_loop(bodies, asyncio.run(run()))


def test_a_sync_direct_client_speaks_responses_for_chat_and_stream():
    bodies: list[dict] = []
    tool_loop = _tool_loop_handler(bodies)

    def handler(request: httpx.Request) -> httpx.Response:
        if json.loads(request.content).get("stream"):
            return httpx.Response(
                200, content=_stream_body("po", "ng"), headers={"content-type": "text/event-stream"}
            )
        return tool_loop(request)

    with DirectClient(
        base_url="https://x/v1",
        model="m",
        api_key="k",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        api="responses",
    ) as client:
        convo = [{"role": "user", "content": "1+1?"}]
        first = client.chat(convo, tools=_TOOLS)
        assert first.tool_calls is not None
        convo.append({"role": "assistant", "content": None, "tool_calls": first.tool_calls})
        convo.extend(execute_tool_calls(first.tool_calls, {"add": lambda a: a + 1}))
        _assert_two_turn_loop(bodies, client.chat(convo, tools=_TOOLS).text)
        assert list(client.stream("ping")) == ["po", "ng"]


def test_a_direct_client_refuses_an_unknown_api():
    with pytest.raises(ValueError, match="unknown provider api 'soap'"):
        DirectClient(base_url="https://x/v1", model="m", api_key="k", api="soap")


def test_a_direct_call_on_responses_sends_verbosity_under_text():
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json=_response(_message("ok")))

    with DirectClient(
        base_url="https://x/v1",
        model="m",
        api_key="k",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        api="responses",
    ) as client:
        assert client.ask("hi", params={"verbosity": "low"}).text == "ok"
    assert bodies[0]["text"] == {"verbosity": "low"}
    assert "verbosity" not in bodies[0]
