"""The pool is rebuilt on four triggers and at no other time: at start, on the
refresh clock, on an explicit ``sync()``, and on pool exhaustion — that last one
debounced, so a pool that stays exhausted under traffic does not storm the ports."""

import asyncio
import logging
import time
from dataclasses import replace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from support import CLOCK_SLACK

from llmbroker import chat
from llmbroker.broker import presets
from llmbroker.broker.broker import AsyncBroker
from llmbroker.exceptions import NoLLMAvailableError
from llmbroker.models import LLMConfig
from llmbroker.sqlite import Registry as SqliteRegistry
from llmbroker.standalone.secrets import DictSecrets, Secrets
from llmbroker.standalone.store import InMemoryStore

_PATCH = "llmbroker.broker.router.call_provider"
_PRESET = '[[llms]]\nname="p1"\nbase_url="https://x/v1"\nmodel="m"\napi_key_ref="K"\n'


@pytest.fixture(autouse=True)
def preset(monkeypatch):
    monkeypatch.setattr(presets, "fetch_preset_text", lambda _name: _PRESET)


def _http_status_error(status: int) -> httpx.HTTPStatusError:
    resp = MagicMock()
    resp.status_code = status
    resp.headers = {}
    resp.text = f"HTTP {status}"
    return httpx.HTTPStatusError("err", request=MagicMock(), response=resp)


class _CountingRegistry:
    """A registry that says how many times the pool has gone back to it."""

    def __init__(self, configs):
        self._configs = list(configs)
        self.loads = 0

    async def load(self):
        self.loads += 1
        return list(self._configs)


class _ListingSecrets:
    """An enumerable backend whose listing is a round trip — AWS, Vault, a DB."""

    def __init__(self, mapping):
        self._mapping = dict(mapping)
        self.listings = 0

    async def resolve(self, ref):
        await asyncio.sleep(0)
        if ref not in self._mapping:
            raise KeyError(ref)
        return self._mapping[ref]

    async def refs(self, prefix=""):
        self.listings += 1
        await asyncio.sleep(0)
        return frozenset(r for r in self._mapping if r.startswith(prefix))


def _cfg(name="p1", ref="K"):
    return LLMConfig(name=name, base_url="https://x/v1", model="m", api_key_ref=ref)


def _broker(registry, **kwargs):
    kwargs.setdefault("secrets", DictSecrets({"K": "key"}))
    kwargs.setdefault("store", InMemoryStore())
    kwargs.setdefault("sync", None)
    return AsyncBroker(registry, **kwargs)


# ── Nothing else rebuilds ────────────────────────────────────────────────────


async def test_an_idle_broker_reads_nothing_across_more_than_a_clock_period(monkeypatch):
    """Automatic fetching is off, so the refresh clock cannot answer for this one:
    what is being asserted is that idling alone rebuilds nothing."""
    registry = _CountingRegistry([_cfg()])
    async with _broker(registry, sync_interval=None) as broker:
        assert await broker.count() == 1
        at_start = registry.loads
        for _ in range(50):
            await asyncio.sleep(0)
        assert registry.loads == at_start


async def test_successful_calls_produce_no_rebuild_at_all(monkeypatch):
    monkeypatch.setattr(_PATCH, AsyncMock(return_value=("ok", None, None)))
    registry = _CountingRegistry([_cfg()])
    async with _broker(registry, sync_interval=None) as broker:
        await broker.ensure_pool()
        at_start = registry.loads
        for _ in range(20):
            assert (await broker.ask("hi")).text == "ok"
        assert registry.loads == at_start


# ── Trigger 1: provisioning ──────────────────────────────────────────────────


async def test_provisioning_rebuilds_once(monkeypatch):
    registry = _CountingRegistry([_cfg()])
    async with _broker(registry, sync_interval=None) as broker:
        await broker.ensure_pool()
        after_first = registry.loads
        await broker.ensure_pool()
        assert registry.loads == after_first
    assert after_first >= 1


# ── Trigger 2: pool exhaustion, debounced ────────────────────────────────────


# A pool the caller is not fully keyed for: p1 it can pay, p2 it cannot. Exhausting
# it is the case a key appearing could actually fix.
def _partly_keyed():
    return [_cfg("p1", "K"), _cfg("p2", "K2")]


