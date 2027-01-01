"""Unit tests for Router: routing logic, backoff/cooldown formula, and failover."""

import asyncio
import json
import time
from contextlib import aclosing
from functools import partial
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from support import make_ring

from llmbroker.broker.learning import Learner
from llmbroker.broker.options import CallOptions
from llmbroker.broker.pool import LLMPool
from llmbroker.broker.result import CallReceipt
from llmbroker.broker.route_state import Outcome, RouteCall
from llmbroker.broker.router import Router
from llmbroker.exceptions import (
    AuthError,
    LLMRequestError,
    NoLLMAvailableError,
    ProviderError,
    RateLimitError,
)
from llmbroker.models import CallStatus, LifecyclePhase, LLMConfig
from llmbroker.optimizer import Optimizer
from llmbroker.standalone.store import InMemoryStore


class _NoStore:
    async def record(self, call):
        pass

    async def record_quality(self, call_id, score, *, scope=None):
        pass


class _RecordingStore:
    """Captures every journaled ``Call`` row, for asserting cooldown/status fields."""

    def __init__(self) -> None:
        self.calls: list = []

    async def record(self, call):
        self.calls.append(call)

    async def record_quality(self, call_id, score, *, scope=None):
        pass


def _cfg(name="p1", ref="K"):
    return LLMConfig(name=name, base_url="https://x/v1", model="m", api_key_ref=ref)


async def _pool(*cfgs) -> LLMPool:
    pool = LLMPool()
    for cfg in cfgs:
        await pool.add(cfg)
    return pool


def _router(pool: LLMPool) -> Router:
    return Router(pool, _NoStore())


async def _noop_resync() -> None:
    return


def _router_with_optimizer(pool: LLMPool, opt: Optimizer) -> Router:
    """Wire the Learner like AsyncBroker does, so rl_fail_count/dead-key drop drive for real."""
    store = InMemoryStore()
    learner = Learner(opt, store, pool)
    return Router(pool, store, optimizer=opt, learner=learner)


async def _attempt(router: Router, cfg: LLMConfig, ring=None) -> Outcome:
    """Run one attempt off the failover driver and return the outcome it reported."""
    call = RouteCall(
        run=partial(
            router._answer,
            messages=[{"role": "user", "content": "hi"}],
            tools=None,
            response_format=None,
        ),
        ring=ring if ring is not None else make_ring(),
        options=CallOptions(parallel_recovery=False),
        answer_deadline=None,
    )
    attempt = router._attempt(call, cfg)
    await call.run(attempt)
    return attempt.outcome


def _spy_cool_down(pool: LLMPool) -> list[float]:
    """Record every delay passed to cool_down while still calling through to the real method."""
    captured: list[float] = []
    original = pool.cool_down

    async def spy(config, delay):
        captured.append(delay)
        await original(config, delay)

    pool.cool_down = spy  # type: ignore[method-assign]
    return captured


def _http_status_error(status: int, retry_after: str | None = None) -> httpx.HTTPStatusError:
    resp = MagicMock()
    resp.status_code = status
    resp.headers = {"Retry-After": retry_after} if retry_after is not None else {}
    resp.text = f"HTTP {status}"
    return httpx.HTTPStatusError("err", request=MagicMock(), response=resp)


_PATCH = "llmbroker.broker.router.call_provider"


def test_happy_path_returns_result():
    async def run():
        router = _router(await _pool(_cfg()))
        with patch(_PATCH, new=AsyncMock(return_value=("hello", None, None))):
            result = await router.chat(
                make_ring(), [{"role": "user", "content": "hi"}], CallOptions()
            )
        assert result.text == "hello"

    asyncio.run(run())


def test_a_ref_the_caller_holds_no_key_for_raises_no_llm_available():
    async def run():
        router = _router(await _pool(_cfg(ref="UNPAYABLE")))
        with pytest.raises(NoLLMAvailableError, match="api_key_ref") as exc_info:
            await router.chat(make_ring(), [{"role": "user", "content": "hi"}], CallOptions(wait=0))
        assert exc_info.value.reason == "no_keys"

    asyncio.run(run())


