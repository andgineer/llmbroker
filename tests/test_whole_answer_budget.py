"""``wait`` bounds the whole answer, in provider time: the clock is disarmed across
every yield and pushed on by what the consumer held, so reading slowly can never spend
it. Past the first delta an exhausted budget ends the call — the model answered and did
nothing wrong, so it is journaled as a budget it did not finish within, never cooled, and
nothing is retried once output has reached the caller.
"""

import asyncio
from contextlib import aclosing
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from support import CLOCK_SLACK, make_ring

from llmbroker import chat
from llmbroker.broker.learning import Learner
from llmbroker.broker.options import CallOptions
from llmbroker.broker.pool import LLMPool
from llmbroker.broker.result import CallReceipt
from llmbroker.broker.router import Router
from llmbroker.exceptions import (
    LLMRequestError,
    LLMTimeoutError,
    NoLLMAvailableError,
    StreamInterruptedError,
    StreamReplacementError,
)
from llmbroker.models import CallStatus, LifecyclePhase, LLMConfig
from llmbroker.optimizer import Optimizer

_SSE = {"content-type": "text/event-stream"}
_DONE = b"data: [DONE]\n\n"


class _RecordingStore:
    def __init__(self) -> None:
        self.rows: list = []

    async def record(self, call) -> None:
        self.rows.append(call)

    async def record_quality(self, call_id, score, *, scope=None):
        pass

    async def calls(self, *, limit: int, **_kw) -> list:
        return self.rows[::-1][:limit]


def _cfg(name: str) -> LLMConfig:
    return LLMConfig(name=name, base_url=f"https://{name}/v1", model="m", api_key_ref="K")


async def _router(*names: str) -> tuple[Router, LLMPool, _RecordingStore]:
    """Pool in curated order: the first name given is the preferred model."""
    pool = LLMPool()
    for order, name in enumerate(names):
        await pool.add(_cfg(name), order)
    store = _RecordingStore()
    return Router(pool, store, learner=Learner(Optimizer(), store, pool)), pool, store


def _mount(router: Router, handler) -> None:
    router._http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=30.0)


def _delta(text: str) -> bytes:
    return b'data: {"choices": [{"delta": {"content": "%s"}}]}\n\n' % text.encode()


def _responder(body):
    return lambda _r: httpx.Response(200, content=body(), headers=_SSE)


def _stream(router: Router, receipt: CallReceipt | None = None, **kwargs):
    return router.stream(
        make_ring(),
        [{"role": "user", "content": "hi"}],
        receipt if receipt is not None else CallReceipt(),
        CallOptions(**kwargs),
    )


async def _drain(router: Router, **kwargs) -> list[str]:
    async with aclosing(_stream(router, **kwargs)) as stream:
        return [d async for d in stream]


def test_validation_time_spends_the_shared_continuation_budget():
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(request.url.host or "")
        return httpx.Response(
            200,
            content=_delta(request.url.host or "") + _DONE,
            headers=_SSE,
        )

    async def run():
        router, _, _ = await _router("a", "b")
        _mount(router, handler)
        stream = _stream(router, wait=0.1)
        async with aclosing(stream):
            assert "".join([delta async for delta in stream]) == "a"
            await asyncio.sleep(0.11)
            return await stream.another()

    assert asyncio.run(run()) is None
    assert requested == ["a"]


def test_a_buffered_answer_survives_shared_deadline_expiry():
    async def run():
        router, _, _ = await _router("a", "b")
        _mount(
            router,
            lambda request: httpx.Response(
                200,
                content=_delta(request.url.host or "") + _DONE,
                headers=_SSE,
            ),
        )
        stream = _stream(router, fastest_of=2, wait=0.1)
        async with aclosing(stream):
            first = "".join([delta async for delta in stream])
            await asyncio.sleep(0.11)
            second = await stream.another()
            return first, second.text

    assert asyncio.run(run()) == ("a", "b")


