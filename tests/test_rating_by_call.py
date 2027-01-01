"""The delayed rating entry point: a rating names the call it rates, by the call's
own id or by the trace the request was made under."""

import asyncio
from contextlib import aclosing
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import aiosqlite
import httpx
import pytest
from support import make_ring

from llmbroker.broker import llms as llms_module
from llmbroker.broker.broker import AsyncBroker
from llmbroker.broker.options import CallOptions
from llmbroker.broker.pool import LLMPool
from llmbroker.broker.result import CallReceipt, StreamHandle
from llmbroker.broker.router import Router
from llmbroker.exceptions import UnknownCallError
from llmbroker.models import Call, CallStatus, LifecyclePhase, LLMConfig, Usage
from llmbroker.optimizer import Optimizer
from llmbroker.sqlite import Store as SqliteStore
from llmbroker.standalone.registry import Registry
from llmbroker.standalone.secrets import DictSecrets
from llmbroker.standalone.store import InMemoryStore

_PATCH = "llmbroker.broker.router.call_provider"


def test_continuation_results_rate_distinct_answered_rows_without_reads():
    class _Store:
        def __init__(self) -> None:
            self.calls = []
            self.ratings = []

        async def record(self, call) -> None:
            self.calls.append(call)

        async def record_quality(self, call_id, score, *, scope=None) -> None:
            self.ratings.append((call_id, score, scope))

    def response(name: str) -> bytes:
        return (
            b'data: {"choices": [{"delta": {"content": "'
            + name.encode()
            + b'"}}]}\n\ndata: [DONE]\n\n'
        )

    async def run():
        pool = LLMPool()
        for order, name in enumerate(("a", "b")):
            await pool.add(
                LLMConfig(
                    name=name,
                    base_url=f"https://{name}/v1",
                    model="m",
                    api_key_ref="K",
                ),
                order,
            )
        store = _Store()
        router = Router(pool, store)
        router._http_client = httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(
                    200,
                    content=response(request.url.host or ""),
                    headers={"content-type": "text/event-stream"},
                ),
            ),
        )
        receipt = CallReceipt()
        routed = router.stream(
            make_ring({"alice/K": "secret"}, scope="alice"),
            [{"role": "user", "content": "hi"}],
            receipt,
            CallOptions(operation="summarize", fastest_of=2),
        )

        stream = StreamHandle(
            routed,
            receipt,
            operation="summarize",
            store=store,
            scope="alice",
            observe_quality=None,
        )
        async with aclosing(stream):
            assert "".join([delta async for delta in stream]) == "a"
            initial_id = receipt.call_id
            second = await stream.another()
            await second.record_quality(0.0)
            await stream.record_quality(1.0)
            assert receipt.call_id == initial_id
        return store, initial_id, second

    store, initial_id, second = asyncio.run(run())
    assert initial_id != second.call_id
    assert store.ratings == [(second.call_id, 0.0, "alice"), (initial_id, 1.0, "alice")]
    assert {call.id for call in store.calls if call.status is CallStatus.OK} == {
        initial_id,
        second.call_id,
    }


def _registry(tmp_path):
    f = tmp_path / "llms.toml"
    f.write_text(
        '[[llms]]\nname="p1"\nbase_url="https://x/v1"\nmodel="m"\napi_key_ref="K"\n'
        '[[llms]]\nname="p2"\nbase_url="https://y/v1"\nmodel="m"\napi_key_ref="K"\n',
    )
    return Registry(f)


def _broker(tmp_path, store=None, optimize=True) -> AsyncBroker:
    return AsyncBroker(
        registry=_registry(tmp_path),
        secrets=DictSecrets({"K": "test"}),
        store=store if store is not None else SqliteStore(str(tmp_path / "b.db")),
        optimize=optimize,
        sync=None,
    )


async def _journal(broker, id_, **kw) -> str:
    """Put one call row in the journal for a rating to name."""
    await broker._store.record(
        Call(
            id=id_,
            llm_name=kw.pop("llm_name", "p1"),
            operation=kw.pop("operation", "summarize"),
            trace_id=kw.pop("trace_id", None),
            status=kw.pop("status", CallStatus.OK),
            ts=kw.pop("ts", datetime.now(UTC)),
            **kw,
        ),
    )
    return id_


