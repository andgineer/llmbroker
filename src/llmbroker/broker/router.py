"""Router: route one completion over the pool with per-LLM failover, journaling
every attempt. How each failure is disposed of is the contract in call-path.md."""

import asyncio
import logging
import math
import time
from collections.abc import Awaitable, Callable
from functools import partial
from typing import NoReturn

import httpx

from llmbroker import chat
from llmbroker.broker.attempt import Attempt
from llmbroker.broker.keyring import KeyRing
from llmbroker.broker.learning import Learner
from llmbroker.broker.options import CallOptions
from llmbroker.broker.pool import LLMPool
from llmbroker.broker.result import AsyncResult, CallReceipt
from llmbroker.broker.route_state import Lane, RouteCall
from llmbroker.broker.stream_owner import RoutedStream
from llmbroker.broker.streaming import StreamBackend, StreamLane
from llmbroker.broker.verdict import FAILOVER_ERRORS, classify
from llmbroker.chat import call_provider
from llmbroker.exceptions import InvalidProviderResponseError, NoLLMAvailableError
from llmbroker.models import LLMConfig
from llmbroker.optimizer import Optimizer
from llmbroker.protocols.store import StoreProtocol

logger = logging.getLogger("llmbroker.broker")


def _check_window(stream_selection_window: float) -> None:
    """Refuse an unusable selection window before any provider request opens."""
    value = stream_selection_window
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value < 0
    ):
        raise ValueError(
            f"stream_selection_window must be a finite non-negative number, got {value!r}",
        )


def _request_params(response_format: dict | None) -> dict[str, object] | None:
    """The routed body's extra keys. A caller that asked for nothing sends the body it
    sent before, byte for byte."""
    return None if response_format is None else {"response_format": response_format}