def test_an_ordinary_consumer_pause_extends_the_deadline_for_a_reserve():
    async def run():
        b_open = asyncio.Event()

        async def recovery():
            await b_open.wait()
            await asyncio.sleep(0.01)
            yield _delta("a")
            await asyncio.sleep(0.1)
            yield _DONE

        async def ordinary():
            b_open.set()
            yield _delta("b")
            yield _DONE

        router, pool, _ = await _router("a", "b")
        await pool.cool_down(pool.config("a"), 60)
        pool._slots["a"].cooldown_until = datetime.now(UTC) - timedelta(seconds=1)
        _mount(router, _lanes({"a": recovery, "b": ordinary}))
        stream = _stream(router, wait=0.08)
        async with aclosing(stream):
            assert await anext(stream) == "b"
            await asyncio.sleep(0.12)
            with pytest.raises(StopAsyncIteration):
                await anext(stream)
            return await stream.another()

    assert asyncio.run(run()).text == "a"


async def _dribbles():
    """Opens at once and then keeps going far past any budget under test."""
    yield _delta("one")
    for _ in range(50):
        await asyncio.sleep(0.05)
        yield _delta("more")
    yield _DONE


async def _prompt_body():
    yield _delta("one")
    yield _delta("two")
    yield _delta("three")
    yield _DONE


# ── the budget covers the answer, not only its opening ───────────────────────


def test_a_budget_bounds_the_whole_answer_however_it_is_chunked():
    """The point: a model that opens at once and then takes its time is inside no
    budget just because its first delta was prompt."""

    async def run():
        router, _, _ = await _router("a")
        _mount(router, _responder(_dribbles))
        with pytest.raises(LLMTimeoutError):
            await _drain(router, wait=0.3)

    asyncio.run(run())


def test_the_deltas_already_yielded_stand():
    async def run():
        router, _, _ = await _router("a")
        _mount(router, _responder(_dribbles))
        seen: list[str] = []
        with pytest.raises(LLMTimeoutError):
            async for delta in _stream(router, wait=0.3):
                seen.append(delta)
        return seen

    assert asyncio.run(run())[0] == "one"


def test_a_slow_consumer_never_spends_the_budget():
    """The load-bearing one: the clock runs only while the library waits on the
    provider, so a consumer that dawdles between deltas can never trip it."""

    async def run():
        router, _, _ = await _router("a")
        _mount(router, _responder(_prompt_body))
        seen: list[str] = []
        async for delta in _stream(router, wait=0.2):
            seen.append(delta)
            await asyncio.sleep(0.3)  # far longer than the whole budget
        return seen

    assert asyncio.run(run()) == ["one", "two", "three"]


def test_a_budget_still_bounds_the_wait_for_the_first_delta():
    """The other side of the boundary: nothing arrived at all, which is silence and is
    cooled — the caller's own timeout still ends the call."""

    async def slow_to_open():
        await asyncio.sleep(5)
        yield _delta("one")
        yield _DONE

    async def run():
        router, pool, _ = await _router("a")
        _mount(router, _responder(slow_to_open))
        async with asyncio.timeout(5):
            with pytest.raises(NoLLMAvailableError):
                await _drain(router, wait=0.3)
        return pool.state("a").phase, pool.state("a").fail_count

    assert asyncio.run(run()) == (LifecyclePhase.COOLING, 1)


def test_no_budget_leaves_streaming_unbounded():
    """Unset is off: the library bounds nothing it was not asked to."""

    async def run():
        router, pool, store = await _router("a")
        _mount(router, _responder(_prompt_body))
        async with asyncio.timeout(10):
            deltas = await _drain(router)
        return deltas, [row.status for row in store.rows], pool.state("a").phase

    assert asyncio.run(run()) == (
        ["one", "two", "three"],
        [CallStatus.OK],
        LifecyclePhase.AVAILABLE,
    )


# ── what an exhausted budget is, and what it is not ──────────────────────────


def test_an_exhausted_budget_does_not_cool_the_model():
    """The model answered and did nothing wrong; cooling it would take it from every
    other caller over one caller's clock. Only silence for the whole budget cools."""

    async def run():
        router, pool, store = await _router("a")
        _mount(router, _responder(_dribbles))
        with pytest.raises(LLMTimeoutError):
            await _drain(router, wait=0.3)
        return pool, store.rows

    pool, rows = asyncio.run(run())
    assert pool.state("a").phase is LifecyclePhase.AVAILABLE
    assert pool.state("a").fail_count == 0
    assert [row.cooldown_until for row in rows] == [None]


