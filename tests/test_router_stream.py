"""Pool streaming: failover before the first delta, no failover after it."""

import asyncio
import json
import time
from contextlib import aclosing
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from support import CLOCK_SLACK, make_ring

from llmbroker.broker import verdict as verdict_module
from llmbroker.broker.broker import AsyncBroker
from llmbroker.broker.llms import AsyncLLMs
from llmbroker.broker.options import CallOptions
from llmbroker.broker.pool import LLMPool
from llmbroker.broker.result import CallReceipt
from llmbroker.broker.router import Router
from llmbroker.direct import AsyncDirectClient
from llmbroker.exceptions import (
    InvalidProviderResponseError,
    LLMTimeoutError,
    NoLLMAvailableError,
    ProviderError,
    StreamInterruptedError,
    StreamReplacementError,
)
from llmbroker.models import CallStatus, LifecyclePhase, LLMConfig, Usage
from llmbroker.standalone.registry import Registry
from llmbroker.standalone.secrets import DictSecrets
from llmbroker.standalone.store import FileStore


class _RecordingStore:
    def __init__(self) -> None:
        self.calls: list = []

    async def record(self, call):
        self.calls.append(call)

    async def record_quality(self, call_id, score, *, scope=None):
        pass


def _cfg(name: str, host: str) -> LLMConfig:
    return LLMConfig(name=name, base_url=f"https://{host}/v1", model="m", api_key_ref="K")


async def _pool(*cfgs: LLMConfig) -> LLMPool:
    pool = LLMPool()
    for cfg in cfgs:
        await pool.add(cfg)
    return pool


def _sse(*deltas: str) -> bytes:
    body = b"".join(
        b'data: {"choices": [{"delta": {"content": "%s"}}]}\n\n' % d.encode() for d in deltas
    )
    return body + b'data: {"choices": [], "usage": {"total_tokens": 7}}\n\n' + b"data: [DONE]\n\n"


def _mount(router: Router, handler) -> None:
    router._http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=5.0)


def _stream(router: Router, **kwargs):
    """One routed stream over a throwaway receipt, for tests reading only the deltas."""
    return router.stream(
        make_ring(), [{"role": "user", "content": "hi"}], CallReceipt(), CallOptions(**kwargs)
    )


async def _drain(router: Router, **kwargs) -> list[str]:
    async with aclosing(_stream(router, **kwargs)) as stream:
        return [d async for d in stream]


# --------------------------------------------------------------------------- #
# happy path
# --------------------------------------------------------------------------- #


def test_stream_yields_deltas_and_journals_one_ok_row():
    store = _RecordingStore()

    async def run():
        pool = await _pool(_cfg("a", "a"))
        router = Router(pool, store)
        _mount(
            router,
            lambda _r: httpx.Response(
                200,
                content=_sse("Hel", "lo"),
                headers={"content-type": "text/event-stream"},
            ),
        )
        return await _drain(router, operation="write")

    assert asyncio.run(run()) == ["Hel", "lo"]
    (row,) = store.calls
    assert (row.llm_name, row.status, row.operation) == ("a", CallStatus.OK, "write")
    assert row.usage.total_tokens == 7  # final usage chunk is journaled
    assert row.latency_ms is not None


def test_stream_arrives_incrementally():
    """Each delta reaches the consumer before the next one is produced."""
    released = asyncio.Event()

    async def body():
        yield b'data: {"choices": [{"delta": {"content": "one"}}]}\n\n'
        await released.wait()
        yield b'data: {"choices": [{"delta": {"content": "two"}}]}\n\n'
        yield b"data: [DONE]\n\n"

    async def run():
        pool = await _pool(_cfg("a", "a"))
        router = Router(pool, _RecordingStore())
        _mount(
            router,
            lambda _r: httpx.Response(
                200, content=body(), headers={"content-type": "text/event-stream"}
            ),
        )
        seen: list[str] = []
        async for delta in _stream(router):
            seen.append(delta)
            released.set()  # only reached if "one" arrived without "two" being ready
        return seen

    assert asyncio.run(run()) == ["one", "two"]


# --------------------------------------------------------------------------- #
# failover before the first delta
# --------------------------------------------------------------------------- #


def test_stream_fails_over_on_429_before_first_delta():
    store = _RecordingStore()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "a":
            return httpx.Response(429, text="slow down")
        return httpx.Response(
            200, content=_sse("ok"), headers={"content-type": "text/event-stream"}
        )

    async def run():
        pool = await _pool(_cfg("a", "a"), _cfg("b", "b"))
        router = Router(pool, store)
        _mount(router, handler)
        deltas = await _drain(router)
        return deltas, pool

    deltas, pool = asyncio.run(run())
    assert deltas == ["ok"]
    statuses = [(c.llm_name, c.status) for c in store.calls]
    assert statuses == [("a", CallStatus.RATE_LIMITED), ("b", CallStatus.OK)]
    assert store.calls[0].cooldown_until is not None  # the 429 cooled 'a' down


def test_stream_fails_over_on_transport_error_before_first_delta():
    store = _RecordingStore()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "a":
            raise httpx.ConnectError("boom")
        return httpx.Response(
            200, content=_sse("ok"), headers={"content-type": "text/event-stream"}
        )

    async def run():
        pool = await _pool(_cfg("a", "a"), _cfg("b", "b"))
        router = Router(pool, store)
        _mount(router, handler)
        return await _drain(router)

    assert asyncio.run(run()) == ["ok"]
    assert [c.llm_name for c in store.calls] == ["a", "b"]


def test_stream_raises_when_every_candidate_fails():
    async def run():
        pool = await _pool(_cfg("a", "a"), _cfg("b", "b"))
        router = Router(pool, _RecordingStore())
        _mount(router, lambda _r: httpx.Response(503, text="down"))
        with pytest.raises(NoLLMAvailableError):
            await _drain(router, wait=0.5)

    asyncio.run(run())


def test_a_stream_that_says_nothing_for_the_whole_budget_is_cooled():
    """No delta for the whole budget is silence, not slowness: the caller still gets its
    own expired wait, and the model is cooled like any other failed attempt."""
    store = _RecordingStore()

    async def body():
        await asyncio.sleep(5)
        yield b'data: {"choices": [{"delta": {"content": "late"}}]}\n\n'

    async def run():
        pool = await _pool(_cfg("a", "a"))
        router = Router(pool, store)
        _mount(
            router,
            lambda _r: httpx.Response(
                200, content=body(), headers={"content-type": "text/event-stream"}
            ),
        )
        with pytest.raises(NoLLMAvailableError) as excinfo:
            await _drain(router, wait=0.2)
        return excinfo.value, pool

    exc, pool = asyncio.run(run())
    assert exc.reason == "timeout"
    assert pool.state("a").phase is LifecyclePhase.COOLING
    assert pool.state("a").fail_count == 1
    (row,) = store.calls
    assert row.status is CallStatus.ERROR
    assert row.cooldown_until is not None
    assert row.budget_ms is not None  # the miss still teaches ordering


def test_wait_does_not_bound_a_slow_consumer():
    """Once deltas flow, the budget is spent: a consumer that dawdles between them
    must not kill its own stream."""

    async def run():
        pool = await _pool(_cfg("a", "a"))
        router = Router(pool, _RecordingStore())
        _mount(
            router,
            lambda _r: httpx.Response(
                200,
                content=_sse("one", "two"),
                headers={"content-type": "text/event-stream"},
            ),
        )
        seen: list[str] = []
        async for delta in _stream(router, wait=0.3):
            seen.append(delta)
            await asyncio.sleep(0.25)  # well past the budget, between deltas
        return seen

    assert asyncio.run(run()) == ["one", "two"]


# --------------------------------------------------------------------------- #
# what a stream reports once it has nothing left to open
# --------------------------------------------------------------------------- #


def _cooling(status: int):
    """Every host fails and cools down, 'b' for half as long as 'a': what the stream
    reports must name the moment the pool is back, which is b's."""

    def handler(request: httpx.Request) -> httpx.Response:
        after = "30" if request.url.host == "b" else "60"
        return httpx.Response(status, text="busy", headers={"Retry-After": after})

    return handler


