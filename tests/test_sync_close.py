"""Closing a synchronous broker answers every call other threads have in flight: each
ends with its result or an error, and none is left waiting on a loop that has stopped."""

import asyncio
import gc
import os
import subprocess
import sys
import threading
import time
import weakref
from concurrent.futures import ThreadPoolExecutor
from functools import partial

import httpx
import pytest

from llmbroker.standalone.registry import Registry
from llmbroker.standalone.secrets import DictSecrets
from llmbroker.standalone.store import FileStore, InMemoryStore
from llmbroker.sync import Broker


def _broker(tmp_path, handler=None) -> Broker:
    registry = tmp_path / "llms.toml"
    registry.write_text(
        '[[llms]]\nname="a"\nbase_url="http://a/v1"\nmodel="m"\napi_key_ref="K"\n',
    )
    broker = Broker(
        registry=Registry(registry),
        secrets=DictSecrets({"K": "k"}),
        store=InMemoryStore(),
        sync=None,
    )
    if handler is not None:
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        broker._async._router._http_client = client
    return broker


def _outcome(call, started: threading.Event, done: threading.Event, seen: list) -> None:
    started.set()
    try:
        seen.append(call())
    except BaseException as exc:
        seen.append(exc)
    done.set()


def _in_thread(call) -> tuple[threading.Event, threading.Event, list]:
    started, done, seen = threading.Event(), threading.Event(), []
    threading.Thread(target=_outcome, args=(call, started, done, seen), daemon=True).start()
    return started, done, seen


def test_a_call_in_flight_when_the_broker_closes_ends_with_an_error(tmp_path):
    asked = threading.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        asked.set()
        await asyncio.sleep(3600)
        raise AssertionError

    broker = _broker(tmp_path, handler)
    _, done, seen = _in_thread(lambda: broker.ask("hi"))
    assert asked.wait(timeout=5.0)

    _, closed, _ = _in_thread(broker.close)

    assert closed.wait(timeout=5.0)
    assert done.wait(timeout=5.0), "the caller waits forever"
    assert isinstance(seen[0], RuntimeError)
    assert str(seen[0]) == "the broker is closed"


@pytest.mark.parametrize("call", ["snapshot", "pull", "another", "close"])
def test_a_call_handed_over_as_the_loop_stops_is_answered(tmp_path, call):
    """The stop is queued on the loop first and the call second, so the loop ends with
    the call accepted and never begun."""
    broker = _broker(tmp_path)
    broker.ensure_pool()
    stream = broker.stream("hi")
    held, go = threading.Event(), threading.Event()

    def hold() -> None:
        held.set()
        go.wait(timeout=5.0)

    broker._loop.call_soon_threadsafe(hold)
    assert held.wait(timeout=5.0)
    broker._loop.call_soon_threadsafe(broker._loop.stop)
    calls = {
        "snapshot": broker.snapshot,
        "pull": lambda: next(stream),
        "another": stream.another,
        "close": stream.close,
    }
    queued = len(broker._loop._ready)
    _, done, seen = _in_thread(calls[call])
    while len(broker._loop._ready) == queued:
        assert not done.is_set()
    go.set()

    assert done.wait(timeout=5.0), "the caller waits forever"
    if call == "close":
        assert seen == [None]
    broker._thread.join(timeout=5.0)
    assert not broker._thread.is_alive()
    broker._finalizer.detach()  # nothing left for it: this test stopped the loop itself


def test_a_call_after_the_close_is_refused(tmp_path):
    broker = _broker(tmp_path)
    broker.ensure_pool()
    llm = broker.get("a")
    broker.close()

    for call in (broker.snapshot, llm.state, lambda: broker.ask("hi")):
        _, done, seen = _in_thread(call)
        assert done.wait(timeout=5.0)
        assert str(seen[0]) == "the broker is closed"


