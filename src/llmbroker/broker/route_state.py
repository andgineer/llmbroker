"""Mutable state shared by atomic and streaming pool routes."""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from llmbroker.broker.keyring import KeyRing
from llmbroker.broker.options import CallOptions
from llmbroker.broker.result import AsyncResult, CallReceipt
from llmbroker.broker.verdict import BudgetExpired, Failed
from llmbroker.exceptions import ProviderError
from llmbroker.models import LLMConfig


@dataclass(slots=True)
class Outcome:
    """Settlement facts reported by one provider attempt."""

    receipt: CallReceipt = field(default_factory=CallReceipt)
    answered: bool = False
    verdict: Failed | BudgetExpired | None = None
    superseded: bool = False
    stopped: bool = False
    completed_at: float | None = None
    began: bool = False
    settling: bool = False
    crashed: Exception | None = None


@dataclass(slots=True)
class Lane:
    """One atomic candidate racing for the call's answer."""

    config: LLMConfig
    outcome: Outcome
    task: asyncio.Task[AsyncResult | None]


@dataclass(slots=True)
class RouteCall:
    """Candidate history, clocks, and settlement tasks for one routed call. ``run`` drives
    one attempt the way this call is answered: whole, or delta by delta."""

    run: Callable[[Any], Any]
    ring: KeyRing
    options: CallOptions
    answer_deadline: float | None
    client_failed: set[str] = field(default_factory=set)
    attempted: set[str] = field(default_factory=set)
    last_client_error: ProviderError | None = None
    expired: bool = False
    losers: list[asyncio.Task[None]] = field(default_factory=list)

    def absorb(self, config: LLMConfig, outcome: Outcome) -> None:
        """Fold one settled attempt into call-wide selection state."""
        verdict = outcome.verdict
        if isinstance(verdict, BudgetExpired):
            self.expired = True
        elif isinstance(verdict, Failed):
            self.client_failed.add(config.name)
            if verdict.error is not None:
                self.last_client_error = verdict.error
