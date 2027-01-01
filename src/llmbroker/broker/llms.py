"""``AsyncLLMs``: one caller's view of the installation's pool — the scope its
journal rows carry and the keys it may pay with. Built by the broker only."""

# The shared base acts on a caller through that caller's own parts, both defined here.
# ruff: noqa: SLF001

import logging
import time
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Mapping
from copy import copy
from dataclasses import replace
from datetime import UTC, datetime, timedelta

from llmbroker.broker.catalog import Catalog
from llmbroker.broker.declared import find_declared
from llmbroker.broker.keyring import KeyRing
from llmbroker.broker.learning import Learner
from llmbroker.broker.options import CallOptions
from llmbroker.broker.pool_view import PoolView
from llmbroker.broker.result import AsyncLLM, AsyncResult, CallReceipt, StreamHandle
from llmbroker.broker.router import Router
from llmbroker.broker.stats import stats_from_calls
from llmbroker.broker.stream_owner import RoutedStream
from llmbroker.direct import AsyncDirectClient
from llmbroker.exceptions import MissingKeyError, NoLLMAvailableError, UnknownCallError
from llmbroker.models import (
    Call,
    CallStatus,
    LLMConfig,
    LLMStats,
    PoolSnapshot,
    check_limit,
    check_preset,
    check_score,
    to_utc,
)
from llmbroker.protocols.store import QueryableStoreProtocol, StoreProtocol

logger = logging.getLogger("llmbroker.broker")

_DEFAULT_STATS_LIMIT = 1000

# How far back a rating key is looked up: an older verdict could not outlive one
# rebuild of the quality window, so it does not earn a scan (rules/selection.md).
_RATING_WINDOW = timedelta(days=7)

# One call's attempts: enough that the answered row is in the page even after failover
# wrote several, small enough that a reused trace is a warning rather than a scan.
_RATING_PAGE = 20