@pytest.mark.parametrize("kwargs", [{}, {"fastest_of": 2}], ids=["single", "raced"])
@pytest.mark.parametrize("status", [429, 503])
def test_a_cooling_pool_ends_a_stream_in_timeout_naming_when_it_is_back(status, kwargs):
    """A stream never reopens a model it has tried, so it ends as soon as every one of
    them has failed — but they come back by themselves, and that is what it reports."""

    async def run():
        pool = await _pool(_cfg("a", "a"), _cfg("b", "b"))
        router = Router(pool, _RecordingStore())
        _mount(router, _cooling(status))
        started = time.monotonic()
        with pytest.raises(NoLLMAvailableError) as excinfo:
            await _drain(router, **kwargs)
        return excinfo.value, time.monotonic() - started

    exc, elapsed = asyncio.run(run())
    assert exc.reason == "timeout"
    assert exc.retry_at is not None
    back_in = exc.retry_at - datetime.now(UTC)
    assert timedelta(seconds=20) < back_in < timedelta(seconds=40)  # b's return, not a's
    assert elapsed < 5  # no cooldown was waited out


@pytest.mark.parametrize("kwargs", [{}, {"fastest_of": 2}], ids=["single", "raced"])
def test_a_stream_opened_on_a_pool_cooling_past_its_budget_ends_at_once(kwargs):
    async def run():
        cfg = _cfg("a", "a")
        pool = await _pool(cfg)
        await pool.cool_down(cfg, 30)
        router = Router(pool, _RecordingStore())
        opened: list = []

        def handler(request: httpx.Request) -> httpx.Response:
            opened.append(request)
            return httpx.Response(503)

        _mount(router, handler)
        started = time.monotonic()
        with pytest.raises(NoLLMAvailableError) as excinfo:
            await _drain(router, wait=2.0, **kwargs)
        elapsed = time.monotonic() - started
        return excinfo.value, elapsed, opened, pool.state("a").cooldown_until

    exc, elapsed, opened, back_at = asyncio.run(run())
    assert (exc.reason, exc.retry_at) == ("timeout", back_at)
    assert elapsed < 1.0
    assert opened == []


def test_every_candidate_rejecting_the_request_raises_the_provider_error_on_a_stream():
    """A request every candidate refused is still the caller's own to fix: the provider's
    error outranks any report about the pool, and nothing was cooled."""

    async def run():
        pool = await _pool(_cfg("a", "a"), _cfg("b", "b"))
        router = Router(pool, _RecordingStore())
        _mount(router, lambda _r: httpx.Response(400, text="messages[0].role is invalid"))
        with pytest.raises(ProviderError) as excinfo:
            await _drain(router, wait=0.3)
        return excinfo.value, pool

    err, pool = asyncio.run(run())
    assert err.status == 400
    assert pool.state("a").phase is LifecyclePhase.AVAILABLE


def test_a_pool_that_cannot_serve_at_all_still_ends_a_stream_in_excluded():
    """Nothing comes back by itself once every key is dead, so the report stays the one
    that says so — a caller told to retry later would wait for nothing."""

    async def run():
        pool = await _pool(_cfg("a", "a"), _cfg("b", "b"))
        router = Router(pool, _RecordingStore())
        _mount(router, lambda _r: httpx.Response(401, text="invalid api key"))
        with pytest.raises(NoLLMAvailableError) as excinfo:
            await _drain(router, wait=0.3)
        return excinfo.value

    exc = asyncio.run(run())
    assert exc.reason == "excluded"
    assert exc.retry_at is None


def test_a_budget_spent_before_any_delta_names_when_the_pool_comes_back():
    """The silence that spent the budget cooled the only candidate, so the caller whose
    own clock ran out is told when that candidate is back."""

    async def body():
        await asyncio.sleep(5)
        yield b'data: {"choices": [{"delta": {"content": "late"}}]}\n\n'

    async def run():
        pool = await _pool(_cfg("a", "a"))
        router = Router(pool, _RecordingStore())
        _mount(
            router,
            lambda _r: httpx.Response(
                200, content=body(), headers={"content-type": "text/event-stream"}
            ),
        )
        with pytest.raises(NoLLMAvailableError) as excinfo:
            await _drain(router, wait=0.2)
        return excinfo.value

    exc = asyncio.run(run())
    assert exc.reason == "timeout"
    assert exc.retry_at is not None
    assert exc.retry_at - datetime.now(UTC) > timedelta(seconds=30)


def test_ask_and_stream_report_the_same_pool_state_and_neither_waits_past_its_budget():
    """One pool state, two surfaces: the same reason, the same moment the pool returns,
    and no budget slept out on a cooldown that outlasts it."""

    async def run(surface):
        pool = await _pool(_cfg("a", "a"), _cfg("b", "b"))
        router = Router(pool, _RecordingStore())
        _mount(router, _cooling(429))
        started = time.monotonic()
        with pytest.raises(NoLLMAvailableError) as excinfo:
            if surface == "ask":
                await router.chat(
                    make_ring(), [{"role": "user", "content": "hi"}], CallOptions(wait=2.0)
                )
            else:
                await _drain(router, wait=2.0)
        return excinfo.value, time.monotonic() - started

    async def both():
        return await run("stream"), await run("ask")

    (streamed, stream_elapsed), (asked, ask_elapsed) = asyncio.run(both())
    assert (streamed.reason, asked.reason) == ("timeout", "timeout")
    assert streamed.retry_at is not None
    assert asked.retry_at is not None
    assert abs(streamed.retry_at - asked.retry_at) < timedelta(seconds=5)
    assert ask_elapsed < 1.0
    assert stream_elapsed < 1.0


def test_only_ask_waits_for_a_cooldown_that_ends_inside_its_budget():
    """The difference between the surfaces: a completion queues for the model it has
    already tried, a stream reports when that model is back."""

    async def run(surface):
        router = Router(await _pool(_cfg("a", "a")), _RecordingStore())
        replies = [
            httpx.Response(429, text="busy", headers={"Retry-After": "1"}),
            httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]}),
        ]
        _mount(router, lambda _r: replies.pop(0))
        started = time.monotonic()
        if surface == "ask":
            reply = await router.chat(
                make_ring(), [{"role": "user", "content": "hi"}], CallOptions(wait=5.0)
            )
            return reply.text, time.monotonic() - started
        with pytest.raises(NoLLMAvailableError) as excinfo:
            await _drain(router, wait=5.0)
        return excinfo.value, time.monotonic() - started

    async def both():
        return await run("stream"), await run("ask")

    (streamed, stream_elapsed), (asked, ask_elapsed) = asyncio.run(both())
    assert streamed.reason == "timeout"
    assert streamed.retry_at is not None
    assert stream_elapsed < 0.5
    assert asked == "ok"
    assert ask_elapsed >= 1.0 - CLOCK_SLACK


# --------------------------------------------------------------------------- #
# after the first delta
# --------------------------------------------------------------------------- #


def test_stream_error_after_first_delta_propagates_and_journals_error():
    store = _RecordingStore()

    async def body():
        yield b'data: {"choices": [{"delta": {"content": "par"}}]}\n\n'
        raise httpx.ReadError("connection dropped")

    async def run():
        pool = await _pool(_cfg("a", "a"), _cfg("b", "b"))
        router = Router(pool, store)
        _mount(
            router,
            lambda _r: httpx.Response(
                200, content=body(), headers={"content-type": "text/event-stream"}
            ),
        )
        seen: list[str] = []
        with pytest.raises(StreamInterruptedError) as excinfo:
            async for delta in _stream(router):
                seen.append(delta)
        return seen, excinfo.value

    seen, exc = asyncio.run(run())
    assert seen == ["par"]  # the deltas already delivered stand
    assert exc.llm_name == "a"
    (row,) = store.calls  # no failover onto 'b': one attempt, one ERROR row
    assert (row.llm_name, row.status) == ("a", CallStatus.ERROR)


def test_non_sse_200_cools_down_and_fails_over():
    """A 200 that is not an SSE stream is a garbage 200: same verdict as on `chat`."""
    store = _RecordingStore()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "a":
            return httpx.Response(
                200,
                content=b"<html><body>502 from your proxy</body></html>",
                headers={"content-type": "text/html"},
            )
        return httpx.Response(
            200, content=_sse("ok"), headers={"content-type": "text/event-stream"}
        )

    async def run():
        pool = await _pool(_cfg("a", "a"), _cfg("b", "b"))
        router = Router(pool, store)
        _mount(router, handler)
        return await _drain(router), pool

    deltas, pool = asyncio.run(run())
    assert deltas == ["ok"]
    assert [(c.llm_name, c.status) for c in store.calls] == [
        ("a", CallStatus.ERROR),
        ("b", CallStatus.OK),
    ]
    assert pool.state("a").phase is LifecyclePhase.COOLING
    assert "no chat-completion chunks decoded" in (store.calls[0].error_detail or "")