async def test_exhaustion_triggers_a_rebuild_and_the_debounce_stops_the_second(monkeypatch):
    monkeypatch.setattr(_PATCH, AsyncMock(side_effect=_http_status_error(429)))
    registry = _CountingRegistry(_partly_keyed())
    async with _broker(registry, sync_interval=None) as broker:
        await broker.ensure_pool()
        at_start = registry.loads

        with pytest.raises(NoLLMAvailableError):
            await broker.ask("hi", wait=0)
        after_first = registry.loads
        assert after_first > at_start

        with pytest.raises(NoLLMAvailableError):
            await broker.ask("hi", wait=0)
        assert registry.loads == after_first


async def test_a_caller_holding_every_key_does_not_rebuild(monkeypatch):
    """The whole pool is cooling and this caller already pays for all of it: no key
    that could appear would change the answer, so the ports are left alone."""
    monkeypatch.setattr(_PATCH, AsyncMock(side_effect=_http_status_error(429)))
    registry = _CountingRegistry([_cfg()])
    async with _broker(registry, sync_interval=None) as broker:
        await broker.ensure_pool()
        at_start = registry.loads

        for _ in range(5):
            with pytest.raises(NoLLMAvailableError):
                await broker.ask("hi", wait=0)

        assert registry.loads == at_start


async def test_a_pool_that_emptied_out_still_rebuilds(monkeypatch):
    """No entry names a ref, so "every key" is vacuously held — but there the registry
    itself is what needs re-reading, and skipping would strand the process."""
    registry = _CountingRegistry([_cfg()])
    async with _broker(registry, sync_interval=None) as broker:
        await broker.ensure_pool()
        registry._configs = []  # a peer dropped the last entry
        await broker.rebuild()
        at_start = registry.loads

        with pytest.raises(NoLLMAvailableError):
            await broker.ask("hi", wait=0)
        assert registry.loads > at_start


async def test_the_debounce_lets_the_next_period_through(monkeypatch):
    monkeypatch.setattr(_PATCH, AsyncMock(side_effect=_http_status_error(429)))
    registry = _CountingRegistry(_partly_keyed())
    async with _broker(registry, sync_interval=None) as broker:
        await broker.ensure_pool()
        with pytest.raises(NoLLMAvailableError):
            await broker.ask("hi", wait=0)
        after_first = registry.loads

        broker._next_exhaustion_rebuild = float("-inf")  # the period has elapsed
        with pytest.raises(NoLLMAvailableError):
            await broker.ask("hi", wait=0)
        assert registry.loads > after_first


async def test_a_rebuild_that_raises_never_reaches_the_caller(tmp_path, monkeypatch, caplog):
    """The reactive trigger runs off a call that has already failed; an unreadable
    port must leave the pool as it is and say so, not replace one error with another."""
    monkeypatch.setattr(_PATCH, AsyncMock(side_effect=_http_status_error(429)))

    class _BrokenRegistry(_CountingRegistry):
        async def load(self):
            await super().load()
            if self.loads > 1:
                raise OSError("registry is gone")
            return _partly_keyed()

    async with _broker(_BrokenRegistry(_partly_keyed()), sync_interval=None) as broker:
        await broker.ensure_pool()
        with caplog.at_level(logging.ERROR, logger="llmbroker.broker"):
            with pytest.raises(NoLLMAvailableError):
                await broker.ask("hi", wait=0)
        assert await broker.count() == 2
    assert any("pool rebuild on pool exhaustion failed" in r.message for r in caplog.records)


# ── What a rebuild costs, and what it must survive ───────────────────────────


async def test_one_enumeration_of_the_secrets_store_per_rebuild():
    """However many callers a process has seen, a rebuild asks the store which refs
    it holds exactly once — a listing per caller is a metered API call per caller."""
    secrets = _ListingSecrets({"K": "key"})
    async with _broker(_CountingRegistry([_cfg()]), secrets=secrets, sync_interval=None) as broker:
        for i in range(20):
            broker.for_scope(f"user-{i}")
        secrets.listings = 0

        await broker.rebuild()

        assert secrets.listings == 1


async def test_a_caller_arriving_mid_rebuild_does_not_break_it():
    """A caller is built per request, so a request landing inside a rebuild is the
    normal case rather than the rare one."""
    secrets = _ListingSecrets({"K": "key", "alice/K": "a"})
    async with _broker(_CountingRegistry([_cfg()]), secrets=secrets, sync_interval=None) as broker:
        broker.for_scope("alice")
        broker.for_scope("bob")

        async def arrive():
            await asyncio.sleep(0)
            broker.for_scope("carol")

        await asyncio.gather(broker.rebuild(), arrive())
        assert (await broker.for_scope("carol").count()) == 1


