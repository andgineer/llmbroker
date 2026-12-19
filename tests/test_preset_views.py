"""Routing presets restrict eligibility while sharing one live installation."""

import asyncio
import json
import tomllib
from dataclasses import replace
from pathlib import Path

import httpx
import pytest

from llmbroker import (
    AsyncBroker,
    Broker,
    DictSecrets,
    FileStore,
    InMemoryStore,
    LLMConfig,
    NoLLMAvailableError,
    curated_pool,
)
from llmbroker.broker import presets
from llmbroker.broker.curated import models_from
from llmbroker.broker.model_list_file import render_model_list
from llmbroker.cli import main
from llmbroker.models import ModelList
from llmbroker.standalone.registry import parse_model_list

SHARED = LLMConfig(
    "both", "https://shared/v1", "both", "A", parallel=1, weight=0.9, presets=("fast", "balanced")
)
OLD = LLMConfig("old", "https://old/v1", "old", "B", weight=0.1)
FAST = LLMConfig("fast", "https://fast/v1", "fast", "C", weight=0.2, presets=("fast",))
SMART = LLMConfig("smart", "https://smart/v1", "smart", "A", weight=1, presets=("quality",))
KEYS = DictSecrets({"A": "one", "B": "two", "C": "three", "user/A": "private"})


class Registry:
    def __init__(self, *configs):
        self.configs = list(configs)

    async def load(self):
        return self.configs


@pytest.fixture
def registry():
    return Registry(SHARED, OLD, FAST, SMART)


@pytest.fixture
def calls(monkeypatch):
    seen = []

    async def send(config, key, *args, **kwargs):
        seen.append((config.name, key))
        return config.name, None, None

    monkeypatch.setattr("llmbroker.broker.router.call_provider", send)
    return seen


def test_balanced_is_the_default_and_every_view_can_fail_over(bundled_presets):
    folder = Path("src/llmbroker/presets")
    assert curated_pool() == curated_pool(preset="balanced")
    data = tomllib.loads((folder / "freetier.gen2.toml").read_text())
    assert all(row["presets"] and row["weight"] > 0 for row in data["llms"])
    catalog = parse_model_list(data)
    assert len({c.name for c in catalog.configs}) == len(catalog.configs)
    assert len({(c.base_url, c.model) for c in catalog.configs}) == len(catalog.configs)
    assert set(catalog.keys) == {c.api_key_ref for c in catalog.configs}
    assert all(info.help for info in catalog.keys.values())
    for preset, minimum in [("balanced", 3), ("fast", 2), ("quality", 2)]:
        view = curated_pool(preset=preset)
        assert view == catalog.for_preset(preset)
        assert set(view.keys) == {cfg.api_key_ref for cfg in view.configs}
        assert len(view.keys) >= minimum
    for file in ("paid-catalog.toml", "paid-catalog.gen2.toml"):
        paid = models_from(tomllib.loads((folder / file).read_text()))
        assert {c.name for c in catalog.configs}.isdisjoint(p.name for p in paid)
    assert parse_model_list(tomllib.loads(render_model_list(catalog))) == catalog


async def test_one_offline_installation_serves_all_views(bundled_presets, calls):
    names = ("balanced", "fast", "quality")
    views = [curated_pool(preset=name) for name in names]
    keys = DictSecrets({key: "test" for view in views for key in view.keys})
    async with AsyncBroker(secrets=keys) as broker:
        answers = await asyncio.gather(
            broker.ask("default"),
            broker.ask("simple", preset="fast"),
            broker.for_preset("quality").ask("complex"),
        )
        for answer, name, view in zip(answers, names, views, strict=True):
            expected = {model.name for model in view.configs}
            assert answer.text in expected
            assert set(await broker.for_preset(name).snapshot()) == expected
        assert len(calls) == 3


@pytest.mark.parametrize("invalid", [[], None, "fast", ["quick"], [1], ["balanced", "unknown"]])
def test_invalid_membership_is_refused(invalid):
    with pytest.raises(ValueError, match="preset"):
        parse_model_list({"llms": [{"name": "x", "base_url": "https://x", "presets": invalid}]})
    with pytest.raises(ValueError, match="preset"):
        LLMConfig.from_metadata(
            name="x", model="x", base_url="x", api_key_ref="A", metadata={"presets": invalid}
        )


