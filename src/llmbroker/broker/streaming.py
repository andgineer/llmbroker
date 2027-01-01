"""Provider-facing streaming attempts and their per-lane state."""

import asyncio
import time
from collections.abc import AsyncGenerator, Awaitable, Callable, Iterable
from contextlib import AsyncExitStack, aclosing
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, NoReturn, TypeVar, cast

import httpx

from llmbroker import chat
from llmbroker.broker.attempt import Attempt
from llmbroker.broker.keyring import KeyRing
from llmbroker.broker.result import AsyncResult, CallReceipt, ObserveQuality
from llmbroker.broker.route_state import Outcome, RouteCall
from llmbroker.broker.verdict import FAILOVER_ERRORS, BudgetExpired, Verdict, classify
from llmbroker.chat import (
    NO_DELTA,
    aiter_chat_chunks,
    empty_answer_error,
    parse_stream_chunk,
    unfinished_answer_error,
)
from llmbroker.exceptions import (
    InvalidProviderResponseError,
    LLMTimeoutError,
    StreamInterruptedError,
)
from llmbroker.http_status import ERROR_FLOOR
from llmbroker.models import CallStatus, LLMConfig
from llmbroker.protocols.store import StoreProtocol
from llmbroker.wire.protocol import Wire, wire_for
from llmbroker.wire.usage import merge_usage

Produced = TypeVar("Produced")


@dataclass(frozen=True, slots=True)
class StreamBackend:
    """The narrow router services needed by streamed calls."""

    configs: Callable[[], Iterable[str]]
    payable: Callable[[KeyRing], Awaitable[frozenset[str]]]
    acquire: Callable[..., Awaitable[list[LLMConfig]]]
    retry_at: Callable[..., datetime | None]
    attempt: Callable[[RouteCall, LLMConfig], Attempt]
    untried: Callable[..., Awaitable[list[LLMConfig]]]
    cancel: Callable[[Any], None]
    stop: Callable[[Any], Awaitable[None]]
    settled: Callable[[RouteCall], Awaitable[None]]
    http: Callable[[], httpx.AsyncClient]
    store: StoreProtocol
    observe_quality: ObserveQuality | None


class BudgetExhaustedError(Exception):
    """The caller's budget ran out before the provider's own ceiling did."""


@dataclass(slots=True)
class StreamLane:
    """One provider attempt retained by a streamed call."""

    config: LLMConfig
    outcome: Outcome
    produced: AsyncGenerator[str, None]
    task: asyncio.Task[None] | None = None
    deltas: list[str] = field(default_factory=list)
    sent: int = 0
    first_delta_at: float | None = None
    failure: BaseException | None = None
    finished: bool = False
    absorbed: bool = False
    retired: bool = False
    opening_order: int = 0
    hold_first: bool = False
    consumer_driven: bool = False
    release_first: asyncio.Event = field(default_factory=asyncio.Event)
    pulled: asyncio.Event = field(default_factory=asyncio.Event)
    wave: int = 0


@dataclass(slots=True)
class StreamRace:
    """Retained lanes and the provisional lane selected for initial deltas."""

    lanes: list[StreamLane]
    width: int
    deadline: float = 0.0
    wake: asyncio.Event = field(default_factory=asyncio.Event)
    exposed: StreamLane | None = None
    done: bool = False

    @property
    def preferred(self) -> StreamLane:
        return self.lanes[0]

    def live(self) -> list[StreamLane]:
        return [lane for lane in self.lanes if not lane.finished]

    def winner(self) -> StreamLane | None:
        """Return the lane whose provider completed a valid answer first. Rank already
        decided who is shown, so a tie the clock cannot split keeps that lane instead of
        withdrawing text the caller has read."""
        best: StreamLane | None = None
        best_key = (0.0, False, 0)
        for lane in self.lanes:
            at = lane.outcome.completed_at
            key = (at, lane is not self.exposed, lane.opening_order) if at is not None else None
            if key is not None and (best is None or key < best_key):
                best, best_key = lane, key
        return best

    def select(self) -> StreamLane | None:
        """Choose whose deltas become the provisional initial stream."""
        preferred = self.preferred
        if preferred.first_delta_at is not None and preferred.first_delta_at < self.deadline:
            return preferred
        if not preferred.finished and time.monotonic() < self.deadline:
            return None
        best: StreamLane | None = None
        best_at = 0.0
        for lane in self.lanes:
            at = lane.first_delta_at
            if at is not None and (best is None or at < best_at):
                best, best_at = lane, at
        return best

    def timeout(self) -> float | None:
        if self.exposed is not None or self.preferred.finished:
            return None
        remaining = self.deadline - time.monotonic()
        return remaining if remaining > 0 else None