async def test_the_refresh_catches_what_its_own_rebuild_raises(monkeypatch, caplog):
    """The refresh runs as a detached task and therefore catches everything: an
    escaping exception is lost rather than naming the port that failed."""

    class _BrokenRegistry(_CountingRegistry):
        async def load(self):
            await super().load()
            if self.loads > 2:
                raise OSError("registry is gone")
            return [_cfg()]

    async with _broker(
        _BrokenRegistry([_cfg()]),
        sync="freetier",
        sync_interval=0.00101,  # nothing was ever checked here, so the clock is due
    ) as broker:
        with caplog.at_level(logging.ERROR, logger="llmbroker.broker"):
            await broker.ensure_pool()  # arms and fires the refresh task
            task = broker._refresher._task
            assert task is not None
            await task

        assert task.exception() is None
        assert any("pool rebuild on the refresh check failed" in r.message for r in caplog.records)
        assert await broker.count() == 1


# ── Trigger 3: an explicit sync ──────────────────────────────────────────────


async def test_an_explicit_sync_always_rebuilds(tmp_path, monkeypatch):
    """Applied or not: a sync bootstraps keys from the environment on every run, and
    a key that has just appeared is the reason a host calls one."""
    monkeypatch.setattr(_PATCH, AsyncMock(return_value=("ok", None, None)))
    db = str(tmp_path / "b.db")
    await SqliteRegistry(db).mirror([replace(_cfg(), from_preset=True)])
    async with _broker(SqliteRegistry(db), sync_interval=None) as broker:
        await broker.ensure_pool()
        rebuilds = 0
        real = broker.rebuild

        async def counting():
            nonlocal rebuilds
            rebuilds += 1
            await real()

        with patch.object(broker, "rebuild", new=counting):
            broker._refresher._rebuild = counting
            await broker.sync("freetier")
            await broker.sync("freetier")  # a no-op sync rebuilds too
        assert rebuilds == 2


async def test_a_sync_report_sees_a_key_set_since_the_last_rebuild(tmp_path, monkeypatch):
    """One key arrives with a provider the list has just gained, the other for a model
    already waiting for it; the rebuild after the sync pays with both."""
    entry = '[[llms]]\nname="{0}"\nbase_url="https://x/v1"\nmodel="m"\napi_key_ref="{0}"\n'
    served = [entry.format("X_OLD")]
    monkeypatch.setattr(presets, "fetch_preset_text", lambda _name: served[0])
    env = tmp_path / ".env"
    env.write_text("X_OLD=\n")
    async with AsyncBroker(
        home=tmp_path, secrets=Secrets(env), store=InMemoryStore(), sync_interval=None
    ) as broker:
        report = await broker.sync("freetier")
        assert [k.api_key_ref for k in report.pending_keys] == ["X_OLD"]
        await broker.ensure_pool()

        env.write_text("X_OLD=old\nX_NEW=new\n")
        served[0] += entry.format("X_NEW")
        report = await broker.sync("freetier")
        assert report.pending_keys == ()
        assert (await broker.snapshot()).missing_keys == ()


async def test_a_key_saved_after_a_sync_reaches_direct_with_no_pool_live(tmp_path):
    """No rebuild follows a sync here, so nothing the report read may outlive it."""
    env = tmp_path / ".env"
    env.write_text("K=key\n")
    async with AsyncBroker(
        home=tmp_path,
        secrets=Secrets(env),
        store=InMemoryStore(),
        sync_interval=None,
        direct=[_cfg("paid", "X_PAID")],
    ) as broker:
        await broker.sync("freetier")
        env.write_text("K=key\nX_PAID=paid-key\n")
        _, key = await broker.llms.resolve_direct(name="paid")
        assert key == "paid-key"


async def test_a_sync_on_a_live_pool_lists_the_store_once(tmp_path):
    secrets = _ListingSecrets({"K": "key"})
    async with AsyncBroker(
        home=tmp_path, secrets=secrets, store=InMemoryStore(), sync_interval=None
    ) as broker:
        await broker.sync("freetier")
        await broker.ensure_pool()
        before = secrets.listings
        await broker.sync("freetier")
        assert secrets.listings == before + 1