class Router:
    """Routes a completion request over the pool, failing over between LLMs."""

    def __init__(
        self,
        pool: LLMPool,
        store: StoreProtocol,
        *,
        optimizer: Optimizer | None = None,
        learner: Learner | None = None,
    ) -> None:
        self._pool = pool
        self._store = store
        self._optimizer = optimizer
        self._learner = learner
        self._http_client: httpx.AsyncClient | None = None

    @property
    def http(self) -> httpx.AsyncClient:
        """The installation's one HTTP client, opened on first use and shared by every
        caller — routed calls and ``direct`` clients alike."""
        if self._http_client is None:
            self._http_client = chat.make_client()
        return self._http_client

    async def chat(
        self,
        ring: KeyRing,
        messages: list[dict],
        options: CallOptions,
        *,
        tools: list[dict] | None = None,
        _answer_deadline: float | None = None,
    ) -> AsyncResult:
        """Run one call over the pool, failing over between LLMs and racing distinct
        candidates where the caller or the pool's own recovery asks for it. The sole
        owner of which candidate comes next and which error the caller finally sees."""
        options.check_racing()
        wait = options.wait
        queue_deadline = None if wait is None else time.monotonic() + wait
        # wait=0 is "do not queue", not "answer instantly": it bounds slot
        # acquisition only, leaving the attempt on the global ceiling.
        answer_deadline = _answer_deadline
        if answer_deadline is None and wait:
            answer_deadline = queue_deadline
        call = RouteCall(
            run=partial(
                self._answer,
                messages=messages,
                tools=tools,
                response_format=options.response_format,
            ),
            ring=ring,
            options=options,
            answer_deadline=answer_deadline,
        )
        while True:
            payable = await self._payable(ring, options.preset)
            configs = await self._acquire(call, queue_deadline, payable)
            if len(configs) == 1:
                answer = await self._alone(call, configs[0])
            else:
                answer = await self._race(call, configs)
            if answer is not None:
                await self._settled(call)
                return answer
            if call.expired:
                self._expired(
                    call,
                    payable,
                    "the wait budget ran out while an LLM was answering",
                )
            # Every lane failed without answering ⇒ loop to the next free LLM.

    async def _payable(self, ring: KeyRing, preset: str) -> frozenset[str]:
        return await ring.payable(c.api_key_ref for c in self._pool.members(preset).values())

    async def _acquire(
        self,
        call: RouteCall,
        queue_deadline: float | None,
        payable: frozenset[str],
        eligible_names: frozenset[str] | None = None,
    ) -> list[LLMConfig]:
        """Reserve this call's next candidates, or raise what the caller can act on."""
        try:
            configs = await self._pool.acquire_many(
                queue_deadline,
                payable=payable,
                width=call.options.width,
                recovery_width=call.options.recovery_width,
                operation=call.options.operation,
                exclude=frozenset(
                    call.client_failed | (call.attempted if eligible_names is not None else set()),
                ),
                answer_deadline=call.answer_deadline,
                preset=call.options.preset,
                eligible_names=eligible_names,
            )
        except NoLLMAvailableError:
            if call.last_client_error is not None:
                raise call.last_client_error from None
            raise
        if eligible_names is not None:
            call.attempted.update(config.name for config in configs)
        return configs

    def _expired(self, call: RouteCall, payable: frozenset[str], message: str) -> NoReturn:
        """The budget ran out with nothing answered. A request an earlier LLM already
        rejected as malformed stays the more useful answer than "the clock ran out"."""
        if call.last_client_error is not None:
            raise call.last_client_error from None
        raise NoLLMAvailableError(
            message,
            reason="timeout",
            retry_at=self._pool.retry_at(
                payable,
                exclude=frozenset(call.client_failed),
                preset=call.options.preset,
            ),
        )

    def _attempt(self, call: RouteCall, config: LLMConfig) -> Attempt:
        """The owner of a slot this call has just reserved."""
        return Attempt(
            call,
            config,
            pool=self._pool,
            store=self._store,
            optimizer=self._optimizer,
            learner=self._learner,
        )

    def _open(self, call: RouteCall, config: LLMConfig) -> Lane:
        """One racing candidate's lane, already scheduled."""
        attempt = self._attempt(call, config)
        task = asyncio.create_task(call.run(attempt))
        return Lane(config=config, outcome=attempt.outcome, task=task)

    async def _alone(self, call: RouteCall, config: LLMConfig) -> AsyncResult | None:
        """One candidate on the call path, which is what an ordinary healthy call is:
        no task, no competitor, nothing to settle but this attempt's own verdict."""
        attempt = self._attempt(call, config)
        answer = await call.run(attempt)
        if answer is None:
            call.absorb(config, attempt.outcome)
        return answer

    async def _race(self, call: RouteCall, configs: list[LLMConfig]) -> AsyncResult | None:
        """Run distinct candidates at once and return the first answer. A lane a real
        failure emptied is refilled from a model this call has not tried; every lane
        still live once an answer exists is superseded."""
        live = [self._open(call, config) for config in configs]
        tried = {config.name for config in configs}
        width = len(configs)
        answer: AsyncResult | None = None
        try:
            while live and answer is None:
                await asyncio.wait(
                    [lane.task for lane in live],
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for lane in [finished for finished in live if finished.task.done()]:
                    live.remove(lane)
                    produced = lane.task.result()
                    if produced is None:
                        call.absorb(lane.config, lane.outcome)
                    elif answer is None:
                        answer = produced
                if answer is None and not call.expired:
                    fresh = await self._untried(call, frozenset(tried), width - len(live))
                    tried.update(config.name for config in fresh)
                    live.extend(self._open(call, config) for config in fresh)
        except BaseException:
            await self._abandon(call, live)
            raise
        for lane in live:
            self._supersede(call, lane)
        return answer

    async def _untried(
        self,
        call: RouteCall,
        tried: frozenset[str],
        needed: int,
        eligible_names: frozenset[str] | None = None,
        *,
        still_needed: Callable[[], bool] | None = None,
    ) -> list[LLMConfig]:
        """Whatever is free this instant among the models this call has not tried. Never
        waits: the lanes still racing must not be stalled to widen the field."""
        if needed <= 0:
            return []
        configs = await self._pool.take_free(
            payable=await self._payable(call.ring, call.options.preset),
            width=needed,
            operation=call.options.operation,
            exclude=tried
            | call.client_failed
            | (call.attempted if eligible_names is not None else set()),
            answer_deadline=call.answer_deadline,
            preset=call.options.preset,
            eligible_names=eligible_names,
            still_needed=still_needed,
        )
        if eligible_names is not None:
            call.attempted.update(config.name for config in configs)
        return configs

    async def _abandon(self, call: RouteCall, live: list[Lane]) -> None:
        """Nothing answered, so nothing was superseded: every lane is taken off its
        provider first and only then waited on, and whatever was already settling
        beside them is finished too."""
        for lane in live:
            self._cancel(lane)
        for lane in live:
            await self._stop(lane)
        await self._settled(call)

    def _supersede(self, call: RouteCall, lane: Lane) -> None:
        """Settle a lane another model has already answered past: cancelled at once, but
        journaled and released beside the answer rather than in front of it — what the
        caller is holding may not wait on a store write it will never read."""
        lane.outcome.superseded = True
        self._cancel(lane)
        call.losers.append(asyncio.create_task(self._stop(lane)))

    @staticmethod
    def _cancel(lane: Lane | StreamLane) -> None:
        """Take a lane off the provider. One already settling is left to finish: it has
        applied its own verdict to the pool and owes the journal the row for it."""
        if lane.task is not None and not lane.outcome.settling:
            lane.task.cancel()

    async def _settled(self, call: RouteCall) -> None:
        """Wait for the lanes settling beside the answer, so every attempt this call
        made is journaled and every slot handed back by the time it ends."""
        if not call.losers:
            return
        pending, call.losers = call.losers, []
        for outcome in await asyncio.gather(*pending, return_exceptions=True):
            if isinstance(outcome, Exception):
                logger.warning("llmbroker: settling a superseded attempt failed: %r", outcome)

    async def _stop(self, lane: Lane | StreamLane) -> None:
        """Let a lane finish whatever it was doing. Cancelling it is the caller's to do
        first, so a lane already settling is never cut short; one cut before its attempt
        began ran no code at all, so its slot is handed back here."""
        task = lane.task
        if task is not None:
            await asyncio.wait([task])
            if task.cancelled():
                if not lane.outcome.began:
                    await self._pool.release(lane.config)
            elif task.exception() is not None:
                logger.warning(
                    "llmbroker: the cancelled attempt on %s failed: %r",
                    lane.config.name,
                    task.exception(),
                )

    async def _answer(
        self,
        attempt: Attempt,
        *,
        messages: list[dict],
        tools: list[dict] | None,
        response_format: dict | None,
    ) -> AsyncResult | None:
        """Run one LLM and return its answer, or leave on the attempt's outcome the
        verdict the driver fails over on."""
        async with attempt:
            if not await attempt.begin():
                return None
            try:
                # httpx applies its timeout per operation (connect, write, read), so
                # only this wall-clock bound keeps the whole attempt inside the budget.
                async with asyncio.timeout(attempt.timeout):
                    content, tool_calls, usage = await call_provider(
                        attempt.config,
                        attempt.resolved_key,
                        messages,
                        tools,
                        client=self.http,
                        timeout=attempt.timeout,
                        params=_request_params(response_format),
                    )
            except FAILOVER_ERRORS as exc:
                if isinstance(exc, InvalidProviderResponseError):
                    attempt.usage = exc.usage
                await attempt.fail(classify(exc, budget_bound=attempt.budget_bound))
                return None
            attempt.usage = usage
            await attempt.succeed()
        return AsyncResult(
            text=content,
            tool_calls=tool_calls,
            usage=usage,
            call_id=attempt.call_id,
            llm_name=attempt.config.name,
            acknowledged=attempt.outcome.receipt.acknowledged,
            operation=attempt.operation,
            store=self._store,
            scope=attempt.scope,
            observe_quality=(
                self._learner.record_quality_observed if self._learner is not None else None
            ),
        )

    # ------------------------------------------------------------------
    # Streaming
    # ------------------------------------------------------------------

    def _stream_backend(self, preset: str) -> StreamBackend:
        """Expose the small service boundary used by the streaming modules."""
        return StreamBackend(
            configs=partial(self._pool.members, preset),
            payable=partial(self._payable, preset=preset),
            acquire=self._acquire,
            retry_at=partial(self._pool.retry_at, preset=preset),
            attempt=self._attempt,
            untried=self._untried,
            cancel=self._cancel,
            stop=self._stop,
            settled=self._settled,
            http=lambda: self.http,
            store=self._store,
            observe_quality=(
                self._learner.record_quality_observed if self._learner is not None else None
            ),
        )

    def stream(  # noqa: PLR0913 - who calls, what, and how its owner is told
        self,
        ring: KeyRing,
        messages: list[dict],
        receipt: CallReceipt,
        options: CallOptions,
        *,
        stream_selection_window: float = 1.0,
        provision: Callable[[], Awaitable[None]] | None = None,
        on_close: Callable[[RoutedStream], None] | None = None,
        _on_exhausted: Callable[[NoLLMAvailableError], Awaitable[bool]] | None = None,
    ) -> RoutedStream:
        """Return the lazy owner of one routed stream and its complete alternatives."""
        options.check_racing()
        _check_window(stream_selection_window)
        return RoutedStream(
            self._stream_backend(options.preset),
            ring,
            messages,
            receipt,
            options,
            stream_selection_window=stream_selection_window,
            on_exhausted=_on_exhausted,
            provision=provision,
            on_close=on_close,
        )

    async def aclose(self) -> None:
        if self._http_client is not None:
            await self._http_client.aclose()
            self._http_client = None
