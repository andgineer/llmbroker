"""What the installation's keys allow: which providers can be paid, where a missing
key comes from, and the log lines that say so only when something changed."""

import logging
from collections.abc import Callable, Mapping

from llmbroker.broker.keyring import KeyRing
from llmbroker.broker.pool import LLMPool
from llmbroker.models import KeyInfo, LLMConfig, PendingKey, PoolHealth
from llmbroker.protocols.registry import KeyInfoProtocol, RegistryProtocol

logger = logging.getLogger("llmbroker.broker")

# Every provider count that is not degraded is one state. Both sentinels are
# negative, so a non-negative remembered state is exactly "was degraded".
_HEALTHY = -1
_NO_POOL = -2


class KeyHealth:
    """Key availability as of the last rebuild, and what has already been logged about it."""

    def __init__(
        self,
        registry: RegistryProtocol,
        pool: LLMPool,
        ring: KeyRing,
        *,
        paid_help: Callable[[], Mapping[str, str]],
        followed_key_info: Callable[[], Mapping[str, KeyInfo]] | None = None,
    ) -> None:
        self._registry = registry
        self._pool = pool
        self._ring = ring
        self._paid_help = paid_help
        self._followed_key_info = followed_key_info
        self._health = PoolHealth()
        self._direct_missing_keys: tuple[PendingKey, ...] = ()
        self._key_info: Mapping[str, KeyInfo] = {}
        self._followed_help: Mapping[str, KeyInfo] = {}
        self._payable: frozenset[str] = frozenset()
        self._scoped_refs: frozenset[str] = frozenset()
        self._reported_state: int | None = None
        self._reported_missing: set[str] = set()
        self._reported_unresolved: set[str] = set()

    def health_for(self, preset: str | None) -> PoolHealth:
        """Count each provider once among the models a call can use in this view."""
        members = self._pool.configs if preset is None else self._pool.members(preset)
        refs = {c.api_key_ref for c in members.values() if c.api_key_ref}
        missing: dict[str, list[str]] = {}
        for cfg in members.values():
            if cfg.api_key_ref and cfg.api_key_ref not in self._payable:
                missing.setdefault(cfg.api_key_ref, []).append(cfg.name)
        return PoolHealth(
            providers_usable=len(refs & self._payable),
            providers_total=len(refs),
            missing_keys=self._pending(missing),
        )

    @property
    def payable(self) -> frozenset[str]:
        """The refs this installation holds a key for as of the last rebuild, a
        caller's own included — what an admin read reports and the alarm counts."""
        return self._payable

    @property
    def direct_missing_keys(self) -> tuple[PendingKey, ...]:
        """Refs the host's own ``direct``-reachable entries want and cannot resolve."""
        return self._direct_missing_keys

    def key_help(self, ref: str) -> str:
        """Where this ref's key comes from: the registry's own ``[keys]`` first — a host
        that wrote its own hint means it — then the list followed, then the paid catalog."""
        for known in (self._key_info, self._followed_help):
            if ref in known and known[ref].help:
                return known[ref].help
        return self._paid_help().get(ref, "")

    def note_listing(self, known: frozenset[str] | None) -> None:
        """Remember which refs some caller holds its own key for, from the rebuild's one
        listing of the secrets store."""
        # A caller's ref is the shared one behind its scope prefix; a ref itself never
        # carries a separator, so the last segment is the ref whatever the scope holds.
        self._scoped_refs = (
            frozenset(r.rsplit("/", 1)[-1] for r in known if "/" in r)
            if known is not None
            else frozenset()
        )

    async def update(self, managed: list[LLMConfig], direct: list[LLMConfig]) -> None:
        """Measure the reconciled pool and the declared models, and log what changed."""
        await self._measure(managed, direct)
        self._report_health()
        self._report_missing_keys()

    def report_unresolved(self, unresolved: Mapping[str, str]) -> None:
        """One line the first time a handle cannot be resolved. Deduplicated on the set,
        like the missing-key lines: nothing else fails, so a handle that stays unresolved
        would otherwise say so on every refresh."""
        for handle, message in unresolved.items():
            if handle not in self._reported_unresolved:
                logger.error("%s", message)
        self._reported_unresolved = set(unresolved)

    def _held(self, ref: str, shared: frozenset[str]) -> bool:
        """Whether this installation holds a key for ``ref`` at all — the shared value,
        or one belonging to a single caller. Which caller is not the measure's
        business; that a key is here, is."""
        return ref in shared or ref in self._scoped_refs

    async def _measure(self, managed: list[LLMConfig], direct: list[LLMConfig]) -> None:
        refs = {c.api_key_ref for c in managed if c.api_key_ref}
        shared = await self._ring.payable(refs)
        self._payable = frozenset(ref for ref in refs if self._held(ref, shared))
        missing = refs - self._payable
        direct_held = await self._direct_without_keys(direct)
        if missing or direct_held:
            await self._read_key_help({*missing, *direct_held})
        self._health = self.health_for(None)
        self._direct_missing_keys = self._pending(direct_held)

    async def _read_key_help(self, missing: set[str]) -> None:
        """The followed list is read only for a ref the registry gave no help for, so a
        registry carrying its own reads nothing more."""
        if isinstance(self._registry, KeyInfoProtocol):
            self._key_info = await self._registry.key_info()
        stored = self._key_info
        if self._followed_key_info is not None and any(
            not (ref in stored and stored[ref].help) for ref in missing
        ):
            self._followed_help = self._followed_key_info()

    async def _direct_without_keys(self, direct: list[LLMConfig]) -> dict[str, list[str]]:
        """Which refs the host's own entries want and cannot resolve, named by the
        handle ``direct()`` takes — the alias where there is one, since a resolved
        ``name`` carries a version the caller never typed."""
        missing: dict[str, list[str]] = {}
        for cfg in direct:
            if not cfg.api_key_ref:
                continue
            shared = await self._ring.resolve(cfg.api_key_ref) is not None
            if not self._held(cfg.api_key_ref, frozenset({cfg.api_key_ref} if shared else ())):
                missing.setdefault(cfg.api_key_ref, []).append(cfg.alias or cfg.name)
        return missing

    def _pending(self, refs: dict[str, list[str]]) -> tuple[PendingKey, ...]:
        return tuple(
            PendingKey(api_key_ref=ref, help=self.key_help(ref), entry_names=tuple(names))
            for ref, names in refs.items()
        )

    def _report_health(self) -> None:
        """One line per transition only: a healthy log carries none of these, and a
        broken one carries exactly one per change."""
        health = self.health_for("balanced")
        # Keyed on the state, not on the log level: 0 and 1 usable providers are
        # both ERROR but different states, and the 1 -> 0 step is the outage.
        if health.providers_total == 0:
            state = _NO_POOL
        else:
            state = health.providers_usable if health.degraded else _HEALTHY
        previous = self._reported_state
        if state == previous:
            return
        self._reported_state = state
        refs = ", ".join(k.api_key_ref for k in health.missing_keys)
        tail = f" — no key for {refs}" if refs else ""
        if state == _NO_POOL:
            # No managed entry names a provider: there is no pool to degrade, and
            # "no provider has a key" would name a cause that is not the case.
            return
        if health.providers_usable == 0:
            logger.error("pool cannot serve any request: no provider has a key%s", tail)
        elif health.degraded:
            logger.error(
                "pool degraded, no failover left: 1 of %d providers usable%s",
                health.providers_total,
                tail,
            )
        elif previous is not None and previous >= 0:
            logger.info(
                "pool recovered: %d of %d providers usable",
                health.providers_usable,
                health.providers_total,
            )

    def _report_missing_keys(self) -> None:
        """One line per ref the first time it turns up missing, carrying where to get
        it. Deduplicated on the set, not on a clock: a reconcile runs on every minute
        of activity and a key that stays missing must not fill the log."""
        pending = (*self._health.missing_keys, *self._direct_missing_keys)
        pooled_refs = {k.api_key_ref for k in self._health.missing_keys}
        for key in pending:
            if key.api_key_ref in self._reported_missing:
                continue
            self._reported_missing.add(key.api_key_ref)
            tail = f" — {key.help}" if key.help else ""
            names = ", ".join(key.entry_names)
            if key.api_key_ref in pooled_refs:
                logger.info(
                    "api_key_ref %r not resolved — %s inactive until the env var / secret"
                    " is set; this is normal, the pool routes over whatever keys are"
                    " present%s",
                    key.api_key_ref,
                    names,
                    tail,
                )
            else:
                logger.info(
                    "api_key_ref %r not resolved — %s is reached by name only, so"
                    " direct() on it fails until the env var / secret is set%s",
                    key.api_key_ref,
                    names,
                    tail,
                )
        self._reported_missing &= {k.api_key_ref for k in pending}