async def _stored_ratings(db_path) -> list[tuple]:
    """``calls()`` folds a rating onto the call it names, so the rating row's own
    columns are visible nowhere but the raw journal."""
    async with aiosqlite.connect(db_path) as db:
        rows = await (
            await db.execute(
                "SELECT call_id, quality_score, scope FROM llmbroker_calls"
                " WHERE kind = 'quality' ORDER BY called_at",
            )
        ).fetchall()
    return [tuple(row) for row in rows]


class _CountingStore:
    """Queryable store that counts the journal reads its owner performs."""

    def __init__(self, inner) -> None:
        self._inner = inner
        self.reads = 0

    async def record(self, call) -> None:
        await self._inner.record(call)

    async def record_quality(self, call_id, score, *, scope=None) -> None:
        await self._inner.record_quality(call_id, score, scope=scope)

    async def calls(self, **kw):
        self.reads += 1
        return await self._inner.calls(**kw)


async def test_record_quality_by_call_id_rates_that_model(tmp_path):
    """The model and the operation are read off the resolved call, never supplied."""
    async with _broker(tmp_path) as broker:
        await _journal(broker, "c1")
        await broker.record_quality(0.25, call_id="c1")

        (row,) = await broker.calls(limit=10)
        assert (row.id, row.score) == ("c1", pytest.approx(0.25))
        assert list(broker._optimizer._scores[("p1", "summarize")]) == [("c1", 0.25)]


async def test_record_quality_by_trace_id_rates_the_call_that_answered(tmp_path):
    """A trace names one request: the attempt that answered it is what the verdict is
    about, and the model and operation come off that row."""
    async with _broker(tmp_path) as broker:
        await _journal(
            broker, "failed", llm_name="p2", trace_id="req-1", status=CallStatus.RATE_LIMITED
        )
        await _journal(broker, "answered", llm_name="p1", trace_id="req-1")
        await _journal(broker, "other", llm_name="p1", trace_id="req-2")
        await broker.record_quality(1.0, trace_id="req-1")

        scored = {r.id: r.score for r in await broker.calls(limit=10)}
        assert scored == {"failed": None, "answered": 1.0, "other": None}
        assert list(broker._optimizer._scores[("p1", "summarize")]) == [("answered", 1.0)]
        assert ("p2", "summarize") not in broker._optimizer._scores


async def test_a_reused_trace_rates_only_its_newest_answered_call(tmp_path):
    """One trace_id on several calls is the host's mistake, and it costs it precision,
    never correctness: exactly one rating lands, on the newest call that answered."""
    async with _broker(tmp_path) as broker:
        now = datetime.now(UTC)
        await _journal(
            broker, "older", llm_name="p1", trace_id="req-1", ts=now - timedelta(hours=2)
        )
        await _journal(broker, "newer", llm_name="p2", trace_id="req-1", ts=now)
        await broker.record_quality(0.0, trace_id="req-1")

        scored = {r.id: r.score for r in await broker.calls(limit=10)}
        assert scored == {"older": None, "newer": 0.0}
        assert ("p1", "summarize") not in broker._optimizer._scores
        assert list(broker._optimizer._scores[("p2", "summarize")]) == [("newer", 0.0)]


@pytest.mark.parametrize(
    "key",
    [{"call_id": "c1"}, {"trace_id": "req-1"}],
    ids=["by-call-id", "by-trace-id"],
)
async def test_a_call_older_than_the_rating_window_is_not_found(tmp_path, key):
    """The lookup is bounded: a verdict this late could not reach the quality window
    anyway, so it is refused loudly instead of resolved by scanning the journal."""
    async with _broker(tmp_path) as broker:
        stale = datetime.now(UTC) - llms_module._RATING_WINDOW - timedelta(hours=1)
        await _journal(broker, "c1", trace_id="req-1", ts=stale)

        with pytest.raises(UnknownCallError, match="7 days"):
            await broker.record_quality(1.0, **key)
        assert not broker._optimizer._scores