def test_sse_framed_error_payload_cools_down_and_fails_over():
    """A 200 whose SSE body carries only a provider error is a garbage 200 too:
    it decodes fine, but no chunk is a chat completion."""
    store = _RecordingStore()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "a":
            return httpx.Response(
                200,
                content=b'data: {"error": {"message": "upstream rate limit", "code": 429}}\n\n'
                b"data: [DONE]\n\n",
                headers={"content-type": "text/event-stream"},
            )
        return httpx.Response(
            200, content=_sse("ok"), headers={"content-type": "text/event-stream"}
        )

    async def run():
        pool = await _pool(_cfg("a", "a"), _cfg("b", "b"))
        router = Router(pool, store)
        _mount(router, handler)
        return await _drain(router), pool

    deltas, pool = asyncio.run(run())
    assert deltas == ["ok"]  # failed over instead of handing back an empty answer
    assert [(c.llm_name, c.status) for c in store.calls] == [
        ("a", CallStatus.ERROR),
        ("b", CallStatus.OK),
    ]
    assert pool.state("a").phase is LifecyclePhase.COOLING


_REPORTED = b'data: {"error": {"message": "upstream overloaded"}}\n\n'


@pytest.mark.parametrize(
    "prelude",
    [b"", b'data: {"choices": [{"delta": {"role": "assistant"}}]}\n\n'],
    ids=["alone", "after-an-empty-chunk"],
)
def test_an_error_reported_before_any_text_fails_over(prelude):
    store = _RecordingStore()

    def handler(request: httpx.Request) -> httpx.Response:
        body = prelude + _REPORTED + _sse("late") if request.url.host == "a" else _sse("ok")
        return httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})

    async def run():
        pool = await _pool(_cfg("a", "a"), _cfg("b", "b"))
        router = Router(pool, store)
        _mount(router, handler)
        return await _drain(router), pool

    deltas, pool = asyncio.run(run())
    assert deltas == ["ok"]
    assert [(c.llm_name, c.status) for c in store.calls] == [
        ("a", CallStatus.ERROR),
        ("b", CallStatus.OK),
    ]
    assert "upstream overloaded" in (store.calls[0].error_detail or "")
    assert pool.state("a").phase is LifecyclePhase.COOLING


def test_an_error_reported_after_text_interrupts_the_stream():
    store = _RecordingStore()

    async def run():
        pool = await _pool(_cfg("a", "a"), _cfg("b", "b"))
        router = Router(pool, store)
        text = b'data: {"choices": [{"delta": {"content": "par"}}]}\n\n'
        _mount(
            router,
            lambda _r: httpx.Response(
                200,
                content=text + _REPORTED + b"data: [DONE]\n\n",
                headers={"content-type": "text/event-stream"},
            ),
        )
        seen: list[str] = []
        with pytest.raises(StreamInterruptedError):
            async for delta in _stream(router):
                seen.append(delta)
        return seen, pool

    seen, pool = asyncio.run(run())
    assert seen == ["par"]
    assert [(c.llm_name, c.status) for c in store.calls] == [("a", CallStatus.ERROR)]
    assert pool.state("a").phase is LifecyclePhase.COOLING
    assert pool._slots["a"].in_flight == 0


def test_a_null_error_and_unrelated_metadata_are_not_a_failure():
    store = _RecordingStore()
    body = (
        b'data: {"error": null, "choices": [{"delta": {"content": "Hel"}}]}\n\n'
        b'data: {"x_info": {"error": "none"}, "choices": [{"delta": {"content": "lo"}}]}\n\n'
        b"data: [DONE]\n\n"
    )

    async def run():
        router = Router(await _pool(_cfg("a", "a")), store)
        _mount(
            router,
            lambda _r: httpx.Response(
                200, content=body, headers={"content-type": "text/event-stream"}
            ),
        )
        return await _drain(router)

    assert asyncio.run(run()) == ["Hel", "lo"]
    assert [c.status for c in store.calls] == [CallStatus.OK]


def test_a_stream_whose_body_is_corrupt_fails_over():
    store = _RecordingStore()

    def handler(request: httpx.Request) -> httpx.Response:
        headers = {"content-type": "text/event-stream"}
        if request.url.host == "a":
            return httpx.Response(
                200,
                headers={**headers, "Content-Encoding": "gzip"},
                stream=httpx.ByteStream(b"not gzip"),
            )
        return httpx.Response(200, content=_sse("ok"), headers=headers)

    async def run():
        pool = await _pool(_cfg("a", "a"), _cfg("b", "b"))
        router = Router(pool, store)
        _mount(router, handler)
        return await _drain(router), pool

    deltas, pool = asyncio.run(run())
    assert deltas == ["ok"]
    assert [(c.llm_name, c.status) for c in store.calls] == [
        ("a", CallStatus.ERROR),
        ("b", CallStatus.OK),
    ]
    assert pool.state("a").phase is LifecyclePhase.COOLING
    assert pool._slots["a"].in_flight == 0


def test_garbage_200_reads_the_same_from_the_router_and_the_direct_client(monkeypatch):
    """One reader decides what makes a body a chat-completion stream, so the pooled
    path raises byte-identically to the direct client — rendered message as well as
    detail, which alone carries no model name and would not catch a divergence."""
    garbage = b'data: {"error": {"message": "upstream rate limit"}}\n\ndata: [DONE]\n\n'
    store = _RecordingStore()
    routed: list[Exception] = []
    real_classify = verdict_module.classify

    def spy(exc, *, budget_bound):
        routed.append(exc)
        return real_classify(exc, budget_bound=budget_bound)

    monkeypatch.setattr("llmbroker.broker.streaming.classify", spy)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "a":
            return httpx.Response(
                200, content=garbage, headers={"content-type": "text/event-stream"}
            )
        return httpx.Response(
            200, content=_sse("ok"), headers={"content-type": "text/event-stream"}
        )

    async def run():
        pool = await _pool(_cfg("a", "a"), _cfg("b", "b"))
        router = Router(pool, store)
        _mount(router, handler)
        await _drain(router)

        client = AsyncDirectClient(
            base_url="https://a/v1",
            model="a",
            api_key="k",
            client=httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=5.0),
        )
        with pytest.raises(InvalidProviderResponseError) as exc_info:
            _ = [d async for d in client.stream("hi")]
        await client.aclose()
        return exc_info.value

    err = asyncio.run(run())
    assert "upstream rate limit" in (err.detail or "")
    assert store.calls[0].error_detail == err.detail
    (routed_err,) = routed
    assert str(routed_err) == str(err)
    assert routed_err.detail == err.detail


@pytest.mark.parametrize(
    "payload",
    [b"5", b'"hi"', b"[1, 2, 3]"],
    ids=["number", "string", "array"],
)
def test_non_object_sse_payload_is_a_garbage_200(payload):
    """A payload decoding to a JSON scalar or array is not a chunk: it must reach
    neither the router nor the direct client as a raw AttributeError/TypeError."""
    store = _RecordingStore()
    garbage = b"data: " + payload + b"\n\ndata: [DONE]\n\n"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "a":
            return httpx.Response(
                200, content=garbage, headers={"content-type": "text/event-stream"}
            )
        return httpx.Response(
            200, content=_sse("ok"), headers={"content-type": "text/event-stream"}
        )

    async def run():
        pool = await _pool(_cfg("a", "a"), _cfg("b", "b"))
        router = Router(pool, store)
        _mount(router, handler)
        deltas = await _drain(router)

        client = AsyncDirectClient(
            base_url="https://a/v1",
            model="a",
            api_key="k",
            client=httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=5.0),
        )
        with pytest.raises(InvalidProviderResponseError) as exc_info:
            _ = [d async for d in client.stream("hi")]
        await client.aclose()
        return deltas, pool, exc_info.value

    deltas, pool, err = asyncio.run(run())
    assert deltas == ["ok"]  # failed over instead of escaping raw
    assert [(c.llm_name, c.status) for c in store.calls] == [
        ("a", CallStatus.ERROR),
        ("b", CallStatus.OK),
    ]
    assert pool.state("a").phase is LifecyclePhase.COOLING
    assert "no chat-completion chunks decoded" in (store.calls[0].error_detail or "")
    assert "no chat-completion chunks decoded" in (err.detail or "")