@dataclass(slots=True)
class StreamBudget:
    """The mutable deadline shared by every attempt owned by one stream."""

    deadline: float | None
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    paused_at: float | None = None

    def pause(self) -> None:
        if self.deadline is not None and self.paused_at is None:
            self.paused_at = time.monotonic()
            self.changed.set()

    def resume(self) -> float:
        if self.paused_at is None:
            return 0.0
        elapsed = time.monotonic() - self.paused_at
        self.paused_at = None
        self.deadline = cast(float, self.deadline) + elapsed
        self.changed.set()
        return elapsed


async def budgeted_await(
    awaited: Awaitable[Produced],
    provider_deadline: float,
    budget: StreamBudget | None,
) -> Produced:
    """Await provider I/O against a deadline an ordinary reader may pause, raising
    ``BudgetExhaustedError`` or ``TimeoutError`` for whichever clock ran out first."""
    task = asyncio.ensure_future(awaited)
    try:
        while True:
            if budget is None:
                async with asyncio.timeout_at(provider_deadline):
                    return await task
            budget.changed.clear()
            deadline = provider_deadline
            expiry: type[Exception] = TimeoutError
            if (
                budget.deadline is not None
                and budget.paused_at is None
                and budget.deadline < provider_deadline
            ):
                deadline, expiry = budget.deadline, BudgetExhaustedError
            changed = asyncio.create_task(budget.changed.wait())
            try:
                done, _ = await asyncio.wait(
                    (task, changed),
                    timeout=max(deadline - time.monotonic(), 0.0),
                    return_when=asyncio.FIRST_COMPLETED,
                )
            finally:
                changed.cancel()
                await asyncio.gather(changed, return_exceptions=True)
            if task in done:
                return task.result()
            if changed in done:
                continue
            raise expiry
    except BaseException:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        raise


async def stream_deltas(  # noqa: PLR0913
    client: httpx.AsyncClient,
    request: tuple[str, dict[str, str], dict],
    attempt: Attempt,
    *,
    wire: Wire,
    timeout: float,
    budget: StreamBudget | None = None,
) -> AsyncGenerator[str, None]:
    """Open one streaming request and yield its text deltas; an abnormal stop raises at the end."""
    url, headers, body = request
    model = attempt.config.name
    loop = asyncio.get_running_loop()
    provider_deadline = loop.time() + timeout
    try:
        async with AsyncExitStack() as opened:
            resp = await budgeted_await(
                opened.enter_async_context(client.stream("POST", url, headers=headers, json=body)),
                provider_deadline,
                budget,
            )
            if resp.status_code >= ERROR_FLOOR:
                await budgeted_await(resp.aread(), provider_deadline, budget)
                resp.raise_for_status()
            chunks = await opened.enter_async_context(
                aclosing(aiter_chat_chunks(resp, model, wire)),
            )
            finish: str | None = None
            while True:
                try:
                    chunk = await budgeted_await(anext(chunks), provider_deadline, budget)
                except StopAsyncIteration:
                    break
                delta, usage, reason = parse_stream_chunk(chunk, model, wire)
                attempt.usage = merge_usage(attempt.usage, usage)
                finish = reason or finish
                if not delta:
                    continue
                if not attempt.started:
                    attempt.open_answer()
                held = loop.time()
                yield delta
                provider_deadline += loop.time() - held
            if (unfinished := unfinished_answer_error(model, finish)) is not None:
                raise unfinished
    except InvalidProviderResponseError as exc:
        exc.usage = attempt.usage = merge_usage(attempt.usage, exc.usage)
        raise
    except BudgetExhaustedError:
        if attempt.started:
            raise
        raise TimeoutError from None


