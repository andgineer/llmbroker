"""DTOs, enums, and the shared resource-lifecycle protocol for llmbroker.

Pure data and the one cross-cutting capability protocol. No I/O, no driver
imports — safe to import from anywhere in the package.
"""

import logging
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import Enum
from types import MappingProxyType
from typing import Any, Protocol, TypeAlias, runtime_checkable

logger = logging.getLogger("llmbroker.registry")

_EMPTY_MAP: Mapping[str, str] = MappingProxyType({})

# Two providers is what "failover" means: one is a single quota with nothing to
# fall back to. It describes the feature, not a tuning knob.
_MIN_USABLE_PROVIDERS = 2

RESERVED_BODY_KEYS = frozenset({"model", "messages", "stream", "stream_options", "tools"})

# Here rather than beside the wires: they import this module, and a config validates its api.
PROVIDER_APIS = frozenset({"chat", "responses"})
DEFAULT_API = "chat"
PRESETS = ("balanced", "fast", "quality")
DEFAULT_PRESETS = ("balanced",)


def check_preset(preset: str) -> str:
    """Reject an unknown routing view before it can fall through to another."""
    if preset not in PRESETS:
        raise ValueError(f"unknown preset {preset!r}, choose one of {', '.join(PRESETS)}")
    return preset


def model_presets(raw: object) -> tuple[str, ...]:
    """Validate membership, normalizing order so a reorder is a no-op at sync."""
    if not isinstance(raw, (list, tuple)) or not raw:
        raise ValueError("presets must be a nonempty list of routing views")
    for value in raw:
        check_preset(value)
    return tuple(name for name in PRESETS if name in raw)


def check_api(api: object) -> None:
    """Refuse a provider API no wire speaks.

    >>> check_api("soap")
    Traceback (most recent call last):
    ValueError: unknown provider api 'soap' — known: chat, responses
    """
    if not isinstance(api, str) or api not in PROVIDER_APIS:
        raise ValueError(
            f"unknown provider api {api!r} — known: {', '.join(sorted(PROVIDER_APIS))}",
        )


def check_request_params(params: Mapping[str, object]) -> None:
    """Refuse a request key llmbroker builds itself: merged, it would silently break the
    call — a moved model, a flipped streaming switch.

    >>> check_request_params({"model": "other"})
    Traceback (most recent call last):
    ValueError: request parameter 'model' is built by llmbroker and cannot be passed
    """
    for key in params:
        if key in RESERVED_BODY_KEYS:
            raise ValueError(
                f"request parameter {key!r} is built by llmbroker and cannot be passed",
            )


class LifecyclePhase(Enum):
    """The FSM label for one LLM's lifecycle, always derived from cooldown_until vs now."""

    AVAILABLE = "available"
    COOLING = "cooling"


@dataclass(frozen=True, slots=True)
class LLMState:
    """Snapshot of one LLM's live runtime state, built fresh on each read."""

    phase: LifecyclePhase = LifecyclePhase.AVAILABLE
    cooldown_until: datetime | None = None
    fail_count: int = 0


@dataclass(frozen=True, slots=True)
class KeyInfo:
    """Per-provider onboarding metadata for one ``api_key_ref``: a help blurb plus
    a free-form passthrough of whatever else the TOML ``[keys.REF]`` section holds —
    llmbroker has no taxonomy opinion on it."""

    api_key_ref: str
    help: str
    extra: dict[str, str]


def _weight_from_metadata(raw: object, name: str) -> float:
    """Read a stored weight, clamping instead of raising: a malformed row in a shared
    database must not take a running broker down at pool build. The file parser, where
    a human is looking, raises instead."""
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        if raw is not None:
            logger.warning("entry %s: ignoring non-numeric weight %r — using 0.0", name, raw)
        return 0.0
    weight = min(1.0, max(0.0, float(raw)))
    if weight != raw:
        logger.warning("entry %s: weight %r out of [0.0, 1.0] — clamped to %s", name, raw, weight)
    return weight