def test_threads_racing_a_close_all_return(tmp_path):
    answer = {"choices": [{"message": {"role": "assistant", "content": "ok"}}]}

    async def handler(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0)
        return httpx.Response(200, json=answer)

    def until_closed(broker: Broker, call: str) -> str:
        while True:
            try:
                broker.ask("hi") if call == "ask" else getattr(broker, call)()
            except RuntimeError as exc:
                return str(exc)

    for _ in range(30):
        broker = _broker(tmp_path, handler)
        broker.ensure_pool()
        racing = [
            _in_thread(partial(until_closed, broker, call))
            for call in ("ask", "ask", "snapshot", "count")
        ]
        for started, _, _ in racing:
            assert started.wait(timeout=5.0)
        broker.close()
        for _, done, seen in racing:
            assert done.wait(timeout=5.0), "the caller waits forever"
            assert "closed" in seen[0]


class _AddedLate(set):
    """Waiting calls, where ``before`` runs just ahead of each call being registered."""

    def __init__(self, before) -> None:
        super().__init__()
        self._before = before

    def add(self, call) -> None:
        self._before()
        super().add(call)


def test_a_call_registered_after_the_close_looked_for_callers_is_never_run(tmp_path):
    """Run, it could outwait a teardown that never ends, with nobody left to release it."""
    broker = _broker(tmp_path)
    broker._gate.waiting = _AddedLate(broker.close)
    ran = []

    async def work() -> None:
        ran.append(True)

    _, done, seen = _in_thread(lambda: broker._run(work()))

    assert done.wait(timeout=5.0), "the caller waits forever"
    assert str(seen[0]) == "the broker is closed"
    broker._thread.join(timeout=5.0)
    assert ran == []


def test_a_call_handed_over_after_the_loop_last_ran_is_answered(tmp_path, monkeypatch):
    broker = _broker(tmp_path)
    loop, close_loop = broker._loop, broker._loop.close
    last_ran, handed_over = threading.Event(), threading.Event()

    def closing() -> None:
        last_ran.set()
        handed_over.wait(timeout=5.0)
        close_loop()

    def finish_the_loop() -> None:
        broker.close()
        last_ran.wait(timeout=5.0)
        hand_over = loop.call_soon_threadsafe
        monkeypatch.setattr(
            loop, "call_soon_threadsafe", lambda *args: (hand_over(*args), handed_over.set())
        )

    monkeypatch.setattr(loop, "close", closing)
    broker._gate.waiting = _AddedLate(finish_the_loop)
    _, done, seen = _in_thread(broker.count)

    assert done.wait(timeout=5.0), "the caller waits forever"
    assert str(seen[0]) == "the broker is closed"


def _closing_mid_handover(broker: Broker, monkeypatch, close) -> None:
    """Run ``close`` on the calling thread while it is handing a call to the loop, as a
    signal handler or a collected object's finalizer may."""
    caller, hand_over = threading.current_thread(), broker._loop.call_soon_threadsafe
    interrupted = []

    def interrupting(callback, *args):
        if threading.current_thread() is caller and not interrupted:
            interrupted.append(True)
            close()
        return hand_over(callback, *args)

    monkeypatch.setattr(broker._loop, "call_soon_threadsafe", interrupting)


def test_a_broker_closed_inside_a_call_being_handed_over_does_not_hang(tmp_path, monkeypatch):
    broker = _broker(tmp_path)
    broker.ensure_pool()

    def call() -> None:
        _closing_mid_handover(broker, monkeypatch, broker.close)
        broker.count()

    _, done, seen = _in_thread(call)

    assert done.wait(timeout=5.0), "the close and the call wait for each other"
    assert str(seen[0]) == "the broker is closed"


def test_a_signal_handler_may_close_the_broker_at_any_moment_of_a_call(tmp_path):
    """The handler runs on the thread whose call it interrupts, so a lock that thread
    holds and the loop needs would never be released."""
    script = f"""
import _thread, signal, threading
from llmbroker.standalone.registry import Registry
from llmbroker.standalone.secrets import DictSecrets
from llmbroker.standalone.store import InMemoryStore
from llmbroker.sync import Broker

for n in range(400):
    broker = Broker(
        registry=Registry({str(tmp_path / "llms.toml")!r}),
        secrets=DictSecrets({{"K": "k"}}),
        store=InMemoryStore(),
        sync=None,
    )
    broker.ensure_pool()
    signal.signal(signal.SIGINT, lambda *_, broker=broker: broker.close())
    threading.Timer(n % 50 * 0.00004, _thread.interrupt_main).start()
    try:
        while True:
            broker.count()
    except RuntimeError as exc:
        assert str(exc) == "the broker is closed", exc
"""
    _broker(tmp_path).close()
    done = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, timeout=60
    )
    assert done.returncode == 0, done.stderr


