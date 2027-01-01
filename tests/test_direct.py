"""Tests for the direct single-model client — mocked httpx transport, no network."""

import asyncio
import gc
import json

import httpx
import pytest

from llmbroker.chat import NO_DELTA
from llmbroker.direct import AsyncDirectClient, DirectClient, DirectResult
from llmbroker.exceptions import (
    AuthError,
    InvalidProviderResponseError,
    LLMRequestError,
    LLMTimeoutError,
    ProviderError,
    RateLimitError,
)
from llmbroker.models import Usage


def _ok_body(content="hi", usage=None) -> dict:
    body: dict = {"choices": [{"message": {"role": "assistant", "content": content}}]}
    if usage is not None:
        body["usage"] = usage
    return body


def _async_client(handler, **kwargs) -> AsyncDirectClient:
    transport = httpx.MockTransport(handler)
    return AsyncDirectClient(
        base_url="https://api.example.com/v1",
        model="m",
        api_key="k",
        client=httpx.AsyncClient(transport=transport, timeout=1.0),
        **kwargs,
    )


def _sync_client(handler, **kwargs) -> DirectClient:
    transport = httpx.MockTransport(handler)
    return DirectClient(
        base_url="https://api.example.com/v1",
        model="m",
        api_key="k",
        client=httpx.Client(transport=transport, timeout=1.0),
        **kwargs,
    )


# --------------------------------------------------------------------------- #
# async ask
# --------------------------------------------------------------------------- #


def test_async_ask_returns_text_and_usage():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_ok_body("hello", usage={"total_tokens": 7}))

    async def run():
        client = _async_client(handler)
        result = await client.ask("hi")
        await client.aclose()
        return result

    result = asyncio.run(run())
    assert isinstance(result, DirectResult)
    assert result.text == "hello"
    assert result.usage is not None
    assert result.usage.total_tokens == 7


def test_async_ask_sends_correct_request():
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers["Authorization"]
        return httpx.Response(200, json=_ok_body())

    async def run():
        client = _async_client(handler)
        await client.ask("hi")
        await client.aclose()

    asyncio.run(run())
    assert seen["url"] == "https://api.example.com/v1/chat/completions"
    assert seen["auth"] == "Bearer k"


def test_async_ask_401_raises_auth_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": "bad key"})

    async def run():
        client = _async_client(handler)
        with pytest.raises(AuthError) as exc_info:
            await client.ask("hi")
        await client.aclose()
        return exc_info.value

    err = asyncio.run(run())
    assert err.status == 401
    assert "bad key" in (err.detail or "")


def test_async_ask_429_raises_rate_limit_with_retry_after():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"Retry-After": "12"}, json={"error": "slow down"})

    async def run():
        client = _async_client(handler)
        with pytest.raises(RateLimitError) as exc_info:
            await client.ask("hi")
        await client.aclose()
        return exc_info.value

    err = asyncio.run(run())
    assert err.status == 429
    assert err.retry_after == 12


def test_async_ask_500_raises_provider_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="boom")

    async def run():
        client = _async_client(handler)
        with pytest.raises(ProviderError) as exc_info:
            await client.ask("hi")
        await client.aclose()
        return exc_info.value

    err = asyncio.run(run())
    assert type(err) is ProviderError
    assert err.status == 500


@pytest.mark.parametrize(
    ("response", "snippet"),
    [
        (httpx.Response(200, text="<html>gateway</html>"), "gateway"),
        (httpx.Response(200, json={"error": {"message": "quota exceeded"}}), "quota exceeded"),
    ],
    ids=["invalid_json", "no_choices"],
)
def test_async_ask_garbage_200_raises_a_typed_error(response, snippet):
    """No failover here by design, but the error is still one of ours: a raw
    JSONDecodeError or KeyError out of a public call is not in the contract."""

    async def run():
        client = _async_client(lambda request: response)
        with pytest.raises(InvalidProviderResponseError) as exc_info:
            await client.ask("hi")
        await client.aclose()
        return exc_info.value

    err = asyncio.run(run())
    assert isinstance(err, LLMRequestError)
    assert err.model == "m"
    assert snippet in err.detail