def _tool_params_from_metadata(raw: object, name: str) -> dict[str, object]:
    """Read stored tool parameters, dropping what no request may carry instead of raising,
    for the same reason a stored weight is clamped."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        logger.warning("entry %s: ignoring tool_params %r — not a table", name, raw)
        return {}
    kept = {str(key): value for key, value in raw.items() if key not in RESERVED_BODY_KEYS}
    if len(kept) != len(raw):
        dropped = sorted(set(raw) - set(kept))
        logger.warning("entry %s: ignoring tool_params %s — built by llmbroker", name, dropped)
    return kept


def _api_from_metadata(raw: object, name: str) -> str:
    """Read a stored provider API, falling back to the default instead of raising, for the
    same reason a stored weight is clamped."""
    if raw is None:
        return DEFAULT_API
    try:
        check_api(raw)
    except ValueError:
        logger.warning("entry %s: ignoring api %r — using %r", name, raw, DEFAULT_API)
        return DEFAULT_API
    return str(raw)


@dataclass(frozen=True, slots=True)
class LLMConfig:
    """Pure config for one LLM — no secret, safe to expose. ``from_preset`` says our
    curated preset supplied these parameters, and so is what a sync may replace."""

    name: str
    base_url: str
    model: str
    api_key_ref: str
    parallel: int | None = None
    from_preset: bool = False
    alias: str | None = None
    weight: float = 0.0
    # What the model needs on a request that carries tools, applied under the caller's
    # own parameters. Out of the hash: a mapping is not hashable, and identity is the name.
    tool_params: Mapping[str, object] = field(default_factory=dict, hash=False)
    api: str = DEFAULT_API
    presets: tuple[str, ...] = DEFAULT_PRESETS

    def __post_init__(self) -> None:
        check_api(self.api)
        object.__setattr__(self, "presets", model_presets(self.presets))
        check_request_params(self.tool_params)
        object.__setattr__(self, "tool_params", dict(self.tool_params))

    def to_metadata(self) -> dict[str, object]:
        """Structured optional config, serialized for the registry's JSON column.

        Only non-default values are stored, so a plain pool config stays empty.

        >>> LLMConfig(name="g", base_url="https://x/v1", model="m", api_key_ref="K").to_metadata()
        {}
        >>> followed = LLMConfig(name="g", base_url="u", model="m", api_key_ref="K", alias="opus")
        >>> followed.to_metadata()
        {'alias': 'opus'}
        >>> curated = LLMConfig(name="g", base_url="u", model="m", api_key_ref="K")
        >>> replace(curated, from_preset=True).to_metadata()
        {'from_preset': True}
        >>> LLMConfig(name="g", base_url="u", model="m", api_key_ref="K", weight=0.7).to_metadata()
        {'weight': 0.7}
        >>> replace(curated, tool_params={"reasoning_effort": "none"}).to_metadata()
        {'tool_params': {'reasoning_effort': 'none'}}
        >>> on_responses = replace(curated, api="responses")
        >>> on_responses.to_metadata()
        {'api': 'responses'}
        >>> LLMConfig.from_metadata(name="g", base_url="u", model="m", api_key_ref="K",
        ...                         metadata=on_responses.to_metadata()).api
        'responses'
        """
        metadata: dict[str, object] = {}
        if self.parallel is not None:
            metadata["parallel"] = self.parallel
        if self.from_preset:
            metadata["from_preset"] = True
        if self.alias is not None:
            metadata["alias"] = self.alias
        if self.weight:
            metadata["weight"] = self.weight
        if self.tool_params:
            metadata["tool_params"] = dict(self.tool_params)
        if self.api != DEFAULT_API:
            metadata["api"] = self.api
        if self.presets != DEFAULT_PRESETS:
            metadata["presets"] = list(self.presets)
        return metadata

    @classmethod
    def from_metadata(
        cls,
        *,
        name: str,
        base_url: str,
        model: str,
        api_key_ref: str,
        metadata: dict[str, object] | None,
    ) -> "LLMConfig":
        """Reconstruct from the core columns plus the JSON ``metadata`` blob."""
        metadata = metadata or {}
        raw_parallel = metadata.get("parallel")
        parallel = raw_parallel if isinstance(raw_parallel, int) else None
        raw_from_preset = metadata.get("from_preset")
        from_preset = raw_from_preset if isinstance(raw_from_preset, bool) else False
        raw_alias = metadata.get("alias")
        alias = raw_alias if isinstance(raw_alias, str) else None
        return cls(
            name=name,
            base_url=base_url,
            model=model,
            api_key_ref=api_key_ref,
            parallel=parallel,
            from_preset=from_preset,
            alias=alias,
            weight=_weight_from_metadata(metadata.get("weight"), name),
            tool_params=_tool_params_from_metadata(metadata.get("tool_params"), name),
            api=_api_from_metadata(metadata.get("api"), name),
            presets=model_presets(metadata.get("presets", DEFAULT_PRESETS)),
        )


@dataclass(frozen=True, slots=True)
class ModelList:
    """A set of entries and the key help that goes with them — read from a source,
    or produced by a merge. ``keys`` is keyed by ``api_key_ref``."""

    configs: list[LLMConfig] = field(default_factory=list)
    keys: dict[str, KeyInfo] = field(default_factory=dict)

    def for_preset(self, preset: str) -> "ModelList":
        """Only this view's models and the key help they need."""
        check_preset(preset)
        configs = [c for c in self.configs if preset in c.presets]
        refs = {c.api_key_ref for c in configs}
        return ModelList(configs, {k: v for k, v in self.keys.items() if k in refs})


