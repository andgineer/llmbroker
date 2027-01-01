"""Catalog: keep the live pool's membership in sync with the registry. ``apply`` is
the only registry write path; what it writes is decided in ``broker.merge``."""

import asyncio
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from types import MappingProxyType

from llmbroker.broker.declared import check_overlay
from llmbroker.broker.health import KeyHealth
from llmbroker.broker.keyring import KeyRing, resolve_ref
from llmbroker.broker.pool import LLMPool
from llmbroker.exceptions import EmptyRegistryError
from llmbroker.models import DeclaredModels, KeyInfo, LLMConfig
from llmbroker.protocols.registry import MutableRegistryProtocol, RegistryProtocol
from llmbroker.protocols.secrets import MutableSecretsProtocol, SecretsProtocol
from llmbroker.protocols.store import DisabledMapProtocol, StoreProtocol
from llmbroker.standalone.secrets import Secrets

_NO_UNRESOLVED: Mapping[str, str] = MappingProxyType({})

_EMPTY_NO_AUTOFILL = (
    "registry is empty and this installation fetches nothing on its own"
    " (sync_interval=None) — fill it from the deploy job that runs your migrations,"
    " with `await broker.sync()`"
)
_EMPTY_NOT_FILLED = (
    "registry is empty — no model list is stored and nothing put one there. Fill it"
    ' with `await broker.sync("freetier")`, or from a deploy job; a broker that follows'
    " nothing (sync=None) fills nothing by itself, and a fill that ran and failed said"
    " why in the log at WARNING"
)


class Catalog:
    """Reconciles the persistent registry into the live pool, and mirrors presets into it."""

    def __init__(  # noqa: PLR0913 - the three ports plus what this pool is allowed to do
        self,
        registry: RegistryProtocol,
        secrets: SecretsProtocol,
        pool: LLMPool,
        ring: KeyRing,
        store: StoreProtocol,
        *,
        overlay: "Callable[[], Awaitable[DeclaredModels]] | None" = None,
        autofill: bool = True,
        relearn: "Callable[[], Awaitable[None]] | None" = None,
        followed_key_info: "Callable[[], Mapping[str, KeyInfo]] | None" = None,
    ) -> None:
        self._registry = registry
        self._secrets = secrets
        self._pool = pool
        self._ring = ring
        self._store = store
        self._overlay = overlay
        self._autofill = autofill
        self._relearn = relearn
        self._declared: DeclaredModels | None = None
        self._declared_lock = asyncio.Lock()
        self._empty = False
        self.health = KeyHealth(
            registry,
            pool,
            ring,
            paid_help=self._paid_help,
            followed_key_info=followed_key_info,
        )

    @property
    def direct_unresolved(self) -> Mapping[str, str]:
        """Handles ``direct=`` declared that the paid catalog could not resolve, each
        with why. Only a call naming one fails; nothing else here knows about them."""
        return self._declared.unresolved if self._declared is not None else _NO_UNRESOLVED

    def _paid_help(self) -> Mapping[str, str]:
        return self._declared.key_help if self._declared is not None else {}

    def invalidate_declared(self) -> None:
        """Drop the resolved overlay so the next read follows the catalog again."""
        self._declared = None

    async def entries(self) -> tuple[list[LLMConfig], list[LLMConfig]]:
        """The stored pool and the models declared in code, apart. This read is not the
        alias clock — ``direct()`` comes through here on every call and must not pay a
        catalog parse."""
        configs = await self._registry.load()
        if self._overlay is None:
            return configs, []
        declared = list((await self._resolve_overlay()).configs)
        check_overlay(configs, declared)
        return configs, declared

    async def _resolve_overlay(self) -> DeclaredModels:
        """Resolve ``direct=`` once, however many callers arrive together: the callers
        that find the resolution dropped are requests, and unserialized each would
        parse — or where nothing is writable, fetch — the catalog for itself."""
        if self._declared is not None:
            return self._declared
        async with self._declared_lock:
            if self._declared is None and self._overlay is not None:
                declared = await self._overlay()
                # The same bootstrap `sync` gives the stored model_list, without which a
                # declared model is dead wherever secrets are not the environment.
                await self.seed_secrets(declared.configs)
                self._declared = declared
                self.health.report_unresolved(declared.unresolved)
            return self._declared if self._declared is not None else DeclaredModels()

    async def rebuild(self, known: frozenset[str] | None = None) -> None:
        """Re-read the registry and re-derive everything learned: pool membership, the
        admin disabled map, and quality from the journal tail. ``known`` is the one
        listing of the secrets store the broker made just before, or ``None``."""
        self.health.note_listing(known)
        stored, declared = await self.entries()
        # What the host declared, not what resolved: a typo is the one thing the
        # registry-is-empty message would send a reader to the wrong place over.
        self._empty = not stored and not declared and not self.direct_unresolved
        await self._reconcile(stored, declared)
        await self._resync_disabled()
        if self._relearn is not None:
            await self._relearn()

    def check_not_empty(self) -> None:
        """Raise when the last rebuild found nothing at all. Only provisioning asks:
        a running pool that empties keeps serving nothing rather than failing a call."""
        if self._empty:
            raise EmptyRegistryError(_EMPTY_NOT_FILLED if self._autofill else _EMPTY_NO_AUTOFILL)

    async def _resync_disabled(self) -> None:
        if not isinstance(self._store, DisabledMapProtocol):
            return
        await self._store.seed_disabled(list(self._pool.configs))
        for name, flag in (await self._store.disabled_map()).items():
            if flag:
                self._pool.set_disabled(name)
            else:
                await self._pool.clear_disabled(name)

    async def _reconcile(self, stored: list[LLMConfig], declared: list[LLMConfig]) -> None:
        """Reconcile the pool with what the registry holds. A declared model is reached
        by name through ``broker.direct`` and never joins it."""
        names = {c.name for c in stored}
        for name in list(self._pool.configs):
            if name not in names:
                await self._pool.drop(name)
        for order, cfg in enumerate(stored):
            await self._pool.add(cfg, order=order)
        await self.health.update(stored, declared)

    async def apply(self, configs: list[LLMConfig]) -> None:
        """Mirror an already-merged model list into the registry and seed its keys.

        The merge decision — what the model list should be — belongs to
        ``broker.merge``; this half only writes it.
        """
        registry = self._require_mutable_registry()
        await registry.mirror(configs)
        await self.seed_secrets(configs)

    async def present_refs(self, refs: Iterable[str]) -> frozenset[str]:
        """Which of ``refs`` a key resolves for here — what a sync report describes,
        never what it decides on."""
        # No listing: with no pool live, no rebuild follows to replace one that aged.
        await self._ring.refresh(None)
        return await self._ring.payable(refs)

    async def seed_secrets(self, configs: Sequence[LLMConfig]) -> None:
        """Copy any env-resolvable keys into a mutable secrets backend, preserving existing."""
        if not isinstance(self._secrets, MutableSecretsProtocol):
            return
        bootstrap = Secrets()
        for cfg in configs:
            if await resolve_ref(self._secrets, cfg.api_key_ref) is not None:
                continue  # already resolvable — preserve
            value = await resolve_ref(bootstrap, cfg.api_key_ref)
            if value is not None:
                await self._secrets.set(cfg.api_key_ref, value)

    def _require_mutable_registry(self) -> MutableRegistryProtocol:
        if not isinstance(self._registry, MutableRegistryProtocol):
            raise TypeError(
                f"{type(self._registry).__name__} does not support mutations"
                " (sync requires a mutable registry such as llmbroker.sqlite.Registry)",
            )
        return self._registry