def test_sync_ask_garbage_200_raises_a_typed_error():
    client = _sync_client(lambda request: httpx.Response(200, text="not json at all"))
    with pytest.raises(InvalidProviderResponseError):
        client.ask("hi")
    client.close()


def test_error_status_with_a_non_json_body_still_maps_to_the_status_error():
    """The status wins over the body: an HTML 503 page is a provider error, not an
    unparseable completion."""
    client = _sync_client(lambda request: httpx.Response(503, text="<html>down</html>"))
    with pytest.raises(RateLimitError) as exc_info:
        client.ask("hi")
    client.close()
    assert exc_info.value.status == 503


def test_async_ask_timeout_raises_llm_timeout():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    async def run():
        client = _async_client(handler)
        with pytest.raises(LLMTimeoutError):
            await client.ask("hi")
        await client.aclose()

    asyncio.run(run())


# --------------------------------------------------------------------------- #
# async stream
# --------------------------------------------------------------------------- #

_SSE = (
    b'data: {"choices": [{"delta": {"content": "Hel"}}]}\n\n'
    b'data: {"choices": [{"delta": {"content": "lo"}}]}\n\n'
    b'data: {"choices": [], "usage": {"total_tokens": 3}}\n\n'
    b"data: [DONE]\n\n"
)


def test_async_stream_yields_deltas():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=_SSE, headers={"content-type": "text/event-stream"})

    async def run():
        client = _async_client(handler)
        deltas = [d async for d in client.stream("hi")]
        await client.aclose()
        return deltas

    deltas = asyncio.run(run())
    assert deltas == ["Hel", "lo"]
    assert "".join(deltas) == "Hello"


def test_async_stream_sets_stream_flag():
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        import json

        seen["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            content=b'data: {"choices": [{"delta": {"content": "x"}}]}\n\ndata: [DONE]\n\n',
        )

    async def run():
        client = _async_client(handler)
        _ = [d async for d in client.stream("hi")]
        await client.aclose()

    asyncio.run(run())
    assert seen["body"]["stream"] is True


# --------------------------------------------------------------------------- #
# sync ask
# --------------------------------------------------------------------------- #


def test_sync_ask_returns_text():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_ok_body("sync-hi"))

    with _sync_client(handler) as client:
        result = client.ask("hi")
    assert result.text == "sync-hi"


def test_sync_ask_403_raises_auth_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, text="nope")

    with _sync_client(handler) as client, pytest.raises(AuthError):
        client.ask("hi")


def test_sync_ask_timeout_raises_llm_timeout():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("slow", request=request)

    with _sync_client(handler) as client, pytest.raises(LLMTimeoutError):
        client.ask("hi")


# --------------------------------------------------------------------------- #
# sync stream
# --------------------------------------------------------------------------- #


def test_sync_stream_yields_deltas_and_forwards_params():
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, content=_SSE, headers={"content-type": "text/event-stream"})

    with _sync_client(handler) as client:
        deltas = list(client.stream("hi", params={"temperature": 0.5}))

    assert deltas == ["Hel", "lo"]
    assert seen["body"]["temperature"] == 0.5
    assert seen["body"]["stream"] is True
    assert seen["body"]["stream_options"] == {"include_usage": True}


# --------------------------------------------------------------------------- #
# input surface + error hierarchy
# --------------------------------------------------------------------------- #


def test_messages_passthrough():
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        import json

        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json=_ok_body())

    async def run():
        client = _async_client(handler)
        await client.ask(messages=[{"role": "system", "content": "s"}])
        await client.aclose()

    asyncio.run(run())
    assert seen["body"]["messages"] == [{"role": "system", "content": "s"}]


def test_prompt_and_messages_both_is_error():
    async def run():
        client = _async_client(lambda request: httpx.Response(200, json=_ok_body()))
        with pytest.raises(ValueError, match="exactly one"):
            await client.ask("hi", messages=[{"role": "user", "content": "x"}])
        await client.aclose()

    asyncio.run(run())