def test_an_exhausted_budget_journals_the_time_it_did_not_finish_within():
    async def run():
        router, _, store = await _router("a")
        _mount(router, _responder(_dribbles))
        with pytest.raises(LLMTimeoutError):
            await _drain(router, wait=0.3)
        return store.rows

    (row,) = asyncio.run(run())
    assert row.status is CallStatus.ERROR
    # Not the caller's `wait` to the millisecond: routing runs inside the budget, so
    # what the attempt was given is what it missed.
    assert row.budget_ms == pytest.approx(300, abs=50)


def test_an_exhausted_budget_is_not_a_stream_death():
    """ "The stream died" and "my own budget ran out" are different states for a host."""

    async def run():
        router, _, _ = await _router("a")
        _mount(router, _responder(_dribbles))
        with pytest.raises(LLMTimeoutError) as excinfo:
            await _drain(router, wait=0.3)
        return excinfo.value

    assert not isinstance(asyncio.run(run()), StreamInterruptedError)


def test_the_next_caller_is_handed_a_sibling():
    """The miss is evidence like any other: an equally tight caller goes elsewhere."""

    def handler(request: httpx.Request) -> httpx.Response:
        body = _dribbles if request.url.host == "a" else _prompt_body
        return httpx.Response(200, content=body(), headers=_SSE)

    async def run():
        router, _, _ = await _router("a", "b")
        _mount(router, handler)
        with pytest.raises(LLMTimeoutError):
            await _drain(router, wait=0.3)

        receipt = CallReceipt()
        async with asyncio.timeout(5):
            _ = [d async for d in _stream(router, receipt, wait=0.5)]
        return receipt.llm_name

    assert asyncio.run(run()) == "b"


def test_a_slow_consumer_does_not_inflate_the_journaled_budget():
    """The miss is evidence about the model, so it is the provider-time budget that
    is journaled — a reader that dawdled must not enlarge the bound it teaches."""

    async def run():
        router, _, store = await _router("a")
        _mount(router, _responder(_dribbles))
        with pytest.raises(LLMTimeoutError):
            async for _ in _stream(router, wait=0.3):
                await asyncio.sleep(0.2)
        return store.rows

    (row,) = asyncio.run(run())
    assert row.budget_ms == pytest.approx(300, abs=50)


# ── a provider that stalls is not a budget that ran out ──────────────────────

_CEILING = 0.2


async def _stalls_after_text():
    yield _delta("one")
    await asyncio.Event().wait()


async def _stall(monkeypatch, body, *, wait, reading=0.0):
    """Read one stalling model under a shortened HTTP ceiling; what it raised and left."""
    monkeypatch.setattr(chat, "HTTP_TIMEOUT", _CEILING)
    router, pool, store = await _router("a")
    _mount(router, _responder(body))
    seen: list[str] = []
    with pytest.raises(LLMRequestError) as excinfo:
        async with asyncio.timeout(5):
            async for delta in _stream(router, wait=wait):
                seen.append(delta)
                await asyncio.sleep(reading)
    (row,) = store.rows
    assert pool._slots["a"].in_flight == 0
    return seen, excinfo.value, row, pool.state("a").phase


@pytest.mark.parametrize("reading", [0.0, 0.3], ids=["prompt", "paused"])
@pytest.mark.parametrize("wait", [None, 5.0], ids=["no-budget", "longer-budget"])
async def test_a_stall_after_text_inside_the_budget_is_the_providers(monkeypatch, wait, reading):
    seen, error, row, phase = await _stall(
        monkeypatch, _stalls_after_text, wait=wait, reading=reading
    )
    assert seen == ["one"]
    assert isinstance(error, StreamInterruptedError)
    assert phase is LifecyclePhase.COOLING
    assert row.status is CallStatus.ERROR
    assert row.budget_ms is None