@dataclass(frozen=True, slots=True)
class PendingKey:
    """One ``api_key_ref`` a synced model list wants and the secrets store does not have,
    with the entries it holds back inactive until it resolves."""

    api_key_ref: str
    help: str
    entry_names: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class DeclaredModels:
    """What ``direct=`` resolved to, what it could not, and where to get the keys.

    The help travels with the entries because nothing stores a declared model —
    there is no registry row for a later read to recover it from.
    """

    configs: tuple[LLMConfig, ...] = ()
    # Factory, not a plain default: mappingproxy is unhashable before 3.12, and
    # dataclasses reject an unhashable default outright.
    key_help: Mapping[str, str] = field(default_factory=lambda: _EMPTY_MAP)
    unresolved: Mapping[str, str] = field(default_factory=lambda: _EMPTY_MAP)


@dataclass(frozen=True, slots=True)
class SyncReport:
    """What one sync did, as raw facts — no severity verdict, the host derives that."""

    source: str
    applied: bool
    added: tuple[str, ...] = ()
    updated: tuple[str, ...] = ()
    removed: tuple[str, ...] = ()
    orphan_refs: tuple[str, ...] = ()
    pending_keys: tuple[PendingKey, ...] = ()
    active_before: int = 0
    active_after: int = 0


class CallStatus(Enum):
    """How one attempt ended. ``SUPERSEDED`` is neutral: a sibling answered first, so
    it proves neither success nor failure and feeds no routing signal."""

    OK = "ok"
    RATE_LIMITED = "rate_limited"
    UNAVAILABLE = "unavailable"
    ERROR = "error"
    SUPERSEDED = "superseded"


TokenCounts: TypeAlias = dict[str, int | dict[str, Any]]
"""Counts under the provider's own names, nested as the provider nests them. Not spelled
recursively: pydantic never finishes a schema for a self-referential alias."""


@dataclass(frozen=True, slots=True)
class Usage:
    """Token counts the provider reported for one call. ``None`` means unreported, never
    zero, and nothing is computed; ``extra`` holds every other count it named."""

    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    total_tokens: int | None = None
    extra: TokenCounts | None = None


@dataclass(frozen=True, slots=True)
class Call:
    """One call attempt, as the journal holds it. ``score`` is the newest host rating
    of this attempt and is filled on reads only — a rating is its own appended row,
    never a field the record was written with."""

    id: str
    llm_name: str
    operation: str | None
    trace_id: str | None
    status: CallStatus | None
    ts: datetime | None = None
    http_status: int | None = None
    latency_ms: int | None = None
    error_detail: str | None = None
    usage: Usage | None = None
    score: float | None = None
    scope: str | None = None
    cooldown_until: datetime | None = None
    # Set only where the caller's own budget ran out mid-attempt: the bound the
    # model failed to answer within, which is the only latency evidence it left.
    budget_ms: int | None = None


def to_utc(value: datetime, field: str) -> datetime:
    """Pin an instant to UTC; refuse a naive one rather than guess its zone.

    >>> from datetime import timedelta, timezone
    >>> to_utc(datetime(2030, 1, 1, 5, tzinfo=timezone(timedelta(hours=5))), "since")
    datetime.datetime(2030, 1, 1, 0, 0, tzinfo=datetime.timezone.utc)
    """
    if not isinstance(value, datetime):
        raise TypeError(f"{field} must be a datetime, got {type(value).__name__}")
    if value.tzinfo is None:
        raise ValueError(f"{field} must be timezone-aware, e.g. datetime.now(UTC)")
    return value.astimezone(UTC)


def with_utc_timestamps(call: "Call") -> "Call":
    """Stamp an unset ``ts`` and pin both journal instants to UTC.

    The write side of the same rule the read bound follows: these two fields are
    what the journal orders, windows, and expires by.
    """
    ts = to_utc(call.ts, "Call.ts") if call.ts is not None else datetime.now(UTC)
    cooldown = (
        to_utc(call.cooldown_until, "Call.cooldown_until")
        if call.cooldown_until is not None
        else None
    )
    return replace(call, ts=ts, cooldown_until=cooldown)


def check_limit(limit: int) -> None:
    """Reject a non-positive journal read limit — backends disagree on what one
    means, and pymongo reads ``limit=0`` as *no limit*."""
    if limit < 1:
        raise ValueError(f"limit must be >= 1, got {limit}")


