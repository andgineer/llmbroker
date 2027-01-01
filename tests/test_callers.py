"""One broker per process, a caller per request: two callers routing on their own
keys over one shared pool, each writing its own scope, and neither paying any I/O
to exist."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from llmbroker.broker.broker import AsyncBroker
from llmbroker.exceptions import NoLLMAvailableError
from llmbroker.models import LLMConfig
from llmbroker.sqlite import Registry as SqliteRegistry
from llmbroker.sqlite import Store as SqliteStore
from llmbroker.standalone.secrets import DictSecrets
from llmbroker.standalone.store import InMemoryStore

_PATCH = "llmbroker.broker.router.call_provider"


def _http_status_error(status: int) -> httpx.HTTPStatusError:
    resp = MagicMock()
    resp.status_code = status
    resp.headers = {}
    resp.text = f"HTTP {status}"
    return httpx.HTTPStatusError("err", request=MagicMock(), response=resp)


async def _keys_used(config, api_key, messages, tools, *, client=None, timeout=None, params=None):
    if api_key == "dead-key":
        raise _http_status_error(401)
    return api_key, None, None


def _cfg(name="p1", ref="KEY", parallel=None):
    return LLMConfig(
        name=name,
        base_url="https://x/v1",
        model="m",
        api_key_ref=ref,
        parallel=parallel,
    )


async def _broker(tmp_path, secrets, configs=(_cfg(),), store=None):
    db = str(tmp_path / "b.db")
    await SqliteRegistry(db).mirror(list(configs))
    return AsyncBroker(
        SqliteRegistry(db),
        secrets=DictSecrets(secrets),
        store=store if store is not None else InMemoryStore(),
        sync=None,
    )


# ── Two callers, two keys, one pool ──────────────────────────────────────────


async def test_each_caller_routes_on_its_own_key(tmp_path, monkeypatch):
    monkeypatch.setattr(_PATCH, _keys_used)
    broker = await _broker(
        tmp_path,
        {"KEY": "shared-key", "alice/KEY": "alice-key", "bob/KEY": "bob-key"},
    )
    async with broker:
        assert (await broker.for_scope("alice").ask("hi")).text == "alice-key"
        assert (await broker.for_scope("bob").ask("hi")).text == "bob-key"


async def test_a_caller_without_a_key_of_its_own_pays_with_the_shared_one(
    tmp_path,
    monkeypatch,
):
    monkeypatch.setattr(_PATCH, _keys_used)
    broker = await _broker(tmp_path, {"KEY": "shared-key", "alice/KEY": "alice-key"})
    async with broker:
        assert (await broker.for_scope("carol").ask("hi")).text == "shared-key"
        assert (await broker.llms.ask("hi")).text == "shared-key"


async def test_each_caller_writes_its_own_scope_on_its_rows(tmp_path, monkeypatch):
    monkeypatch.setattr(_PATCH, _keys_used)
    broker = await _broker(
        tmp_path, {"KEY": "shared-key"}, store=SqliteStore(str(tmp_path / "j.db"))
    )
    async with broker:
        await broker.for_scope("alice").ask("hi")
        await broker.for_scope("bob").ask("hi")
        await broker.llms.ask("hi")
        rows = await broker.calls(limit=10)
    assert {r.scope for r in rows} == {"alice", "bob", None}


async def test_a_delayed_rating_resolves_within_the_callers_scope(tmp_path, monkeypatch):
    """The scope comes from the caller object, not from the key: a caller resolves
    the call it rates among its own rows."""
    monkeypatch.setattr(_PATCH, _keys_used)
    broker = await _broker(
        tmp_path, {"KEY": "shared-key"}, store=SqliteStore(str(tmp_path / "j.db"))
    )
    async with broker:
        alice = await broker.for_scope("alice").ask("hi")
        await broker.for_scope("alice").record_quality(1.0, call_id=alice.call_id)
        rows = await broker.for_scope("alice").calls(limit=10)
    assert [(r.scope, r.score) for r in rows] == [("alice", 1.0)]


# ── A caller costs nothing to make ───────────────────────────────────────────


async def test_making_a_caller_performs_no_port_io(tmp_path, monkeypatch):
    """A caller is built per request, so anything it reads at construction is read
    on every request. Counted over the ports, not asserted on one call."""
    monkeypatch.setattr(_PATCH, _keys_used)
    reads: list[str] = []

    class _CountingSecrets:
        def __init__(self, mapping):
            self._mapping = mapping

        async def resolve(self, ref):
            reads.append(ref)
            return self._mapping[ref]

    db = str(tmp_path / "b.db")
    await SqliteRegistry(db).mirror([_cfg()])
    broker = AsyncBroker(
        SqliteRegistry(db),
        secrets=_CountingSecrets({"KEY": "shared-key"}),
        store=InMemoryStore(),
        sync=None,
    )
    async with broker:
        reads.clear()
        callers = [broker.for_scope(f"user-{i}") for i in range(50)]
        assert reads == []
        assert len({id(c) for c in callers}) == 50


async def test_the_same_scope_keeps_the_same_keys(tmp_path, monkeypatch):
    """A caller object is free to build per request; what must not be rebuilt per
    request is the ring behind it, or every request would re-read the key."""
    monkeypatch.setattr(_PATCH, _keys_used)
    reads: list[str] = []

    class _CountingSecrets:
        def __init__(self, mapping):
            self._mapping = mapping

        async def resolve(self, ref):
            reads.append(ref)
            return self._mapping[ref]

    db = str(tmp_path / "b.db")
    await SqliteRegistry(db).mirror([_cfg()])
    broker = AsyncBroker(
        SqliteRegistry(db),
        secrets=_CountingSecrets({"KEY": "shared-key", "alice/KEY": "alice-key"}),
        store=InMemoryStore(),
        sync=None,
    )
    async with broker:
        await broker.for_scope("alice").ask("hi")
        reads.clear()
        for _ in range(5):
            assert (await broker.for_scope("alice").ask("hi")).text == "alice-key"
        assert reads == []


async def test_an_empty_scope_is_refused(tmp_path):
    broker = await _broker(tmp_path, {"KEY": "k"})
    async with broker:
        with pytest.raises(ValueError, match="must not be empty"):
            broker.for_scope("")


# ── One pool, one client, one cap ────────────────────────────────────────────


async def test_parallel_one_holds_across_two_callers(tmp_path):
    """The slot counter is what holds a provider to its cap, so it must be the pool's
    and not the caller's — one counter per user is not a cap."""
    started = asyncio.Event()
    release = asyncio.Event()

    async def _blocking(
        config, api_key, messages, tools, *, client=None, timeout=None, params=None
    ):
        started.set()
        await release.wait()
        return "ok", None, None

    broker = await _broker(tmp_path, {"KEY": "k"}, configs=[_cfg(parallel=1)])
    async with broker:
        with patch(_PATCH, new=_blocking):
            first = asyncio.ensure_future(broker.for_scope("alice").ask("hi"))
            await asyncio.wait_for(started.wait(), timeout=2.0)
            with pytest.raises(NoLLMAvailableError):
                await broker.for_scope("bob").ask("hi", wait=0)
            release.set()
            assert (await first).text == "ok"


