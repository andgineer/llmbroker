"""Synchronous Broker / LLM / Result / Stream: blocking proxies that submit coroutines
to an ``AsyncBroker`` on a dedicated background event-loop thread."""

import asyncio
import logging
import os
import sys
import threading
import weakref
from abc import ABC, abstractmethod
from collections.abc import Callable, Coroutine, Mapping, Sequence
from concurrent.futures import CancelledError, Future, ThreadPoolExecutor
from contextlib import suppress
from contextvars import ContextVar, copy_context
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Any

from llmbroker.broker.broker import (
    _DEFAULT_SYNC_INTERVAL,
    _SYNC_DEFAULT,
    AsyncBroker,
    _SyncDefault,
)
from llmbroker.broker.llms import _DEFAULT_STATS_LIMIT, AsyncLLMs
from llmbroker.broker.result import AsyncLLM, AsyncResult, StreamHandle
from llmbroker.direct import DirectClient
from llmbroker.models import (
    Call,
    LLMConfig,
    LLMMetrics,
    LLMState,
    LLMStats,
    PoolSnapshot,
    SyncReport,
    Usage,
)
from llmbroker.optimizer import Optimizer
from llmbroker.protocols.registry import RegistryProtocol
from llmbroker.protocols.secrets import SecretsProtocol
from llmbroker.protocols.store import StoreProtocol

logger = logging.getLogger("llmbroker.broker")


class _BrokerClosedError(RuntimeError):
    def __init__(self) -> None:
        super().__init__("the broker is closed")


class _Gate:
    """Whether the loop still takes calls, and those it owes an answer."""

    def __init__(self) -> None:
        self.shut = False
        self.stops_itself = False  # a teardown nobody waits for is under way
        self.thread_id: int | None = None
        self.pid = os.getpid()
        self.waiting: set[_Handover] = set()

    def lost(self) -> bool:
        """Whether the loop's thread will never run again: interpreter exit froze it, or
        this process is a fork, which has no such thread."""
        return sys.is_finalizing() or os.getpid() != self.pid

    def awaits_caller(self) -> bool:
        """Whether the loop cannot finish its work until the calling code returns: that code
        runs on the loop, or in a worker thread one of its tasks may be awaiting."""
        return threading.get_ident() == self.thread_id or self in _serving.get()


# Several when one broker's port calls another broker: each waits for the next.
_serving: ContextVar[frozenset[_Gate]] = ContextVar("llmbroker_serving", default=frozenset())