async def test_record_quality_raises_when_nothing_resolves(tmp_path):
    async with _broker(tmp_path) as broker:
        with pytest.raises(UnknownCallError, match="no answered call"):
            await broker.record_quality(1.0, call_id="never-happened")


async def test_record_quality_raises_when_every_attempt_failed(tmp_path):
    """A trace whose every attempt failed names nothing rateable — loud, not silent."""
    async with _broker(tmp_path) as broker:
        await _journal(broker, "failed", trace_id="req-1", status=CallStatus.ERROR)
        with pytest.raises(UnknownCallError, match="req-1"):
            await broker.record_quality(0.0, trace_id="req-1")


@pytest.mark.parametrize(
    "keys",
    [{}, {"call_id": "c1", "trace_id": "req-1"}],
    ids=["neither", "both"],
)
async def test_record_quality_requires_exactly_one_key(tmp_path, keys):
    async with _broker(tmp_path) as broker:
        with pytest.raises(ValueError, match="exactly one of call_id= or trace_id="):
            await broker.record_quality(1.0, **keys)


async def test_record_quality_warns_when_the_resolution_read_comes_back_full(
    tmp_path, monkeypatch, caplog
):
    """A page that comes back full is a trace carrying more than one call's attempts —
    the host hears that its trace is reused rather than only losing precision."""
    monkeypatch.setattr(llms_module, "_RATING_PAGE", 2)
    async with _broker(tmp_path) as broker:
        now = datetime.now(UTC)
        for i in range(3):
            await _journal(broker, f"a{i}", trace_id="req-1", ts=now - timedelta(minutes=i))
        with caplog.at_level("WARNING", logger="llmbroker.broker"):
            await broker.record_quality(1.0, trace_id="req-1")
        assert "req-1" in caplog.text
        assert {r.id: r.score for r in await broker.calls(limit=10)} == {
            "a0": 1.0,
            "a1": None,
            "a2": None,
        }


async def test_result_record_quality_needs_no_read(tmp_path):
    """The live handle already holds the call id, the model and the operation."""
    store = _CountingStore(SqliteStore(str(tmp_path / "b.db")))
    async with _broker(tmp_path, store) as broker:
        with patch(_PATCH, new=AsyncMock(return_value=("ok", None, None))):
            result = await broker.ask("x", operation="summarize")
        store.reads = 0  # the pool build's own tail read is not this test's subject

        await result.record_quality(1.0)
        assert store.reads == 0

        await broker.record_quality(1.0, call_id=result.call_id)
        assert store.reads == 1


async def test_scoped_caller_resolves_and_writes_its_own_scope(tmp_path):
    """The scope comes from the caller object, not from the key: two callers sharing
    one trace each rate only their own attempt."""
    async with _broker(tmp_path) as broker:
        await _journal(broker, "alice-call", llm_name="p1", trace_id="req-1", scope="alice")
        await _journal(broker, "bob-call", llm_name="p2", trace_id="req-1", scope="bob")

        await broker.for_scope("alice").record_quality(1.0, trace_id="req-1")

        scored = {r.id: r.score for r in await broker.calls(limit=10)}
        assert scored == {"alice-call": 1.0, "bob-call": None}
        assert list(broker._optimizer._scores[("p1", "summarize")]) == [("alice-call", 1.0)]
        assert ("p2", "summarize") not in broker._optimizer._scores


async def test_a_caller_stamps_its_scope_on_the_rating_row(tmp_path):
    """The scope reaches the journal as attribution on the rating row itself. The fold
    never reads it back, so the raw journal is the only place it can be seen at all."""
    db = str(tmp_path / "b.db")
    async with _broker(tmp_path, SqliteStore(db)) as broker:
        await _journal(broker, "c1", scope="alice")
        await broker.for_scope("alice").record_quality(0.25, call_id="c1")

        assert await _stored_ratings(db) == [("c1", pytest.approx(0.25), "alice")]