def test_a_pool_the_caller_cannot_pay_for_raises_immediately_with_default_wait():
    """Regression for the eager-guard/hang fix: a pool this caller holds no key for
    must not block on the default wait=None forever — the check runs before any slot
    acquisition."""

    async def run():
        pool = LLMPool()
        await pool.add(_cfg(ref="UNPAYABLE"))
        router = _router(pool)
        with pytest.raises(NoLLMAvailableError, match="api_key_ref") as exc_info:
            await router.chat(make_ring(), [{"role": "user", "content": "hi"}], CallOptions())
        assert exc_info.value.reason == "no_keys"

    asyncio.run(run())


def test_mixed_keyed_and_keyless_pool_routes_over_keyed_only():
    """A keyless config is never acquirable, so the router routes to the keyed one
    without raising and without ever blocking on the keyless slot."""

    async def run():
        keyed, keyless = _cfg("keyed"), _cfg("keyless", ref="UNPAYABLE")
        pool = LLMPool()
        await pool.add(keyed)
        await pool.add(keyless)
        router = _router(pool)
        with patch(_PATCH, new=AsyncMock(return_value=("ok", None, None))):
            result = await router.chat(
                make_ring(), [{"role": "user", "content": "hi"}], CallOptions(wait=0)
            )
        assert result.text == "ok"
        assert result.llm_name == "keyed"

    asyncio.run(run())


def test_http_429_wait0_raises_no_llm_available():
    async def run():
        router = _router(await _pool(_cfg()))
        with patch(_PATCH, new=AsyncMock(side_effect=_http_status_error(429))):
            with pytest.raises(NoLLMAvailableError) as exc_info:
                await router.chat(
                    make_ring(), [{"role": "user", "content": "hi"}], CallOptions(wait=0)
                )
        assert exc_info.value.reason == "timeout"

    asyncio.run(run())


def test_http_503_wait0_raises_no_llm_available():
    async def run():
        router = _router(await _pool(_cfg()))
        with patch(_PATCH, new=AsyncMock(side_effect=_http_status_error(503))):
            with pytest.raises(NoLLMAvailableError) as exc_info:
                await router.chat(
                    make_ring(), [{"role": "user", "content": "hi"}], CallOptions(wait=0)
                )
        assert exc_info.value.reason == "timeout"

    asyncio.run(run())


def test_http_429_wait0_fails_over_when_second_model_free():
    """With wait=0 and a second model instantly available, failover now happens
    within the same call — wait=0 only bounds the whole request, not each attempt."""

    async def run():
        a, b = _cfg("a"), _cfg("b")
        pool = await _pool(a, b)
        router = _router(pool)
        with patch(
            _PATCH,
            new=AsyncMock(side_effect=[_http_status_error(429), ("ok", None, None)]),
        ):
            result = await router.chat(
                make_ring(), [{"role": "user", "content": "hi"}], CallOptions(wait=0)
            )
        assert result.text == "ok"
        assert pool.state("a").phase is LifecyclePhase.COOLING

    asyncio.run(run())


def test_wait_bounds_whole_request():
    """A model that cools well past the deadline must not let wait=0.5 block past ~1s,
    even though ``_attempt`` itself never checks ``wait`` anymore."""

    async def run():
        cfg = _cfg()
        pool = await _pool(cfg)
        router = _router(pool)
        start = time.monotonic()
        with patch(_PATCH, new=AsyncMock(side_effect=_http_status_error(429, "30"))):
            with pytest.raises(NoLLMAvailableError) as exc_info:
                await router.chat(
                    make_ring(), [{"role": "user", "content": "hi"}], CallOptions(wait=0.5)
                )
        assert time.monotonic() - start < 1.0
        assert exc_info.value.reason == "timeout"

    asyncio.run(run())