def test_a_non_object_payload_among_real_chunks_leaves_the_stream_working():
    """The guard skips one payload, not the answer around it."""
    store = _RecordingStore()

    async def run():
        pool = await _pool(_cfg("a", "a"))
        router = Router(pool, store)
        _mount(
            router,
            lambda _r: httpx.Response(
                200,
                content=b"data: [1, 2, 3]\n\n"
                b'data: {"choices": [{"delta": {"content": "ok"}}]}\n\n'
                b"data: [DONE]\n\n",
                headers={"content-type": "text/event-stream"},
            ),
        )
        return await _drain(router), pool

    deltas, pool = asyncio.run(run())
    assert deltas == ["ok"]
    assert [(c.llm_name, c.status) for c in store.calls] == [("a", CallStatus.OK)]
    assert pool.state("a").phase is LifecyclePhase.AVAILABLE


_MALFORMED_CHUNKS = [
    b'{"choices": [{"delta": null}]}',
    b'{"choices": [null]}',
    b'{"choices": ["x"]}',
    b'{"choices": {"delta": {"content": "hi"}}}',
]


@pytest.mark.parametrize(
    "chunk",
    _MALFORMED_CHUNKS,
    ids=["delta-null", "choice-null", "choice-not-an-object", "choices-not-a-list"],
)
def test_malformed_chunk_shape_is_a_garbage_200(chunk):
    """A chunk that is an object carrying `choices` still counts as a completion, so
    a shape the extractor cannot read must fail over rather than escape raw."""
    store = _RecordingStore()
    garbage = b"data: " + chunk + b"\n\ndata: [DONE]\n\n"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "a":
            return httpx.Response(
                200, content=garbage, headers={"content-type": "text/event-stream"}
            )
        return httpx.Response(
            200, content=_sse("ok"), headers={"content-type": "text/event-stream"}
        )

    async def run():
        pool = await _pool(_cfg("a", "a"), _cfg("b", "b"))
        router = Router(pool, store)
        _mount(router, handler)
        deltas = await _drain(router)

        client = AsyncDirectClient(
            base_url="https://a/v1",
            model="a",
            api_key="k",
            client=httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=5.0),
        )
        with pytest.raises(InvalidProviderResponseError) as exc_info:
            _ = [d async for d in client.stream("hi")]
        await client.aclose()
        return deltas, pool, exc_info.value

    deltas, pool, err = asyncio.run(run())
    assert deltas == ["ok"]  # failed over instead of escaping raw
    assert [(c.llm_name, c.status) for c in store.calls] == [
        ("a", CallStatus.ERROR),
        ("b", CallStatus.OK),
    ]
    assert pool.state("a").phase is LifecyclePhase.COOLING
    assert err.model == "a"


def test_a_malformed_chunk_after_the_first_delta_interrupts_the_stream():
    """Past the first delta the answer is already partly the caller's: the model is
    cooled and the caller is told, rather than the truncation passing for an ending."""
    store = _RecordingStore()

    async def run():
        pool = await _pool(_cfg("a", "a"))
        router = Router(pool, store)
        _mount(
            router,
            lambda _r: httpx.Response(
                200,
                content=b'data: {"choices": [{"delta": {"content": "par"}}]}\n\n'
                b'data: {"choices": [{"delta": null}]}\n\n'
                b"data: [DONE]\n\n",
                headers={"content-type": "text/event-stream"},
            ),
        )
        seen: list[str] = []
        with pytest.raises(StreamInterruptedError) as exc_info:
            async for delta in _stream(router):
                seen.append(delta)
        return seen, pool, exc_info.value

    seen, pool, err = asyncio.run(run())
    assert seen == ["par"]  # the delta already delivered stands
    assert err.llm_name == "a"
    (row,) = store.calls
    assert (row.llm_name, row.status) == ("a", CallStatus.ERROR)
    assert row.cooldown_until is not None
    assert pool.state("a").phase is LifecyclePhase.COOLING


def test_a_finish_chunk_with_no_choices_is_not_malformed():
    """The guard must not fire on the ordinary preamble and usage shapes."""
    store = _RecordingStore()

    async def run():
        pool = await _pool(_cfg("a", "a"))
        router = Router(pool, store)
        _mount(
            router,
            lambda _r: httpx.Response(
                200,
                content=b'data: {"choices": []}\n\n'
                b'data: {"choices": [{"delta": {"content": "ok"}}]}\n\n'
                b'data: {"choices": [{"delta": {}, "finish_reason": "stop"}],'
                b' "usage": {"total_tokens": 7}}\n\n'
                b"data: [DONE]\n\n",
                headers={"content-type": "text/event-stream"},
            ),
        )
        return await _drain(router), pool

    deltas, pool = asyncio.run(run())
    assert deltas == ["ok"]
    (row,) = store.calls
    assert (row.llm_name, row.status) == ("a", CallStatus.OK)
    assert row.usage.total_tokens == 7
    assert pool.state("a").phase is LifecyclePhase.AVAILABLE


def test_stream_reraises_the_provider_error_when_every_candidate_rejects_the_request():
    """A 4xx is the request's fault on the streaming path too: nothing is cooled, and
    the provider's own error beats a generic `NoLLMAvailableError`."""
    store = _RecordingStore()

    async def run():
        pool = await _pool(_cfg("a", "a"), _cfg("b", "b"))
        router = Router(pool, store)
        _mount(router, lambda _r: httpx.Response(400, text="messages[0].role is invalid"))
        with pytest.raises(ProviderError) as exc_info:
            await _drain(router)
        return exc_info.value, pool

    err, pool = asyncio.run(run())
    assert err.status == 400
    assert err.detail == "messages[0].role is invalid"
    assert [(c.llm_name, c.status) for c in store.calls] == [
        ("a", CallStatus.ERROR),
        ("b", CallStatus.ERROR),
    ]
    assert all(c.cooldown_until is None for c in store.calls)
    assert pool.state("a").phase is LifecyclePhase.AVAILABLE
    assert pool.state("b").phase is LifecyclePhase.AVAILABLE


def test_abandoned_stream_releases_the_slot():
    """A consumer that breaks out must not cost the model a unit of `parallel`."""
    store = _RecordingStore()

    async def run():
        cfg = LLMConfig(name="a", base_url="https://a/v1", model="m", api_key_ref="K", parallel=1)
        pool = await _pool(cfg)
        router = Router(pool, store)
        _mount(
            router,
            lambda _r: httpx.Response(
                200,
                content=_sse("one", "two", "three"),
                headers={"content-type": "text/event-stream"},
            ),
        )
        async with aclosing(_stream(router)) as stream:
            async for delta in stream:
                assert delta == "one"
                break
        # a second stream can only start if the first released its only slot
        return await _drain(router)

    assert asyncio.run(run()) == ["one", "two", "three"]
    assert [c.status for c in store.calls] == [CallStatus.OK, CallStatus.OK]


def test_held_iterator_releases_the_slot_when_closed():
    """A consumer that keeps the iterator past the loop owns closing it — that is
    the only signal an async generator has, and `aclosing` is how it is sent."""
    store = _RecordingStore()

    async def run():
        cfg = LLMConfig(name="a", base_url="https://a/v1", model="m", api_key_ref="K", parallel=1)
        pool = await _pool(cfg)
        router = Router(pool, store)
        _mount(
            router,
            lambda _r: httpx.Response(
                200,
                content=_sse("one", "two", "three"),
                headers={"content-type": "text/event-stream"},
            ),
        )
        async with aclosing(_stream(router)) as deltas:
            async for delta in deltas:
                assert delta == "one"
                break
        assert [c.status for c in store.calls] == [CallStatus.OK]  # settled on close
        return await _drain(router)  # the only slot is free again

    assert asyncio.run(run()) == ["one", "two", "three"]


# --------------------------------------------------------------------------- #
# broker façade
# --------------------------------------------------------------------------- #


def test_broker_stream_end_to_end(tmp_path):
    f = tmp_path / "llms.toml"
    f.write_text('[[llms]]\nname="a"\nbase_url="https://a/v1"\nmodel="m"\napi_key_ref="K"\n')

    async def run():
        broker = AsyncBroker(
            registry=Registry(f),
            secrets=DictSecrets({"K": "test"}),
            store=FileStore(tmp_path / "store"),
            sync=None,
        )
        async with broker:
            await broker.ensure_pool()
            broker._router._http_client = httpx.AsyncClient(
                transport=httpx.MockTransport(
                    lambda _r: httpx.Response(
                        200,
                        content=_sse("po", "ol"),
                        headers={"content-type": "text/event-stream"},
                    ),
                ),
                timeout=5.0,
            )
            return [d async for d in broker.stream("hi", operation="write")]

    assert asyncio.run(run()) == ["po", "ol"]