class AsyncCallSurface(ABC):
    """The calls a broker and a caller both offer, each made for the caller the
    subclass supplies: itself, or the broker's unscoped one."""

    @property
    @abstractmethod
    def _caller(self) -> "AsyncLLMs":
        """Whose keys, scope and preset a call made here uses."""

    async def ask(  # noqa: PLR0913 - the call knobs, one keyword each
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
    ) -> AsyncResult:
        caller = self._caller
        return await caller._chat(
            [{"role": "user", "content": prompt}],
            CallOptions(
                preset=caller._preset if preset is None else preset,
                operation=operation,
                trace_id=trace_id,
                wait=wait,
                fastest_of=fastest_of,
                parallel_recovery=parallel_recovery,
                response_format=response_format,
            ),
        )

    async def chat(  # noqa: PLR0913 - what to send, and the call knobs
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
    ) -> AsyncResult:
        caller = self._caller
        return await caller._chat(
            messages,
            CallOptions(
                preset=caller._preset if preset is None else preset,
                operation=operation,
                trace_id=trace_id,
                wait=wait,
                fastest_of=fastest_of,
                parallel_recovery=parallel_recovery,
                response_format=response_format,
            ),
            tools=tools,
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
    ) -> StreamHandle:
        """Return an owned stream that can supply another complete pool answer.
        The broker closes it; use ``async with`` for earlier release."""
        caller = self._caller
        return caller._stream(
            prompt,
            CallOptions(
                preset=caller._preset if preset is None else preset,
                operation=operation,
                trace_id=trace_id,
                wait=wait,
                fastest_of=fastest_of,
                parallel_recovery=parallel_recovery,
                response_format=response_format,
            ),
            stream_selection_window=stream_selection_window,
        )

    async def direct(
        self,
        alias: str | None = None,
        *,
        name: str | None = None,
    ) -> AsyncDirectClient:
        """A client for exactly one model of your own — no pool, no failover.

        Takes exactly one of ``alias`` or ``name=``; raises ``PoolModelError``,
        ``UnknownModelError`` or ``MissingKeyError``. See ``docs/`` "Direct model calls".
        """
        caller = self._caller
        cfg, key = await caller.resolve_direct(alias, name=name)
        return AsyncDirectClient(
            base_url=cfg.base_url,
            model=cfg.model,
            api_key=key,
            client=caller._router.http,
            tool_params=cfg.tool_params,
            api=cfg.api,
        )

    async def get(self, name: str) -> AsyncLLM:
        caller = self._caller
        await caller._ensure_pool()
        return caller._pool_view.get(name, caller._preset)

    async def count(self) -> int:
        caller = self._caller
        await caller._ensure_pool()
        return caller._pool_view.count(caller._preset)

    async def snapshot(self) -> PoolSnapshot:
        """Models and provider coverage for this preset, across all credentials."""
        caller = self._caller
        await caller._ensure_pool()
        return await caller._pool_view.snapshot(caller._preset)

    async def record_quality(
        self,
        score: float,
        *,
        call_id: str | None = None,
        trace_id: str | None = None,
    ) -> None:
        """Rate a past call, by exactly one key — one rating, on the newest answered
        call the key names within the rating window. Raises ``UnknownCallError`` when
        nothing there answered. See ``docs/`` "Quality rating"."""
        check_score(score)
        if (call_id is None) == (trace_id is None):
            raise ValueError(
                "record_quality() takes exactly one of call_id= or trace_id= —"
                " a rating names the call it rates",
            )
        caller = self._caller
        row = await caller._resolve_rated(call_id=call_id, trace_id=trace_id)
        await caller._store.record_quality(row.id, score, scope=caller.scope)
        if caller._learner is not None:
            caller._learner.record_quality_observed(row.llm_name, row.operation, row.id, score)

    async def calls(
        self,
        *,
        limit: int,
        since: datetime | None = None,
        operation: str | None = None,
        trace_id: str | None = None,
        call_id: str | None = None,
    ) -> list[Call]:
        """Newest-first journal tail: this caller's rows, or the whole installation's for
        the broker and its unscoped caller. One row per call attempt, each carrying the
        newest score it was rated with. Never provisions the pool."""
        check_limit(limit)
        caller = self._caller
        return await caller._require_queryable().calls(
            limit=limit,
            scope=caller.scope,
            since=to_utc(since, "since") if since is not None else None,
            operation=operation,
            trace_id=trace_id,
            call_id=call_id,
        )

    async def stats(
        self,
        *,
        since: datetime | None = None,
        limit: int = _DEFAULT_STATS_LIMIT,
        operation: str | None = None,
    ) -> Mapping[str, LLMStats]:
        """Per-model counts of the call records ``calls`` covers, over a window, keyed by
        model name. ``limit`` caps rows read, not the window: totals summing to it mean the
        window may be truncated. Never provisions the pool."""
        rows = await self._caller.calls(limit=limit, since=since, operation=operation)
        return stats_from_calls(rows)


