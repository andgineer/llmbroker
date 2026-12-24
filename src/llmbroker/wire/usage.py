"""Token counts as every wire reports them, reduced to what the journal can store."""

import math

from llmbroker.models import TokenCounts, Usage

_MAX_INT64 = 2**63 - 1
_MAX_DEPTH = 8


def token_count(value: object) -> int | None:
    """One reported token count, or ``None`` when it is not one the journal can store: a
    non-number, a fraction, a negative, or a magnitude past a 64-bit column — keeping
    that last one loses the whole row on insert (``1e400`` decodes to ``inf``).

    >>> token_count(7), token_count(0), token_count("12"), token_count(-1), token_count(10**30)
    (7, 0, None, None, None)
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float) and (not math.isfinite(value) or value != int(value)):
        return None
    return int(value) if 0 <= value <= _MAX_INT64 else None


def _counts(raw: dict, depth: int = 1) -> TokenCounts | None:
    """The valid counts of one mapping, or ``None`` where it holds none. An unprintable
    name is dropped because PostgreSQL JSONB refuses NUL and would lose the row."""
    if depth > _MAX_DEPTH:
        return None
    kept: TokenCounts = {}
    for name, value in raw.items():
        if not name.isprintable():
            continue
        count = _counts(value, depth + 1) if isinstance(value, dict) else token_count(value)
        if count is not None:
            kept[name] = count
    return kept or None


def usage_from(raw: object, *, prompt: str, completion: str) -> Usage | None:
    """A provider's usage object under its own names for the prompt and completion counts,
    ``None`` where it holds no valid count.

    >>> usage_from({"input_tokens": 3, "output_tokens": 4, "total_tokens": 7,
    ...             "output_tokens_details": {"reasoning_tokens": 2}},
    ...            prompt="input_tokens", completion="output_tokens")  # doctest: +ELLIPSIS
    Usage(prompt_tokens=3, ..., extra={'output_tokens_details': {'reasoning_tokens': 2}})
    """
    if not isinstance(raw, dict):
        return None
    known = {prompt, completion, "total_tokens"}
    usage = Usage(
        prompt_tokens=token_count(raw.get(prompt)),
        completion_tokens=token_count(raw.get(completion)),
        total_tokens=token_count(raw.get("total_tokens")),
        extra=_counts({k: v for k, v in raw.items() if k not in known}),
    )
    return None if usage == Usage() else usage


def merge_usage(earlier: Usage | None, later: Usage | None) -> Usage | None:
    """Two cumulative reports of one stream as one: the later value of each count stands,
    and one it omits keeps the earlier. Never adds, and mutates neither.

    >>> merge_usage(Usage(prompt_tokens=3, total_tokens=4), Usage(total_tokens=9))
    Usage(prompt_tokens=3, completion_tokens=None, total_tokens=9, extra=None)
    """
    if earlier is None or later is None:
        return later or earlier
    return Usage(
        prompt_tokens=_latest(earlier.prompt_tokens, later.prompt_tokens),
        completion_tokens=_latest(earlier.completion_tokens, later.completion_tokens),
        total_tokens=_latest(earlier.total_tokens, later.total_tokens),
        extra=_merge_counts(earlier.extra or {}, later.extra or {}) or None,
    )


def _latest(earlier: int | None, later: int | None) -> int | None:
    return earlier if later is None else later


def _merge_counts(earlier: TokenCounts, later: TokenCounts) -> TokenCounts:
    merged = dict(earlier)
    for name, value in later.items():
        was = merged.get(name)
        both = isinstance(was, dict) and isinstance(value, dict)
        merged[name] = _merge_counts(was, value) if both else value
    return merged