# --------------------------------------------------------------------------- #
# the handle: what answered, and what it spent
# --------------------------------------------------------------------------- #


async def _streaming_broker(tmp_path, handler, *names: str, store=None) -> AsyncBroker:
    """A provisioned broker over ``names``, answering through ``handler``."""
    f = tmp_path / "llms.toml"
    f.write_text(
        "".join(
            f'[[llms]]\nname="{n}"\nbase_url="https://{n}/v1"\nmodel="m"\napi_key_ref="K"\n'
            for n in names
        ),
    )
    broker = AsyncBroker(
        registry=Registry(f),
        secrets=DictSecrets({"K": "test"}),
        store=store if store is not None else FileStore(tmp_path / "store"),
        sync=None,
    )
    await broker.ensure_pool()
    broker._router._http_client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        timeout=5.0,
    )
    return broker


def _empty_sse(_request: httpx.Request) -> httpx.Response:
    """A well-formed completion carrying no text at all — the shape the free tier
    really answers with, not a garbage body."""
    return httpx.Response(
        200,
        content=b'data: {"choices": [{"delta": {}, "finish_reason": "stop"}]}\n\n'
        b'data: {"choices": [], "usage": {"total_tokens": 4}}\n\n'
        b"data: [DONE]\n\n",
        headers={"content-type": "text/event-stream"},
    )


def _ok_sse(*deltas: str):
    return lambda _r: httpx.Response(
        200, content=_sse(*deltas), headers={"content-type": "text/event-stream"}
    )


def test_stream_handle_names_the_model_that_answered(tmp_path):
    async def run():
        broker = await _streaming_broker(tmp_path, _ok_sse("Hel", "lo"), "a")
        async with broker:
            handle = broker.stream("hi", operation="write")
            deltas = [d async for d in handle]
            (row,) = await broker.calls(limit=10)
            return deltas, handle.llm_name, handle.call_id, handle.operation, row

    deltas, llm_name, call_id, operation, row = asyncio.run(run())
    assert deltas == ["Hel", "lo"]
    assert row.status is CallStatus.OK
    assert (llm_name, call_id, operation) == (row.llm_name, row.id, "write")


def test_stream_handle_identity_is_unset_before_the_first_delta(tmp_path):
    """Failover may still move a call until then, so an earlier value would name a
    model that did not answer."""
    opened = asyncio.Event()
    released = asyncio.Event()

    async def body():
        await released.wait()
        yield b'data: {"choices": [{"delta": {"content": "late"}}]}\n\n'
        yield b"data: [DONE]\n\n"

    def handler(_request: httpx.Request) -> httpx.Response:
        opened.set()
        return httpx.Response(200, content=body(), headers={"content-type": "text/event-stream"})

    async def run():
        broker = await _streaming_broker(tmp_path, handler, "a")
        async with broker:
            handle = broker.stream("hi")
            deltas = handle.__aiter__()
            pulling = asyncio.ensure_future(anext(deltas))
            await opened.wait()  # the request is in flight, still no delta
            before = (handle.llm_name, handle.call_id, handle.usage)
            released.set()
            first = await pulling
            after = (handle.llm_name, handle.call_id)
            await handle.aclose()
            return before, first, after

    before, first, after = asyncio.run(run())
    assert before == (None, None, None)
    assert first == "late"
    assert after[0] == "a" and after[1] is not None


def test_stream_handle_identity_survives_failover(tmp_path):
    """The first candidate 429s before any delta; the handle names the one that
    actually answered, whichever the pool reached for first."""
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url.host))
        if len(seen) == 1:
            return httpx.Response(429, text="slow down")
        return httpx.Response(
            200, content=_sse("ok"), headers={"content-type": "text/event-stream"}
        )

    async def run():
        broker = await _streaming_broker(tmp_path, handler, "a", "b")
        async with broker:
            handle = broker.stream("hi")
            deltas = [d async for d in handle]
            rows = await broker.calls(limit=10)
            return deltas, handle.llm_name, handle.call_id, rows

    deltas, llm_name, call_id, rows = asyncio.run(run())
    assert deltas == ["ok"]
    cooled = next(r for r in rows if r.status is CallStatus.RATE_LIMITED)
    answered = next(r for r in rows if r.status is CallStatus.OK)
    assert llm_name == answered.llm_name != cooled.llm_name
    assert call_id == answered.id


def test_stream_handle_identity_matches_the_interrupted_stream_error(tmp_path):
    """A mid-stream death names the model on the exception; the handle names the
    same one, so a host has it whichever it reaches for."""

    async def body():
        yield b'data: {"choices": [{"delta": {"content": "par"}}]}\n\n'
        raise httpx.ReadError("connection dropped")

    async def run():
        broker = await _streaming_broker(
            tmp_path,
            lambda _r: httpx.Response(
                200, content=body(), headers={"content-type": "text/event-stream"}
            ),
            "a",
        )
        async with broker:
            handle = broker.stream("hi")
            seen: list[str] = []
            with pytest.raises(StreamInterruptedError) as excinfo:
                async for delta in handle:
                    seen.append(delta)
            return seen, handle.llm_name, excinfo.value.llm_name

    seen, llm_name, error_name = asyncio.run(run())
    assert seen == ["par"]
    assert llm_name == error_name == "a"


def test_stream_handle_identity_stands_after_an_abandoned_stream(tmp_path):
    """A consumer that breaks out still got an answer — the handle keeps naming what
    produced it, so the partial reply is still rateable."""

    async def run():
        broker = await _streaming_broker(tmp_path, _ok_sse("one", "two", "three"), "a")
        async with broker:
            handle = broker.stream("hi")
            async for delta in handle:
                assert delta == "one"
                break
            await handle.aclose()
            (row,) = await broker.calls(limit=10)
            return handle.llm_name, handle.call_id, row

    llm_name, call_id, row = asyncio.run(run())
    assert row.status is CallStatus.OK
    assert (llm_name, call_id) == (row.llm_name, row.id)


def test_stream_handle_reports_usage_after_completion(tmp_path):
    """Token counts reach the caller nowhere else on this path."""

    async def run():
        broker = await _streaming_broker(tmp_path, _ok_sse("Hel", "lo"), "a")
        async with broker:
            handle = broker.stream("hi")
            during: list[object] = []
            async for _ in handle:
                during.append(handle.usage)
            return during, handle.usage

    during, usage = asyncio.run(run())
    assert during[0] is None  # not known until the attempt is over
    assert usage.total_tokens == 7


def _reported(content: str | None, **usage) -> bytes:
    chunk = {"choices": [] if content is None else [{"delta": {"content": content}}]}
    return b"data: " + json.dumps({**chunk, "usage": usage}).encode() + b"\n\n"


def _live_sse(body) -> httpx.Response:
    return httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})


def test_a_pooled_stream_merges_cumulative_reports(tmp_path):
    """Replacing the report wholesale let a partial one erase the earlier detail."""

    async def body():
        yield _reported("a", prompt_tokens=5, prompt_tokens_details={"cached_tokens": 2})
        yield _reported("b", completion_tokens=1)
        yield _reported(None, completion_tokens=3)
        yield b"data: [DONE]\n\n"

    async def run():
        broker = await _streaming_broker(tmp_path, lambda _r: _live_sse(body()), "a")
        async with broker:
            handle = broker.stream("hi")
            assert [d async for d in handle] == ["a", "b"]
            (row,) = await broker.calls(limit=10)
            return handle.usage, row.usage

    usage, journaled = asyncio.run(run())
    assert usage == journaled
    assert usage == Usage(5, 3, None, {"prompt_tokens_details": {"cached_tokens": 2}})


@pytest.mark.parametrize(
    ("death", "raised", "detail"),
    [
        (httpx.ReadError("dropped"), StreamInterruptedError, "ReadError"),
        (RuntimeError("a bug"), RuntimeError, "RuntimeError"),
        (None, LLMTimeoutError, "answer budget exhausted"),
    ],
    ids=["interrupted", "crashed", "out-of-budget"],
)
def test_a_stream_that_died_mid_answer_keeps_the_usage_it_reported(tmp_path, death, raised, detail):
    async def body():
        yield _reported("par", total_tokens=3)
        if death is None:
            await asyncio.Event().wait()
        raise death

    async def run():
        broker = await _streaming_broker(tmp_path, lambda _r: _live_sse(body()), "a")
        async with broker:
            handle = broker.stream("hi", wait=0.2 if death is None else None)
            with pytest.raises(raised):
                async for delta in handle:
                    assert delta == "par"
            await handle.aclose()
            (row,) = await broker.calls(limit=10)
            with pytest.raises(ValueError, match="not in the journal yet"):
                await handle.record_quality(1.0)
            return handle, row

    handle, row = asyncio.run(run())
    assert row.status is CallStatus.ERROR
    assert detail in (row.error_detail or "")
    assert (handle.llm_name, handle.call_id) == ("a", row.id)
    assert handle.usage == row.usage == Usage(total_tokens=3)