async def test_many_callers_share_one_http_client(tmp_path, monkeypatch):
    monkeypatch.setattr(_PATCH, _keys_used)
    broker = await _broker(tmp_path, {"KEY": "k"})
    async with broker:
        clients = set()
        for scope in ("alice", "bob", "carol"):
            await broker.for_scope(scope).ask("hi")
            clients.add(id(broker._router.http))
        assert len(clients) == 1


# ── A dead key belongs to the caller that spent it ───────────────────────────


async def test_a_dead_key_drops_one_callers_resolution_only(tmp_path, monkeypatch):
    monkeypatch.setattr(_PATCH, _keys_used)
    broker = await _broker(
        tmp_path,
        {"KEY": "shared-key", "alice/KEY": "dead-key"},
    )
    async with broker:
        with pytest.raises(NoLLMAvailableError):
            await broker.for_scope("alice").ask("hi", wait=0)

        assert (await broker.for_scope("bob").ask("hi")).text == "shared-key"
        assert (await broker.llms.ask("hi")).text == "shared-key"


async def test_a_dead_shared_key_withdraws_the_model_from_every_shared_caller(
    tmp_path,
    monkeypatch,
):
    """The shared value is one credential: a caller that met a 401 on it says nothing
    about a caller holding a key of its own, and everything about its neighbours."""
    monkeypatch.setattr(_PATCH, _keys_used)
    broker = await _broker(tmp_path, {"KEY": "dead-key", "bob/KEY": "bob-key"})
    async with broker:
        with pytest.raises(NoLLMAvailableError):
            await broker.for_scope("alice").ask("hi", wait=0)

        with pytest.raises(NoLLMAvailableError):
            await broker.llms.ask("hi", wait=0)
        assert (await broker.for_scope("bob").ask("hi")).text == "bob-key"