async def test_scope_and_view_share_state_without_changing_each_other(registry, calls, tmp_path):
    async with AsyncBroker(registry, sync=None, secrets=KEYS, store=FileStore(tmp_path)) as broker:
        scoped = broker.for_scope("user")
        fast = scoped.for_preset("fast")
        assert fast.scope == "user"
        assert await fast.count() == 2
        assert set(await fast.snapshot()) == {"both", "fast"}
        assert set(await broker.snapshot()) == {"both", "old"}
        assert (await fast.get("both")).config == SHARED
        with pytest.raises(KeyError):
            await fast.get("old")
        assert (await fast.chat([], preset="quality")).text == "smart"
        assert calls[-1] == ("smart", "private")
        for _ in range(10):
            reply = await fast.ask("x", operation="translate")
            assert reply.text == "both"
            await reply.record_quality(0)
        assert (await broker.stats())["both"].total == 10
        assert (await broker.ask("x", operation="translate")).text == "old"
        assert (await fast.ask("x", operation="translate")).text == "fast"
        assert (await scoped.ask("x", operation="review")).text == "both"
        assert calls[-1] == ("both", "private")
        await broker.disable_llm("both")
        assert (await fast.ask("x")).text == "fast"
        assert (await broker.ask("x")).text == "old"
        assert (await broker.ask("x", preset="quality")).text == "smart"


async def test_shared_capacity_and_concurrent_views(registry, monkeypatch):
    entered = asyncio.Event()
    release = asyncio.Event()

    async def send(config, *args, **kwargs):
        if config == SHARED:
            entered.set()
            await asyncio.wait_for(release.wait(), 3)
        return config.name, None, None

    monkeypatch.setattr("llmbroker.broker.router.call_provider", send)
    async with AsyncBroker(registry, sync=None, secrets=KEYS, store=InMemoryStore()) as broker:
        pending = asyncio.create_task(broker.ask("x"))
        await asyncio.wait_for(entered.wait(), 3)
        try:
            assert (await broker.ask("x", preset="fast", wait=0)).text == "fast"
            assert (await broker.ask("x", preset="quality", wait=0)).text == "smart"
        finally:
            release.set()
            assert (await pending).text == "both"


async def test_overlap_shares_cooldown_and_retry_excludes_other_views(registry, monkeypatch):
    seen = []

    async def fail(config, *args, **kwargs):
        seen.append(config.name)
        req = httpx.Request("POST", config.base_url)
        raise httpx.HTTPStatusError(
            "busy", request=req, response=httpx.Response(429, headers={"Retry-After": "90"})
        )

    monkeypatch.setattr("llmbroker.broker.router.call_provider", fail)
    async with AsyncBroker(registry, sync=None, secrets=KEYS, store=InMemoryStore()) as broker:
        with pytest.raises(NoLLMAvailableError) as err:
            await broker.ask("x", preset="fast", wait=0, fastest_of=3)
        assert set(seen) == {"both", "fast"}
        assert err.value.retry_at
        assert (await broker.snapshot())["both"].cooldown_until
        with pytest.raises(NoLLMAvailableError):
            await broker.ask("x", wait=0)
        assert seen[-1] == "old" and len(seen) == 3


async def test_a_model_limit_leaves_its_sibling_available_on_the_same_key(monkeypatch):
    alternate = replace(FAST, api_key_ref=SHARED.api_key_ref)
    seen = []

    async def send(config, key, *args, **kwargs):
        seen.append((config.name, key))
        if config == SHARED:
            raise httpx.HTTPStatusError(
                "model quota exhausted",
                request=httpx.Request("POST", config.base_url),
                response=httpx.Response(429, headers={"Retry-After": "60"}),
            )
        return config.name, None, None

    monkeypatch.setattr("llmbroker.broker.router.call_provider", send)
    async with AsyncBroker(
        Registry(SHARED, alternate), sync=None, secrets=KEYS, store=InMemoryStore()
    ) as broker:
        fast = broker.for_preset("fast")
        assert (await fast.ask("x", wait=0)).text == "fast"
        assert seen == [("both", "one"), ("fast", "one")]
        snap = await fast.snapshot()
        assert len(snap) == 2
        assert snap.providers_usable == snap.providers_total == 1
        assert snap.degraded
        assert snap["fast"].cooldown_until is None
        assert snap["both"].cooldown_until == (await broker.snapshot())["both"].cooldown_until