class _Workers(ThreadPoolExecutor):
    """The loop's default executor. Unlike asyncio's own it carries the context, so a close
    made under a plain ``run_in_executor`` is recognised as one the loop may be awaiting."""

    def submit(self, fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Future[Any]:
        return super().submit(copy_context().run, fn, *args, **kwargs)


class _Handover:
    """One call's way to the loop and back. A bare lock, not a ``Future``: a signal handler
    may close the broker on a thread inside the ``Future``'s own lock, which the loop needs."""

    def __init__(self, gate: _Gate, coro: Coroutine[Any, Any, Any]) -> None:
        self._gate = gate
        self._coro = coro
        self._task: asyncio.Task[Any] | None = None
        self._unanswered = threading.Lock()
        self._unanswered.acquire()

    def begin(self) -> None:
        # In this callback's own copy of the caller's context.
        _serving.set(_serving.get() | {self._gate})
        self._task = asyncio.ensure_future(self._coro)
        self._task.add_done_callback(self._settled)

    def _settled(self, task: "asyncio.Task[Any]") -> None:
        if not task.cancelled():
            task.exception()  # marks it retrieved, should the caller have been interrupted
        self.release()

    def release(self) -> None:
        """Let the caller go, answered or not."""
        with suppress(RuntimeError):  # released already
            self._unanswered.release()

    def result(self) -> Any:
        self._unanswered.acquire()
        # Kept nowhere past this call: an error's traceback holds this frame, and through
        # a cycle with the task it would keep the broker from being freed when dropped.
        task, self._task = self._task, None
        try:
            if task is None:
                self._coro.close()
                raise _BrokerClosedError
            if not task.done():
                raise _BrokerClosedError
            if task.cancelled():
                raise CancelledError
            return task.result()
        finally:
            del task


async def _cancel_unfinished() -> None:
    own = asyncio.current_task()
    while tasks := asyncio.all_tasks() - {own}:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    await asyncio.get_running_loop().shutdown_asyncgens()


def _run_loop(loop: asyncio.AbstractEventLoop, gate: _Gate, _pinned: AsyncBroker) -> None:
    """Thread target: own ``loop`` until it is stopped, then close it. Top-level on
    purpose — a bound method would keep the ``Broker`` reachable and its finalizer could
    never fire."""
    # A daemon thread's frame outlives interpreter exit, so ``_pinned`` keeps its streams'
    # pending tasks from being freed then, each printing "Task was destroyed but pending".
    asyncio.set_event_loop(loop)
    gate.thread_id = threading.get_ident()
    try:
        loop.run_forever()
    finally:
        gate.shut = True
        try:
            loop.run_until_complete(_cancel_unfinished())
        finally:
            loop.close()
            # Handed over too late for the loop to run it, or left by a loop that broke.
            for call in list(gate.waiting):
                call.release()


def _stopped(loop: asyncio.AbstractEventLoop, task: "asyncio.Task[None]") -> None:
    loop.stop()
    if not task.cancelled() and (exc := task.exception()) is not None:
        logger.error("closing a broker nobody closed failed", exc_info=exc)


def _stop_after_teardown(loop: asyncio.AbstractEventLoop, broker: AsyncBroker) -> None:
    loop.create_task(broker.aclose()).add_done_callback(partial(_stopped, loop))


def _shutdown(loop: asyncio.AbstractEventLoop, gate: _Gate, broker: AsyncBroker) -> None:
    """The collector's backstop: schedule the teardown on the loop and return at once.
    Waiting could deadlock on a lock the collecting thread already holds."""
    gate.stops_itself = True
    loop.call_soon_threadsafe(_stop_after_teardown, loop, broker)


def _run_on(
    loop: asyncio.AbstractEventLoop,
    gate: _Gate,
    coro: Coroutine[Any, Any, Any],
) -> Any:
    if gate.shut or gate.lost():
        coro.close()
        raise _BrokerClosedError
    if threading.get_ident() == gate.thread_id:
        coro.close()
        raise RuntimeError("a synchronous call cannot be made from the broker's own loop")
    call = _Handover(gate, coro)
    gate.waiting.add(call)
    try:
        try:
            loop.call_soon_threadsafe(call.begin)
        except RuntimeError:  # the loop closed after the check
            call.release()
        return call.result()
    except CancelledError:
        if gate.shut:
            raise _BrokerClosedError from None
        raise
    finally:
        gate.waiting.discard(call)


async def _pull(handle: StreamHandle) -> str | None:
    """The next delta, or ``None`` once the stream has ended."""
    try:
        return await anext(handle)
    except StopAsyncIteration:
        return None


def _close_on_loop(handle: StreamHandle) -> None:
    # The stream holds its own cleanup task, so this one needs no reference kept.
    asyncio.ensure_future(handle.aclose())


def _abandon(loop: asyncio.AbstractEventLoop, handle: StreamHandle) -> None:
    """Close a stream nobody closed, without waiting: a finalizer may run on the loop's
    own thread, where waiting on the loop would deadlock."""
    if loop.is_closed():
        return
    with suppress(RuntimeError):  # the loop closed after the check: nothing to cancel
        loop.call_soon_threadsafe(_close_on_loop, handle)


class Result:
    """Synchronous analogue of AsyncResult."""

    def __init__(self, run_fn: "Callable[[Any], Any]", async_result: AsyncResult) -> None:
        self._run = run_fn
        self._async = async_result
        self.text = async_result.text
        self.tool_calls = async_result.tool_calls
        self.usage = async_result.usage

    @property
    def llm_name(self) -> str:
        return self._async.llm_name

    @property
    def operation(self) -> str | None:
        return self._async.operation

    @property
    def call_id(self) -> str:
        return self._async.call_id

    def record_quality(self, score: float) -> None:
        self._run(self._async.record_quality(score))


class LLM:
    """Synchronous analogue of AsyncLLM."""

    def __init__(self, run_fn: "Callable[[Any], Any]", async_llm: AsyncLLM) -> None:
        self._run = run_fn
        self._async = async_llm

    @property
    def config(self) -> LLMConfig:
        return self._async.config

    @property
    def disabled(self) -> bool:
        return self._async.disabled

    def state(self) -> LLMState:
        return self._run(self._async.state())

    def metrics(self) -> LLMMetrics:
        return self._run(self._async.metrics())


class Stream:
    """Synchronous analogue of StreamHandle. Each pull runs on the broker's loop, so it
    raises what the async stream raises at that pull; closing it, or dropping it
    unclosed, closes the async stream and so cancels the provider request."""

    def __init__(
        self,
        broker: "Broker",
        loop: asyncio.AbstractEventLoop,
        handle: StreamHandle,
    ) -> None:
        self._broker = broker  # a live stream keeps its broker, and so its loop, alive
        self._run = broker._run  # noqa: SLF001
        self._async = handle
        self._finalizer = weakref.finalize(self, _abandon, loop, handle)
        # At exit the loop thread dies with the process; a close scheduled then never runs.
        self._finalizer.atexit = False

    @property
    def llm_name(self) -> str | None:
        return self._async.llm_name

    @property
    def call_id(self) -> str | None:
        return self._async.call_id

    @property
    def operation(self) -> str | None:
        return self._async.operation

    @property
    def usage(self) -> Usage | None:
        return self._async.usage

    def __iter__(self) -> "Stream":
        return self

    def __next__(self) -> str:
        if not self._finalizer.alive or self._async.closed:
            raise StopIteration
        try:
            delta = self._run(_pull(self._async))
        except (CancelledError, _BrokerClosedError):
            # A close of this stream or of the broker, made from another thread, ends it.
            if self._async.closed:
                raise StopIteration from None
            raise
        if delta is None:
            raise StopIteration
        return delta

    def another(self) -> Result | None:
        try:
            answer = self._run(self._async.another())
        except CancelledError:
            if self._async.closed:
                raise RuntimeError("the stream is closed") from None
            raise
        return None if answer is None else Result(self._run, answer)

    def record_quality(self, score: float) -> None:
        self._run(self._async.record_quality(score))

    def close(self) -> None:
        """Close all provider work and wait for its settlement."""
        gate = self._broker._gate  # noqa: SLF001
        if gate.lost() or gate.awaits_caller():
            self._finalizer()
            return
        if self._finalizer.detach() is None:
            return
        with suppress(_BrokerClosedError):  # the broker's own close has settled it
            self._run(self._async.aclose())

    def __enter__(self) -> "Stream":
        if not self._finalizer.alive or self._async.closed:
            raise RuntimeError("the stream is closed")
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


class CallSurface(ABC):
    """Synchronous analogue of AsyncCallSurface: the calls a broker and a caller both
    offer, each made for the caller the subclass supplies."""

    _loop: asyncio.AbstractEventLoop
    _run: Callable[[Any], Any]

    @property
    @abstractmethod
    def _caller(self) -> AsyncLLMs:
        """Whose keys, scope and preset a call made here uses."""

    @property
    @abstractmethod
    def _owner(self) -> "Broker":
        """The broker a stream opened here keeps alive."""

    def ask(  # noqa: PLR0913 - the call knobs, one keyword each
        self,
        prompt: str,
        *,
        preset: str | None = None,
        operation: str | None = None,
        trace_id: str | None = None,
        wait: float | None = None,
        fastest_of: int | None = None,
        parallel_recovery: bool = True,
        response_format: dict | None = None,
    ) -> Result:
        return Result(
            self._run,
            self._run(
                self._caller.ask(
                    prompt,
                    preset=preset,
                    operation=operation,
                    trace_id=trace_id,
                    wait=wait,
                    fastest_of=fastest_of,
                    parallel_recovery=parallel_recovery,
                    response_format=response_format,
                ),
            ),
        )

    def chat(  # noqa: PLR0913 - what to send, and the call knobs
        self,
        messages: list[dict],
        *,
        tools: list[dict] | None = None,
        preset: str | None = None,
        operation: str | None = None,
        trace_id: str | None = None,
        wait: float | None = None,
        fastest_of: int | None = None,
        parallel_recovery: bool = True,
        response_format: dict | None = None,
    ) -> Result:
        return Result(
            self._run,
            self._run(
                self._caller.chat(
                    messages,
                    tools=tools,
                    preset=preset,
                    operation=operation,
                    trace_id=trace_id,
                    wait=wait,
                    fastest_of=fastest_of,
                    parallel_recovery=parallel_recovery,
                    response_format=response_format,
                ),
            ),
        )

    def stream(  # noqa: PLR0913 - the call knobs, one keyword each
        self,
        prompt: str,
        *,
        preset: str | None = None,
        operation: str | None = None,
        trace_id: str | None = None,
        wait: float | None = None,
        fastest_of: int | None = None,
        parallel_recovery: bool = True,
        response_format: dict | None = None,
        stream_selection_window: float = 1.0,
    ) -> Stream:
        """Return an owned stream that can supply another complete pool answer. The
        broker closes it; ``with`` or ``close()`` releases it earlier."""
        return Stream(
            self._owner,
            self._loop,
            self._caller.stream(
                prompt,
                preset=preset,
                operation=operation,
                trace_id=trace_id,
                wait=wait,
                fastest_of=fastest_of,
                parallel_recovery=parallel_recovery,
                response_format=response_format,
                stream_selection_window=stream_selection_window,
            ),
        )

    def direct(self, alias: str | None = None, *, name: str | None = None) -> DirectClient:
        """Return a synchronous direct client for a declared model — same alias/name
        keyspaces and errors as the async counterpart."""
        cfg, key = self._run(self._caller.resolve_direct(alias, name=name))
        return DirectClient(
            base_url=cfg.base_url,
            model=cfg.model,
            api_key=key,
            tool_params=cfg.tool_params,
            api=cfg.api,
        )

    def get(self, name: str) -> LLM:
        return LLM(self._run, self._run(self._caller.get(name)))

    def count(self) -> int:
        return self._run(self._caller.count())

    def snapshot(self) -> PoolSnapshot:
        return self._run(self._caller.snapshot())

    def record_quality(
        self,
        score: float,
        *,
        call_id: str | None = None,
        trace_id: str | None = None,
    ) -> None:
        self._run(self._caller.record_quality(score, call_id=call_id, trace_id=trace_id))

    def calls(
        self,
        *,
        limit: int,
        since: datetime | None = None,
        operation: str | None = None,
        trace_id: str | None = None,
        call_id: str | None = None,
    ) -> list[Call]:
        return self._run(
            self._caller.calls(
                limit=limit,
                since=since,
                operation=operation,
                trace_id=trace_id,
                call_id=call_id,
            ),
        )

    def stats(
        self,
        *,
        since: datetime | None = None,
        limit: int = _DEFAULT_STATS_LIMIT,
        operation: str | None = None,
    ) -> Mapping[str, LLMStats]:
        return self._run(self._caller.stats(since=since, limit=limit, operation=operation))


class LLMs(CallSurface):
    """Synchronous analogue of AsyncLLMs — one caller over the shared pool."""

    def __init__(
        self,
        broker: "Broker",
        loop: asyncio.AbstractEventLoop,
        async_llms: AsyncLLMs,
    ) -> None:
        self._broker = broker  # a live caller keeps its broker, and so its loop, alive
        self._loop = loop
        self._run = broker._run  # noqa: SLF001
        self._async = async_llms

    def for_preset(self, preset: str) -> "LLMs":
        """Keep this caller's scope while choosing its default routing view."""
        return LLMs(self._broker, self._loop, self._async.for_preset(preset))

    @property
    def scope(self) -> str | None:
        return self._async.scope

    @property
    def _caller(self) -> AsyncLLMs:
        return self._async

    @property
    def _owner(self) -> "Broker":
        return self._broker


class Broker(CallSurface):
    """Synchronous client over an AsyncBroker on a background loop thread."""

    def __init__(  # noqa: PLR0913
        self,
        registry: RegistryProtocol | str | Path | None = None,
        *,
        secrets: SecretsProtocol | None = None,
        store: StoreProtocol | None = None,
        optimize: bool | Optimizer = True,
        sync: str | None | _SyncDefault = _SYNC_DEFAULT,
        sync_interval: float | None = _DEFAULT_SYNC_INTERVAL,
        home: str | Path | None = None,
        direct: Sequence[str | LLMConfig] = (),
    ) -> None:
        self._async = AsyncBroker(
            registry,
            secrets=secrets,
            store=store,
            optimize=optimize,
            sync=sync,
            sync_interval=sync_interval,
            home=home,
            direct=direct,
        )
        self._loop = asyncio.new_event_loop()
        self._loop.set_default_executor(_Workers(thread_name_prefix="llmbroker"))
        self._gate = _Gate()
        self._thread = threading.Thread(
            target=_run_loop,
            args=(self._loop, self._gate, self._async),
            daemon=True,
            name="llmbroker-loop",
        )
        self._thread.start()
        # Backstop for a Broker nobody closes. The callback never holds self, so it does
        # not pin the instance it is registered on.
        self._finalizer = weakref.finalize(self, _shutdown, self._loop, self._gate, self._async)
        # At exit the executors are already shut, so a teardown could journal nothing.
        self._finalizer.atexit = False
        self._run = partial(_run_on, self._loop, self._gate)

    @property
    def llms(self) -> "LLMs":
        # Made on each access: stored, it would hold self in a cycle only the cycle
        # collector could break, and the teardown would then run on whatever thread it hits.
        return LLMs(self, self._loop, self._async.llms)

    @property
    def _caller(self) -> AsyncLLMs:
        return self._async.llms

    @property
    def _owner(self) -> "Broker":
        return self

    def for_preset(self, preset: str) -> LLMs:
        """Select a routing view over the same installation."""
        return self.llms.for_preset(preset)

    def for_scope(self, scope: str) -> "LLMs":
        """A caller that pays with ``scope``\'s own keys and writes ``scope`` on every
        row it journals. Costs no I/O."""
        return LLMs(self, self._loop, self._async.for_scope(scope))

    def ensure_pool(self) -> None:
        """Provision now rather than on the first call that routes — the eager fail-fast."""
        self._run(self._async.ensure_pool())

    def sync(self, source: str | None = None) -> SyncReport | None:
        return self._run(self._async.sync(source))

    def rebuild(self) -> None:
        """Re-read every caller's keys, the registry and quality now, fetching no model list."""
        self._run(self._async.rebuild())

    @property
    def last_sync_report(self) -> SyncReport | None:
        return self._async.last_sync_report

    def disable_llm(self, name: str) -> None:
        self._run(self._async.disable_llm(name))

    def enable_llm(self, name: str) -> None:
        self._run(self._async.enable_llm(name))

    # ── lifecycle ──
    def close(self) -> None:
        """Close every owned stream and wait until each is settled and journaled."""
        if self._gate.lost() or self._gate.awaits_caller():
            self._finalizer()
            return
        if self._finalizer.detach() is None:
            if self._gate.stops_itself:  # never behind a waiting close: this may interrupt it
                self._thread.join()
            return
        try:
            self._run(self._async.aclose())
        finally:
            self._loop.call_soon_threadsafe(self._loop.stop)
            self._thread.join()

    def __enter__(self) -> "Broker":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
