"""One routed attempt settles once: wherever it is cut or breaks, exactly its own slot
goes back. Every case keeps a second slot of the same model busy, so a slot returned
twice shows as plainly as one never returned."""

import asyncio
from collections.abc import Callable

import httpx
import pytest
from support import make_ring

from llmbroker.broker.learning import Learner
from llmbroker.broker.options import CallOptions
from llmbroker.broker.pool import LLMPool
from llmbroker.broker.result import CallReceipt
from llmbroker.broker.router import Router
from llmbroker.exceptions import NoLLMAvailableError
from llmbroker.models import CallStatus, LifecyclePhase, LLMConfig
from llmbroker.optimizer import Optimizer
from llmbroker.wire.chat_completions import CHAT_COMPLETIONS

_MESSAGES = [{"role": "user", "content": "hi"}]
_LIMIT = 2.0

both_routes = pytest.mark.parametrize("streamed", [False, True], ids=["completion", "stream"])


class _Store:
    def __init__(self) -> None:
        self.calls: list = []

    async def record(self, call):
        self.calls.append(call)

    async def record_quality(self, call_id, score, *, scope=None):
        pass


class _Bench:
    """A router over one model, one slot of which is already busy with another call."""

    def __init__(self, router: Router, pool: LLMPool, store: _Store) -> None:
        self.router = router
        self.pool = pool
        self.store = store
        self.ring = make_ring()

    @property
    def busy(self) -> int:
        return self.pool._slots["a"].in_flight

    @property
    def statuses(self) -> list[CallStatus]:
        return [call.status for call in self.store.calls]

    async def call(self, *, streamed: bool) -> str:
        if not streamed:
            return (await self.router.chat(self.ring, _MESSAGES, CallOptions(wait=0))).text
        stream = self.router.stream(self.ring, _MESSAGES, CallReceipt(), CallOptions(wait=0))
        try:
            return "".join([delta async for delta in stream])
        finally:
            await stream.aclose()


async def _bench(
    handler: Callable[[httpx.Request], httpx.Response],
    *,
    store: _Store | None = None,
    optimizer: Optimizer | None = None,
) -> _Bench:
    pool = LLMPool(optimizer=optimizer)
    config = LLMConfig(name="a", base_url="https://a/v1", model="m", api_key_ref="K", parallel=2)
    await pool.add(config, 0)
    store = store or _Store()
    learner = Learner(optimizer, store, pool) if optimizer is not None else None
    router = Router(pool, store, optimizer=optimizer, learner=learner)
    router._http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    await pool.acquire(None, payable=frozenset({"K"}))
    return _Bench(router, pool, store)


def _answer(request: httpx.Request) -> httpx.Response:
    if b'"stream":true' in request.content.replace(b" ", b""):
        return httpx.Response(
            200,
            content=b'data: {"choices": [{"delta": {"content": "ok"}}]}\n\ndata: [DONE]\n\n',
            headers={"content-type": "text/event-stream"},
        )
    return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})


def _never_asked(_request: httpx.Request) -> httpx.Response:
    raise AssertionError("no request may open")


async def _cut(task: asyncio.Task) -> None:
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, _LIMIT)


def _after_reservation(bench: _Bench, lookup) -> None:
    """Answer the lookup that picks the candidates and hand ``lookup`` the next one, as a
    rebuild landing between the two does."""
    original, asked = bench.ring.resolve, []

    async def resolve(ref):
        asked.append(ref)
        return await (original(ref) if len(asked) == 1 else lookup())

    bench.ring.resolve = resolve  # type: ignore[method-assign]


@both_routes
def test_a_call_cancelled_while_rereading_its_key_returns_its_slot(streamed):
    async def run():
        bench = await _bench(_never_asked)
        reading = asyncio.Event()

        async def lookup():
            reading.set()
            await asyncio.Event().wait()

        _after_reservation(bench, lookup)
        task = asyncio.create_task(bench.call(streamed=streamed))
        await asyncio.wait_for(reading.wait(), _LIMIT)
        assert bench.busy == 2
        await _cut(task)
        return bench

    bench = asyncio.run(run())
    assert bench.busy == 1
    assert bench.statuses == []  # nothing reached the provider, so there is nothing to record