async def test_record_quality_rates_a_model_that_left_the_pool(tmp_path):
    """The model is read off the journal row, not looked up in the pool: an entry the
    registry no longer carries is still rateable, and its verdict still counts."""
    async with _broker(tmp_path) as broker:
        await _journal(broker, "orphan", llm_name="ghost")
        await broker.record_quality(0.0, call_id="orphan")

        assert list(broker._optimizer._scores[("ghost", "summarize")]) == [("orphan", 0.0)]


async def test_re_rating_one_call_cannot_demote_a_model(tmp_path):
    """Ten verdicts on one answer stay one observation, so the minimum-count guard is
    not something a host clears by rating the same call over and over."""
    opt = Optimizer(quality_min_count=10, quality_floor=0.3)
    async with _broker(tmp_path, optimize=opt) as broker:
        await _journal(broker, "c1")
        for _ in range(10):
            await broker.record_quality(0.0, call_id="c1")

        assert list(opt._scores[("p1", "summarize")]) == [("c1", 0.0)]
        assert opt.is_demoted("p1", "summarize") is False


async def test_rating_one_result_twice_is_one_vote(tmp_path):
    """The live handle holds its call id, so keying the window by the call makes the
    read-free path safe against a repeat too — the newer verdict simply replaces."""
    store = _CountingStore(SqliteStore(str(tmp_path / "b.db")))
    async with _broker(tmp_path, store) as broker:
        with patch(_PATCH, new=AsyncMock(return_value=("ok", None, None))):
            result = await broker.ask("x", operation="summarize")
        store.reads = 0

        await result.record_quality(0.0)
        await result.record_quality(1.0)

        assert store.reads == 0
        assert list(broker._optimizer._scores[("p1", "summarize")]) == [(result.call_id, 1.0)]


async def test_record_quality_on_a_non_queryable_store_raises_typeerror(tmp_path):
    """The key must be resolved against the journal, so a store with no read path
    surfaces the same refusal ``calls()`` already raises."""
    async with _broker(tmp_path, InMemoryStore()) as broker:
        with pytest.raises(TypeError, match="not queryable"):
            await broker.record_quality(1.0, call_id="c1")


class _FaultyStore(_CountingStore):
    """A queryable store whose writes fail on demand, before or after the row landed."""

    def __init__(self, inner, *, record: str = "ok", rating_fails: int = 0) -> None:
        super().__init__(inner)
        self._record = record
        self._rating_fails = rating_fails
        self.attempts: list[str] = []
        self.ratings: list[tuple[str, float]] = []

    async def record(self, call) -> None:
        self.attempts.append(call.id)
        if self._record == "lost":
            raise OSError("journal is unavailable")
        await super().record(call)
        if self._record == "landed":
            raise OSError("the connection died after the commit")

    async def record_quality(self, call_id, score, *, scope=None) -> None:
        if self._rating_fails:
            self._rating_fails -= 1
            raise OSError("journal is unavailable")
        self.ratings.append((call_id, score))
        await super().record_quality(call_id, score, scope=scope)


def _sse_answer(_request: httpx.Request) -> httpx.Response:
    return httpx.Response(
        200,
        content=(
            b'data: {"choices": [{"delta": {"content": "par"}}]}\n\n'
            b'data: {"choices": [{"delta": {"content": "tial"}}],'
            b' "usage": {"prompt_tokens": 3, "completion_tokens": 2}}\n\n'
            b"data: [DONE]\n\n"
        ),
        headers={"content-type": "text/event-stream"},
    )


async def _answer(broker, kind: str) -> tuple[str, object]:
    """One finished answer's text and the object that rates it."""
    await broker.ensure_pool()
    broker._router._http_client = httpx.AsyncClient(transport=httpx.MockTransport(_sse_answer))
    if kind == "ask":
        with patch(_PATCH, new=AsyncMock(return_value=("partial", None, Usage(3, 2)))):
            result = await broker.ask("x", operation="summarize")
        return result.text, result
    stream = broker.stream("x", operation="summarize")
    if kind == "abandoned":
        text = await anext(stream)
        await stream.aclose()
        return text, stream
    text = "".join([delta async for delta in stream])
    return text, stream


