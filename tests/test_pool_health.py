"""Pool health: the provider counts, the `degraded` predicate, and the one ERROR
per transition. `snapshot()` and the log read the same measurement, so an admin
UI and an alerting rule can never disagree.
"""

import asyncio
import logging

import pytest

from llmbroker.broker.broker import AsyncBroker
from llmbroker.broker.catalog import Catalog
from llmbroker.broker.keyring import KeyRing
from llmbroker.broker.pool import LLMPool
from llmbroker.models import DeclaredModels, KeyInfo, LLMConfig, LLMSnapshot
from llmbroker.standalone.registry import Registry as FileRegistry
from llmbroker.standalone.secrets import DictSecrets
from llmbroker.standalone.store import InMemoryStore

_ENTRY = '[[llms]]\nname="{name}"\nbase_url="https://{name}/v1"\nmodel="m"\napi_key_ref="{ref}"\n'
_DECLARED = LLMConfig(name="paid", base_url="https://paid/v1", model="m", api_key_ref="P")


def _registry(tmp_path, *entries, keys=""):
    target = tmp_path / "llms.toml"
    target.write_text(
        "".join(_ENTRY.format(name=name, ref=ref) for name, ref in entries) + keys,
    )
    return FileRegistry(target)


def _broker(tmp_path, *entries, present=(), keys=""):
    return AsyncBroker(
        registry=_registry(tmp_path, *entries, keys=keys),
        secrets=DictSecrets({ref: "sk" for ref in present}),
        store=InMemoryStore(),
        sync=None,
    )


# ── The snapshot is a mapping and carries the pool-wide facts ────────────────


async def test_the_snapshot_is_still_a_mapping_of_name_to_llm_snapshot(tmp_path):
    async with _broker(tmp_path, ("a", "A"), ("b", "B"), present=("A", "B")) as broker:
        snap = await broker.snapshot()
        assert set(snap) == {"a", "b"}
        assert isinstance(snap["a"], LLMSnapshot)
        assert [name for name, _ in snap.items()] == ["a", "b"]
        assert "a" in snap
        assert len(snap) == 2
        assert snap.get("ghost") is None


async def test_two_entries_on_one_ref_count_as_one_provider(tmp_path):
    async with _broker(tmp_path, ("a", "SHARED"), ("b", "SHARED"), present=("SHARED",)) as broker:
        snap = await broker.snapshot()
        assert (snap.providers_usable, snap.providers_total) == (1, 1)
        assert snap.degraded is True


@pytest.mark.parametrize(
    ("present", "usable", "degraded"),
    [((), 0, True), (("A",), 1, True), (("A", "B"), 2, False)],
)
async def test_degraded_at_zero_and_one_usable_provider(tmp_path, present, usable, degraded):
    async with _broker(tmp_path, ("a", "A"), ("b", "B"), present=present) as broker:
        snap = await broker.snapshot()
        assert (snap.providers_usable, snap.providers_total) == (usable, 2)
        assert snap.degraded is degraded


async def test_missing_keys_carry_the_help_text_from_the_keys_table(tmp_path):
    keys = '[keys.B]\nhelp = "get one at example.com"\n'
    async with _broker(tmp_path, ("a", "A"), ("b", "B"), present=("A",), keys=keys) as broker:
        snap = await broker.snapshot()
        assert [(k.api_key_ref, k.help, k.entry_names) for k in snap.missing_keys] == [
            ("B", "get one at example.com", ("b",)),
        ]


async def test_a_ref_one_entry_can_use_is_not_a_missing_key(tmp_path):
    """Two entries on one ref are one quota: the provider is usable, so nothing is
    held back — even though a second entry on it happens to be keyless."""
    async with _broker(tmp_path, ("a", "SHARED"), ("b", "B"), present=("SHARED",)) as broker:
        snap = await broker.snapshot()
        assert [k.api_key_ref for k in snap.missing_keys] == ["B"]