@pytest.mark.parametrize("reading", [0.0, 0.3], ids=["prompt", "paused"])
async def test_a_stall_after_text_past_a_shorter_budget_is_a_miss(monkeypatch, reading):
    seen, error, row, phase = await _stall(
        monkeypatch, _stalls_after_text, wait=0.1, reading=reading
    )
    assert seen == ["one"]
    assert isinstance(error, LLMTimeoutError)
    assert phase is LifecyclePhase.AVAILABLE
    assert row.budget_ms is not None and 0 < row.budget_ms <= 100


@pytest.mark.parametrize(
    ("wait", "missed"),
    [(0.1, True), (None, False), (0.5, False)],
    ids=["shorter-budget", "no-budget", "longer-budget"],
)
async def test_a_stall_before_text_cools_whichever_clock_ran_out(monkeypatch, wait, missed):
    seen, error, row, phase = await _stall(monkeypatch, _silent, wait=wait)
    assert seen == []
    assert isinstance(error, NoLLMAvailableError)
    assert error.reason == "timeout"
    assert phase is LifecyclePhase.COOLING
    assert (row.budget_ms is not None) is missed


async def test_a_reader_slower_than_the_ceiling_still_gets_the_whole_answer(monkeypatch):
    monkeypatch.setattr(chat, "HTTP_TIMEOUT", _CEILING)
    router, _, store = await _router("a")
    _mount(router, _responder(_prompt_body))
    seen: list[str] = []
    async for delta in _stream(router, wait=5.0):
        seen.append(delta)
        await asyncio.sleep(0.3)
    assert seen == ["one", "two", "three"]
    assert [row.status for row in store.rows] == [CallStatus.OK]


# ── the body of an error is provider time too ────────────────────────────────


async def test_a_blocked_error_body_ends_at_the_budget():
    router, pool, store = await _router("a")
    _mount(router, lambda _r: httpx.Response(429, content=_silent()))
    loop = asyncio.get_running_loop()
    started = loop.time()
    with pytest.raises(NoLLMAvailableError) as excinfo:
        await asyncio.wait_for(_drain(router, wait=0.2), timeout=3.0)
    assert 0.2 - CLOCK_SLACK <= loop.time() - started < 2.0
    assert excinfo.value.reason == "timeout"
    assert len(store.rows) == 1
    assert pool._slots["a"].in_flight == 0


async def test_a_prompt_error_body_keeps_its_status_text_and_retry_after():
    async def refusal():
        yield b"slow "
        yield b"down"

    router, _, store = await _router("a")
    _mount(router, lambda _r: httpx.Response(429, content=refusal(), headers={"Retry-After": "30"}))
    with pytest.raises(NoLLMAvailableError):
        await _drain(router, wait=2.0)
    (row,) = store.rows
    assert (row.status, row.http_status, row.error_detail) == (
        CallStatus.RATE_LIMITED,
        429,
        "slow down",
    )
    assert (row.cooldown_until - row.ts).total_seconds() == pytest.approx(30, abs=1)


# ── one budget, several lanes ────────────────────────────────────────────────


async def _silent():
    await asyncio.Event().wait()
    yield _DONE  # pragma: no cover - the lane is cancelled or times out first


def _lanes(bodies: dict):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=bodies[request.url.host or ""](), headers=_SSE)

    return handler


def test_a_dribbling_provisional_lane_is_replaced_by_a_hidden_complete_answer():
    """The budget ends the lane the caller was reading, but a sibling had already
    finished inside it — so the call ends on that answer, not on the timeout."""

    async def run():
        async def dribbles():
            yield _delta("a-partial")
            for _ in range(50):
                await asyncio.sleep(0.05)
                yield _delta("more")
            yield _DONE  # pragma: no cover

        async def completes():
            await asyncio.sleep(0.15)
            yield _delta("b-whole")
            yield _DONE

        router, _, store = await _router("a", "b")
        _mount(router, _lanes({"a": dribbles, "b": completes}))
        receipt = CallReceipt()
        seen: list[str] = []
        raised = None
        try:
            async for delta in _stream(router, receipt, fastest_of=2, wait=0.5):
                seen.append(delta)
        except StreamReplacementError as exc:
            raised = exc
        return seen, raised, receipt, store

    seen, raised, receipt, store = asyncio.run(run())
    assert seen[0] == "a-partial"
    assert set(seen) <= {"a-partial", "more"}
    assert raised is not None
    assert (raised.streamed_llm_name, raised.replacement.text) == ("a", "b-whole")
    assert receipt.llm_name == "b"
    assert {row.llm_name: row.status for row in store.rows}["b"] is CallStatus.OK