def test_neither_prompt_nor_messages_is_error():
    async def run():
        client = _async_client(lambda request: httpx.Response(200, json=_ok_body()))
        with pytest.raises(ValueError, match="exactly one"):
            await client.ask()
        await client.aclose()

    asyncio.run(run())


def test_error_hierarchy():
    assert issubclass(AuthError, ProviderError)
    assert issubclass(RateLimitError, ProviderError)
    assert issubclass(ProviderError, LLMRequestError)
    assert issubclass(LLMTimeoutError, LLMRequestError)


def test_external_client_not_closed_on_aclose():
    external = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json=_ok_body())),
        timeout=1.0,
    )

    async def run():
        client = AsyncDirectClient(base_url="https://x/v1", model="m", api_key="k", client=external)
        await client.ask("hi")
        await client.aclose()
        closed = external.is_closed
        await external.aclose()
        return closed

    assert asyncio.run(run()) is False


# --------------------------------------------------------------------------- #
# request parameters
# --------------------------------------------------------------------------- #


def test_async_ask_forwards_params():
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json=_ok_body())

    async def run():
        client = _async_client(handler)
        await client.ask("hi", params={"temperature": 0, "reasoning_effort": "low"})
        await client.aclose()

    asyncio.run(run())
    assert seen["body"]["temperature"] == 0
    assert seen["body"]["reasoning_effort"] == "low"


def test_async_stream_forwards_params_and_keeps_streaming_keys():
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, content=_SSE, headers={"content-type": "text/event-stream"})

    async def run():
        client = _async_client(handler)
        _ = [d async for d in client.stream("hi", params={"temperature": 0.5})]
        await client.aclose()

    asyncio.run(run())
    assert seen["body"]["temperature"] == 0.5
    assert seen["body"]["stream"] is True
    assert seen["body"]["stream_options"] == {"include_usage": True}


def test_sync_ask_forwards_params():
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json=_ok_body())

    client = _sync_client(handler)
    client.ask("hi", params={"max_tokens": 16})
    client.close()
    assert seen["body"]["max_tokens"] == 16


def test_reserved_param_raises_before_any_request():
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(200, json=_ok_body())

    async def run():
        client = _async_client(handler)
        with pytest.raises(ValueError, match="'model'"):
            await client.ask("hi", params={"model": "someone-elses"})
        with pytest.raises(ValueError, match="'stream'"):
            _ = [d async for d in client.stream("hi", params={"stream": False})]
        await client.aclose()

    asyncio.run(run())

    sync = _sync_client(handler)
    with pytest.raises(ValueError, match="'messages'"):
        sync.ask("hi", params={"messages": []})
    sync.close()

    assert calls == []


# --------------------------------------------------------------------------- #
# chat with tools
# --------------------------------------------------------------------------- #

_TOOLS = [
    {
        "type": "function",
        "function": {"name": "add", "parameters": {"type": "object", "properties": {}}},
    },
]
_TOOL_CALLS = [{"id": "c1", "type": "function", "function": {"name": "add", "arguments": "{}"}}]


def _tool_calls_body() -> dict:
    message = {"role": "assistant", "content": None, "tool_calls": _TOOL_CALLS}
    return {"choices": [{"message": message}], "usage": {"total_tokens": 4}}


def test_async_chat_sends_tools_with_tool_choice_and_returns_tool_calls():
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json=_tool_calls_body())

    async def run():
        client = _async_client(handler)
        result = await client.chat([{"role": "user", "content": "1+2?"}], tools=_TOOLS)
        await client.aclose()
        return result

    result = asyncio.run(run())
    assert seen["body"]["tools"] == _TOOLS
    assert seen["body"]["tool_choice"] == "auto"
    assert seen["body"]["messages"] == [{"role": "user", "content": "1+2?"}]
    assert result.tool_calls == _TOOL_CALLS
    assert result.usage.total_tokens == 4