# ── The ERROR, on the transition only ────────────────────────────────────────


def _health_lines(caplog):
    return [
        (r.levelno, r.message)
        for r in caplog.records
        if r.message.startswith(("pool cannot serve", "pool degraded", "pool recovered"))
    ]


async def test_a_healthy_pool_logs_nothing_about_health(tmp_path, caplog):
    with caplog.at_level(logging.INFO, logger="llmbroker.broker"):
        async with _broker(tmp_path, ("a", "A"), ("b", "B"), present=("A", "B")) as broker:
            await broker.count()
            await broker.rebuild()
    assert _health_lines(caplog) == []


async def test_one_usable_provider_is_an_error_naming_the_missing_ref(tmp_path, caplog):
    with caplog.at_level(logging.INFO, logger="llmbroker.broker"):
        async with _broker(tmp_path, ("a", "A"), ("b", "B"), present=("A",)) as broker:
            await broker.count()
    ((level, message),) = _health_lines(caplog)
    assert level == logging.ERROR
    assert "no failover left" in message
    assert "B" in message


async def test_no_usable_provider_says_the_pool_cannot_serve(tmp_path, caplog):
    with caplog.at_level(logging.INFO, logger="llmbroker.broker"):
        async with _broker(tmp_path, ("a", "A"), ("b", "B")) as broker:
            await broker.count()
    ((level, message),) = _health_lines(caplog)
    assert level == logging.ERROR
    assert "cannot serve any request" in message


async def test_the_error_is_logged_once_per_transition_not_per_reconcile(tmp_path, caplog):
    with caplog.at_level(logging.INFO, logger="llmbroker.broker"):
        async with _broker(tmp_path, ("a", "A"), ("b", "B"), present=("A",)) as broker:
            await broker.count()
            await broker.rebuild()
            await broker.rebuild()
    assert len(_health_lines(caplog)) == 1


async def test_recovery_logs_exactly_one_info(tmp_path, caplog):
    secrets = DictSecrets({"A": "sk"})
    broker = AsyncBroker(
        registry=_registry(tmp_path, ("a", "A"), ("b", "B")),
        secrets=secrets,
        store=InMemoryStore(),
        sync=None,
    )
    with caplog.at_level(logging.INFO, logger="llmbroker.broker"):
        async with broker:
            await broker.count()
            secrets._mapping["B"] = "sk"
            await broker.rebuild()
            await broker.rebuild()
    levels = [level for level, _ in _health_lines(caplog)]
    assert levels == [logging.ERROR, logging.INFO]
    assert _health_lines(caplog)[1][1] == "pool recovered: 2 of 2 providers usable"


async def test_a_healthy_pool_that_loses_a_provider_alarms(tmp_path, caplog):
    """The transition the ERROR exists for: a model list change leaves one quota."""
    registry = _registry(tmp_path, ("a", "A"), ("b", "B"))
    broker = AsyncBroker(
        registry=registry,
        secrets=DictSecrets({"A": "sk", "B": "sk"}),
        store=InMemoryStore(),
        sync=None,
    )
    with caplog.at_level(logging.INFO, logger="llmbroker.broker"):
        async with broker:
            await broker.count()
            assert _health_lines(caplog) == []
            registry.path.write_text(_ENTRY.format(name="a", ref="A"))
            await broker.rebuild()
    ((level, message),) = _health_lines(caplog)
    assert level == logging.ERROR
    assert "1 of 1 providers usable" in message