def test_http_500_fails_over_to_next_llm():
    """A generic HTTP error cools the failed slot and tries the next LLM instead of raising."""

    async def run():
        a, b = _cfg("a"), _cfg("b")
        pool = await _pool(a, b)
        router = _router(pool)
        with patch(
            _PATCH,
            new=AsyncMock(side_effect=[_http_status_error(500), ("ok", None, None)]),
        ):
            result = await router.chat(
                make_ring(), [{"role": "user", "content": "hi"}], CallOptions()
            )
        assert result.text == "ok"
        assert pool.state("a").phase is LifecyclePhase.COOLING

    asyncio.run(run())


def test_http_429_fails_over_to_next_llm():
    """429 with Retry-After cools the failed slot and tries the next LLM in the same
    request, with the default wait — the flagship failover path."""

    async def run():
        a, b = _cfg("a"), _cfg("b")
        pool = await _pool(a, b)
        router = _router(pool)
        with patch(
            _PATCH,
            new=AsyncMock(side_effect=[_http_status_error(429, "5"), ("ok", None, None)]),
        ):
            result = await router.chat(
                make_ring(), [{"role": "user", "content": "hi"}], CallOptions()
            )
        assert result.text == "ok"
        assert pool.state("a").phase is LifecyclePhase.COOLING

    asyncio.run(run())


def test_network_error_fails_over_to_next_llm():
    async def run():
        a, b = _cfg("a"), _cfg("b")
        pool = await _pool(a, b)
        router = _router(pool)
        with patch(
            _PATCH,
            new=AsyncMock(side_effect=[httpx.ConnectError("refused"), ("ok", None, None)]),
        ):
            result = await router.chat(
                make_ring(), [{"role": "user", "content": "hi"}], CallOptions()
            )
        assert result.text == "ok"
        assert pool.state("a").phase is LifecyclePhase.COOLING

    asyncio.run(run())


def test_401_fails_over_to_next_llm_within_same_request(caplog):
    """A rejected key leaves the ring at once, so this caller stops offering that ref
    — and the current request still fails over to a model on another one."""

    async def run():
        a, b = _cfg("a"), _cfg("b", ref="OTHER")
        pool = await _pool(a, b)
        opt = Optimizer()
        router = _router_with_optimizer(pool, opt)
        ring = make_ring({"K": "dead", "OTHER": "live"})
        with (
            patch(_PATCH, new=AsyncMock(side_effect=[_http_status_error(401), ("ok", None, None)])),
            caplog.at_level("ERROR", logger="llmbroker.broker"),
        ):
            result = await router.chat(ring, [{"role": "user", "content": "hi"}], CallOptions())
        assert result.text == "ok"
        assert await ring.payable(["K", "OTHER"]) == frozenset({"OTHER"})
        assert any("API key" in r.message for r in caplog.records)

    asyncio.run(run())


def test_dropped_slot_mid_flight_is_skipped_by_release():
    """A config dropped from the pool after being acquired is a legal no-op on release."""

    async def run():
        cfg = _cfg()
        pool = await _pool(cfg)
        router = _router(pool)
        acquired = await pool.acquire(time.monotonic(), payable=frozenset({"K"}))
        await pool.drop(cfg.name)  # removed while in flight
        await pool.release(acquired)  # must not raise
        with pytest.raises(NoLLMAvailableError):
            await router.chat(make_ring(), [{"role": "user", "content": "hi"}], CallOptions(wait=0))

    asyncio.run(run())


def test_empty_pool_wait0_raises_no_llm_available():
    async def run():
        router = _router(LLMPool())
        with pytest.raises(NoLLMAvailableError) as exc_info:
            await router.chat(make_ring(), [{"role": "user", "content": "hi"}], CallOptions(wait=0))
        assert exc_info.value.reason == "empty_pool"

    asyncio.run(run())


def test_all_disabled_raises_with_all_disabled_reason():
    async def run():
        pool = await _pool(_cfg())
        pool.set_disabled("p1")
        router = _router(pool)
        with pytest.raises(NoLLMAvailableError) as exc_info:
            await router.chat(make_ring(), [{"role": "user", "content": "hi"}], CallOptions(wait=0))
        assert exc_info.value.reason == "all_disabled"

    asyncio.run(run())