@both_routes
def test_a_lane_answered_past_while_rereading_its_key_returns_its_slot_without_a_row(streamed):
    async def run():
        bench = await _bench(_answer)
        reserve = LLMConfig(name="b", base_url="https://b/v1", model="m", api_key_ref="K2")
        await bench.pool.add(reserve, 1)
        bench.ring = make_ring({"K": "secret", "K2": "secret"})
        original, asked = bench.ring.resolve, []

        async def resolve(ref):
            asked.append(ref)
            if asked.count("K2") == 2:
                await asyncio.Event().wait()
            return await original(ref)

        bench.ring.resolve = resolve  # type: ignore[method-assign]
        if streamed:
            stream = bench.router.stream(
                bench.ring, _MESSAGES, CallReceipt(), CallOptions(fastest_of=2)
            )
            text = await asyncio.wait_for(anext(stream), _LIMIT)
            await asyncio.wait_for(stream.aclose(), _LIMIT)
        else:
            call = bench.router.chat(bench.ring, _MESSAGES, CallOptions(fastest_of=2))
            text = (await asyncio.wait_for(call, _LIMIT)).text
        assert asked.count("K2") == 2
        return text, bench

    text, bench = asyncio.run(run())
    assert text == "ok"
    assert [(call.llm_name, call.status) for call in bench.store.calls] == [("a", CallStatus.OK)]
    assert (bench.busy, bench.pool._slots["b"].in_flight) == (1, 0)


@both_routes
def test_a_key_lookup_that_breaks_returns_the_slot_and_raises(streamed):
    async def run():
        bench = await _bench(_never_asked)

        async def lookup():
            raise RuntimeError("ring bug")

        _after_reservation(bench, lookup)
        with pytest.raises(RuntimeError, match="ring bug"):
            await asyncio.wait_for(bench.call(streamed=streamed), _LIMIT)
        return bench

    bench = asyncio.run(run())
    assert bench.busy == 1
    assert bench.statuses == [CallStatus.ERROR]


@both_routes
def test_a_request_that_cannot_be_built_returns_the_slot_and_raises(monkeypatch, streamed):
    def refuse(*args, **kwargs):
        raise RuntimeError("build bug")

    monkeypatch.setattr(type(CHAT_COMPLETIONS), "build_request", refuse)

    async def run():
        bench = await _bench(_never_asked)
        with pytest.raises(RuntimeError, match="build bug"):
            await asyncio.wait_for(bench.call(streamed=streamed), _LIMIT)
        return bench

    bench = asyncio.run(run())
    assert bench.busy == 1
    assert bench.statuses == [CallStatus.ERROR]
    assert bench.pool.state("a").phase is LifecyclePhase.AVAILABLE


@both_routes
def test_a_client_that_cannot_open_cools_the_model_like_any_socket_error(monkeypatch, streamed):
    """An unreadable CA bundle surfaces as an ``OSError`` on building the client, and both
    routes dispose of it as one raised by the request itself."""

    def refuse():
        raise FileNotFoundError("no CA bundle")

    async def run():
        bench = await _bench(_never_asked)
        bench.router._http_client = None
        monkeypatch.setattr("llmbroker.chat.make_client", refuse)
        with pytest.raises(NoLLMAvailableError):
            await asyncio.wait_for(bench.call(streamed=streamed), _LIMIT)
        return bench

    bench = asyncio.run(run())
    assert bench.busy == 1
    assert bench.statuses == [CallStatus.ERROR]
    assert bench.pool.state("a").phase is LifecyclePhase.COOLING


@both_routes
def test_provider_io_that_breaks_returns_the_slot_and_raises(streamed):
    def crash(_request):
        raise RuntimeError("transport bug")

    async def run():
        bench = await _bench(crash)
        with pytest.raises(RuntimeError, match="transport bug"):
            await asyncio.wait_for(bench.call(streamed=streamed), _LIMIT)
        return bench

    bench = asyncio.run(run())
    assert bench.busy == 1
    assert bench.statuses == [CallStatus.ERROR]


def test_a_completion_cancelled_at_the_provider_returns_its_slot_and_records_nothing():
    async def run():
        asked = asyncio.Event()

        async def hang(_request):
            asked.set()
            await asyncio.Event().wait()

        bench = await _bench(hang)
        task = asyncio.create_task(bench.call(streamed=False))
        await asyncio.wait_for(asked.wait(), _LIMIT)
        await _cut(task)
        return bench

    bench = asyncio.run(run())
    assert bench.busy == 1
    assert bench.statuses == []


@both_routes
def test_cancelling_a_call_while_its_row_is_written_returns_one_slot(streamed):
    async def run():
        writing, written = asyncio.Event(), asyncio.Event()

        class _SlowStore(_Store):
            async def record(self, call):
                writing.set()
                await written.wait()
                await super().record(call)

        bench = await _bench(_answer, store=_SlowStore())
        task = asyncio.create_task(bench.call(streamed=streamed))
        await asyncio.wait_for(writing.wait(), _LIMIT)
        task.cancel()
        written.set()  # closing a stream waits for a row already being written
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, _LIMIT)
        return bench

    assert asyncio.run(run()).busy == 1