async def test_membership_and_health_on_empty_or_unpayable_view(registry, calls):
    async with AsyncBroker(
        registry, sync=None, secrets=DictSecrets({"B": "key"}), store=InMemoryStore()
    ) as broker:
        fast = broker.for_preset("fast")
        snapshot = await fast.snapshot()
        assert snapshot.providers_total == 2 and snapshot.providers_usable == 0
        assert {k.api_key_ref for k in snapshot.missing_keys} == {"A", "C"}
        with pytest.raises(NoLLMAvailableError) as err:
            await fast.ask("x")
        assert err.value.reason == "no_keys"
        registry.configs = [OLD]
        await broker.rebuild()
        with pytest.raises(NoLLMAvailableError) as err:
            await fast.ask("x")
        assert err.value.reason == "empty_pool"
        assert not calls
        assert (await broker.ask("x")).text == "old"


@pytest.mark.parametrize("database", [False, True])
async def test_sync_mirrors_the_union_and_reuses_the_view(database, tmp_path, monkeypatch, calls):
    source = tmp_path / "registry.db" if database else None
    models = ModelList([SHARED, OLD, FAST, SMART])
    monkeypatch.setattr(presets, "fetch_preset_text", lambda name: render_model_list(models))
    async with AsyncBroker(source, secrets=KEYS) as broker:
        fast = broker.for_preset("fast")
        assert (await fast.ask("x")).text == "both"
        models.configs[0] = replace(SHARED, presets=("balanced",))
        report = await broker.sync()
        assert report.updated == ("both",)
        assert (await fast.ask("x")).text == "fast"
        assert (await broker.ask("x")).text == "both"
    async with AsyncBroker(source, secrets=KEYS, sync_interval=None) as other:
        assert set(await other.for_preset("fast").snapshot()) == {"fast"}
        assert set(await other.for_preset("quality").snapshot()) == {"smart"}


def test_sync_views_and_per_call_override(registry, calls):
    with Broker(registry, sync=None, secrets=KEYS, store=InMemoryStore()) as broker:
        view = broker.for_preset("quality")
        assert set(view.snapshot()) == {"smart"} and view.count() == 1
        assert view.ask("x").text == "smart"
        assert view.ask("x", preset="balanced").text == "both"
        assert broker.ask("x", preset="quality").text == "smart"
        assert broker.chat([], preset="fast").text == "both"
        assert broker.for_scope("user").for_preset("quality").chat([]).text == "smart"
        assert calls[-1] == ("smart", "private")
        with pytest.raises(ValueError, match="preset"):
            broker.for_preset("unknown")
        with pytest.raises(ValueError, match="preset"):
            broker.ask("x", preset="unknown")
        with pytest.raises(ValueError, match="preset"):
            broker.stream("x", preset="unknown")


def stream_client(seen):
    def handle(request):
        model = json.loads(request.content)["model"]
        seen.append(model)
        if model == "both":
            return httpx.Response(429, headers={"Retry-After": "60"})
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\ndata: [DONE]\n\n',
        )

    return httpx.AsyncClient(transport=httpx.MockTransport(handle))


@pytest.mark.parametrize("width", [1, 3])
async def test_stream_and_race_stay_inside_view(registry, width):
    seen = []
    async with AsyncBroker(registry, sync=None, secrets=KEYS, store=InMemoryStore()) as broker:
        broker._router._http_client = stream_client(seen)
        async with broker.stream("x", preset="fast", fastest_of=width, wait=1) as stream:
            assert [delta async for delta in stream] == ["ok"]
        assert "fast" in seen and set(seen) <= {"both", "fast"}
        async with broker.for_preset("quality").stream("x") as stream:
            assert [delta async for delta in stream] == ["ok"]
        assert seen[-1] == "smart"


def test_sync_stream(registry):
    seen = []
    with Broker(registry, sync=None, secrets=KEYS, store=InMemoryStore()) as broker:
        broker._async._router._http_client = stream_client(seen)
        with broker.stream("x", preset="quality") as stream:
            assert list(stream) == ["ok"]
        assert seen == ["smart"]


def test_cli_views(bundled_presets, capsys):
    assert main(["list", "--preset", "quality"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert {line.split()[1] for line in lines if line.startswith("pool ")} == {
        c.name for c in curated_pool(preset="quality").configs
    }
    assert main(["env", "freetier", "--preset", "fast"]) == 0
    assert {
        line.split("=")[0] for line in capsys.readouterr().out.splitlines() if line.endswith("=")
    } == set(curated_pool(preset="fast").keys)