def test_a_tool_calls_only_reply_is_an_answer_not_an_empty_one():
    """No text and tool calls is a reply the caller acts on — only no text and no
    tool calls is the empty answer a direct call raises on."""
    client = _sync_client(lambda request: httpx.Response(200, json=_tool_calls_body()))
    result = client.chat([{"role": "user", "content": "1+2?"}], tools=_TOOLS)
    client.close()
    assert (result.text, result.tool_calls) == ("", _TOOL_CALLS)


def test_sync_chat_sends_tools_and_forwards_params_and_timeout():
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        seen["timeout"] = request.extensions["timeout"]
        return httpx.Response(200, json=_ok_body("3"))

    client = _sync_client(handler)
    result = client.chat(
        [{"role": "user", "content": "1+2?"}],
        tools=_TOOLS,
        timeout=0.5,
        params={"tool_choice": "required"},
    )
    client.close()
    assert seen["body"]["tools"] == _TOOLS
    assert seen["body"]["tool_choice"] == "required"
    assert seen["timeout"]["read"] == 0.5
    assert (result.text, result.tool_calls) == ("3", None)


def test_chat_without_tools_sends_no_tool_keys():
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json=_ok_body())

    async def run():
        client = _async_client(handler)
        await client.chat([{"role": "user", "content": "hi"}])
        await client.aclose()

    asyncio.run(run())
    assert "tools" not in seen["body"]
    assert "tool_choice" not in seen["body"]


_NEEDS = {"reasoning_effort": "none"}
_SSE_OK = b'data: {"choices": [{"delta": {"content": "ok"}}]}\n\ndata: [DONE]\n\n'


def _bodies() -> tuple[list[dict], object]:
    """A provider that records every request body and answers each in the shape asked."""
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        bodies.append(body)
        if body.get("stream"):
            return httpx.Response(
                200, content=_SSE_OK, headers={"content-type": "text/event-stream"}
            )
        return httpx.Response(200, json=_ok_body())

    return bodies, handler


def test_async_client_tool_params_ride_a_chat_with_tools_only():
    bodies, handler = _bodies()

    async def run():
        client = _async_client(handler, tool_params=_NEEDS)
        await client.chat([{"role": "user", "content": "1+2?"}], tools=_TOOLS)
        await client.chat([{"role": "user", "content": "hi"}])
        await client.ask("hi")
        assert [delta async for delta in client.stream("hi")] == ["ok"]
        await client.aclose()

    asyncio.run(run())
    assert [b.get("reasoning_effort") for b in bodies] == ["none", None, None, None]
    assert bodies[0]["tools"] == _TOOLS


def test_sync_client_tool_params_ride_a_chat_with_tools_only():
    bodies, handler = _bodies()
    client = _sync_client(handler, tool_params=_NEEDS)
    client.chat([{"role": "user", "content": "1+2?"}], tools=_TOOLS)
    client.chat([{"role": "user", "content": "hi"}])
    client.ask("hi")
    client.close()
    assert [b.get("reasoning_effort") for b in bodies] == ["none", None, None]


def test_a_callers_params_win_over_the_clients_tool_params():
    bodies, handler = _bodies()
    client = _sync_client(handler, tool_params=_NEEDS)
    client.chat([], tools=_TOOLS, params={"reasoning_effort": "low"})
    client.close()

    async def run():
        async_client = _async_client(handler, tool_params=_NEEDS)
        await async_client.chat([], tools=_TOOLS, params={"reasoning_effort": "low"})
        await async_client.aclose()

    asyncio.run(run())
    assert [b["reasoning_effort"] for b in bodies] == ["low", "low"]


def test_chat_refuses_tools_passed_as_a_param():
    client = _sync_client(lambda request: httpx.Response(200, json=_ok_body()))
    with pytest.raises(ValueError, match="'tools'"):
        client.chat([], params={"tools": _TOOLS})
    client.close()


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(500, text="boom"),
        httpx.Response(200, json={"choices": [{"message": {"role": "assistant"}}]}),
    ],
    ids=["provider_error", "empty_answer"],
)
def test_async_chat_raises_like_ask(response):
    async def run():
        client = _async_client(lambda request: response)
        with pytest.raises(LLMRequestError):
            await client.chat([{"role": "user", "content": "hi"}], tools=_TOOLS)
        await client.aclose()

    asyncio.run(run())