class _Gated:
    """Parks every provider call until it is let go, then answers 401 to a dead key."""

    def __init__(self, *dead):
        self._dead = dead
        self.parked: asyncio.Queue[tuple[str, asyncio.Event]] = asyncio.Queue()

    async def __call__(
        self, config, api_key, messages, tools, *, client=None, timeout=None, params=None
    ):
        gate = asyncio.Event()
        self.parked.put_nowait((api_key, gate))
        await gate.wait()
        if api_key in self._dead:
            raise _http_status_error(401)
        return api_key, None, None

    async def start(self, caller, key):
        """One call in flight on ``key``, and the gate that lets it finish."""
        call = asyncio.create_task(caller.ask("hi", wait=0))
        used, gate = await asyncio.wait_for(self.parked.get(), timeout=2.0)
        assert used == key
        return call, gate


async def _rejected(call, gate):
    gate.set()
    with pytest.raises(NoLLMAvailableError):
        await asyncio.wait_for(call, timeout=2.0)


async def test_two_overlapping_rejections_of_a_private_key_leave_the_shared_one(
    tmp_path, monkeypatch
):
    gated = _Gated("dead-key")
    monkeypatch.setattr(_PATCH, gated)
    broker = await _broker(tmp_path, {"KEY": "shared-key", "alice/KEY": "dead-key"})
    async with broker:
        alice = broker.for_scope("alice")
        first = await gated.start(alice, "dead-key")
        second = await gated.start(alice, "dead-key")
        await _rejected(*first)
        # The shared ring holds its value by now, as it does in a serving process.
        shared, gate = await gated.start(broker.llms, "shared-key")
        gate.set()
        assert (await shared).text == "shared-key"
        await _rejected(*second)

        monkeypatch.setattr(_PATCH, _keys_used)
        assert (await broker.llms.ask("hi", wait=0)).text == "shared-key"
        assert (await broker.for_scope("bob").ask("hi", wait=0)).text == "shared-key"
        with pytest.raises(NoLLMAvailableError):
            await alice.ask("hi", wait=0)


async def test_a_late_rejection_of_a_private_key_after_a_rebuild_leaves_the_shared_one(
    tmp_path, monkeypatch
):
    gated = _Gated("dead-key")
    monkeypatch.setattr(_PATCH, gated)
    broker = await _broker(tmp_path, {"KEY": "shared-key", "alice/KEY": "dead-key"})
    async with broker:
        late = await gated.start(broker.for_scope("alice"), "dead-key")
        await broker.rebuild()
        shared, gate = await gated.start(broker.llms, "shared-key")
        await _rejected(*late)
        gate.set()
        assert (await shared).text == "shared-key"

        monkeypatch.setattr(_PATCH, _keys_used)
        assert (await broker.llms.ask("hi", wait=0)).text == "shared-key"


async def test_a_late_rejection_of_a_replaced_key_leaves_the_replacement(tmp_path, monkeypatch):
    gated = _Gated("dead-key")
    monkeypatch.setattr(_PATCH, gated)
    broker = await _broker(tmp_path, {"KEY": "shared-key", "alice/KEY": "dead-key"})
    async with broker:
        alice = broker.for_scope("alice")
        late = await gated.start(alice, "dead-key")
        broker._secrets._mapping["alice/KEY"] = "fresh-key"
        await broker.rebuild()
        fresh, fresh_gate = await gated.start(alice, "fresh-key")
        fresh_gate.set()
        assert (await fresh).text == "fresh-key"

        monkeypatch.setattr(_PATCH, _keys_used)
        await _rejected(*late)
        assert (await alice.ask("hi", wait=0)).text == "fresh-key"