class AsyncLLMs(AsyncCallSurface):
    """Route and rate calls over the broker's one shared pool, paying with this
    caller's keys and writing its scope on every row it journals."""

    def __init__(  # noqa: PLR0913 - a caller is its ring over the installation's parts
        self,
        ring: KeyRing,
        *,
        router: Router,
        catalog: Catalog,
        pool_view: PoolView,
        store: StoreProtocol,
        learner: Learner | None,
        ensure_pool: Callable[[], Awaitable[None]],
        tick: Callable[[], None],
        on_exhausted: Callable[[NoLLMAvailableError, KeyRing, str], Awaitable[bool]],
        own_stream: Callable[[RoutedStream], None],
        release_stream: Callable[[RoutedStream], None],
    ) -> None:
        self._ring = ring
        self._preset = "balanced"
        self._router = router
        self._catalog = catalog
        self._pool_view = pool_view
        self._store = store
        self._learner = learner
        self._ensure_pool = ensure_pool
        self._tick = tick
        self._on_exhausted = on_exhausted
        self._own_stream = own_stream
        self._release_stream = release_stream

    def for_preset(self, preset: str) -> "AsyncLLMs":
        """A routing view sharing this caller's credentials, journal and live slots."""
        view = copy(self)
        view._preset = check_preset(preset)
        return view

    @property
    def scope(self) -> str | None:
        """Whose calls these are — the attribution on this caller's journal rows."""
        return self._ring.scope

    @property
    def _caller(self) -> "AsyncLLMs":
        return self

    async def _chat(
        self,
        messages: list[dict],
        options: CallOptions,
        *,
        tools: list[dict] | None = None,
    ) -> AsyncResult:
        await self._ensure_pool()
        # An unset or zero ``wait`` leaves every attempt on the global ceiling.
        deadline = time.monotonic() + options.wait if options.wait else None
        try:
            return await self._router.chat(self._ring, messages, options, tools=tools)
        except NoLLMAvailableError as exc:
            if not await self._on_exhausted(exc, self._ring, options.preset):
                raise
            if deadline is not None and time.monotonic() >= deadline:
                raise
        # The ports were re-read inside this request, so it may as well have the
        # answer: queuing for nothing, and only on what the first pass left.
        return await self._router.chat(
            self._ring,
            messages,
            replace(options, wait=0),
            tools=tools,
            _answer_deadline=deadline,
        )

    def _stream(
        self,
        prompt: str,
        options: CallOptions,
        *,
        stream_selection_window: float,
    ) -> StreamHandle:
        receipt = CallReceipt()
        routed = self._router.stream(
            self._ring,
            [{"role": "user", "content": prompt}],
            receipt,
            options,
            stream_selection_window=stream_selection_window,
            provision=self._ensure_pool,
            on_close=self._release_stream,
            _on_exhausted=lambda exc: self._on_exhausted(exc, self._ring, options.preset),
        )
        self._own_stream(routed)
        return StreamHandle(
            routed,
            receipt,
            operation=options.operation,
            store=self._store,
            scope=self.scope,
            observe_quality=(
                self._learner.record_quality_observed if self._learner is not None else None
            ),
        )

    async def resolve_direct(
        self,
        alias: str | None = None,
        *,
        name: str | None = None,
    ) -> tuple[LLMConfig, str]:
        """Look the entry up in its keyspace and resolve it against this caller's ring
        (shared by the synchronous façade)."""
        if (alias is None) == (name is None):
            raise ValueError(
                "direct() takes exactly one of alias (positional) or name= —"
                " they are separate keyspaces",
            )
        self._tick()
        stored, declared = await self._catalog.entries()
        cfg = find_declared(stored, declared, self._catalog.direct_unresolved, alias, name)
        ref = alias if alias is not None else name
        key = await self._ring.resolve(cfg.api_key_ref)
        if key is None:
            hint = self._catalog.health.key_help(cfg.api_key_ref)
            raise MissingKeyError(
                f"api_key_ref {cfg.api_key_ref!r} for model {ref!r} could not be resolved"
                " — set the env var or configure a secrets backend" + (f". {hint}" if hint else ""),
            )
        return cfg, key

    async def _resolve_rated(self, *, call_id: str | None, trace_id: str | None) -> Call:
        """The one call a rating key names: the newest that answered, inside the window.
        A trace naming more rows than one call's attempts is the host reusing it, which
        is reported — the rating still lands on exactly one call."""
        key = f"call_id={call_id!r}" if call_id is not None else f"trace_id={trace_id!r}"
        # A call id names one row; a trace names one call's attempts.
        limit = 1 if call_id is not None else _RATING_PAGE
        rows = await self.calls(
            limit=limit,
            since=datetime.now(UTC) - _RATING_WINDOW,
            call_id=call_id,
            trace_id=trace_id,
        )
        if trace_id is not None and len(rows) == _RATING_PAGE:
            logger.warning(
                "record_quality: %s matched the %d-row read bound — a trace names one"
                " call, so the rating lands on the newest that answered under it",
                key,
                _RATING_PAGE,
            )
        answered = next((row for row in rows if row.status is CallStatus.OK), None)
        if answered is None:
            raise UnknownCallError(
                f"no answered call found for {key} within the last"
                f" {_RATING_WINDOW.days} days — it may be older than that, purged by"
                " retention, or every attempt under it failed",
            )
        return answered

    def _require_queryable(self) -> QueryableStoreProtocol:
        if not isinstance(self._store, QueryableStoreProtocol):
            raise TypeError(
                "this store backend is not queryable — use a queryable backend"
                " (e.g. llmbroker.sqlite.Store) for calls()",
            )
        return self._store