def test_async_chat_timeout_raises_llm_timeout():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    async def run():
        client = _async_client(handler)
        with pytest.raises(LLMTimeoutError):
            await client.chat([{"role": "user", "content": "hi"}], tools=_TOOLS)
        await client.aclose()

    asyncio.run(run())


# --------------------------------------------------------------------------- #
# usage on a stream
# --------------------------------------------------------------------------- #


def _event(payload: dict) -> bytes:
    return b"data: " + json.dumps(payload).encode() + b"\n\n"


def _chat_delta(text: str, usage: dict | None = None) -> bytes:
    chunk: dict = {"choices": [{"delta": {"content": text}}]}
    return _event(chunk if usage is None else {**chunk, "usage": usage})


def _chat_usage(**usage) -> bytes:
    return _event({"choices": [], "usage": usage})


_DONE = b"data: [DONE]\n\n"

# One answer on each wire: a text delta, then a final event with the usage and no text.
_WIRES = {
    "chat": (
        [
            _chat_delta("Hi"),
            _chat_usage(
                prompt_tokens=5,
                completion_tokens=4,
                total_tokens=9,
                completion_tokens_details={"reasoning_tokens": 3},
            ),
            _DONE,
        ],
        Usage(5, 4, 9, {"completion_tokens_details": {"reasoning_tokens": 3}}),
    ),
    "responses": (
        [
            _event({"type": "response.output_text.delta", "delta": "Hi"}),
            _event(
                {
                    "type": "response.completed",
                    "response": {
                        "status": "completed",
                        "output": [],
                        "usage": {
                            "input_tokens": 5,
                            "output_tokens": 4,
                            "total_tokens": 9,
                            "output_tokens_details": {"reasoning_tokens": 3},
                        },
                    },
                },
            ),
        ],
        Usage(5, 4, 9, {"output_tokens_details": {"reasoning_tokens": 3}}),
    ),
}


class _Events(httpx.AsyncByteStream, httpx.SyncByteStream):
    """A provider's body, one event per read, counting how many were pulled. An exception
    among the events is raised at its turn."""

    def __init__(self, *events: bytes | Exception) -> None:
        self._events = events
        self.pulled = 0
        self.closed = False

    def __iter__(self):
        for event in self._events:
            self.pulled += 1
            if isinstance(event, Exception):
                raise event
            yield event

    async def __aiter__(self):
        for event in self:
            yield event

    def close(self) -> None:
        self.closed = True

    async def aclose(self) -> None:
        self.closed = True


class _Pulls:
    """One direct stream driven the same way on either facade."""

    def __init__(self, facade: str, handler, **kwargs) -> None:
        self._sync = facade == "sync"
        self._loop = asyncio.new_event_loop()
        self.client = (_sync_client if self._sync else _async_client)(handler, **kwargs)
        self.stream = self.client.stream("hi")

    def pull(self, stream=None) -> str:
        stream = self.stream if stream is None else stream
        return next(stream) if self._sync else self._loop.run_until_complete(anext(stream))

    def drain(self) -> list[str]:
        seen = []
        while True:
            try:
                seen.append(self.pull())
            except (StopIteration, StopAsyncIteration):
                return seen

    def close(self) -> None:
        if self._sync:
            self.stream.close()
        else:
            self._loop.run_until_complete(self.stream.aclose())

    def __enter__(self) -> "_Pulls":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
        if self._sync:
            self.client.close()
        else:
            self._loop.run_until_complete(self.client.aclose())
        self._loop.run_until_complete(self._loop.shutdown_asyncgens())
        self._loop.close()


def _serving(*bodies: _Events):
    left = list(bodies)

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, stream=left.pop(0), headers={"content-type": "text/event-stream"}
        )

    return handler


both_facades = pytest.mark.parametrize("facade", ["async", "sync"])
both_wires = pytest.mark.parametrize("api", list(_WIRES))

_RESPONSES_NAMES = {"prompt_tokens": "input_tokens", "completion_tokens": "output_tokens"}