def test_timeout_reason_carries_retry_at_of_earliest_cooldown():
    async def run():
        router = _router(await _pool(_cfg()))
        with patch(_PATCH, new=AsyncMock(side_effect=_http_status_error(429, "30"))):
            with pytest.raises(NoLLMAvailableError) as exc_info:
                await router.chat(
                    make_ring(), [{"role": "user", "content": "hi"}], CallOptions(wait=0)
                )
        assert exc_info.value.reason == "timeout"
        assert exc_info.value.retry_at is not None

    asyncio.run(run())


# ---------------------------------------------------------------------------
# Client-side 4xx failover — never cools, excluded for the rest of the request only
# ---------------------------------------------------------------------------


def test_400_fails_over_without_cooling_and_leaves_no_cooldown_on_the_row():
    async def run():
        a, b = _cfg("a"), _cfg("b")
        pool = await _pool(a, b)
        store = _RecordingStore()
        router = Router(pool, store)
        with patch(
            _PATCH,
            new=AsyncMock(side_effect=[_http_status_error(400), ("ok", None, None)]),
        ):
            result = await router.chat(
                make_ring(), [{"role": "user", "content": "hi"}], CallOptions()
            )
        assert result.text == "ok"
        assert pool.state("a").phase is LifecyclePhase.AVAILABLE  # never cooled
        row_a = next(c for c in store.calls if c.llm_name == "a")
        assert row_a.cooldown_until is None
        assert row_a.http_status == 400

    asyncio.run(run())


def test_every_model_rejecting_the_request_raises_the_provider_error():
    """The last rejection surfaces as llmbroker's own ProviderError, never as the
    transport library's exception: a host catches one hierarchy, not two."""

    async def run():
        a, b = _cfg("a"), _cfg("b")
        pool = await _pool(a, b)
        router = _router(pool)
        err_a, err_b = _http_status_error(400), _http_status_error(400)
        with patch(_PATCH, new=AsyncMock(side_effect=[err_a, err_b])):
            with pytest.raises(ProviderError) as exc_info:
                await router.chat(make_ring(), [{"role": "user", "content": "hi"}], CallOptions())
        raised = exc_info.value
        assert isinstance(raised, LLMRequestError)
        assert not isinstance(raised, (AuthError, RateLimitError, httpx.HTTPError))
        assert (raised.status, raised.detail) == (400, "HTTP 400")

    asyncio.run(run())


def test_client_error_exclusion_is_per_request_not_persistent():
    """A model excluded by a 400 in one request is fair game again on the next."""

    async def run():
        a, b = _cfg("a"), _cfg("b")
        pool = await _pool(a, b)
        router = _router(pool)
        with patch(
            _PATCH,
            new=AsyncMock(side_effect=[_http_status_error(400), ("ok", None, None)]),
        ):
            first = await router.chat(
                make_ring(), [{"role": "user", "content": "hi"}], CallOptions()
            )
        assert first.text == "ok"

        with patch(_PATCH, new=AsyncMock(return_value=("still fine", None, None))):
            second = await router.chat(
                make_ring(), [{"role": "user", "content": "hi"}], CallOptions()
            )
        assert second.text == "still fine"

    asyncio.run(run())


# ---------------------------------------------------------------------------
# Cooldown-duration formula: trust the provider, scale only within a streak
# ---------------------------------------------------------------------------


def test_first_429_in_streak_trusts_provider_number_verbatim():
    async def run():
        cfg = _cfg()
        pool = await _pool(cfg)
        opt = Optimizer(backoff_factor=2.0, max_delay=999_999)
        router = _router_with_optimizer(pool, opt)
        captured = _spy_cool_down(pool)

        with patch(_PATCH, new=AsyncMock(side_effect=_http_status_error(429, "100"))):
            outcome = await _attempt(router, cfg)

        assert outcome.verdict is None
        assert captured == [100]

    asyncio.run(run())


