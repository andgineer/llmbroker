"""The ``/chat/completions`` wire — the shape every caller already writes, sent verbatim."""

from collections.abc import Mapping
from typing import Any

from llmbroker.models import Usage, check_request_params
from llmbroker.wire.usage import usage_from

_CHAT_PATH = "/chat/completions"


def build_chat_request(  # noqa: PLR0913
    base_url: str,
    model: str,
    api_key: str,
    messages: list[dict],
    tools: list[dict] | None = None,
    *,
    stream: bool = False,
    params: Mapping[str, object] | None = None,
    tool_params: Mapping[str, object] | None = None,
) -> tuple[str, dict[str, str], dict[str, Any]]:
    """Return (url, headers, json_body) for an OpenAI-compatible chat completion.

    ``tool_params`` (what the model needs with tools) land only when ``tools`` do, and the
    caller's own ``params`` land last; a key this builder owns is refused in either.

    >>> url, headers, body = build_chat_request("https://x/v1", "m", "k", [], stream=True)
    >>> url
    'https://x/v1/chat/completions'
    >>> body["stream"], body["stream_options"]
    (True, {'include_usage': True})
    >>> build_chat_request("https://x/v1", "m", "k", [], params={"model": "other"})
    Traceback (most recent call last):
    ValueError: request parameter 'model' is built by llmbroker and cannot be passed
    """
    body: dict[str, Any] = {"model": model, "messages": messages}
    if tools:
        body["tools"] = tools
        body["tool_choice"] = "auto"
    if stream:
        body["stream"] = True
        body["stream_options"] = {"include_usage": True}
    check_request_params(tool_params or {})
    check_request_params(params or {})
    if tools:
        body.update(tool_params or {})
    body.update(params or {})
    return (
        f"{base_url}{_CHAT_PATH}",
        {"Authorization": f"Bearer {api_key}"},
        body,
    )


def message_from_response(data: dict) -> dict:
    """Extract the assistant message object from a chat-completion response body."""
    return data["choices"][0]["message"]


def parse_usage(obj: object) -> Usage | None:
    """The token counts of a completion body or a stream chunk, whatever its shape."""
    raw = obj.get("usage") if isinstance(obj, dict) else None
    return usage_from(raw, prompt="prompt_tokens", completion="completion_tokens")


def parse_tool_calls(message: dict) -> list[dict] | None:
    """Extract the raw ``tool_calls`` list from an assistant message, verbatim."""
    tool_calls = message.get("tool_calls")
    if not tool_calls:
        return None
    return tool_calls


def finish_reason(data: dict) -> str | None:
    """The stop reason a completion body or a stream chunk reports, ``None`` when it has none.

    >>> finish_reason({"choices": [{"delta": {}, "finish_reason": "length"}]})
    'length'
    >>> finish_reason({"choices": [], "usage": {}}), finish_reason({"choices": [{}]})
    (None, None)
    """
    choices = data.get("choices") or []
    if not choices:
        return None
    reason = choices[0].get("finish_reason")
    return reason if isinstance(reason, str) and reason else None


def _stream_delta(chunk: dict) -> str:
    """Text delta carried by one OpenAI-compatible stream chunk (``""`` when none).

    >>> _stream_delta({"choices": [{"delta": {"content": "Hi"}}]})
    'Hi'
    >>> _stream_delta({"choices": [], "usage": {"total_tokens": 3}})
    ''
    """
    choices = chunk.get("choices") or []
    if not choices:
        return ""
    return str(choices[0].get("delta", {}).get("content") or "")


def parse_completion(data: Any) -> tuple[str, list[dict] | None, Usage | None, str | None]:
    """Pull (content, tool_calls, usage, finish reason) out of a chat-completion body."""
    message = message_from_response(data)
    return (
        str(message.get("content") or ""),
        parse_tool_calls(message),
        parse_usage(data),
        finish_reason(data),
    )


def is_chunk(obj: dict) -> bool:
    """``choices`` is what makes an SSE object a chunk; a usage-only chunk carries it empty."""
    return "choices" in obj


def parse_stream_chunk(obj: dict) -> tuple[str, Usage | None, str | None]:
    """Pull (delta, usage, finish reason) out of one stream chunk, raising on an error the
    provider reports in its place."""
    if error := obj.get("error"):
        raise ValueError(f"the provider reported an error in the stream: {error}")
    return _stream_delta(obj), parse_usage(obj), finish_reason(obj)


class ChatCompletions:
    """The ``Wire`` for an OpenAI-compatible chat-completions endpoint."""

    build_request = staticmethod(build_chat_request)
    parse_completion = staticmethod(parse_completion)
    parse_usage = staticmethod(parse_usage)
    is_chunk = staticmethod(is_chunk)
    parse_stream_chunk = staticmethod(parse_stream_chunk)


CHAT_COMPLETIONS = ChatCompletions()