def _delta(api: str, text: str) -> bytes:
    if api == "chat":
        return _chat_delta(text)
    return _event({"type": "response.output_text.delta", "delta": text})


def _report(api: str, **usage) -> bytes:
    """An event of this wire carrying token counts and no text."""
    if api == "chat":
        return _chat_usage(**usage)
    named = {_RESPONSES_NAMES.get(name, name): count for name, count in usage.items()}
    response = {"status": "completed", "output": [], "usage": named}
    return _event({"type": "response.completed", "response": response})


@both_facades
@pytest.mark.parametrize("api", list(_WIRES))
def test_a_stream_reports_the_usage_of_its_final_event(facade, api):
    events, expected = _WIRES[api]
    with _Pulls(facade, _serving(_Events(*events)), api=api) as pulls:
        assert pulls.stream.usage is None
        assert pulls.pull() == "Hi"
        assert pulls.stream.usage is None
        assert pulls.drain() == []
        assert pulls.stream.usage == expected


@both_facades
def test_a_stream_nobody_reported_usage_on_says_so(facade):
    with _Pulls(facade, _serving(_Events(_chat_delta("Hi"), _DONE))) as pulls:
        assert pulls.drain() == ["Hi"]
        assert pulls.stream.usage is None


@both_facades
def test_two_interleaved_streams_of_one_client_keep_their_own_usage(facade):
    bodies = [
        _Events(_chat_delta(name), _chat_usage(total_tokens=total), _chat_delta(name), _DONE)
        for name, total in (("a", 1), ("b", 2))
    ]
    with _Pulls(facade, _serving(*bodies)) as pulls:
        other = pulls.client.stream("hi")
        assert (pulls.pull(), pulls.pull(other)) == ("a", "b")
        assert (pulls.pull(), other.usage) == ("a", None)
        assert pulls.stream.usage == Usage(total_tokens=1)
        assert pulls.pull(other) == "b"
        assert (pulls.stream.usage, other.usage) == (Usage(total_tokens=1), Usage(total_tokens=2))
        with pytest.raises((StopIteration, StopAsyncIteration)):
            pulls.pull(other)


@both_facades
def test_an_error_reported_after_text_raises_the_typed_error(facade):
    reported = b'data: {"error": {"message": "overloaded"}, "usage": {"total_tokens": 3}}\n\n'
    with _Pulls(facade, _serving(_Events(_chat_delta("a"), reported, _DONE))) as pulls:
        assert pulls.pull() == "a"
        with pytest.raises(InvalidProviderResponseError) as exc_info:
            pulls.pull()
        assert exc_info.value.model == "m"
        assert "overloaded" in (exc_info.value.detail or "")
        assert pulls.stream.usage == Usage(total_tokens=3)


@both_facades
def test_closing_before_the_first_pull_sends_nothing(facade):
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, content=_SSE)

    with _Pulls(facade, handler) as pulls:
        pulls.close()
        assert pulls.drain() == []
        assert (sent, pulls.stream.usage) == ([], None)


def test_usage_stays_readable_after_a_cancelled_pull():
    waiting = asyncio.Event()

    async def body():
        yield _chat_delta("a", {"total_tokens": 3})
        waiting.set()
        await asyncio.Event().wait()

    async def run():
        client = _async_client(lambda _r: httpx.Response(200, content=body()))
        stream = client.stream("hi")
        assert await anext(stream) == "a"
        pull = asyncio.ensure_future(anext(stream))
        await waiting.wait()
        pull.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pull
        await client.aclose()
        return stream.usage

    assert asyncio.run(run()) == Usage(total_tokens=3)


@both_facades
@both_wires
def test_repeated_reports_are_cumulative_and_a_partial_one_erases_nothing(facade, api):
    details = {"cached_tokens": 2}
    body = _Events(
        _report(api, prompt_tokens=5, completion_tokens=1, prompt_tokens_details=details),
        _delta(api, "a"),
        _report(api, completion_tokens=2),
        _delta(api, "b"),
        _DONE,
    )
    with _Pulls(facade, _serving(body), api=api) as pulls:
        assert pulls.pull() == "a"
        assert pulls.stream.usage == Usage(5, 1, None, {"prompt_tokens_details": details})
        assert pulls.drain() == ["b"]
        assert pulls.stream.usage == Usage(5, 2, None, {"prompt_tokens_details": details})