def check_score(score: float) -> None:
    """Reject a quality score outside ``[0, 1]`` — the Wilson bound the optimizer
    derives from the window is only defined on that interval."""
    if not 0.0 <= score <= 1.0:
        raise ValueError(f"quality score must be within [0.0, 1.0], got {score}")


def check_weight(weight: float) -> None:
    """Reject a curated weight outside ``[0, 1]`` — it is a prior on the same scale as
    a host quality rating, and blends with one."""
    if not 0.0 <= weight <= 1.0:
        raise ValueError(f"weight must be within [0.0, 1.0], got {weight}")


def check_aliases(configs: "list[LLMConfig]") -> None:
    """Reject a registry carrying one alias twice. Enforced on every read, not just a
    file parse: a lookup returns the first match."""
    seen: set[str] = set()
    for cfg in configs:
        if cfg.alias is None:
            continue
        if cfg.alias in seen:
            raise ValueError(
                f"Registry: duplicate alias {cfg.alias!r} — an alias names exactly one entry",
            )
        seen.add(cfg.alias)


@dataclass(frozen=True, slots=True)
class LLMMetrics:
    """Per-LLM admin read-model derived from Call rows."""

    call_count: int
    last_status: CallStatus | None
    last_at: datetime | None


@dataclass(frozen=True, slots=True)
class LLMStats:
    """Per-LLM aggregate of call records over a time window.

    ``by_status`` holds only statuses actually seen, so "how many were not OK" is
    a subtraction from ``total``, not an assumption about the enum's shape.
    """

    total: int
    by_status: Mapping[CallStatus, int]
    first_at: datetime | None
    last_at: datetime | None
    last_status: CallStatus | None


@dataclass(frozen=True, slots=True)
class LLMSnapshot:
    """Frozen point-in-time materialization of one LLM: raw facts, no status enum.
    ``demoted_operations`` may contain ``None`` — the bucket for calls made with no
    ``operation=`` label."""

    config: LLMConfig
    disabled: bool
    has_key: bool
    cooldown_until: datetime | None
    demoted_operations: tuple[str | None, ...]
    metrics: LLMMetrics | None


@dataclass(frozen=True, slots=True)
class PoolHealth:
    """How much of the pool can actually serve a request, by provider.

    The unit is the ``api_key_ref``: two entries on one ref are one quota and one
    failure domain. ``missing_keys`` names only refs no managed entry can use.
    """

    providers_usable: int = 0
    providers_total: int = 0
    missing_keys: tuple[PendingKey, ...] = ()

    @property
    def degraded(self) -> bool:
        """One usable provider is a single quota with nothing to fail over to. A
        registry that pools nothing has no pool to degrade."""
        return bool(self.providers_total) and self.providers_usable < _MIN_USABLE_PROVIDERS


@dataclass(frozen=True, slots=True)
class PoolSnapshot(Mapping[str, LLMSnapshot]):
    """Point-in-time view of the whole pool. Iterate it like a dict of
    ``name -> LLMSnapshot``; the properties describe the pool as a whole and come
    from the same measurement the degradation alarm uses."""

    _llms: Mapping[str, LLMSnapshot]
    _health: PoolHealth
    _direct_missing_keys: tuple[PendingKey, ...] = ()
    _direct_unresolved: Mapping[str, str] = field(default_factory=lambda: _EMPTY_MAP)

    @property
    def providers_usable(self) -> int:
        return self._health.providers_usable

    @property
    def providers_total(self) -> int:
        return self._health.providers_total

    @property
    def missing_keys(self) -> tuple[PendingKey, ...]:
        return self._health.missing_keys

    @property
    def direct_missing_keys(self) -> tuple[PendingKey, ...]:
        """Refs the host's own ``direct``-reachable models want and cannot resolve.
        Kept apart from ``missing_keys``, which counts the pool's failover capacity —
        a model that is never routed can neither degrade nor repair it."""
        return self._direct_missing_keys

    @property
    def direct_unresolved(self) -> Mapping[str, str]:
        """Handles ``direct=`` declared and could not resolve, each with why. A typo in
        one alias is visible here without making a call, and fails nothing else."""
        return self._direct_unresolved

    @property
    def degraded(self) -> bool:
        return self._health.degraded

    def __getitem__(self, name: str) -> LLMSnapshot:
        return self._llms[name]

    def __iter__(self) -> Iterator[str]:
        return iter(self._llms)

    def __len__(self) -> int:
        return len(self._llms)


@runtime_checkable
class AsyncResourceProtocol(Protocol):
    """Lifecycle capability for any backend that holds an open resource.

    Orthogonal to a backend's data contract. ``aclose()`` is idempotent.
    """

    async def aclose(self) -> None: ...
