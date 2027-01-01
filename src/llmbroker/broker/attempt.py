"""One routed attempt: from the slot reserved for it to the row it leaves in the journal."""

import asyncio
import logging
import time
import uuid
from collections.abc import Coroutine
from datetime import UTC, datetime, timedelta
from types import TracebackType

from llmbroker import chat
from llmbroker.broker.learning import Learner
from llmbroker.broker.pool import LLMPool
from llmbroker.broker.route_state import Outcome, RouteCall
from llmbroker.broker.verdict import BudgetExpired, Failed, Verdict
from llmbroker.http_status import is_auth_failure
from llmbroker.models import Call, CallStatus, LLMConfig, Usage
from llmbroker.optimizer import Optimizer
from llmbroker.protocols.store import StoreProtocol

logger = logging.getLogger("llmbroker.broker")

_MIN_COOLDOWN_SEC = 1.0
# A year: longer than any real wait, and short of where the date or a float overflows.
_MAX_COOLDOWN_SEC = 365 * 86400.0
# Far past any cap, and short of where the power overflows a float.
_MAX_BACKOFF_EXPONENT = 32


class Attempt:
    """Owns one reserved slot. Entered before anything can fail, it hands the slot back
    exactly once however it ends, and settles on exit what neither ``succeed`` nor
    ``fail`` did."""

    def __init__(  # noqa: PLR0913 - whose attempt on what, over the installation's parts
        self,
        call: RouteCall,
        config: LLMConfig,
        *,
        pool: LLMPool,
        store: StoreProtocol,
        optimizer: Optimizer | None,
        learner: Learner | None,
    ) -> None:
        self._pool = pool
        self._store = store
        self._optimizer = optimizer
        self._learner = learner
        self._call = call
        self.config = config
        self.outcome = Outcome()
        self.call_id = str(uuid.uuid4())
        self.resolved_key = ""
        self.timeout = chat.HTTP_TIMEOUT
        self.budget_bound = False
        self.usage: Usage | None = None
        self.started = False
        self._began_at = time.monotonic()
        self._backoff = 1.0
        self._holds_slot = True

    @property
    def elapsed(self) -> float:
        return time.monotonic() - self._began_at

    @property
    def operation(self) -> str | None:
        return self._call.options.operation

    @property
    def scope(self) -> str | None:
        return self._call.ring.scope

    async def __aenter__(self) -> "Attempt":
        self.outcome.began = True
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        if not self._holds_slot:
            return
        outcome = self.outcome
        # Without a key nothing reached the provider, so a lane let go there has no row.
        if self.resolved_key and outcome.superseded:
            # Neutral: losing a race proves neither availability nor failure.
            await self._release()
            await self._record(CallStatus.SUPERSEDED)
        elif self.resolved_key and outcome.stopped:
            await self.succeed()
        else:
            await self._release()
            if isinstance(exc, Exception):
                outcome.crashed = exc
                await self._record(CallStatus.ERROR, error_detail=type(exc).__name__)

    async def begin(self) -> bool:
        """Read the key and the clocks. ``False`` where no request may open: the key has
        gone since the slot was taken, or the caller's ``wait`` is already spent."""
        config = self.config
        key = await self._call.ring.resolve(config.api_key_ref)
        if key is None:
            await self._release()
            self.outcome.verdict = Failed(error=None)
            return False
        self.resolved_key = key
        self._began_at = time.monotonic()
        # Read before the first record is awaited (which increments rl_fail_count via
        # the learner), so the first failure in a streak always sees exponent 0.
        if self._optimizer is not None:
            fails = min(self._optimizer.rl_fail_count(config.name), _MAX_BACKOFF_EXPONENT)
            self._backoff = self._optimizer.backoff_factor**fails
        self._bound_timeout()
        if self.budget_bound and self.timeout == 0.0:
            await self._release()
            await self._record(CallStatus.ERROR, error_detail="wait budget exhausted")
            self.outcome.verdict = BudgetExpired()
            return False
        return True

    def open_answer(self) -> None:
        """Name this attempt as what is answering: its first output has arrived."""
        self.started = True
        self.outcome.receipt.llm_name = self.config.name
        self.outcome.receipt.call_id = self.call_id

    async def succeed(self) -> None:
        receipt = self.outcome.receipt
        self.open_answer()
        receipt.settled = True
        # Before the slot goes back: the waiter it wakes must find the model available.
        self._pool.clear_cooling(self.config.name)
        self._pool.clear_budget_bound(self.config.name)
        await self._release()
        receipt.acknowledged = await self._record(CallStatus.OK, http_status=200)

    async def fail(self, verdict: Verdict) -> None:
        """Dispose of a classified failure: cool the model down or just hand the slot
        back, then journal it. The two facts are independent — a missed budget may also
        be a cooldown."""
        config = self.config
        delay: float | None = None
        budget_ms: int | None = None
        if verdict.http_status is not None and is_auth_failure(verdict.http_status):
            self._call.ring.forget(config.api_key_ref, self.resolved_key)
        if isinstance(verdict.outcome, BudgetExpired):
            # Applied as well as journaled: the next caller on this node must not
            # wait on a rebuild, nor on learning being switched on.
            budget_ms = int(self.timeout * 1000)
            self._pool.raise_budget_bound(config.name, self.timeout, datetime.now(UTC))
        if verdict.cool_base is None:
            await self._release()
        else:
            delay = self._capped_wait(verdict.cool_base)
            await self._return_slot(self._pool.cool_down(config, delay))
        await self._record(
            verdict.status,
            http_status=verdict.http_status,
            error_detail=verdict.detail,
            cooldown_delay=delay,
            budget_ms=budget_ms,
        )
        self.outcome.verdict = verdict.outcome

    async def _release(self) -> None:
        await self._return_slot(self._pool.release(self.config))

    async def _return_slot(self, handing_back: Coroutine[None, None, None]) -> None:
        """Give the slot up through ``handing_back``, which a cancellation arriving while
        it waits for the pool neither cuts short nor repeats."""
        self.outcome.settling = True
        self._holds_slot = False
        try:
            await asyncio.shield(handing_back)
        except Exception:
            self._holds_slot = True
            raise

    def _bound_timeout(self) -> None:
        """Bound the attempt by the global ceiling, or by what is left of the caller's
        ``wait`` budget where that is less."""
        if self._call.answer_deadline is None:
            return
        remaining = self._call.answer_deadline - time.monotonic()
        if remaining < self.timeout:
            self.timeout, self.budget_bound = max(remaining, 0.0), True

    def _capped_wait(self, base: float) -> float:
        # Raised to the floor before scaling: a zero would stay zero however long the streak.
        base = min(max(base, _MIN_COOLDOWN_SEC), _MAX_COOLDOWN_SEC)
        cap = self._optimizer.max_delay if self._optimizer else base
        return max(_MIN_COOLDOWN_SEC, min(base * self._backoff, cap, _MAX_COOLDOWN_SEC))

    async def _record(
        self,
        status: CallStatus,
        *,
        http_status: int | None = None,
        error_detail: str | None = None,
        cooldown_delay: float | None = None,
        budget_ms: int | None = None,
    ) -> bool:
        """Whether the store acknowledged the record. A write that raised may still have
        landed, so it counts as unacknowledged and is never repeated."""
        if self.started:
            self.outcome.receipt.usage = self.usage
        now = datetime.now(UTC)
        call = Call(
            id=self.call_id,
            llm_name=self.config.name,
            operation=self.operation,
            trace_id=self._call.options.trace_id,
            status=status,
            ts=now,
            http_status=http_status,
            latency_ms=int(self.elapsed * 1000),
            error_detail=error_detail,
            usage=self.usage,
            scope=self.scope,
            cooldown_until=(
                now + timedelta(seconds=cooldown_delay) if cooldown_delay is not None else None
            ),
            budget_ms=budget_ms,
        )
        acknowledged = False
        try:
            await self._store.record(call)
            acknowledged = True
        except Exception:  # noqa: BLE001
            logger.exception("llmbroker: store.record failed")
        # Guarded separately and reached even when the write failed: a journal nobody
        # can write must not also blind the pool to what just happened.
        if self._learner is not None:
            try:
                await self._learner.observe(call)
            except Exception:  # noqa: BLE001
                logger.exception("llmbroker: learning from the call failed")
        return acknowledged