async def test_the_last_provider_going_is_its_own_alarm(tmp_path, caplog):
    """Both degraded states are ERROR, so keying the alarm on the log level would
    swallow the 1 -> 0 step — the moment the pool stops answering at all."""
    registry = _registry(tmp_path, ("a", "A"), ("b", "B"))
    broker = AsyncBroker(
        registry=registry,
        secrets=DictSecrets({"A": "sk"}),
        store=InMemoryStore(),
        sync=None,
    )
    with caplog.at_level(logging.INFO, logger="llmbroker.broker"):
        async with broker:
            await broker.count()
            assert "no failover left" in _health_lines(caplog)[0][1]
            registry.path.write_text(_ENTRY.format(name="b", ref="B"))
            await broker.rebuild()
            assert (await broker.snapshot()).providers_usable == 0
    assert [level for level, _ in _health_lines(caplog)] == [logging.ERROR, logging.ERROR]
    assert "cannot serve any request" in _health_lines(caplog)[1][1]


async def test_gaining_a_further_provider_is_not_worth_a_line(tmp_path, caplog):
    """Every healthy count is one state: recovery is news, a fourth quota is not."""
    registry = _registry(tmp_path, ("a", "A"), ("b", "B"))
    secrets = DictSecrets({"A": "sk", "B": "sk"})
    broker = AsyncBroker(registry=registry, secrets=secrets, store=InMemoryStore(), sync=None)
    with caplog.at_level(logging.INFO, logger="llmbroker.broker"):
        async with broker:
            await broker.count()
            registry.path.write_text(
                "".join(
                    _ENTRY.format(name=n, ref=r) for n, r in (("a", "A"), ("b", "B"), ("c", "C"))
                )
            )
            secrets._mapping["C"] = "sk"
            await broker.rebuild()
    assert _health_lines(caplog) == []


async def test_a_registry_that_pools_nothing_is_not_a_degraded_pool(tmp_path, caplog):
    """A declared model never joins the pool, so an installation with nothing else has
    no pool to degrade — and "no provider has a key" would name a cause that is not
    the case here. `direct=` makes this shape ordinary."""
    target = tmp_path / "llms.toml"
    target.write_text("")
    broker = AsyncBroker(
        registry=FileRegistry(target),
        secrets=DictSecrets({"P": "sk"}),
        store=InMemoryStore(),
        sync=None,
        direct=[_DECLARED],
    )
    with caplog.at_level(logging.INFO, logger="llmbroker.broker"):
        async with broker:
            await broker.count()
            snap = await broker.snapshot()
    assert (snap.providers_usable, snap.providers_total) == (0, 0)
    assert snap.degraded is False
    assert _health_lines(caplog) == []


async def test_a_pool_that_empties_out_does_not_report_a_recovery(tmp_path, caplog):
    """Losing the last managed entry is a membership change, not a repair."""
    registry = _registry(tmp_path, ("a", "A"), ("b", "B"))
    broker = AsyncBroker(
        registry=registry,
        secrets=DictSecrets({"A": "sk"}),
        store=InMemoryStore(),
        sync=None,
    )
    with caplog.at_level(logging.INFO, logger="llmbroker.broker"):
        async with broker:
            await broker.count()
            assert "no failover left" in _health_lines(caplog)[0][1]
            registry.path.write_text("")
            await broker.rebuild()
    assert len(_health_lines(caplog)) == 1


async def test_a_revoked_key_deactivates_its_provider(tmp_path, caplog):
    """The reconcile resolved nothing for B, so the pool must stop counting it and
    stop routing at it — not keep the stale value until the journal condemns it."""
    secrets = DictSecrets({"A": "sk", "B": "sk"})
    broker = AsyncBroker(
        registry=_registry(tmp_path, ("a", "A"), ("b", "B")),
        secrets=secrets,
        store=InMemoryStore(),
        sync=None,
    )
    with caplog.at_level(logging.INFO, logger="llmbroker.broker"):
        async with broker:
            await broker.count()
            del secrets._mapping["B"]
            await broker.rebuild()
            snap = await broker.snapshot()
    assert (snap.providers_usable, snap.providers_total) == (1, 2)
    assert snap["b"].has_key is False
    assert broker._pool.config("b").api_key_ref not in broker._catalog.health.payable
    assert [k.api_key_ref for k in snap.missing_keys] == ["B"]
    assert "no failover left" in _health_lines(caplog)[0][1]