def test_an_attempt_that_died_before_any_delta_keeps_its_usage_to_its_own_row(tmp_path):
    async def dying():
        yield _reported(None, total_tokens=3)
        raise httpx.ReadError("dropped")

    def handler(request: httpx.Request) -> httpx.Response:
        return _live_sse(dying() if request.url.host == "a" else _sse("ok"))

    async def run():
        broker = await _streaming_broker(tmp_path, handler, "a", "b")
        async with broker:
            handle = broker.stream("hi")
            assert [d async for d in handle] == ["ok"]
            return handle, await broker.calls(limit=10)

    handle, rows = asyncio.run(run())
    assert (handle.llm_name, handle.usage) == ("b", Usage(total_tokens=7))
    assert {row.llm_name: row.usage for row in rows} == {
        "a": Usage(total_tokens=3),
        "b": Usage(total_tokens=7),
    }


def test_a_superseded_lane_journals_the_usage_it_had_reported(tmp_path):
    lane_read = asyncio.Event()

    async def losing():
        yield _reported("lost", total_tokens=3)
        lane_read.set()
        await asyncio.Event().wait()

    async def winning():
        await lane_read.wait()
        yield _sse("won")

    def handler(request: httpx.Request) -> httpx.Response:
        return _live_sse(winning() if request.url.host == "a" else losing())

    async def run():
        broker = await _streaming_broker(tmp_path, handler, "a", "b")
        async with broker:
            async with broker.stream("hi", fastest_of=2, stream_selection_window=5.0) as handle:
                assert [d async for d in handle] == ["won"]
            return handle, await broker.calls(limit=10)

    handle, rows = asyncio.run(run())
    assert (handle.llm_name, handle.usage) == ("a", Usage(total_tokens=7))
    superseded = next(row for row in rows if row.llm_name == "b")
    assert (superseded.status, superseded.usage) == (CallStatus.SUPERSEDED, Usage(total_tokens=3))


def test_stream_handle_records_quality(tmp_path):
    """Rating off the handle needs no key of the caller's and no journal read."""

    async def run():
        broker = await _streaming_broker(tmp_path, _ok_sse("ok"), "a")
        async with broker:
            handle = broker.stream("hi", operation="write")
            _ = [d async for d in handle]
            await handle.record_quality(0.25)
            return await broker.calls(limit=10)

    (row,) = asyncio.run(run())
    assert row.score == 0.25


def test_stream_handle_record_quality_before_an_answer_raises(tmp_path):
    """There is no call to rate yet: nothing has answered, and failover may still move."""

    async def run():
        broker = await _streaming_broker(tmp_path, _ok_sse("ok"), "a")
        async with broker:
            handle = broker.stream("hi")
            with pytest.raises(ValueError, match="not in the journal yet"):
                await handle.record_quality(1.0)
            await handle.aclose()
            return await broker.calls(limit=10)

    assert asyncio.run(run()) == []  # nothing was journaled: no request was opened


def test_stream_handle_record_quality_mid_stream_raises(tmp_path):
    """A rating written before the call's own row would be dropped by a projection
    that folds the two in one pass, so mid-stream it is refused rather than lost."""

    async def run():
        broker = await _streaming_broker(tmp_path, _ok_sse("one", "two"), "a")
        async with broker:
            handle = broker.stream("hi", operation="write")
            named: list[str | None] = []
            async for _delta in handle:
                named.append(handle.llm_name)
                with pytest.raises(ValueError, match="not in the journal yet"):
                    await handle.record_quality(0.5)
            await handle.record_quality(0.5)  # the answer is over: now it lands
            return named, await broker.calls(limit=10)

    named, (row,) = asyncio.run(run())
    assert named == ["a", "a"]  # named all along — it is the rating that had to wait
    assert row.score == 0.5


def test_stream_handle_rating_survives_a_broken_off_stream(tmp_path):
    """Stopping early and rating what arrived: the close settles the call, so the
    score is readable back rather than silently dropped."""

    async def run():
        broker = await _streaming_broker(tmp_path, _ok_sse("one", "two", "three"), "a")
        async with broker:
            handle = broker.stream("hi", operation="write")
            async for _delta in handle:
                break
            await handle.aclose()
            await handle.record_quality(0.0)
            return await broker.calls(limit=10)

    (row,) = asyncio.run(run())
    assert (row.status, row.score) == (CallStatus.OK, 0.0)


def test_a_stream_handle_never_names_an_answer_that_carried_no_delta(tmp_path):
    """An answer with no delta is no answer: the last candidate leaves the caller an
    exception, and nothing to rate — no model named, no OK row, no score."""

    async def run():
        broker = await _streaming_broker(tmp_path, _empty_sse, "a")
        async with broker:
            handle = broker.stream("hi", operation="write", wait=0)
            with pytest.raises(NoLLMAvailableError):
                async for _delta in handle:
                    pass
            with pytest.raises(ValueError, match="not in the journal"):
                await handle.record_quality(1.0)
            (row,) = await broker.calls(limit=10)
            return handle.llm_name, row

    llm_name, row = asyncio.run(run())
    assert llm_name is None
    assert row.status is CallStatus.ERROR
    assert row.score is None


# --------------------------------------------------------------------------- #
# response_format on the streaming path
# --------------------------------------------------------------------------- #

_SCHEMA = {
    "type": "json_schema",
    "json_schema": {"name": "card", "schema": {"type": "object"}, "strict": True},
}


def _stream_bodies(responder, **kwargs) -> tuple[list[dict], list[str]]:
    """Drain one routed stream over a mock transport, returning every body posted."""
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return responder(len(bodies))

    async def run():
        router = Router(await _pool(_cfg("a", "a"), _cfg("b", "b")), _RecordingStore())
        _mount(router, handler)
        return await _drain(router, **kwargs)

    return bodies, asyncio.run(run())


def _sse_ok(_n: int) -> httpx.Response:
    return httpx.Response(
        200,
        content=_sse("hi"),
        headers={"content-type": "text/event-stream"},
    )


def test_stream_response_format_reaches_the_body_and_keeps_the_streaming_keys():
    bodies, deltas = _stream_bodies(_sse_ok, response_format=_SCHEMA)
    assert deltas == ["hi"]
    assert bodies[0]["response_format"] == _SCHEMA
    assert bodies[0]["stream"] is True
    assert bodies[0]["stream_options"] == {"include_usage": True}


def test_stream_response_format_survives_a_failover_unchanged():
    def responder(n: int) -> httpx.Response:
        return httpx.Response(500, text="nope") if n == 1 else _sse_ok(n)

    bodies, deltas = _stream_bodies(responder, response_format=_SCHEMA)
    assert deltas == ["hi"]
    assert len(bodies) == 2
    assert bodies[0]["response_format"] == bodies[1]["response_format"] == _SCHEMA


def test_omitting_response_format_streams_the_body_it_streamed_before():
    bodies, _deltas = _stream_bodies(_sse_ok)
    assert bodies[0] == {
        "model": "m",
        "messages": [{"role": "user", "content": "hi"}],
        "stream": True,
        "stream_options": {"include_usage": True},
    }


def test_broker_stream_carries_response_format_through_every_hop(tmp_path):
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return _ok_sse("hi")(request)

    async def run():
        broker = await _streaming_broker(tmp_path, handler, "a")
        async with broker:
            assert [d async for d in broker.stream("hi", response_format=_SCHEMA)] == ["hi"]
            assert [d async for d in broker.llms.stream("hi", response_format=_SCHEMA)] == ["hi"]
            assert [d async for d in broker.stream("hi")] == ["hi"]

    asyncio.run(run())
    assert [body.get("response_format") for body in bodies] == [_SCHEMA, _SCHEMA, None]


# --------------------------------------------------------------------------- #
# the handle under an explicit streaming race
# --------------------------------------------------------------------------- #