def name(receipt: CallReceipt, lane: StreamLane) -> None:
    """Name the provisional lane without marking the handle settled."""
    receipt.llm_name = lane.outcome.receipt.llm_name
    receipt.call_id = lane.outcome.receipt.call_id


def publish(receipt: CallReceipt, winner: StreamLane) -> None:
    """Copy the winner's settlement onto the handle the caller holds. Each lane names
    itself on its own until it has won, so a loser can never claim the answer."""
    won = winner.outcome.receipt
    receipt.llm_name = won.llm_name
    receipt.call_id = won.call_id
    receipt.usage = won.usage
    receipt.settled = won.settled
    receipt.acknowledged = won.acknowledged


def replacement(backend: StreamBackend, call: RouteCall, winner: StreamLane) -> AsyncResult:
    """Build the complete result belonging to a retained lane."""
    return AsyncResult(
        text="".join(winner.deltas),
        tool_calls=None,
        usage=winner.outcome.receipt.usage,
        call_id=cast(str, winner.outcome.receipt.call_id),
        llm_name=winner.config.name,
        acknowledged=winner.outcome.receipt.acknowledged,
        operation=call.options.operation,
        store=backend.store,
        scope=call.ring.scope,
        observe_quality=backend.observe_quality,
    )


async def stream_attempt(
    attempt: Attempt,
    *,
    http: Callable[[], httpx.AsyncClient],
    messages: list[dict],
    response_format: dict | None,
    budget: StreamBudget,
) -> AsyncGenerator[str, None]:
    """Stream one LLM's deltas, or leave on the attempt's outcome the verdict the driver
    fails over on. What fails past the first delta raises."""
    config, outcome = attempt.config, attempt.outcome
    async with attempt:
        if not await attempt.begin():
            return
        wire = wire_for(config.api)
        request = wire.build_request(
            config.base_url,
            config.model,
            attempt.resolved_key,
            messages,
            stream=True,
            params=None if response_format is None else {"response_format": response_format},
        )
        try:
            deltas = stream_deltas(
                http(),
                request,
                attempt,
                wire=wire,
                timeout=chat.HTTP_TIMEOUT,
                budget=budget,
            )
            async with aclosing(deltas):
                async for delta in deltas:
                    yield delta
        except BudgetExhaustedError:
            await exhausted(attempt)
        except FAILOVER_ERRORS as exc:
            await fail_stream(attempt, exc)
            return
        except GeneratorExit:
            outcome.stopped = True
            raise
        if not attempt.started:
            error = empty_answer_error(config.name, NO_DELTA)
            await attempt.fail(classify(error, budget_bound=False))
            return
        outcome.completed_at = time.monotonic()
        outcome.answered = True
        await attempt.succeed()


async def exhausted(attempt: Attempt) -> NoReturn:
    elapsed = attempt.elapsed
    await attempt.fail(
        Verdict(
            CallStatus.ERROR,
            f"answer budget exhausted after {elapsed:.1f}s",
            outcome=BudgetExpired(),
        ),
    )
    raise LLMTimeoutError(
        f"{attempt.config.name}: the answer was still arriving {elapsed:.1f}s in, past"
        " the budget, and nothing can be retried once output has reached the caller",
    )


async def fail_stream(attempt: Attempt, exc: Exception) -> None:
    started = attempt.started
    await attempt.fail(classify(exc, budget_bound=attempt.budget_bound and not started))
    if started:
        raise StreamInterruptedError(
            f"{attempt.config.name}: the stream died after it had already emitted"
            " deltas — no failover is possible once output has reached the caller",
            llm_name=attempt.config.name,
        ) from exc
