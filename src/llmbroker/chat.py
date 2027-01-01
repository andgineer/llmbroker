"""The call primitives every wire shares: posting, SSE reading, error mapping and retry
parsing. The resolved key is passed in, never read off the config."""

import json
from collections.abc import AsyncIterator, Iterator, Mapping
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

from llmbroker.exceptions import (
    AuthError,
    InvalidProviderResponseError,
    ProviderError,
    RateLimitError,
)
from llmbroker.http_status import is_auth_failure, is_rate_limit
from llmbroker.models import LLMConfig, Usage
from llmbroker.wire.protocol import Wire, wire_for

HTTP_TIMEOUT = 60.0
_BODY_SNIPPET = 300


def retry_after_seconds(headers: Mapping[str, str], default_sec: int) -> int:
    """Parse ``Retry-After`` as either delay-seconds or an HTTP-date, per RFC 9110."""
    raw = headers.get("Retry-After")
    if raw is None:
        return default_sec
    try:
        return int(raw)
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(raw)
    except (TypeError, ValueError, OverflowError):
        return default_sec
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max(0, int((when - datetime.now(UTC)).total_seconds()))


def provider_error(status: int, detail: str, headers: Mapping[str, str]) -> ProviderError:
    """Map an error HTTP status onto the provider-error hierarchy — the one mapping
    both call paths use, so a pooled call and a direct one report the same failure
    as the same type."""
    if is_auth_failure(status):
        return AuthError(f"provider rejected the key (HTTP {status})", status=status, detail=detail)
    if is_rate_limit(status):
        retry_after = None
        if headers.get("Retry-After") is not None:
            retry_after = retry_after_seconds(headers, 0)
        return RateLimitError(
            f"provider rate-limited or unavailable (HTTP {status})",
            status=status,
            detail=detail,
            retry_after=retry_after,
        )
    return ProviderError(f"provider returned HTTP {status}", status=status, detail=detail)


def make_client(timeout: float = HTTP_TIMEOUT) -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=timeout)


@asynccontextmanager
async def _resolve_client(
    client: httpx.AsyncClient | None,
) -> AsyncIterator[httpx.AsyncClient]:
    """Yield the caller's shared client untouched, or an ephemeral one closed on exit."""
    if client is not None:
        yield client
    else:
        async with make_client() as ephemeral:
            yield ephemeral


def _invalid_body(
    model: str,
    snippet: str,
    usage: Usage | None = None,
) -> InvalidProviderResponseError:
    return InvalidProviderResponseError(
        f"{model}: HTTP 200 body is not a completion its wire can parse",
        model=model,
        detail=snippet[:_BODY_SNIPPET],
        usage=usage,
    )


def _invalid_stream(
    model: str,
    detail: str,
    usage: Usage | None = None,
) -> InvalidProviderResponseError:
    return InvalidProviderResponseError(
        f"{model}: HTTP 200 body is not an SSE stream its wire can parse",
        model=model,
        detail=detail[:_BODY_SNIPPET],
        usage=usage,
    )


NO_DELTA = "the stream ended without a text delta"
_NO_ANSWER = "no text and no tool calls"


def empty_answer_error(
    model: str,
    detail: str,
    usage: Usage | None = None,
) -> InvalidProviderResponseError:
    """A 200 that parses as a chat completion and carries no answer at all. The same
    type an unusable body raises, because the disposal is the same: fail over, or
    raise where there is nothing to fail over to."""
    return InvalidProviderResponseError(
        f"{model}: HTTP 200 completion carried no text and no tool calls",
        model=model,
        detail=detail[:_BODY_SNIPPET],
        usage=usage,
    )


# A length cut is normal, Z.ai's context-window overflow included: the pool sends no token
# cap, so it is the request outgrowing the provider's own limit, which failover would repeat.
NORMAL_FINISHES = frozenset(
    {"stop", "tool_calls", "function_call", "length", "model_context_window_exceeded"},
)


def unfinished_answer_error(
    model: str,
    reason: str | None,
    usage: Usage | None = None,
) -> InvalidProviderResponseError | None:
    """The failure a pooled answer is when its provider stopped it abnormally, else ``None``.

    >>> unfinished_answer_error("m", "stop"), unfinished_answer_error("m", None)
    (None, None)
    >>> unfinished_answer_error("m", "LENGTH") is None
    True
    >>> unfinished_answer_error("m", "content_filter").detail
    'finish_reason=content_filter'
    """
    if reason is None or reason.lower() in NORMAL_FINISHES:
        return None
    return InvalidProviderResponseError(
        f"{model}: the provider ended the answer abnormally (finish_reason={reason})",
        model=model,
        detail=f"finish_reason={reason}"[:_BODY_SNIPPET],
        usage=usage,
    )


def _parse_completion(
    data: Any,
    model: str,
    wire: Wire,
) -> tuple[str, list[dict] | None, Usage | None, str | None]:
    """Pull (content, tool_calls, usage, finish reason) out of a decoded completion body.
    The caught set is deliberately broad: an escape here reaches the caller raw and skips
    failover."""
    try:
        content, tool_calls, usage, reason = wire.parse_completion(data)
    except (ArithmeticError, AttributeError, KeyError, IndexError, TypeError, ValueError) as exc:
        raise _invalid_body(model, str(data), wire.parse_usage(data)) from exc
    if not content and not tool_calls:
        raise empty_answer_error(model, f"{_NO_ANSWER}: {data}", usage)
    return content, tool_calls, usage, reason