def test_second_consecutive_429_scales_its_own_number_not_the_first():
    """Regression test for the compounding trap: day-scale then short-scale must not compound."""

    async def run():
        cfg = _cfg()
        pool = await _pool(cfg)
        opt = Optimizer(backoff_factor=2.0, max_delay=999_999)
        router = _router_with_optimizer(pool, opt)
        captured = _spy_cool_down(pool)

        with patch(_PATCH, new=AsyncMock(side_effect=_http_status_error(429, "86400"))):
            await _attempt(router, cfg)
        with patch(_PATCH, new=AsyncMock(side_effect=_http_status_error(429, "200"))):
            await _attempt(router, cfg)

        assert captured == [86400, 200 * 2]

    asyncio.run(run())


def test_success_resets_streak_so_later_429_trusted_verbatim_again():
    async def run():
        cfg = _cfg()
        pool = await _pool(cfg)
        opt = Optimizer(backoff_factor=2.0, max_delay=999_999)
        router = _router_with_optimizer(pool, opt)
        captured = _spy_cool_down(pool)

        with patch(_PATCH, new=AsyncMock(side_effect=_http_status_error(429, "100"))):
            await _attempt(router, cfg)
        with patch(_PATCH, new=AsyncMock(return_value=("ok", None, None))):
            await _attempt(router, cfg)
        assert opt.rl_fail_count(cfg.name) == 0

        with patch(_PATCH, new=AsyncMock(side_effect=_http_status_error(429, "50"))):
            await _attempt(router, cfg)

        assert captured == [100, 50]

    asyncio.run(run())


def test_429_without_retry_after_falls_back_to_default_before_scaling():
    async def run():
        cfg = _cfg()
        pool = await _pool(cfg)
        opt = Optimizer(backoff_factor=2.0, max_delay=999_999)
        router = _router_with_optimizer(pool, opt)
        captured = _spy_cool_down(pool)

        with patch(_PATCH, new=AsyncMock(side_effect=_http_status_error(429))):
            await _attempt(router, cfg)

        assert captured == [60]

    asyncio.run(run())


def test_wait_time_capped_at_max_delay():
    async def run():
        cfg = _cfg()
        pool = await _pool(cfg)
        opt = Optimizer(backoff_factor=2.0, max_delay=500.0)
        router = _router_with_optimizer(pool, opt)
        captured = _spy_cool_down(pool)

        with patch(_PATCH, new=AsyncMock(side_effect=_http_status_error(429, "10000"))):
            await _attempt(router, cfg)

        assert captured == [500.0]

    asyncio.run(run())


def _hosted(name: str) -> LLMConfig:
    return LLMConfig(name=name, base_url=f"https://{name}/v1", model="m", api_key_ref="K")


def _sse_ok() -> httpx.Response:
    body = b'data: {"choices": [{"delta": {"content": "ok"}}]}\n\ndata: [DONE]\n\n'
    return httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})


async def _text(router: Router, *, streamed: bool, **kwargs) -> str:
    messages = [{"role": "user", "content": "hi"}]
    if not streamed:
        return (await router.chat(make_ring(), messages, CallOptions(**kwargs))).text
    async with aclosing(
        router.stream(make_ring(), messages, CallReceipt(), CallOptions(**kwargs))
    ) as deltas:
        return "".join([delta async for delta in deltas])


@pytest.mark.parametrize("streamed", [False, True], ids=["atomic", "streamed"])
@pytest.mark.parametrize("optimize", [False, True], ids=["plain", "optimizer"])
@pytest.mark.parametrize(
    "retry_after",
    ["0", "-5", "Wed, 21 Oct 2015 07:28:00 GMT"],
    ids=["zero", "negative", "past"],
)
def test_an_immediate_retry_still_cools_the_model_and_a_healthy_one_answers(
    retry_after, optimize, streamed
):
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.host)
        # A bound on the tight loop this guards against, so a regression fails fast.
        if request.url.host == "a" and len(asked) < 20:
            return httpx.Response(429, headers={"Retry-After": retry_after})
        return _sse_ok() if streamed else _ok(1)

    async def run():
        pool = await _pool(_hosted("a"), _hosted("b"))
        router = _router_with_optimizer(pool, Optimizer()) if optimize else _router(pool)
        captured = _spy_cool_down(pool)
        router._http_client = _mock_client(handler)
        try:
            return await _text(router, streamed=streamed), captured, pool.state("a").phase
        finally:
            await router.aclose()

    assert asyncio.run(run()) == ("ok", [1.0], LifecyclePhase.COOLING)
    assert asked == ["a", "b"]