@pytest.mark.parametrize("closed", ["broker", "stream"])
def test_a_close_on_the_loops_own_thread_does_not_wait_for_it(tmp_path, closed):
    """Where the collector runs a host object's finalizer is not the host's choice."""
    broker = _broker(tmp_path)
    broker.ensure_pool()
    stream = broker.stream("hi")

    broker._loop.call_soon_threadsafe((broker if closed == "broker" else stream).close)
    if closed == "stream":
        _, done, seen = _in_thread(broker.count)
        assert done.wait(timeout=5.0), "the loop waits for itself"
        assert seen == [1]
        assert broker.count() == 1  # by now what the close scheduled has run
        assert stream._async.closed
        broker.close()

    broker._thread.join(timeout=5.0)
    assert not broker._thread.is_alive()
    assert stream._async.closed


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_a_port_that_breaks_the_loop_leaves_no_caller_waiting(tmp_path):
    asked = threading.Semaphore(0)

    async def handler(request: httpx.Request) -> httpx.Response:
        asked.release()
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            raise SystemExit from None
        raise AssertionError

    broker = _broker(tmp_path, handler)
    broker.ensure_pool()
    calls = [_in_thread(lambda: broker.ask("hi")) for _ in range(3)]
    for _ in calls:
        assert asked.acquire(timeout=5.0)

    _, closed, _ = _in_thread(broker.close)

    assert closed.wait(timeout=5.0)
    for _, done, _ in calls:
        assert done.wait(timeout=5.0), "the caller waits forever"
    broker._thread.join(timeout=5.0)  # its traceback belongs to this test


def test_another_ended_by_the_closing_broker_says_the_stream_is_closed(tmp_path):
    asked = threading.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        if not first:
            first.append(True)
            body = b'data: {"choices": [{"delta": {"content": "x"}}]}\n\ndata: [DONE]\n\n'
            return httpx.Response(200, content=body)
        asked.set()
        await asyncio.sleep(3600)
        raise AssertionError

    first: list[bool] = []
    broker = _broker(tmp_path, handler)
    with_second = tmp_path / "llms.toml"
    with_second.write_text(with_second.read_text() + with_second.read_text().replace('"a"', '"b"'))
    stream = broker.stream("hi")
    assert list(stream) == ["x"]
    _, done, seen = _in_thread(stream.another)
    assert asked.wait(timeout=5.0)

    broker.close()

    assert done.wait(timeout=5.0)
    assert isinstance(seen[0], RuntimeError)
    assert str(seen[0]) == "the stream is closed"


def test_a_failed_call_does_not_keep_a_dropped_broker_alive(tmp_path):
    broker = _broker(tmp_path)
    broker.ensure_pool()
    dropped = weakref.ref(broker)
    gc.disable()
    try:
        with pytest.raises(KeyError):
            broker.get("unknown")
        del broker
        assert dropped() is None
    finally:
        gc.enable()


def test_a_port_calling_its_own_broker_is_refused_rather_than_left_waiting(tmp_path):
    seen = []

    async def handler(request: httpx.Request) -> httpx.Response:
        try:
            broker.count()
        except RuntimeError as exc:
            seen.append(str(exc))
        body = {"choices": [{"message": {"role": "assistant", "content": "ok"}}]}
        return httpx.Response(200, json=body)

    broker = _broker(tmp_path, handler)
    _, done, answers = _in_thread(lambda: broker.ask("hi").text)

    assert done.wait(timeout=5.0), "the loop waits for itself"
    assert answers == ["ok"]
    assert seen == ["a synchronous call cannot be made from the broker's own loop"]
    broker.close()


async def _streaming(request: httpx.Request) -> httpx.Response:
    body = b'data: {"choices": [{"delta": {"content": "x"}}]}\n\ndata: [DONE]\n\n'
    return httpx.Response(200, content=body)