@pytest.mark.parametrize("status", [200, 400, 500])
@both_routes
def test_cancelling_a_call_while_its_slot_is_going_back_returns_one_slot(streamed, status):
    async def run():
        answered = asyncio.Event()

        def handler(request):
            return _answer(request) if status == 200 else httpx.Response(status, text="no")

        bench = await _bench(handler)
        for name in ("release", "cool_down"):
            original = getattr(bench.pool, name)

            async def spied(*args, original=original):
                answered.set()
                await original(*args)

            setattr(bench.pool, name, spied)
        original_acquire = bench.pool.acquire_many

        async def acquire_many(*args, **kwargs):
            taken = await original_acquire(*args, **kwargs)
            await bench.pool._cond.acquire()  # a contended pool: settlement has to queue
            return taken

        bench.pool.acquire_many = acquire_many  # type: ignore[method-assign]
        task = asyncio.create_task(bench.call(streamed=streamed))
        await asyncio.wait_for(answered.wait(), _LIMIT)
        task.cancel()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        bench.pool._cond.release()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, _LIMIT)
        for _ in range(5):
            await asyncio.sleep(0)
        return bench

    assert asyncio.run(run()).busy == 1


@both_routes
def test_a_store_that_fails_leaves_the_answer_and_one_slot_back(streamed):
    class _BrokenStore(_Store):
        async def record(self, call):
            raise OSError("journal is gone")

    async def run():
        bench = await _bench(_answer, store=_BrokenStore())
        return await asyncio.wait_for(bench.call(streamed=streamed), _LIMIT), bench

    text, bench = asyncio.run(run())
    assert text == "ok"
    assert bench.busy == 1


@pytest.mark.parametrize("broken", ["cool_down", "raise_budget_bound"])
@both_routes
def test_a_settlement_that_breaks_still_returns_one_slot(monkeypatch, streamed, broken):
    """The disposal itself failing is a bug like any other: raised, never a lost slot."""

    def refuse(*args, **kwargs):
        raise RuntimeError("settlement bug")

    async def run():
        async def stall(_request):
            await asyncio.Event().wait()

        bench = await _bench(stall if broken == "raise_budget_bound" else _limited)
        monkeypatch.setattr(bench.pool, broken, refuse)
        wait = 0.05 if broken == "raise_budget_bound" else 0
        with pytest.raises(RuntimeError, match="settlement bug"):
            if streamed:
                stream = bench.router.stream(
                    bench.ring, _MESSAGES, CallReceipt(), CallOptions(wait=wait)
                )
                await asyncio.wait_for(anext(stream), _LIMIT)
            else:
                await asyncio.wait_for(
                    bench.router.chat(bench.ring, _MESSAGES, CallOptions(wait=wait)), _LIMIT
                )
        return bench

    bench = asyncio.run(run())
    assert bench.busy == 1
    assert bench.statuses == [CallStatus.ERROR]


def _limited(_request: httpx.Request) -> httpx.Response:
    return httpx.Response(429, headers={"Retry-After": "5"}, text="slow down")


@both_routes
def test_a_settled_call_returns_exactly_its_own_slot(streamed):
    async def run():
        bench = await _bench(_answer, optimizer=Optimizer())
        assert await asyncio.wait_for(bench.call(streamed=streamed), _LIMIT) == "ok"
        return bench

    bench = asyncio.run(run())
    assert bench.busy == 1
    assert bench.statuses == [CallStatus.OK]


@both_routes
def test_an_answer_ends_a_cooldown_for_the_caller_its_slot_wakes(streamed):
    """Nothing wakes that caller again before the cooldown runs out, so the model must
    already be available when the slot goes back."""

    async def run():
        asked, go = asyncio.Event(), asyncio.Event()

        async def handler(request):
            asked.set()
            await go.wait()
            return _answer(request)

        bench = await _bench(handler)
        answering = asyncio.create_task(bench.call(streamed=streamed))
        await asyncio.wait_for(asked.wait(), _LIMIT)
        await bench.pool.cool_down(bench.pool.config("a"), 60.0)  # the other call fails
        waiting = asyncio.create_task(bench.pool.acquire(None, payable=frozenset({"K"})))
        await asyncio.sleep(0.01)
        assert not waiting.done()
        go.set()
        assert await asyncio.wait_for(answering, _LIMIT) == "ok"
        return await asyncio.wait_for(waiting, _LIMIT)

    assert asyncio.run(run()).name == "a"