@pytest.mark.parametrize("streamed", [False, True], ids=["atomic", "streamed"])
@pytest.mark.parametrize("optimize", [False, True], ids=["plain", "optimizer"])
@pytest.mark.parametrize(
    "retry_after",
    ["1798761600000", "9" * 400, "-" + "9" * 400, "Wed, 21 Oct 2015 07:28:00 +99999999999999"],
    ids=["millisecond-timestamp", "beyond-a-float", "below-a-float", "unreadable-date"],
)
def test_an_absurd_retry_after_cools_the_model_and_returns_its_slot(
    retry_after, optimize, streamed
):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "a":
            return httpx.Response(429, headers={"Retry-After": retry_after})
        return _sse_ok() if streamed else _ok(1)

    async def run():
        pool = await _pool(_hosted("a"), _hosted("b"))
        store = _RecordingStore()
        opt = Optimizer() if optimize else None
        learner = Learner(opt, store, pool) if opt is not None else None
        router = Router(pool, store, optimizer=opt, learner=learner)
        router._http_client = _mock_client(handler)
        try:
            text = await _text(router, streamed=streamed)
        finally:
            await router.aclose()
        return text, store.calls, pool.state("a").phase, pool._slots["a"].in_flight

    text, rows, phase, in_flight = asyncio.run(run())
    assert text == "ok"
    assert [row.status for row in rows] == [CallStatus.RATE_LIMITED, CallStatus.OK]
    assert phase is LifecyclePhase.COOLING
    assert in_flight == 0


def _cooldown_after(streak: int, retry_after: str, optimizer: Optimizer) -> tuple[float, int]:
    """The delay one 429 gives a model already ``streak`` failures in, and its slots held."""

    async def run():
        pool = await _pool(_hosted("a"))
        optimizer._rl_fail_count["a"] = streak
        router = _router_with_optimizer(pool, optimizer)
        captured = _spy_cool_down(pool)
        router._http_client = _mock_client(
            lambda _r: httpx.Response(429, headers={"Retry-After": retry_after})
        )
        with pytest.raises(NoLLMAvailableError):
            await _text(router, streamed=False, wait=0)
        await router.aclose()
        return captured[0], pool._slots["a"].in_flight

    return asyncio.run(run())


@pytest.mark.parametrize("retry_after", ["0", "-5"], ids=["zero", "negative"])
def test_a_streak_of_immediate_retries_backs_off_from_the_floor(retry_after):
    delays = [_cooldown_after(streak, retry_after, Optimizer())[0] for streak in range(4)]
    assert delays == [1.0, 2.0, 4.0, 8.0]


def test_a_long_streak_under_an_unlimited_cap_returns_its_slot():
    delay, in_flight = _cooldown_after(1100, "60", Optimizer(max_delay=float("inf")))
    assert delay == 365 * 86400.0
    assert in_flight == 0


@pytest.mark.parametrize("streamed", [False, True], ids=["atomic", "streamed"])
def test_a_very_long_streak_gives_the_capped_delay(streamed):
    async def run():
        pool = await _pool(_hosted("a"))
        opt = Optimizer(max_delay=500.0)
        opt._rl_fail_count["a"] = 1100
        store = _RecordingStore()
        router = Router(pool, store, optimizer=opt, learner=Learner(opt, store, pool))
        captured = _spy_cool_down(pool)
        router._http_client = _mock_client(
            lambda _r: httpx.Response(429, headers={"Retry-After": "5"})
        )
        with pytest.raises(NoLLMAvailableError):
            await _text(router, streamed=streamed, wait=0)
        await router.aclose()
        return captured, store.calls, pool._slots["a"].in_flight

    captured, rows, in_flight = asyncio.run(run())
    assert captured == [500.0]
    assert [row.status for row in rows] == [CallStatus.RATE_LIMITED]
    assert in_flight == 0