@pytest.mark.parametrize("record", ["lost", "landed"])
@pytest.mark.parametrize("kind", ["ask", "stream", "abandoned"])
async def test_an_answer_whose_record_failed_is_delivered_and_never_rated(tmp_path, kind, record):
    """The answer is paid for, so it is handed over whole; a rating of it could name a
    call no reader will find, so it reaches neither the store nor the live window."""
    store = _FaultyStore(SqliteStore(str(tmp_path / "b.db")), record=record)
    async with _broker(tmp_path, store) as broker:
        text, answer = await _answer(broker, kind)

        with pytest.raises(UnknownCallError, match="never acknowledged"):
            await answer.record_quality(0.0)

        assert text == ("par" if kind == "abandoned" else "partial")
        assert (answer.llm_name, answer.call_id) == ("p1", store.attempts[0])
        if kind != "abandoned":
            assert (answer.usage.prompt_tokens, answer.usage.completion_tokens) == (3, 2)
        assert store.ratings == []
        assert not broker._optimizer._scores
        assert len(store.attempts) == 1  # an ambiguous write is never repeated
        slot = broker._pool._slots["p1"]
        assert slot.in_flight == 0
        assert broker._pool.state("p1").phase is LifecyclePhase.AVAILABLE
        assert broker._optimizer.rl_fail_count("p1") == 0


@pytest.mark.parametrize("kind", ["ask", "stream", "abandoned"])
async def test_a_store_without_a_read_path_acknowledges_by_returning(tmp_path, kind):
    async with _broker(tmp_path, InMemoryStore()) as broker:
        _, answer = await _answer(broker, kind)
        await answer.record_quality(0.25)
        assert list(broker._optimizer._scores[("p1", "summarize")]) == [(answer.call_id, 0.25)]


@pytest.mark.parametrize("kind", ["ask", "stream"])
async def test_a_failed_rating_write_teaches_nothing_and_may_be_repeated(tmp_path, kind):
    """The call is acknowledged, so only this rating is lost: the host sees the store's
    own error and can offer the same verdict again."""
    store = _FaultyStore(SqliteStore(str(tmp_path / "b.db")), rating_fails=1)
    async with _broker(tmp_path, store) as broker:
        _, answer = await _answer(broker, kind)
        with pytest.raises(OSError, match="unavailable"):
            await answer.record_quality(1.0)
        assert not broker._optimizer._scores

        await answer.record_quality(1.0)
        assert store.ratings == [(answer.call_id, 1.0)]
        assert list(broker._optimizer._scores[("p1", "summarize")]) == [(answer.call_id, 1.0)]


async def test_a_blocked_record_keeps_the_call_unfinished_until_it_returns(tmp_path):
    """While the store holds the write, the answer is not over: the older error stays,
    the slot is already back, and the write's return is what opens the rating."""
    entered, release = asyncio.Event(), asyncio.Event()

    class _Blocked(_FaultyStore):
        async def record(self, call) -> None:
            entered.set()
            await release.wait()
            await super().record(call)

    store = _Blocked(SqliteStore(str(tmp_path / "b.db")))
    async with _broker(tmp_path, store) as broker:
        await broker.ensure_pool()
        broker._router._http_client = httpx.AsyncClient(transport=httpx.MockTransport(_sse_answer))
        stream = broker.stream("x", operation="summarize")

        async def read():
            return "".join([delta async for delta in stream])

        reading = asyncio.create_task(read())
        await asyncio.wait_for(entered.wait(), timeout=5.0)
        with pytest.raises(ValueError, match="not in the journal yet"):
            await stream.record_quality(1.0)
        assert broker._pool._slots["p1"].in_flight == 0
        assert store.ratings == []

        release.set()
        text = await asyncio.wait_for(reading, timeout=5.0)
        await stream.record_quality(1.0)
        assert text == "partial"
        assert store.ratings == [(stream.call_id, 1.0)]