async def test_a_key_rejected_during_a_sync_does_not_lose_the_new_model_list(tmp_path, monkeypatch):
    """The report's key read precedes the merge, so a failure there would drop the update."""
    entry = '[[llms]]\nname="{0}"\nbase_url="https://x/v1"\nmodel="m"\napi_key_ref="{0}"\n'
    served = [entry.format("A") + entry.format("B")]
    monkeypatch.setattr(presets, "fetch_preset_text", lambda _name: served[0])

    class _RejectsMidRead(DictSecrets):
        ring = None

        async def resolve(self, ref):
            if ref == "A" and self.ring is not None:
                ring, self.ring = self.ring, None
                assert await ring.resolve("B") == "b"
                ring.forget("B", "b")
            return await super().resolve(ref)

    secrets = _RejectsMidRead({"A": "a", "B": "b", "NEW": "new"})
    async with AsyncBroker(
        home=tmp_path, secrets=secrets, store=InMemoryStore(), sync_interval=None
    ) as broker:
        await broker.sync("freetier")
        await broker.ensure_pool()
        ring = broker._shared_ring
        await ring.payable(["A", "B"])
        ring.forget("A", "a")

        served[0] += entry.format("NEW")
        secrets.ring = ring
        await broker.sync("freetier")

        assert [c.name for c in await broker._registry.load()] == ["A", "B", "NEW"]
        assert (await broker.snapshot())["NEW"].has_key
        assert await ring.resolve("B") is None


async def test_a_broker_over_the_environment_lists_once_per_rebuild(tmp_path, monkeypatch):
    """The default resolver takes the same path as any enumerable store: one listing per
    rebuild, a read only for a name it holds, and the keys it always resolved."""

    class _Counting(Secrets):
        listings = 0

        def __init__(self, env_file):
            super().__init__(env_file)
            self.reads: list[str] = []

        async def refs(self, prefix=""):
            self.listings += 1
            return await super().refs(prefix)

        async def resolve(self, ref):
            self.reads.append(ref)
            return await super().resolve(ref)

    monkeypatch.setenv("X_ENV", "from-env")
    env = tmp_path / ".env"
    env.write_text("X_FILE=from-file\nX_LATER=\n")
    secrets = _Counting(env)
    refs = ("X_ENV", "X_FILE", "X_LATER")
    registry = _CountingRegistry([_cfg(ref.lower(), ref) for ref in refs])
    async with _broker(registry, secrets=secrets, sync_interval=None) as broker:
        await broker.ensure_pool()
        assert secrets.listings == 1
        assert sorted(secrets.reads) == ["X_ENV", "X_FILE"]
        assert {r: await broker._shared_ring.resolve(r) for r in refs} == {
            "X_ENV": "from-env",
            "X_FILE": "from-file",
            "X_LATER": None,
        }

        env.write_text("X_FILE=from-file\nX_LATER=filled-in-later\n")
        await broker.rebuild()
        assert secrets.listings == 2
        assert await broker._shared_ring.resolve("X_LATER") == "filled-in-later"


async def test_a_key_stored_while_the_pool_is_exhausted_answers_the_same_call(monkeypatch):
    """What the reactive trigger exists for, end to end: no key at start, one stored
    by an admin, and the very next call that needs it answers from it — the re-read
    happens inside that request, so the caller never sees the failure."""
    monkeypatch.setattr(_PATCH, AsyncMock(return_value=("ok", None, None)))
    secrets = DictSecrets({})
    async with _broker(_CountingRegistry([_cfg()]), secrets=secrets, sync_interval=None) as broker:
        with pytest.raises(NoLLMAvailableError):
            await broker.ask("hi", wait=0)

        secrets._mapping["K"] = "stored-now"
        broker._next_exhaustion_rebuild = float("-inf")

        assert (await broker.ask("hi", wait=0)).text == "ok"


async def test_a_key_stored_while_the_pool_cools_past_the_budget_answers_at_once(monkeypatch):
    """The re-read runs at the start of the budget, while there is time left to answer."""
    provider = AsyncMock(return_value=("ok", None, None))
    monkeypatch.setattr(_PATCH, provider)
    secrets = DictSecrets({"K": "key"})
    registry = _CountingRegistry(_partly_keyed())
    async with _broker(registry, secrets=secrets, sync_interval=None) as broker:
        await broker.ensure_pool()
        await broker._pool.cool_down(broker._pool.config("p1"), 30)
        secrets._mapping["K2"] = "landed"

        started = time.monotonic()
        reply = await broker.ask("hi", wait=2.0)
        elapsed = time.monotonic() - started

    assert reply.llm_name == "p2"
    assert elapsed < 1.0
    assert provider.await_count == 1


# ── The second pass ends at the caller's own deadline ────────────────────────


class _SlowRereadSecrets(_ListingSecrets):
    """A listing that outlasts one tick of a coarse clock, so a budget the first pass
    spent reads as spent however early its timer fired."""

    async def refs(self, prefix=""):
        await asyncio.sleep(2 * CLOCK_SLACK + 0.01)
        return await super().refs(prefix)