def test_a_store_that_cannot_record_still_drives_the_learner():
    """A journal nobody can write must not also blind the pool: the dead-key drop and
    the cooldown streak are what keep the next call off a model this one condemned."""

    async def run():
        cfg = _cfg("a")
        pool = await _pool(cfg, _cfg("b"))
        opt = Optimizer()

        class _BrokenStore:
            async def record(self, call):
                raise OSError("journal is gone")

            async def record_quality(self, call_id, score, *, scope=None):
                pass

        store = _BrokenStore()
        learner = Learner(opt, store, pool)
        router = Router(pool, store, optimizer=opt, learner=learner)

        ring = make_ring()
        with patch(_PATCH, new=AsyncMock(side_effect=_http_status_error(401))):
            await _attempt(router, cfg, ring)

        assert await ring.resolve("K") is None  # the dead key still left the ring

    asyncio.run(run())


# --------------------------------------------------------------------------- #
# response_format: forwarded to whichever model answers, and nothing more
# --------------------------------------------------------------------------- #

_SCHEMA = {
    "type": "json_schema",
    "json_schema": {"name": "card", "schema": {"type": "object"}, "strict": True},
}


def _mock_client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=1.0)


def _model_cfg(name: str) -> LLMConfig:
    return LLMConfig(name=name, base_url="https://x/v1", model=f"{name}-model", api_key_ref="K")


def _bodies_of(handler_result, **kwargs) -> tuple[list[dict], object]:
    """Run one routed chat over a mock transport and return every body posted."""
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return handler_result(len(bodies))

    async def run():
        pool = await _pool(_model_cfg("a"), _model_cfg("b"))
        router = Router(pool, _NoStore())
        router._http_client = _mock_client(handler)
        try:
            return await router.chat(
                make_ring(), [{"role": "user", "content": "hi"}], CallOptions(**kwargs)
            )
        finally:
            await router.aclose()

    result = asyncio.run(run())
    return bodies, result


def _ok(_n: int) -> httpx.Response:
    return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})


def _fail_then_ok(n: int) -> httpx.Response:
    return httpx.Response(500, text="nope") if n == 1 else _ok(n)


def test_response_format_reaches_the_body_verbatim():
    bodies, result = _bodies_of(_ok, response_format=_SCHEMA)
    assert result.text == "ok"
    assert bodies[0]["response_format"] == _SCHEMA


def test_response_format_survives_a_failover_unchanged():
    """The second candidate must be asked the same question as the first."""
    bodies, result = _bodies_of(_fail_then_ok, response_format=_SCHEMA)
    assert result.text == "ok"
    assert len(bodies) == 2
    assert bodies[0]["model"] != bodies[1]["model"]
    assert bodies[0]["response_format"] == bodies[1]["response_format"] == _SCHEMA


def test_omitting_response_format_posts_the_body_it_posted_before():
    bodies, _result = _bodies_of(_ok)
    assert bodies[0] == {"model": "a-model", "messages": [{"role": "user", "content": "hi"}]}


def test_an_answer_that_ignores_the_schema_is_an_ordinary_successful_call():
    """The broker never reads the caller's schema, so a non-conforming answer is a
    success — no cooldown, no exclusion, and one OK row."""
    store = _RecordingStore()

    async def run():
        pool = await _pool(_model_cfg("a"), _model_cfg("b"))
        router = Router(pool, store)
        router._http_client = _mock_client(
            lambda _r: httpx.Response(
                200,
                json={"choices": [{"message": {"content": '```json\n{"other": 1}\n```'}}]},
            ),
        )
        try:
            result = await router.chat(
                make_ring(),
                [{"role": "user", "content": "hi"}],
                CallOptions(response_format=_SCHEMA),
            )
        finally:
            await router.aclose()
        return result, pool

    result, pool = asyncio.run(run())
    assert result.text.startswith("```json")
    (row,) = store.calls
    assert row.status.value == "ok"
    assert row.cooldown_until is None
    assert pool.state("a").phase is LifecyclePhase.AVAILABLE