def test_a_raced_handle_names_the_provisional_model_and_then_the_winner(tmp_path):
    """While provisional deltas arrive the handle names the lane producing them and
    refuses a rating; after the replacement both it and the result name the winner."""
    release = asyncio.Event()

    async def preferred():
        yield b'data: {"choices": [{"delta": {"content": "a-partial"}}]}\n\n'
        await asyncio.Event().wait()
        yield b"data: [DONE]\n\n"  # pragma: no cover

    async def reserve():
        await release.wait()
        yield _sse("b-whole")

    def handler(request: httpx.Request) -> httpx.Response:
        body = preferred() if request.url.host == "a" else reserve()
        return httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})

    async def run():
        broker = await _streaming_broker(tmp_path, handler, "a", "b")
        async with broker:
            handle = broker.stream("hi", operation="write", fastest_of=2)
            deltas = handle.__aiter__()
            seen = [await asyncio.wait_for(anext(deltas), timeout=2.0)]
            provisional = handle.llm_name
            unrateable = False
            try:
                await handle.record_quality(0.5)
            except ValueError:
                unrateable = True
            release.set()
            raised = None
            try:
                async for delta in deltas:
                    seen.append(delta)  # pragma: no cover
            except StreamReplacementError as exc:
                raised = exc
            await handle.record_quality(0.75)
            await raised.replacement.record_quality(0.75)
            rows = await broker.calls(limit=10)
            return seen, provisional, unrateable, handle, raised, rows

    seen, provisional, unrateable, handle, raised, rows = asyncio.run(run())
    assert (seen, provisional, unrateable) == (["a-partial"], "a", True)
    assert raised.streamed_llm_name == "a"
    assert raised.replacement.text == "b-whole"
    assert (handle.llm_name, handle.call_id) == ("b", raised.replacement.call_id)
    answered = [row for row in rows if row.status is CallStatus.OK]
    assert [(row.llm_name, row.score) for row in answered] == [("b", 0.75)]


def test_the_selection_window_reaches_the_router_through_the_broker(tmp_path):
    """A window of zero drops the ranked preference all the way down the call path."""
    release = asyncio.Event()

    async def preferred():
        await release.wait()
        await asyncio.sleep(0.01)
        yield _sse("a-late")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "a":
            body = preferred()
        else:
            release.set()
            body = _reserve_first()
        return httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})

    async def _reserve_first():
        yield _sse("b-first")

    async def run():
        broker = await _streaming_broker(tmp_path, handler, "a", "b")
        async with broker:
            handle = broker.stream("hi", fastest_of=2, stream_selection_window=0)
            deltas = [d async for d in handle]
            return deltas, handle.llm_name

    assert asyncio.run(run()) == (["b-first"], "b")


def test_the_selection_window_survives_the_post_exhaustion_retry():
    """The routed owner keeps every knob while its one initial refresh runs."""

    class _SpyRouter:
        def __init__(self) -> None:
            self.windows: list[float] = []

        def stream(self, _ring, _messages, receipt, _options, **kwargs):
            self.windows.append(kwargs["stream_selection_window"])

            async def deltas():
                refreshed = await kwargs["_on_exhausted"](
                    NoLLMAvailableError("nothing yet", reason="empty_pool"),
                )
                assert refreshed is True
                receipt.llm_name = "a"
                receipt.settled = True
                yield "after-rebuild"

            return deltas()

    async def run():
        router = _SpyRouter()

        async def ensure_pool() -> None:
            return None

        async def on_exhausted(_exc, ring, preset) -> bool:
            assert ring is caller._ring
            assert preset == "quality"
            return True

        caller = AsyncLLMs(
            make_ring(),
            router=router,
            catalog=None,
            pool_view=None,
            store=_RecordingStore(),
            learner=None,
            ensure_pool=ensure_pool,
            tick=lambda: None,
            on_exhausted=on_exhausted,
            own_stream=lambda stream: None,
            release_stream=lambda stream: None,
        )
        handle = caller.stream("hi", preset="quality", fastest_of=2, stream_selection_window=0.25)
        return [d async for d in handle], router.windows

    assert asyncio.run(run()) == (["after-rebuild"], [0.25])


@pytest.mark.parametrize("scoped", [False, True])
def test_broker_context_settles_retained_streams_before_closing_the_store(tmp_path, scoped):
    async def run():
        reserve_open = asyncio.Event()
        reserve_closed = asyncio.Event()

        class Store:
            closed = False

            def __init__(self):
                self.rows = []

            async def record(self, call):
                assert not self.closed
                self.rows.append(call)

            async def record_quality(self, call_id, score, *, scope=None):
                pass

            async def aclose(self):
                assert reserve_closed.is_set()
                assert client.is_closed
                assert len(self.rows) == 2
                self.closed = True

        async def reserve():
            reserve_open.set()
            try:
                await asyncio.Event().wait()
                yield b""  # pragma: no cover
            finally:
                reserve_closed.set()

        def handler(request):
            return httpx.Response(
                200,
                content=_sse("answer") if request.url.host == "a" else reserve(),
                headers={"content-type": "text/event-stream"},
            )

        store = Store()
        broker = await _streaming_broker(tmp_path, handler, "a", "b", store=store)
        client = broker._router.http
        before = asyncio.all_tasks()
        async with broker:
            caller = broker.for_scope("alice") if scoped else broker
            stream = caller.stream("hi", fastest_of=2)
            assert "".join([delta async for delta in stream]) == "answer"
            await asyncio.wait_for(reserve_open.wait(), timeout=1)
            assert not reserve_closed.is_set()
        assert store.closed
        assert [row.status for row in store.rows] == [CallStatus.OK, CallStatus.SUPERSEDED]
        assert all(row.scope == ("alice" if scoped else None) for row in store.rows)
        assert all(slot.in_flight == 0 for slot in broker._pool._slots.values())
        assert not broker._streams
        assert asyncio.all_tasks() - before == set()
        with pytest.raises(RuntimeError, match="closed"):
            await stream.another()
        with pytest.raises(RuntimeError, match="closed"):
            caller.stream("too late")
        await broker.aclose()

    asyncio.run(run())


def test_stream_context_releases_early_on_host_error_and_broker_remains_usable(tmp_path):
    async def run():
        broker = await _streaming_broker(tmp_path, _ok_sse("one", "two"), "a")
        async with broker:
            with pytest.raises(ValueError, match="host rejected"):
                async with broker.stream("hi") as stream:
                    assert await anext(stream) == "one"
                    raise ValueError("host rejected")
            assert not broker._streams
            assert broker._pool._slots["a"].in_flight == 0
            assert not broker._router.http.is_closed
            await stream.record_quality(0.0)
            async with broker.stream("again") as next_stream:
                assert "".join([delta async for delta in next_stream]) == "onetwo"
            with pytest.raises(RuntimeError, match="closed"):
                async with stream:
                    pass

    asyncio.run(run())


def test_broker_closes_unstarted_streams_without_provisioning(tmp_path):
    async def run():
        broker = AsyncBroker(home=tmp_path, sync=None)
        stream = broker.stream("hi")
        async with stream:
            assert broker._provisioned is False
            assert not stream.closed
        assert stream.closed
        pending = broker.for_scope("alice").stream("later")
        await broker.aclose()
        assert pending.closed
        assert broker._provisioned is False
        assert broker._router._http_client is None
        with pytest.raises(StopAsyncIteration):
            await anext(pending)
        with pytest.raises(RuntimeError, match="closed"):
            async with pending:
                pass

    asyncio.run(run())


@pytest.mark.parametrize("continuation", [False, True])
def test_broker_close_interrupts_a_stream_operation(tmp_path, continuation):
    async def run():
        opened = asyncio.Event()
        closed = asyncio.Event()

        async def waiting():
            opened.set()
            try:
                await asyncio.Event().wait()
                yield b""  # pragma: no cover
            finally:
                closed.set()

        def handler(request):
            content = _sse("first") if continuation and request.url.host == "a" else waiting()
            return httpx.Response(
                200, content=content, headers={"content-type": "text/event-stream"}
            )

        broker = await _streaming_broker(tmp_path, handler, "a", "b")
        stream = broker.stream("hi", fastest_of=1)
        if continuation:
            assert "".join([delta async for delta in stream]) == "first"
        operation = asyncio.create_task(stream.another() if continuation else anext(stream))
        await asyncio.wait_for(opened.wait(), timeout=1)
        await asyncio.wait_for(broker.aclose(), timeout=1)
        with pytest.raises(asyncio.CancelledError):
            await operation
        assert closed.is_set()
        assert not broker._streams
        assert all(slot.in_flight == 0 for slot in broker._pool._slots.values())

    asyncio.run(run())