def _decoded_body(resp: httpx.Response, model: str) -> Any:
    try:
        return resp.json()
    except ValueError as exc:
        raise _invalid_body(model, resp.text) from exc


def completion_from_response(
    resp: httpx.Response,
    model: str,
    wire: Wire,
) -> tuple[str, list[dict] | None, Usage | None]:
    """Decode a successful completion response and pull its parts out. Anything the
    schema does not admit raises ``InvalidProviderResponseError``, so no caller of a 200
    sees a raw decoding error."""
    content, tool_calls, usage, _ = _parse_completion(_decoded_body(resp, model), model, wire)
    return content, tool_calls, usage


async def call_provider(  # noqa: PLR0913
    config: LLMConfig,
    api_key: str,
    messages: list[dict],
    tools: list[dict] | None,
    *,
    client: httpx.AsyncClient | None = None,
    timeout: float | None = None,
    params: Mapping[str, object] | None = None,
) -> tuple[str, list[dict] | None, Usage | None]:
    """POST a pooled completion and return (content, tool_calls, usage); an abnormal stop
    raises like a malformed body. A passed ``client`` is reused and never closed here;
    ``timeout`` bounds this one request, overriding the client's own."""
    wire = wire_for(config.api)
    url, headers, body = wire.build_request(
        config.base_url,
        config.model,
        api_key,
        messages,
        tools,
        params=params,
        tool_params=config.tool_params,
    )
    async with _resolve_client(client) as active:
        if timeout is None:
            resp = await active.post(url, headers=headers, json=body)
        else:
            resp = await active.post(url, headers=headers, json=body, timeout=timeout)
        resp.raise_for_status()
    content, tool_calls, usage, reason = _parse_completion(
        _decoded_body(resp, config.name),
        config.name,
        wire,
    )
    if (unfinished := unfinished_answer_error(config.name, reason, usage)) is not None:
        raise unfinished
    return content, tool_calls, usage


_SSE_DATA_PREFIX = "data:"
_SSE_DONE = "[DONE]"


def _sse_payload(raw: str) -> str | None:
    """What one SSE line carries after ``data:``, or ``None`` for any other line.

    >>> _sse_payload(" data: [DONE] "), _sse_payload(": keep-alive")
    ('[DONE]', None)
    """
    line = raw.strip()
    if not line.startswith(_SSE_DATA_PREFIX):
        return None
    return line[len(_SSE_DATA_PREFIX) :].strip()


def _sse_object(payload: str) -> dict | None:
    """A payload decoded, or ``None`` where it is not a JSON object — every consumer
    here may assume an object, so a scalar, an array or garbage is skipped.

    >>> _sse_object('{"a": 1}'), _sse_object("[1]"), _sse_object("{oops")
    ({'a': 1}, None, None)
    """
    try:
        decoded = json.loads(payload)
    except json.JSONDecodeError:
        return None
    return decoded if isinstance(decoded, dict) else None


def _no_chat_chunks(resp: httpx.Response, model: str) -> InvalidProviderResponseError:
    return _invalid_stream(
        model,
        f"content-type={resp.headers.get('content-type', '')!r}, no chat-completion chunks decoded",
    )


async def aiter_sse_chunks(response: httpx.Response) -> AsyncIterator[dict]:
    """Yield decoded JSON objects from an SSE stream body;
    ``data: [DONE]`` ends it."""
    async for raw in response.aiter_lines():
        payload = _sse_payload(raw)
        if payload == _SSE_DONE:
            return
        if payload is not None and (chunk := _sse_object(payload)) is not None:
            yield chunk


def iter_sse_chunks(response: httpx.Response) -> Iterator[dict]:
    """The synchronous twin of ``aiter_sse_chunks``."""
    for raw in response.iter_lines():
        payload = _sse_payload(raw)
        if payload == _SSE_DONE:
            return
        if payload is not None and (chunk := _sse_object(payload)) is not None:
            yield chunk


async def aiter_chat_chunks(resp: httpx.Response, model: str, wire: Wire) -> AsyncIterator[dict]:
    """Yield the decoded objects of a streamed body. A body decoding no chunk of its wire
    raises on exhaustion; an answer with no delta is a separate verdict its consumer
    reaches, not a body that is not a stream."""
    completions = 0
    async for chunk in aiter_sse_chunks(resp):
        completions += wire.is_chunk(chunk)
        yield chunk
    if not completions:
        raise _no_chat_chunks(resp, model)


def iter_chat_chunks(resp: httpx.Response, model: str, wire: Wire) -> Iterator[dict]:
    """The synchronous twin of ``aiter_chat_chunks``."""
    completions = 0
    for chunk in iter_sse_chunks(resp):
        completions += wire.is_chunk(chunk)
        yield chunk
    if not completions:
        raise _no_chat_chunks(resp, model)


def parse_stream_chunk(
    chunk: dict,
    model: str,
    wire: Wire,
) -> tuple[str, Usage | None, str | None]:
    """Pull (delta, usage, finish reason) out of one stream chunk. The caught set is
    deliberately broad: an escape here reaches the caller raw and skips failover."""
    try:
        return wire.parse_stream_chunk(chunk)
    except (ArithmeticError, AttributeError, KeyError, IndexError, TypeError, ValueError) as exc:
        raise _invalid_stream(model, str(chunk), wire.parse_usage(chunk)) from exc