async def test_a_fully_keyed_pool_never_reads_the_key_table(tmp_path):
    """Help text is only ever rendered for a missing key, so the common case must
    cost no registry read at all."""
    registry = _registry(tmp_path, ("a", "A"), ("b", "B"))
    reads = 0
    original = registry.key_info

    async def counted():
        nonlocal reads
        reads += 1
        return await original()

    registry.key_info = counted
    async with AsyncBroker(
        registry=registry,
        secrets=DictSecrets({"A": "sk", "B": "sk"}),
        store=InMemoryStore(),
        sync=None,
    ) as broker:
        await broker.count()
        await broker.rebuild()
        assert reads == 0
        registry.path.write_text(
            _ENTRY.format(name="a", ref="A") + _ENTRY.format(name="c", ref="C")
        )
        await broker.rebuild()
    assert reads == 1


# ── An installation whose keys are all per-user is not a dead pool ───────────


async def test_a_key_belonging_to_one_caller_still_counts_its_provider(tmp_path, caplog):
    """Requirement 5 of the mission: keys may be per-user, and their absence from the
    shared ring proves nothing. Such an installation serves every request it is
    handed, so reporting it dead would be false — and would freeze the removal alarm
    at zero, where a curated removal could never move it again."""
    secrets = DictSecrets({"alice/A": "sk", "bob/A": "sk"})
    async with AsyncBroker(
        registry=_registry(tmp_path, ("a", "A"), ("b", "B")),
        secrets=secrets,
        store=InMemoryStore(),
        sync=None,
    ) as broker:
        with caplog.at_level(logging.ERROR, logger="llmbroker.broker"):
            await broker.count()
        snap = await broker.snapshot()

    assert (snap.providers_usable, snap.providers_total) == (1, 2)
    assert snap["a"].has_key is True
    assert snap["b"].has_key is False
    assert [k.api_key_ref for k in snap.missing_keys] == ["B"]
    assert "no failover left" in _health_lines(caplog)[0][1]


async def test_a_backend_that_cannot_list_sees_only_the_shared_key(tmp_path):
    """The honest narrowing: a plain function answers for one name at a time, so a key
    held for a single caller is invisible until that caller arrives."""
    async with AsyncBroker(
        registry=_registry(tmp_path, ("a", "A")),
        secrets={"alice/A": "sk"}.__getitem__,
        store=InMemoryStore(),
        sync=None,
    ) as broker:
        snap = await broker.snapshot()
    assert snap.providers_usable == 0


async def test_a_scoped_ref_nothing_pools_is_not_counted(tmp_path):
    """The measure follows the registry: a caller's key for a ref no entry names
    cannot make a provider appear."""
    secrets = DictSecrets({"alice/GHOST": "sk", "A": "sk"})
    async with AsyncBroker(
        registry=_registry(tmp_path, ("a", "A")),
        secrets=secrets,
        store=InMemoryStore(),
        sync=None,
    ) as broker:
        snap = await broker.snapshot()
    assert (snap.providers_usable, snap.providers_total) == (1, 1)


# ── Key help: the registry's own, then the list followed, then the paid catalog ──


class _ReadOnlyRegistry:
    def __init__(self, configs):
        self._configs = list(configs)

    async def load(self, user_id=None):
        return list(self._configs)


class _KeyInfoRegistry(_ReadOnlyRegistry):
    def __init__(self, configs, keys):
        super().__init__(configs)
        self._keys = keys
        self.key_info_reads = 0

    async def key_info(self):
        self.key_info_reads += 1
        return dict(self._keys)


class _FollowedHelp:
    def __init__(self, keys):
        self._keys = keys
        self.reads = 0

    def __call__(self):
        self.reads += 1
        return dict(self._keys)