def test_cancelled_broker_close_waiter_does_not_interrupt_stream_settlement(tmp_path):
    async def run():
        writing = asyncio.Event()
        release_write = asyncio.Event()

        class Store:
            closed = False
            close_count = 0

            def __init__(self):
                self.rows = []

            async def record(self, call):
                writing.set()
                await release_write.wait()
                assert not self.closed
                self.rows.append(call)

            async def record_quality(self, call_id, score, *, scope=None):
                pass

            async def aclose(self):
                assert len(self.rows) == 1
                self.closed = True
                self.close_count += 1

        store = Store()
        broker = await _streaming_broker(tmp_path, _ok_sse("answer"), "a", store=store)
        stream = broker.stream("hi")
        assert await anext(stream) == "answer"
        finishing = asyncio.create_task(anext(stream))
        await asyncio.wait_for(writing.wait(), timeout=1)
        closing = asyncio.create_task(broker.aclose())
        await asyncio.sleep(0)
        closing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await closing
        assert not store.closed
        release_write.set()
        await asyncio.wait_for(broker.aclose(), timeout=1)
        with pytest.raises(asyncio.CancelledError):
            await finishing
        assert store.closed
        assert not broker._streams
        await broker.aclose()
        assert store.close_count == 1

    asyncio.run(run())


def test_broker_close_cancels_lazy_stream_provisioning(tmp_path, monkeypatch):
    async def run():
        starting = asyncio.Event()
        stopped = asyncio.Event()
        broker = AsyncBroker(home=tmp_path, sync=None)

        async def ensure_pool():
            starting.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        monkeypatch.setattr(broker, "ensure_pool", ensure_pool)
        stream = broker.for_scope("alice").stream("hi")
        pulling = asyncio.create_task(anext(stream))
        await asyncio.wait_for(starting.wait(), timeout=1)
        await asyncio.wait_for(broker.aclose(), timeout=1)
        with pytest.raises(asyncio.CancelledError):
            await pulling
        assert stopped.is_set()
        assert not broker._streams
        assert broker._router._http_client is None

    asyncio.run(run())


class _Silent:
    """A provider where ``a`` answers at once if told to, and everything else blocks."""

    def __init__(self, *answering: str) -> None:
        self._answering = answering
        self.opened = asyncio.Event()
        self.closes = 0

    async def _body(self):
        self.opened.set()
        try:
            await asyncio.Event().wait()
            yield b""  # pragma: no cover
        finally:
            self.closes += 1

    def __call__(self, request: httpx.Request) -> httpx.Response:
        content = _sse("first") if request.url.host in self._answering else self._body()
        return httpx.Response(200, content=content, headers={"content-type": "text/event-stream"})


async def _finished(*tasks: asyncio.Task) -> None:
    """Every task ends by itself: a deadlock fails here instead of hanging the run."""
    _, pending = await asyncio.wait(tasks, timeout=2)
    assert not pending


@pytest.mark.parametrize("closer", ["handle", "broker"])
@pytest.mark.parametrize("continuation", [False, True], ids=["pull", "another"])
def test_closing_a_stream_its_reader_holds_in_a_context_ends_both(tmp_path, closer, continuation):
    async def run():
        provider = _Silent("a") if continuation else _Silent()
        broker = await _streaming_broker(tmp_path, provider, "a", "b")
        stream = broker.stream("hi", parallel_recovery=False)

        async def read():
            async with stream:
                if continuation:
                    assert [delta async for delta in stream] == ["first"]
                    await stream.another()
                else:
                    await anext(stream)

        reading = asyncio.create_task(read())
        await asyncio.wait_for(provider.opened.wait(), timeout=1)
        closing = asyncio.create_task((stream if closer == "handle" else broker).aclose())
        await _finished(reading, closing)
        assert closing.exception() is None
        assert reading.cancelled()
        assert stream.closed
        assert provider.closes == 1
        assert not broker._streams
        assert all(slot.in_flight == 0 for slot in broker._pool._slots.values())
        await stream.aclose()
        await broker.aclose()

    asyncio.run(run())


@pytest.mark.parametrize("closer", ["handle", "broker"])
def test_closing_during_provisioning_ends_a_reader_in_a_context(tmp_path, monkeypatch, closer):
    async def run():
        starting = asyncio.Event()
        broker = AsyncBroker(home=tmp_path, sync=None)

        async def ensure_pool():
            starting.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(broker, "ensure_pool", ensure_pool)
        stream = broker.for_scope("alice").stream("hi")

        async def read():
            async with stream:
                await anext(stream)

        reading = asyncio.create_task(read())
        await asyncio.wait_for(starting.wait(), timeout=1)
        for second in (anext(stream), stream.another()):
            with pytest.raises(RuntimeError, match="already has an active pull"):
                await second
        closing = asyncio.create_task((stream if closer == "handle" else broker).aclose())
        await _finished(reading, closing)
        assert closing.exception() is None
        assert reading.cancelled()
        assert not broker._streams
        with pytest.raises(StopAsyncIteration):
            await anext(stream)
        assert broker._router._http_client is None
        await broker.aclose()

    asyncio.run(run())


def test_a_cancelled_stream_closer_leaves_the_settlement_to_the_next_one(tmp_path):
    """The broker keeps the stream until it has settled, whoever stopped waiting."""

    async def run():
        writing, release_write = asyncio.Event(), asyncio.Event()

        class Store:
            rows = 0

            async def record(self, call):
                writing.set()
                await release_write.wait()
                self.rows += 1

            async def record_quality(self, call_id, score, *, scope=None):
                pass

        store = Store()
        broker = await _streaming_broker(tmp_path, _ok_sse("one", "two"), "a", store=store)
        stream = broker.stream("hi")
        assert await anext(stream) == "one"
        closing = asyncio.create_task(stream.aclose())
        await asyncio.wait_for(writing.wait(), timeout=1)
        closing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await closing
        assert stream.closed
        assert len(broker._streams) == 1
        again = [asyncio.create_task(c.aclose()) for c in (stream, broker)]
        await asyncio.sleep(0)
        assert not any(task.done() for task in again)
        release_write.set()
        await _finished(*again)
        assert [task.exception() for task in again] == [None, None]
        assert store.rows == 1
        assert not broker._streams

    asyncio.run(run())


def test_a_stream_that_failed_to_settle_is_still_let_go(tmp_path, monkeypatch):
    async def run():
        broker = await _streaming_broker(tmp_path, _ok_sse("one", "two"), "a")

        async def broken(_call):
            raise OSError("settlement failed")

        monkeypatch.setattr(broker._router, "_settled", broken)
        stream = broker.stream("hi")
        assert await anext(stream) == "one"
        with pytest.raises(OSError, match="settlement failed"):
            await stream.aclose()
        assert stream.closed
        assert not broker._streams
        await broker.aclose()

    asyncio.run(run())


@pytest.mark.parametrize(
    "options",
    [{"fastest_of": 0}, {"parallel_recovery": 1}, {"stream_selection_window": -1}],
    ids=lambda options: next(iter(options)),
)
def test_invalid_racing_options_are_refused_where_the_stream_is_made(tmp_path, options):
    async def run():
        async with AsyncBroker(home=tmp_path, sync=None) as broker:
            with pytest.raises(ValueError, match=next(iter(options))):
                broker.stream("hi", **options)
            assert not broker._streams
            assert broker._provisioned is False

    asyncio.run(run())


@pytest.mark.parametrize("fault", ["provisioning", "pool"])
def test_a_failed_start_closes_the_stream_and_the_broker_lets_it_go(tmp_path, monkeypatch, fault):
    async def run():
        broker = await _streaming_broker(tmp_path, lambda _request: httpx.Response(500), "a")
        provisions = []

        async def ensure_pool():
            provisions.append(1)
            if fault == "provisioning":
                raise OSError("registry is unreachable")

        monkeypatch.setattr(broker, "ensure_pool", ensure_pool)
        stream = broker.for_scope("alice").stream("hi")
        with pytest.raises(OSError if fault == "provisioning" else NoLLMAvailableError):
            await anext(stream)
        assert stream.closed
        assert not broker._streams
        with pytest.raises(StopAsyncIteration):
            await anext(stream)
        with pytest.raises(RuntimeError, match="the stream is closed"):
            await stream.another()
        assert provisions == [1]
        await stream.aclose()
        await broker.aclose()

    asyncio.run(run())