@both_facades
@both_wires
@pytest.mark.parametrize("reported", [None, {"total_tokens": 3}])
def test_a_stream_refused_as_empty_carries_what_it_spent(facade, api, reported):
    """A well-formed stream carrying no delta is no answer, and direct has nothing to
    fail over to — so it raises, diagnosed apart from a body that is not a stream."""
    body = _Events(_delta(api, ""), _report(api, **(reported or {})), _DONE)
    expected = reported and Usage(**reported)
    with _Pulls(facade, _serving(body), api=api) as pulls:
        with pytest.raises(InvalidProviderResponseError) as exc_info:
            pulls.pull()
        assert exc_info.value.model == "m"
        assert exc_info.value.detail == NO_DELTA
        assert (exc_info.value.usage, pulls.stream.usage) == (expected, expected)
        assert body.closed


_NOT_A_STREAM = "no chat-completion chunks decoded"


@both_facades
@pytest.mark.parametrize(
    ("api", "body", "content_type", "detail"),
    [
        ("chat", b"<html>502 from your proxy</html>", "text/html", _NOT_A_STREAM),
        ("responses", b"<html>502 from your proxy</html>", "text/html", _NOT_A_STREAM),
        ("chat", json.dumps(_ok_body()).encode(), "application/json", _NOT_A_STREAM),
        ("responses", b'{"output": []}', "application/json", _NOT_A_STREAM),
        (
            "chat",
            _event({"error": {"message": "upstream rate limit"}}) + _DONE,
            "text/event-stream",
            "upstream rate limit",
        ),
        (
            "responses",
            _event({"type": "error", "message": "upstream rate limit"}),
            "text/event-stream",
            _NOT_A_STREAM,
        ),
    ],
)
def test_a_garbage_200_raises_instead_of_yielding_nothing(facade, api, body, content_type, detail):
    """A proxy error page, a provider ignoring `stream`, an SSE-framed error payload:
    `ask` raises on all three, so a stream must not hand back a silent empty answer."""

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=body, headers={"content-type": content_type})

    with _Pulls(facade, handler, api=api) as pulls:
        with pytest.raises(InvalidProviderResponseError) as exc_info:
            pulls.pull()
        assert exc_info.value.model == "m"
        assert detail in (exc_info.value.detail or "")


@both_facades
@both_wires
@pytest.mark.parametrize(
    ("status", "headers", "error"),
    [
        (401, {}, AuthError),
        (403, {}, AuthError),
        (429, {"Retry-After": "7"}, RateLimitError),
        (500, {}, ProviderError),
    ],
)
def test_an_error_status_raises_at_the_first_pull(facade, api, status, headers, error):
    """Nothing is sent until the first pull, which is where the status error surfaces —
    typed as ``ask`` types it."""
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(status, headers=headers, json={"error": "no"})

    with _Pulls(facade, handler, api=api) as pulls:
        assert sent == []
        with pytest.raises(error) as exc_info:
            pulls.pull()
        assert type(exc_info.value) is error
        assert exc_info.value.status == status
        assert "no" in (exc_info.value.detail or "")
        if isinstance(exc_info.value, RateLimitError):
            assert exc_info.value.retry_after == 7
        assert (len(sent), pulls.stream.usage) == (1, None)


@both_facades
@both_wires
def test_a_stream_that_times_out_before_answering_raises_llm_timeout(facade, api):
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    with _Pulls(facade, handler, api=api) as pulls:
        with pytest.raises(LLMTimeoutError):
            pulls.pull()
        assert pulls.stream.usage is None