def test_a_store_that_never_returns_holds_nobody_once_the_broker_closes(tmp_path):
    """Its own close, a stream's close and the reader all wait on that store until then."""
    writing = threading.Event()

    class StuckStore(InMemoryStore):
        async def record(self, call) -> None:
            writing.set()
            await asyncio.sleep(3600)

    broker = _broker(tmp_path, _streaming)
    broker._async._router._store = broker._async._store = StuckStore()
    stream = broker.stream("hi")
    _, read, _ = _in_thread(lambda: list(stream))
    assert writing.wait(timeout=5.0)
    _, stream_closed, _ = _in_thread(stream.close)

    began = time.monotonic()
    broker.close()

    assert time.monotonic() - began < 1.0
    assert read.wait(timeout=5.0)
    assert stream_closed.wait(timeout=5.0)


def test_a_store_may_close_its_own_broker_from_a_thread_pool_of_its_own(tmp_path):
    class ClosingStore(InMemoryStore):
        async def record(self, call) -> None:
            with ThreadPoolExecutor(max_workers=1) as pool:
                await asyncio.get_running_loop().run_in_executor(pool, broker.close)

    broker = _broker(tmp_path, _streaming)
    broker._async._router._store = broker._async._store = ClosingStore()
    stream = broker.stream("hi")
    _, done, _ = _in_thread(lambda: list(stream))

    assert done.wait(timeout=5.0), "the close and the store wait for each other"
    broker._thread.join(timeout=5.0)
    assert not broker._thread.is_alive()


def test_a_close_from_a_worker_of_another_broker_the_loop_awaits_does_not_wait(tmp_path):
    class AskingStore(InMemoryStore):
        async def record(self, call) -> None:
            await asyncio.to_thread(lambda: list(inner.stream("hi")))

    class ClosingStore(InMemoryStore):
        async def record(self, call) -> None:
            await asyncio.to_thread(outer.close)

    outer, inner = _broker(tmp_path, _streaming), _broker(tmp_path, _streaming)
    outer._async._router._store = outer._async._store = AskingStore()
    inner._async._router._store = inner._async._store = ClosingStore()
    stream = outer.stream("hi")
    _, done, _ = _in_thread(lambda: list(stream))

    assert done.wait(timeout=5.0), "the two brokers wait for each other"
    outer.close()
    inner.close()


def test_an_open_stream_is_still_journaled_while_the_process_lives(tmp_path):
    broker = _broker(tmp_path, _streaming)
    store = broker._async._router._store = broker._async._store = FileStore(tmp_path / "store")
    next(broker.stream("hi"))

    broker.close()

    broker._thread.join(timeout=5.0)
    assert len(asyncio.run(store.calls(limit=5))) == 1


_HOST = """
from llmbroker.standalone.registry import Registry
from llmbroker.standalone.secrets import DictSecrets
from llmbroker.standalone.store import InMemoryStore
from llmbroker.sync import Broker

broker = Broker(
    registry=Registry("llms.toml"),
    secrets=DictSecrets({"K": "k"}),
    store=InMemoryStore(),
    sync=None,
)
broker.ensure_pool()
stream = broker.stream("hi")

class Host:
    def __del__(self):
        try:
            broker.count()
        except RuntimeError as exc:
            print(exc)
        stream.close()
        broker.close()
        print("returned", flush=True)
"""
_AT_EXIT = "import host; kept = host.Host()"
_IN_A_FORK = """
import os, signal
import host

child = os.fork()
if not child:
    signal.alarm(10)
    host.Host()
    os._exit(0)
os.waitpid(child, 0)
host.broker.close()
"""


@pytest.mark.parametrize(
    "script",
    [_AT_EXIT] + ([_IN_A_FORK] if hasattr(os, "fork") else []),
    ids=["at-exit"] + (["in-a-fork"] if hasattr(os, "fork") else []),
)
def test_a_broker_whose_loop_thread_is_gone_is_not_waited_for(tmp_path, script):
    _broker(tmp_path).close()
    (tmp_path / "host.py").write_text(_HOST)
    done = subprocess.run(
        [sys.executable, "-c", script], cwd=tmp_path, capture_output=True, text=True, timeout=20
    )
    assert done.stdout.splitlines() == ["the broker is closed", "returned"], done.stderr