def _provider(captured, secrets, *, first, second):
    """``p1`` runs ``first`` while K2 lands in the store; ``p2`` runs ``second``."""

    async def fake(config, api_key, messages, tools, *, client=None, timeout=None, params=None):
        captured.append((config.name, timeout))
        if config.name == "p1":
            secrets._mapping["K2"] = "landed"
            return await first()
        return await second()

    return fake


async def _hang():
    await asyncio.sleep(30)


async def _answer():
    return "ok", None, None


async def _reject_the_key_after_a_while():
    await asyncio.sleep(0.2)
    raise _http_status_error(401)


async def test_a_second_pass_gets_only_what_the_first_left_of_the_budget(monkeypatch):
    """The first model spends part of the budget before its key is rejected, and the one
    whose key has just landed hangs: the caller is held for one budget, not a ceiling."""
    monkeypatch.setattr(chat, "HTTP_TIMEOUT", 5.0)
    secrets = DictSecrets({"K": "key"})
    captured: list = []
    monkeypatch.setattr(
        _PATCH,
        _provider(captured, secrets, first=_reject_the_key_after_a_while, second=_hang),
    )
    registry = _CountingRegistry(_partly_keyed())
    async with _broker(registry, secrets=secrets, sync_interval=None) as broker:
        await broker.ensure_pool()
        started = time.monotonic()
        with pytest.raises(NoLLMAvailableError) as exc_info:
            await broker.ask("hi", wait=1.0)
        elapsed = time.monotonic() - started

    assert exc_info.value.reason == "timeout"
    assert [name for name, _ in captured] == ["p1", "p2"]
    assert captured[1][1] <= 1.0 - 0.2 + CLOCK_SLACK
    assert 1.0 - CLOCK_SLACK <= elapsed < 3.0


async def test_a_budget_the_first_pass_spent_opens_no_second_attempt(monkeypatch):
    """The re-read still runs, for the next call's sake; this one keeps its own error."""
    monkeypatch.setattr(chat, "HTTP_TIMEOUT", 5.0)
    secrets = _SlowRereadSecrets({"K": "key"})
    captured: list = []
    monkeypatch.setattr(_PATCH, _provider(captured, secrets, first=_hang, second=_answer))
    registry = _CountingRegistry(_partly_keyed())
    async with _broker(registry, secrets=secrets, sync_interval=None) as broker:
        await broker.ensure_pool()
        at_start = registry.loads
        with pytest.raises(NoLLMAvailableError) as exc_info:
            await broker.ask("hi", wait=0.3)

        assert registry.loads == at_start + 1
        assert [name for name, _ in captured] == ["p1"]
        assert exc_info.value.reason == "timeout"
        assert "while an LLM was answering" in str(exc_info.value)
        assert (await broker.ask("hi", wait=5.0)).llm_name == "p2"


async def test_a_negative_wait_opens_no_second_attempt(monkeypatch):
    """A budget spent before the call is spent for the pass after a re-read too."""
    provider = AsyncMock(return_value=("ok", None, None))
    monkeypatch.setattr(_PATCH, provider)
    registry = _CountingRegistry(_partly_keyed())
    async with _broker(registry, sync_interval=None) as broker:
        await broker.ensure_pool()
        at_start = registry.loads
        with pytest.raises(NoLLMAvailableError):
            await broker.ask("hi", wait=-1.0)
        assert registry.loads == at_start + 1
        assert provider.await_count == 0


@pytest.mark.parametrize(("wait", "bounded"), [(10.0, True), (0, False), (None, False)])
async def test_a_key_landing_on_an_exhausted_pool_answers_whatever_the_wait(
    monkeypatch,
    wait,
    bounded,
):
    """A pool exhausted at once leaves the budget whole. Only a positive ``wait`` bounds
    the second pass: the others asked for the global ceiling."""
    provider = AsyncMock(return_value=("ok", None, None))
    monkeypatch.setattr(_PATCH, provider)
    secrets = DictSecrets({})
    async with _broker(_CountingRegistry([_cfg()]), secrets=secrets, sync_interval=None) as broker:
        await broker.ensure_pool()
        secrets._mapping["K"] = "stored-now"

        assert (await broker.ask("hi", wait=wait)).text == "ok"

    timeout = provider.await_args.kwargs["timeout"]
    if bounded:
        assert 5.0 < timeout <= 10.0 + CLOCK_SLACK
    else:
        assert timeout == chat.HTTP_TIMEOUT