async def test_overlapping_rejections_of_the_shared_key_withdraw_it_for_everyone_paying_with_it(
    tmp_path, monkeypatch
):
    gated = _Gated("dead-key")
    monkeypatch.setattr(_PATCH, gated)
    broker = await _broker(tmp_path, {"KEY": "dead-key", "bob/KEY": "bob-key"})
    async with broker:
        alice = await gated.start(broker.for_scope("alice"), "dead-key")
        carol = await gated.start(broker.for_scope("carol"), "dead-key")
        await _rejected(*alice)
        await _rejected(*carol)

        monkeypatch.setattr(_PATCH, _keys_used)
        for caller in (broker.llms, broker.for_scope("alice"), broker.for_scope("dave")):
            with pytest.raises(NoLLMAvailableError) as exc_info:
                await caller.ask("hi", wait=0)
            assert exc_info.value.reason == "no_keys"
        assert (await broker.for_scope("bob").ask("hi")).text == "bob-key"


# ── The broker's own verbs are the unscoped caller ───────────────────────────


async def test_the_broker_verbs_are_the_unscoped_caller(tmp_path, monkeypatch):
    monkeypatch.setattr(_PATCH, AsyncMock(return_value=("ok", None, None)))
    broker = await _broker(tmp_path, {"KEY": "k"})
    async with broker:
        assert broker.llms.scope is None
        assert (await broker.ask("hi")).text == "ok"
        assert await broker.count() == await broker.llms.count()
        assert (await broker.get("p1")).config == (await broker.llms.get("p1")).config


class _CostlySecrets:
    """A store where every lookup is a network round trip — Vault, AWS, a DB."""

    def __init__(self, mapping):
        self._mapping = dict(mapping)
        self.reads: list[str] = []

    async def resolve(self, ref):
        self.reads.append(ref)
        if ref not in self._mapping:
            raise KeyError(ref)
        return self._mapping[ref]

    async def refs(self, prefix=""):
        return frozenset(r for r in self._mapping if r.startswith(prefix))


async def test_first_time_callers_cost_the_secrets_store_nothing(tmp_path, monkeypatch):
    """A per-user deployment meets new scopes constantly. None of them may cost a
    round trip for a ref the last listing already said nobody holds."""
    monkeypatch.setattr(_PATCH, _keys_used)
    secrets = _CostlySecrets({"KEY": "shared-key"})
    db = str(tmp_path / "b.db")
    await SqliteRegistry(db).mirror([_cfg(), _cfg(name="p2", ref="KEY2")])
    broker = AsyncBroker(SqliteRegistry(db), secrets=secrets, store=InMemoryStore(), sync=None)
    async with broker:
        await broker.ensure_pool()
        secrets.reads.clear()

        for i in range(200):
            await broker.for_scope(f"user-{i}").ask("hi")

        assert secrets.reads == []


async def test_a_caller_reads_back_its_own_history(tmp_path, monkeypatch):
    """A host giving each user a key of their own must be able to show that user its
    own calls; the broker's own read stays the whole installation's view."""
    monkeypatch.setattr(_PATCH, _keys_used)
    broker = await _broker(
        tmp_path, {"KEY": "shared-key"}, store=SqliteStore(str(tmp_path / "j.db"))
    )
    async with broker:
        await broker.for_scope("alice").ask("hi")
        await broker.for_scope("bob").ask("hi")
        await broker.llms.ask("hi")

        assert [r.scope for r in await broker.for_scope("alice").calls(limit=10)] == ["alice"]
        assert len(await broker.calls(limit=10)) == 3

        alice_total = sum(s.total for s in (await broker.for_scope("alice").stats()).values())
        assert (alice_total, sum(s.total for s in (await broker.stats()).values())) == (1, 3)


async def test_a_callers_journal_read_never_provisions_the_pool(tmp_path):
    """Invariant 6 holds for a caller's read exactly as for the broker's."""
    broker = await _broker(
        tmp_path, {"KEY": "k"}, configs=(), store=SqliteStore(str(tmp_path / "j.db"))
    )
    assert await broker.for_scope("alice").calls(limit=10) == []
    assert broker._provisioned is False
    await broker.aclose()
