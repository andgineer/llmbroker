"""Every call a broker and a caller share, made through each of the four classes that
offer it: what the host states has to reach the provider and the journal."""

import asyncio
import inspect
import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from llmbroker.broker.broker import AsyncBroker
from llmbroker.exceptions import NoLLMAvailableError, UnknownCallError
from llmbroker.models import CallStatus, LLMConfig
from llmbroker.standalone.registry import Registry
from llmbroker.standalone.secrets import DictSecrets
from llmbroker.standalone.store import FileStore
from llmbroker.sync import Broker

_LLMS = """
[[llms]]
name = "a"
base_url = "https://a/v1"
model = "m"
api_key_ref = "K"
presets = ["balanced"]

[[llms]]
name = "b"
base_url = "https://b/v1"
model = "m"
api_key_ref = "K"
presets = ["balanced", "fast"]
"""

_OWN = LLMConfig(name="own", base_url="https://own/v1", model="paid", api_key_ref="K")
_SCHEMA = {"type": "json_object"}
_TOOLS = [{"type": "function", "function": {"name": "f", "parameters": {"type": "object"}}}]


def _reply(request: httpx.Request) -> httpx.Response:
    if json.loads(request.content).get("stream"):
        body = b'data: {"choices": [{"delta": {"content": "hi"}}]}\n\ndata: [DONE]\n\n'
        return httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})
    return httpx.Response(200, json={"choices": [{"message": {"content": "hi"}}]})


class _Surface:
    """One class's shared calls, made blocking whether it is sync or async."""

    def __init__(self, target, run: Callable) -> None:
        self._target = target
        self._run = run
        self.reply = _reply
        self.requests: list[tuple[str, dict]] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append((request.url.host, json.loads(request.content)))
        return self.reply(request)

    def call(self, method: str, *args, **kwargs):
        made = getattr(self._target, method)(*args, **kwargs)
        return self._run(made) if inspect.iscoroutine(made) else made

    def route(self, method: str, **options):
        """One whole routed call through ``method``, however it delivers its answer."""
        what = [{"role": "user", "content": "q"}] if method == "chat" else "q"
        answer = self.call(method, what, **options)
        if method != "stream":
            return answer
        if hasattr(answer, "__next__"):
            with answer:
                list(answer)
        else:
            self._run(self._read(answer))
        return answer

    @staticmethod
    async def _read(handle) -> None:
        async with handle:
            async for _ in handle:
                pass


@pytest.fixture(params=["async broker", "async caller", "sync broker", "sync caller"])
def surface(request, tmp_path):
    path = tmp_path / "llms.toml"
    path.write_text(_LLMS)
    ports = {
        "secrets": DictSecrets({"K": "secret"}),
        "store": FileStore(tmp_path / "store"),
        "sync": None,
        "direct": [_OWN],
    }
    kind, what = request.param.split()

    def mount(broker: AsyncBroker, made: _Surface) -> _Surface:
        broker._router._http_client = httpx.AsyncClient(
            transport=httpx.MockTransport(made.handle),
        )
        return made

    if kind == "sync":
        with Broker(Registry(path), **ports) as broker:
            target = broker if what == "broker" else broker.llms
            yield mount(broker._async, _Surface(target, broker._run))
        return
    with asyncio.Runner() as runner:
        broker = AsyncBroker(Registry(path), **ports)
        target = broker if what == "broker" else broker.llms
        yield mount(broker, _Surface(target, runner.run))
        runner.run(broker.aclose())


_ROUTED = pytest.mark.parametrize("method", ["ask", "chat", "stream"])


@_ROUTED
def test_every_option_reaches_the_call(surface, method):
    surface.route(
        method,
        preset="fast",
        operation="op",
        trace_id="t",
        response_format=_SCHEMA,
    )
    [(host, body)] = surface.requests
    assert host == "b"
    assert body["messages"] == [{"role": "user", "content": "q"}]
    assert body["response_format"] == _SCHEMA
    [row] = surface.call("calls", limit=10)
    assert (row.llm_name, row.operation, row.trace_id) == ("b", "op", "t")


@_ROUTED
def test_a_call_that_states_nothing_sends_nothing_extra(surface, method):
    surface.route(method)
    [(host, body)] = surface.requests
    assert host == "a"
    assert "response_format" not in body
    assert "tools" not in body
    [row] = surface.call("calls", limit=10)
    assert (row.operation, row.trace_id) == (None, None)


def test_tools_reach_the_provider(surface):
    surface.route("chat", tools=_TOOLS)
    [(_, body)] = surface.requests
    assert body["tools"] == _TOOLS