def test_no_lane_complete_at_the_shared_deadline_leaves_nothing_to_replace():
    """Partial provisional output stays non-authoritative: with nothing complete when the
    budget runs out, the call ends on the failure belonging to the text the caller saw."""

    async def run():
        async def dribbles():
            yield _delta("a-partial")
            for _ in range(50):
                await asyncio.sleep(0.05)
                yield _delta("more")
            yield _DONE  # pragma: no cover

        router, _, _ = await _router("a", "b")
        _mount(router, _lanes({"a": dribbles, "b": _silent}))
        seen: list[str] = []
        with pytest.raises(LLMTimeoutError):
            async for delta in _stream(router, fastest_of=2, wait=0.4):
                seen.append(delta)
        return seen

    assert asyncio.run(run())[0] == "a-partial"


def test_every_racing_lane_is_given_the_one_budget_and_not_a_share_of_it():
    async def run():
        router, _, store = await _router("a", "b")
        _mount(router, _lanes({"a": _silent, "b": _silent}))
        loop = asyncio.get_running_loop()
        started = loop.time()
        with pytest.raises(NoLLMAvailableError) as raised:
            await asyncio.wait_for(
                _drain(router, fastest_of=2, parallel_recovery=False, wait=0.3),
                timeout=3.0,
            )
        return raised.value, loop.time() - started, store

    error, elapsed, store = asyncio.run(run())
    assert error.reason == "timeout"
    # Neither doubled by the second lane nor halved into per-lane shares.
    assert 0.3 - CLOCK_SLACK <= elapsed < 0.9
    assert {row.llm_name for row in store.rows} == {"a", "b"}
    assert all(row.budget_ms is not None and 0 < row.budget_ms <= 300 for row in store.rows)


def test_a_slow_consumer_changes_neither_the_winner_nor_the_journaled_budget():
    """The lanes are drained in the background, so the reader's own pace can neither
    spend the budget nor decide which provider finished first."""

    async def run():
        async def prompt_lane():
            yield _delta("a-one")
            yield _delta("a-two")
            yield _DONE

        router, _, store = await _router("a", "b")
        _mount(router, _lanes({"a": prompt_lane, "b": _silent}))
        receipt = CallReceipt()
        seen: list[str] = []
        async for delta in _stream(router, receipt, fastest_of=2, wait=0.3):
            seen.append(delta)
            await asyncio.sleep(0.2)  # longer than the whole budget
        return seen, receipt, store

    seen, receipt, store = asyncio.run(run())
    assert seen == ["a-one", "a-two"]
    assert receipt.llm_name == "a"
    rows = {row.llm_name: row for row in store.rows}
    assert rows["a"].status is CallStatus.OK
    assert rows["a"].budget_ms is None


def test_buffered_replay_after_completion_is_not_timed_out_by_consumer_delay():
    """Once the winner's provider has finished, what is left is memory: handing it over
    is not placed under a new answer deadline."""

    async def run():
        async def whole_answer():
            yield _delta("one")
            yield _delta("two")
            yield _delta("three")
            yield _DONE

        router, _, store = await _router("a", "b")
        _mount(router, _lanes({"a": whole_answer, "b": _silent}))
        seen: list[str] = []
        async for delta in _stream(router, fastest_of=2, wait=0.3):
            seen.append(delta)
            await asyncio.sleep(0.25)
        return seen, [row.status for row in store.rows if row.llm_name == "a"]

    assert asyncio.run(run()) == (["one", "two", "three"], [CallStatus.OK])