@both_facades
@both_wires
@pytest.mark.parametrize(
    ("failure", "error"),
    [
        (httpx.ReadError("dropped"), httpx.ReadError),
        (httpx.ReadTimeout("slow"), LLMTimeoutError),
    ],
    ids=["dropped", "timeout"],
)
def test_usage_stays_readable_after_a_failure_mid_stream(facade, api, failure, error):
    body = _Events(_delta(api, "a"), _report(api, total_tokens=3), failure)
    with _Pulls(facade, _serving(body), api=api) as pulls:
        assert pulls.pull() == "a"
        with pytest.raises(error):
            pulls.pull()
        assert pulls.stream.usage == Usage(total_tokens=3)
        assert body.closed


@both_facades
@both_wires
@pytest.mark.parametrize("reported", [None, {"total_tokens": 3}])
def test_an_early_close_keeps_the_last_report_and_reads_no_further_event(facade, api, reported):
    before = [_report(api, **reported)] if reported else []
    body = _Events(
        *before,
        _delta(api, "a"),
        _delta(api, "b"),
        _report(api, total_tokens=9),
        _DONE,
    )
    with _Pulls(facade, _serving(body), api=api) as pulls:
        assert pulls.pull() == "a"
        assert not body.closed
        pulls.close()
        pulls.close()
        assert (body.pulled, body.closed) == (len(before) + 1, True)
        assert pulls.stream.usage == (reported and Usage(**reported))
        assert pulls.drain() == []


@both_facades
def test_usage_reported_on_a_text_chunk_is_readable_as_soon_as_that_text(facade):
    """Only the chat wire carries both in one event."""
    body = _Events(_chat_delta("a", {"total_tokens": 3}), _chat_delta("b"), _DONE)
    with _Pulls(facade, _serving(body)) as pulls:
        assert pulls.pull() == "a"
        assert pulls.stream.usage == Usage(total_tokens=3)
        pulls.close()
        assert pulls.stream.usage == Usage(total_tokens=3)


@both_wires
def test_dropping_a_sync_stream_closes_the_response_without_the_garbage_collector(api):
    """A generator holding the stream object would make a cycle, and the provider would
    keep writing until the collector ran."""
    body = _Events(_delta(api, "a"), _delta(api, "b"), _DONE)
    gc.disable()
    try:
        with _sync_client(_serving(body), api=api) as client:
            stream = client.stream("hi")
            assert next(stream) == "a"
            assert not body.closed
            del stream
            assert (body.closed, body.pulled) == (True, 1)
    finally:
        gc.enable()


@both_wires
def test_dropping_an_async_stream_closes_the_response_without_the_garbage_collector(api):
    """The event loop closes a dropped generator, but only once nothing refers to it."""

    class _Body(_Events):
        def __init__(self, *events: bytes) -> None:
            super().__init__(*events)
            self.released = asyncio.Event()

        async def aclose(self) -> None:
            await super().aclose()
            self.released.set()

    async def run():
        body = _Body(_delta(api, "a"), _delta(api, "b"), _DONE)
        client = _async_client(_serving(body), api=api)
        stream = client.stream("hi")
        assert await anext(stream) == "a"
        assert not body.closed
        del stream
        await asyncio.wait_for(body.released.wait(), 1.0)
        await client.aclose()
        return body.closed, body.pulled

    gc.disable()
    try:
        assert asyncio.run(run()) == (True, 1)
    finally:
        gc.enable()


@pytest.mark.parametrize("method", ["ask", "chat"])
@pytest.mark.parametrize("spent", [{"total_tokens": 4}, None])
def test_a_refused_empty_answer_carries_what_it_spent(method, spent):
    argument = "hi" if method == "ask" else [{"role": "user", "content": "hi"}]
    expected = spent and Usage(**spent)

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_ok_body("", usage=spent))

    async def run():
        client = _async_client(handler)
        with pytest.raises(InvalidProviderResponseError) as exc_info:
            await getattr(client, method)(argument)
        await client.aclose()
        return exc_info.value

    assert asyncio.run(run()).usage == expected
    with _sync_client(handler) as client, pytest.raises(InvalidProviderResponseError) as sync_info:
        getattr(client, method)(argument)
    assert sync_info.value.usage == expected