def _ref_cfg(name, ref):
    return LLMConfig(name=name, base_url="https://x/v1", model="m", api_key_ref=ref)


def _help_catalog(registry, followed, secrets=None, overlay=None):
    secrets = secrets or DictSecrets({})
    return Catalog(
        registry,
        secrets,
        LLMPool(),
        KeyRing(secrets),
        InMemoryStore(),
        overlay=overlay,
        followed_key_info=followed,
    )


def _info(ref, text):
    return KeyInfo(api_key_ref=ref, help=text, extra={})


async def test_a_registry_without_key_metadata_reports_the_followed_lists_help():
    followed = _FollowedHelp({"K": _info("K", "curated help")})
    catalog = _help_catalog(_ReadOnlyRegistry([_ref_cfg("p1", "K")]), followed)
    await catalog.rebuild()
    assert [(k.api_key_ref, k.help) for k in catalog.health.health_for(None).missing_keys] == [
        ("K", "curated help")
    ]


async def test_a_registrys_own_help_wins_and_the_followed_list_is_not_read():
    registry = _KeyInfoRegistry([_ref_cfg("p1", "K")], {"K": _info("K", "host help")})
    followed = _FollowedHelp({"K": _info("K", "curated help")})
    catalog = _help_catalog(registry, followed)
    await catalog.rebuild()
    assert [k.help for k in catalog.health.health_for(None).missing_keys] == ["host help"]
    assert followed.reads == 0


async def test_a_ref_the_registry_gives_no_help_for_falls_to_the_followed_list():
    registry = _KeyInfoRegistry(
        [_ref_cfg("p1", "A"), _ref_cfg("p2", "B")],
        {"A": _info("A", "host help"), "B": _info("B", "")},
    )
    followed = _FollowedHelp({"A": _info("A", "curated A"), "B": _info("B", "curated B")})
    catalog = _help_catalog(registry, followed)
    await catalog.rebuild()
    assert [(k.api_key_ref, k.help) for k in catalog.health.health_for(None).missing_keys] == [
        ("A", "host help"),
        ("B", "curated B"),
    ]


async def test_a_fully_keyed_installation_reads_no_help_at_all():
    registry = _KeyInfoRegistry([_ref_cfg("p1", "K")], {"K": _info("K", "host help")})
    followed = _FollowedHelp({"K": _info("K", "curated help")})
    catalog = _help_catalog(registry, followed, secrets=DictSecrets({"K": "key"}))
    await catalog.rebuild()
    assert catalog.health.health_for(None).missing_keys == ()
    assert (registry.key_info_reads, followed.reads) == (0, 0)


async def test_the_followed_list_outranks_the_paid_catalog_for_a_declared_models_key():
    declared = [_ref_cfg("frontier", "PAID")]

    async def overlay():
        return DeclaredModels(configs=tuple(declared), key_help={"PAID": "paid catalog help"})

    followed = _FollowedHelp({"PAID": _info("PAID", "curated help")})
    catalog = _help_catalog(
        _ReadOnlyRegistry([_ref_cfg("p1", "K")]),
        followed,
        secrets=DictSecrets({"K": "key"}),
        overlay=overlay,
    )
    await catalog.rebuild()
    assert [k.help for k in catalog.health.direct_missing_keys] == ["curated help"]
    assert followed.reads == 1


async def test_a_declared_key_the_followed_list_does_not_carry_keeps_the_paid_catalogs_help():
    async def overlay():
        return DeclaredModels(
            configs=(_ref_cfg("frontier", "PAID"),),
            key_help={"PAID": "paid catalog help"},
        )

    catalog = _help_catalog(
        _ReadOnlyRegistry([_ref_cfg("p1", "K")]),
        _FollowedHelp({"K": _info("K", "curated help")}),
        secrets=DictSecrets({"K": "key"}),
        overlay=overlay,
    )
    await catalog.rebuild()
    assert [k.help for k in catalog.health.direct_missing_keys] == ["paid catalog help"]