@_ROUTED
def test_fastest_of_races_that_many_models(surface, method):
    surface.route(method, fastest_of=2)
    assert {host for host, _ in surface.requests} == {"a", "b"}


@_ROUTED
def test_wait_zero_does_not_queue_for_a_cooling_model(surface, method):
    """A dropped ``wait`` would sit out the cooldown and answer."""

    def once_refused(request: httpx.Request) -> httpx.Response:
        if len(surface.requests) > 1:
            return _reply(request)
        return httpx.Response(429, headers={"retry-after": "1"})

    surface.reply = once_refused
    with pytest.raises(NoLLMAvailableError):
        surface.route(method, preset="fast", wait=0)
    assert len(surface.requests) == 1


@_ROUTED
@pytest.mark.parametrize(
    "option",
    [{"preset": "cheap"}, {"fastest_of": 0}, {"fastest_of": True}, {"parallel_recovery": 1}],
)
def test_an_invalid_option_is_refused_before_any_request(surface, method, option):
    [name] = option
    with pytest.raises(ValueError, match=name):
        surface.call(method, [] if method == "chat" else "q", **option)
    assert surface.requests == []


def test_an_invalid_selection_window_is_refused_by_the_call_itself(surface):
    with pytest.raises(ValueError, match="stream_selection_window"):
        surface.call("stream", "q", stream_selection_window=-1)


@pytest.mark.parametrize("scoped", [False, True])
def test_only_a_preset_and_a_stream_option_are_checked_before_the_pool(tmp_path, scoped):
    path = tmp_path / "llms.toml"
    path.write_text(_LLMS)

    async def run():
        broker = AsyncBroker(Registry(path), secrets=DictSecrets({"K": "x"}), sync=None)
        target = broker.for_scope("alice") if scoped else broker
        await broker.aclose()
        for call in (target.ask, target.chat):
            with pytest.raises(ValueError, match="preset"):
                await call("q", preset="cheap", fastest_of=0)
            with pytest.raises(RuntimeError, match="the broker is closed"):
                await call("q", fastest_of=0)
        with pytest.raises(ValueError, match="preset"):
            target.stream("q", preset="cheap", fastest_of=0)
        with pytest.raises(ValueError, match="fastest_of"):
            target.stream("q", fastest_of=0, stream_selection_window=-1)
        with pytest.raises(RuntimeError, match="the broker is closed"):
            target.stream("q")

    asyncio.run(run())


def test_a_rating_and_the_journal_filters_name_the_rows_asked_for(surface):
    first = surface.route("ask", operation="x", trace_id="t1")
    second = surface.route("ask", operation="y", trace_id="t2")
    surface.call("record_quality", 0.25, call_id=first.call_id)
    surface.call("record_quality", 0.75, trace_id="t2")

    def ids(**filters) -> list[str]:
        return [row.id for row in surface.call("calls", **{"limit": 10, **filters})]

    assert ids() == [second.call_id, first.call_id]
    assert ids(limit=1) == [second.call_id]
    assert ids(operation="x") == [first.call_id]
    assert ids(trace_id="t2") == [second.call_id]
    assert ids(call_id=first.call_id) == [first.call_id]
    later = datetime.now(UTC) + timedelta(hours=1)
    assert ids(since=later) == []
    assert [row.score for row in surface.call("calls", limit=10)] == [0.75, 0.25]

    def counted(**filters) -> int:
        stats = surface.call("stats", **filters)
        return sum(one.by_status.get(CallStatus.OK, 0) for one in stats.values())

    assert counted() == 2
    assert counted(operation="x") == 1
    assert counted(limit=1) == 1
    assert counted(since=later) == 0
    with pytest.raises(UnknownCallError):
        surface.call("record_quality", 0.5, call_id="nobody")


def test_inspection_and_direct_answer_alike(surface):
    assert surface.call("count") == 2
    assert surface.call("get", "b").config.name == "b"
    assert list(surface.call("snapshot")) == ["a", "b"]
    assert surface.call("direct", name="own")._model == "paid"


def test_a_host_narrowing_calls_on_its_own_broker_keeps_stats(tmp_path):
    class Narrowed(AsyncBroker):
        async def calls(self, last: int = 5):  # type: ignore[override]
            return await super().calls(limit=last)

    path = tmp_path / "llms.toml"
    path.write_text(_LLMS)

    async def run():
        broker = Narrowed(Registry(path), store=FileStore(tmp_path / "store"), sync=None)
        try:
            return await broker.calls(), await broker.stats()
        finally:
            await broker.aclose()

    assert asyncio.run(run()) == ([], {})
