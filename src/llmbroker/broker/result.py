"""Per-call result handle and the live per-LLM view returned by the broker."""

import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Protocol, cast

from llmbroker.broker.pool import LLMPool
from llmbroker.exceptions import UnknownCallError
from llmbroker.models import LLMConfig, LLMMetrics, LLMState, Usage, check_score
from llmbroker.protocols.store import StoreProtocol

MetricsSource = Callable[[], Awaitable[dict[str, LLMMetrics]]]
ObserveQuality = Callable[[str, str | None, str, float], None]


class _StreamSource(Protocol):
    @property
    def closed(self) -> bool: ...

    def __aiter__(self) -> AsyncIterator[str]: ...

    async def __anext__(self) -> str: ...

    async def another(self) -> "AsyncResult | None": ...

    async def aclose(self) -> None: ...


logger = logging.getLogger("llmbroker.broker")

_UNRATEABLE = (
    "this call is not in the journal yet — a streamed call becomes rateable when its"
    " answer ends; close the stream first if you stopped reading early"
)
_UNACKNOWLEDGED = (
    "the store never acknowledged the record of call_id={!r}, so a rating could name a"
    " call the journal does not hold — the answer itself is unaffected"
)


@dataclass(slots=True)
class CallReceipt:
    """What one routed call has settled so far: which model answered it, under what
    call id, and what it spent. ``settled`` says the answer is over, ``acknowledged``
    that the store took its record: a rating needs both."""

    llm_name: str | None = None
    call_id: str | None = None
    usage: Usage | None = None
    settled: bool = False
    acknowledged: bool = False


class RoutedCall:
    """What every routed call hands back: the model that answered, and the rating that
    names it without a journal read."""

    def __init__(
        self,
        receipt: CallReceipt,
        *,
        operation: str | None,
        store: StoreProtocol,
        scope: str | None,
        observe_quality: ObserveQuality | None,
    ) -> None:
        self._receipt = receipt
        self._operation = operation
        self._store = store
        self._scope = scope
        self._observe_quality = observe_quality

    @property
    def llm_name(self) -> str | None:
        """Name of the model that answered — persist it to rate the call later."""
        return self._receipt.llm_name

    @property
    def call_id(self) -> str | None:
        """Opaque id of this call; an optional passthrough for host analytics."""
        return self._receipt.call_id

    @property
    def operation(self) -> str | None:
        """Operation label passed to the call, or None."""
        return self._operation

    @property
    def usage(self) -> Usage | None:
        """Token counts the provider reported, where it reported any."""
        return self._receipt.usage

    async def record_quality(self, score: float) -> None:
        """Rate the call this came from — no journal read: the model, the operation
        and the call id are already here. Raises ``ValueError`` until the call has
        settled, and ``UnknownCallError`` where the store never acknowledged it."""
        check_score(score)
        receipt = self._receipt
        if not receipt.settled or receipt.llm_name is None or receipt.call_id is None:
            raise ValueError(_UNRATEABLE)
        if not receipt.acknowledged:
            raise UnknownCallError(_UNACKNOWLEDGED.format(receipt.call_id))
        await self._store.record_quality(receipt.call_id, score, scope=self._scope)
        if self._observe_quality is not None:
            self._observe_quality(receipt.llm_name, self._operation, receipt.call_id, score)


class AsyncResult(RoutedCall):
    """Returned by AsyncBroker.ask()/chat() — a call that has already answered."""

    def __init__(  # noqa: PLR0913
        self,
        *,
        text: str,
        tool_calls: list[dict] | None,
        usage: Usage | None,
        call_id: str,
        llm_name: str,
        acknowledged: bool,
        operation: str | None = None,
        store: StoreProtocol,
        scope: str | None = None,
        observe_quality: ObserveQuality | None = None,
    ) -> None:
        super().__init__(
            CallReceipt(
                llm_name=llm_name,
                call_id=call_id,
                usage=usage,
                settled=True,
                acknowledged=acknowledged,
            ),
            operation=operation,
            store=store,
            scope=scope,
            observe_quality=observe_quality,
        )
        self.text = text
        self.tool_calls = tool_calls

    @property
    def llm_name(self) -> str:
        """Name of the model that answered — persist it to rate the call later."""
        return cast(str, self._receipt.llm_name)

    @property
    def call_id(self) -> str:
        """Opaque id of this call; an optional passthrough for host analytics."""
        return cast(str, self._receipt.call_id)


class StreamHandle(RoutedCall):
    """A streamed answer whose owner can supply further complete pool answers.
    The broker closes it; ``async with`` releases its resources earlier."""

    def __init__(  # noqa: PLR0913
        self,
        source: _StreamSource,
        receipt: CallReceipt,
        *,
        operation: str | None,
        store: StoreProtocol,
        scope: str | None,
        observe_quality: ObserveQuality | None,
    ) -> None:
        super().__init__(
            receipt,
            operation=operation,
            store=store,
            scope=scope,
            observe_quality=observe_quality,
        )
        self._source = source

    @property
    def closed(self) -> bool:
        """Whether this stream is over: closed by its owner or the broker, or failed."""
        return self._source.closed

    async def __aenter__(self) -> "StreamHandle":
        if self.closed:
            raise RuntimeError("the stream is closed")
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    def __aiter__(self) -> "StreamHandle":
        return self

    async def __anext__(self) -> str:
        return await anext(self._source)

    async def another(self) -> AsyncResult | None:
        """Return the next complete answer from this routed call, or ``None``."""
        return await self._source.another()

    async def aclose(self) -> None:
        """Close all provider work and await its settlement."""
        await self._source.aclose()


class AsyncLLM:
    """Handle returned by ``AsyncBroker.get(name)`` — live view into broker internals."""

    def __init__(
        self,
        name: str,
        config: LLMConfig,
        pool: LLMPool,
        metrics_source: MetricsSource,
    ) -> None:
        self._name = name
        self._config = config
        self._pool = pool
        self._metrics_source = metrics_source

    @property
    def config(self) -> LLMConfig:
        return self._config

    @property
    def disabled(self) -> bool:
        return self._pool.is_disabled(self._name)

    async def state(self) -> LLMState:
        return self._pool.state(self._name)

    async def metrics(self) -> LLMMetrics:
        all_metrics = await self._metrics_source()
        return all_metrics.get(self._name, LLMMetrics(0, None, None))