async def test_no_followed_list_leaves_a_registry_without_metadata_with_no_help():
    catalog = _help_catalog(_ReadOnlyRegistry([_ref_cfg("p1", "K")]), None)
    await catalog.rebuild()
    assert [(k.api_key_ref, k.help) for k in catalog.health.health_for(None).missing_keys] == [
        ("K", "")
    ]


# ── Partial-key framing: an unresolved key is normal, not alarming ──────────


def test_unresolved_key_logs_info_not_warning(caplog):
    async def run():
        pool = LLMPool()
        catalog = Catalog(
            _ReadOnlyRegistry([_ref_cfg("p1", "K")]),
            DictSecrets({}),
            pool,
            KeyRing(DictSecrets({})),
            InMemoryStore(),
        )
        with caplog.at_level(logging.INFO, logger="llmbroker.broker"):
            await catalog.rebuild()
            catalog.check_not_empty()

    asyncio.run(run())
    assert any(r.levelno == logging.INFO and "not resolved" in r.message for r in caplog.records)
    assert not any(r.levelno == logging.WARNING for r in caplog.records)


# ── A ref or a handle is reported when it changes, not when it is re-read ────


def _broker_lines(caplog):
    return [(r.levelno, r.message) for r in caplog.records if r.name == "llmbroker.broker"]


async def test_a_key_lost_again_is_reported_again(caplog):
    secrets = DictSecrets({})
    catalog = _help_catalog(_ReadOnlyRegistry([_ref_cfg("p1", "K")]), None, secrets=secrets)

    async def lines_of_a_rebuild():
        caplog.clear()
        await catalog._ring.refresh(None)
        await catalog.rebuild()
        return [line for line in _broker_lines(caplog) if "not resolved" in line[1]]

    with caplog.at_level(logging.INFO, logger="llmbroker.broker"):
        first = await lines_of_a_rebuild()
        assert first == [
            (
                logging.INFO,
                "api_key_ref 'K' not resolved — p1 inactive until the env var / secret is set;"
                " this is normal, the pool routes over whatever keys are present",
            )
        ]
        assert await lines_of_a_rebuild() == []
        secrets._mapping["K"] = "sk"
        assert await lines_of_a_rebuild() == []
        del secrets._mapping["K"]
        assert await lines_of_a_rebuild() == first


async def test_a_missing_key_of_a_declared_model_says_it_is_reached_by_name(caplog):
    async def overlay():
        return DeclaredModels(
            configs=(_ref_cfg("frontier", "PAID"),),
            key_help={"PAID": "paid help"},
        )

    catalog = _help_catalog(_ReadOnlyRegistry([]), None, overlay=overlay)
    with caplog.at_level(logging.INFO, logger="llmbroker.broker"):
        await catalog.rebuild()
    assert _broker_lines(caplog) == [
        (
            logging.INFO,
            "api_key_ref 'PAID' not resolved — frontier is reached by name only, so direct()"
            " on it fails until the env var / secret is set — paid help",
        )
    ]


async def test_an_unresolved_handle_is_reported_once_until_it_resolves(caplog):
    unresolved = {"opuss": "no such alias"}

    async def overlay():
        return DeclaredModels(unresolved=dict(unresolved))

    catalog = _help_catalog(_ReadOnlyRegistry([]), None, overlay=overlay)

    async def lines_of_a_resolution():
        caplog.clear()
        catalog.invalidate_declared()
        await catalog.entries()
        return _broker_lines(caplog)

    with caplog.at_level(logging.INFO, logger="llmbroker.broker"):
        first = await lines_of_a_resolution()
        assert first == [(logging.ERROR, "no such alias")]
        assert await lines_of_a_resolution() == []
        unresolved.clear()
        assert await lines_of_a_resolution() == []
        unresolved["opuss"] = "no such alias"
        assert await lines_of_a_resolution() == first
