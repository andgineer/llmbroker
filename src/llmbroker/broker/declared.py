"""The models a host declares with ``direct=``: what they may be called, and finding one."""

from collections.abc import Mapping

from llmbroker.exceptions import PoolModelError, UnknownModelError
from llmbroker.models import LLMConfig


def check_overlay(stored: list[LLMConfig], declared: list[LLMConfig]) -> None:
    """A model declared in code must not claim a handle the registry already uses.

    Two sources for one name is the case a registry's own uniqueness rules cannot
    see, so it is named here — with both sides, since the only fix is to drop one.
    """
    names = {c.name for c in stored}
    aliases = {c.alias for c in stored if c.alias is not None}
    seen_names: set[str] = set()
    seen_aliases: set[str] = set()
    for cfg in declared:
        # The alias first: it is the word the caller actually typed, while a name
        # resolved from it carries a model version they never saw.
        if cfg.alias is not None and cfg.alias in seen_aliases:
            raise ValueError(
                f"direct= declares the alias {cfg.alias!r} twice — an alias names"
                " exactly one entry",
            )
        if cfg.name in seen_names:
            raise ValueError(
                f"direct= declares {cfg.name!r} twice — drop one of the two entries",
            )
        if cfg.name in names:
            raise ValueError(
                f"direct= declares {cfg.name!r}, and the registry already carries an"
                " entry of that name — drop one of the two declarations",
            )
        if cfg.alias is not None:
            if cfg.alias in aliases:
                raise ValueError(
                    f"direct= declares the alias {cfg.alias!r}, and the registry already"
                    " carries an entry with it — an alias names exactly one entry",
                )
            seen_aliases.add(cfg.alias)
        seen_names.add(cfg.name)


_POOL_MODEL_HINT = (
    "pool models are anonymous — reach them with ask()/chat()/stream(), which route and"
    " learn; declare the model with direct=[...] if you need to call it by name"
)


def find_declared(
    stored: list[LLMConfig],
    declared: list[LLMConfig],
    unresolved: Mapping[str, str],
    alias: str | None,
    name: str | None,
) -> LLMConfig:
    """Resolve one model declared with ``direct=`` from exactly one of the two keyspaces.

    A miss whose string exists in the *other* keyspace, or in the pool, says so —
    those are one typo and one wrong expectation apart at a call site.
    """
    if alias is not None:
        return _by_alias(stored, declared, unresolved, alias)
    for cfg in declared:
        if cfg.name == name:
            return cfg
    if any(c.alias == name for c in declared):
        raise UnknownModelError(
            f"no declared model named {name!r}; a declared model with this alias exists"
            f" — call direct({name!r})",
        )
    if any(c.name == name for c in stored):
        raise PoolModelError(f"{name!r} is a preset-managed pool model: {_POOL_MODEL_HINT}")
    raise UnknownModelError(f"no model named {name!r} was declared with direct=")


def _by_alias(
    stored: list[LLMConfig],
    declared: list[LLMConfig],
    unresolved: Mapping[str, str],
    alias: str,
) -> LLMConfig:
    """The declared model this alias names, or why there is none — a handle the paid
    catalog could not resolve included, which is the one miss that is not a typo."""
    for cfg in declared:
        if cfg.alias == alias:
            return cfg
    if alias in unresolved:
        raise UnknownModelError(unresolved[alias])
    if any(c.name == alias for c in declared):
        raise UnknownModelError(
            f"no declared model with alias {alias!r}; a declared model with this name"
            f" exists — call direct(name={alias!r})",
        )
    if any(c.name == alias for c in stored):
        # The pre-alias call shape: direct() took a name, and a pool name at that.
        # Sending it to direct(name=...) first would only spend an error saying so.
        raise PoolModelError(f"{alias!r} is a preset-managed pool model: {_POOL_MODEL_HINT}")
    raise UnknownModelError(f"no model was declared with alias {alias!r}")
