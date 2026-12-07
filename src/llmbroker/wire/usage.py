"""Token counts as every wire reports them, reduced to what the journal can store."""

import math

from llmbroker.models import Usage

_MAX_INT64 = 2**63 - 1


def token_count(value: object) -> int | None:
    """One reported token count, or ``None`` when it is not one the journal can
    store: a non-number, a fraction, or a magnitude past a 64-bit column — keeping
    that last one loses the whole row on insert (``1e400`` decodes to ``inf``).

    >>> token_count(7), token_count("12"), token_count(float("inf")), token_count(10**30)
    (7, None, None, None)
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float) and (not math.isfinite(value) or value != int(value)):
        return None
    return int(value) if -_MAX_INT64 - 1 <= value <= _MAX_INT64 else None


def usage_from(raw: object, *, prompt: str, completion: str) -> Usage | None:
    """A provider's usage object under its own names for the prompt and completion counts.

    >>> usage_from({"input_tokens": 3, "output_tokens": 4, "total_tokens": 7, "cached": 1},
    ...            prompt="input_tokens", completion="output_tokens")
    Usage(prompt_tokens=3, completion_tokens=4, total_tokens=7, extra={'cached': 1})
    """
    if not isinstance(raw, dict):
        return None
    known = {prompt, completion, "total_tokens"}
    extra = {
        k: count for k, v in raw.items() if k not in known and (count := token_count(v)) is not None
    }
    return Usage(
        prompt_tokens=token_count(raw.get(prompt)),
        completion_tokens=token_count(raw.get(completion)),
        total_tokens=token_count(raw.get("total_tokens")),
        extra=extra or None,
    )
