"""The OpenAI Responses wire: a chat-completions-shaped request translated to
``/responses``, and its answer translated back."""

from collections.abc import Mapping
from typing import Any

from llmbroker.models import Usage, check_request_params
from llmbroker.wire.usage import usage_from

_RESPONSES_PATH = "/responses"
_INSTRUCTION_ROLES = frozenset({"system", "developer"})
_BUILT_HERE = ("input", "instructions")
_TOKEN_CAPS = ("max_tokens", "max_completion_tokens")
_NESTED = frozenset({"text", "reasoning"})


def _check_built_here(params: Mapping[str, object]) -> None:
    check_request_params(params)
    for key in _BUILT_HERE:
        if key in params:
            raise ValueError(
                f"request parameter {key!r} is built by llmbroker and cannot be passed",
            )
    for key in _NESTED:
        if key in params and not isinstance(params[key], dict):
            raise ValueError(f"request parameter {key!r} must be an object on this API")


def _text_of(content: object) -> str:
    """The text a message carries, whether a string or a list of content parts."""
    if isinstance(content, list):
        return "".join(
            str(part.get("text") or "")
            for part in content
            if isinstance(part, dict) and part.get("type") == "text"
        )
    return "" if content is None else str(content)


def _part(part: object, text_type: str) -> object:
    """One chat content part as a Responses one; a part of no known type is sent as is."""
    if not isinstance(part, dict):
        return part
    if part.get("type") == "text":
        return {"type": text_type, "text": part.get("text", "")}
    if part.get("type") == "image_url":
        image = part.get("image_url")
        source = image if isinstance(image, dict) else {"url": image}
        converted = {"type": "input_image", "image_url": source.get("url")}
        if source.get("detail"):
            converted["detail"] = source["detail"]
        return converted
    return part


def _message_item(role: str, content: object) -> dict:
    # An assistant turn fed back is the model's own output, which Responses types as such.
    text_type = "output_text" if role == "assistant" else "input_text"
    if isinstance(content, list):
        return {"role": role, "content": [_part(part, text_type) for part in content]}
    return {"role": role, "content": "" if content is None else str(content)}


def _input_items(messages: list[dict]) -> tuple[str | None, list[dict]]:
    """``(instructions, input)`` for a chat message list.

    >>> _input_items([{"role": "system", "content": "be brief"},
    ...               {"role": "tool", "tool_call_id": "c1", "content": "4"}])
    ('be brief', [{'type': 'function_call_output', 'call_id': 'c1', 'output': '4'}])
    """
    instructions: list[str] = []
    items: list[dict] = []
    for message in messages:
        role = str(message.get("role") or "user")
        if role in _INSTRUCTION_ROLES:
            instructions.append(_text_of(message.get("content")))
        elif role == "tool":
            items.append(
                {
                    "type": "function_call_output",
                    "call_id": message.get("tool_call_id"),
                    "output": _text_of(message.get("content")),
                },
            )
        else:
            calls = message.get("tool_calls") or []
            if message.get("content") or not calls:
                items.append(_message_item(role, message.get("content")))
            items.extend(
                {
                    "type": "function_call",
                    "call_id": call.get("id"),
                    "name": call.get("function", {}).get("name"),
                    "arguments": call.get("function", {}).get("arguments") or "{}",
                }
                for call in calls
            )
    return ("\n\n".join(instructions) if instructions else None), items


def _tool(tool: dict) -> dict:
    if tool.get("type") == "function" and isinstance(tool.get("function"), dict):
        return {"type": "function", **tool["function"]}
    return tool


def _translated(params: Mapping[str, object]) -> dict[str, object]:
    """Chat-completions parameters under their Responses names; the rest verbatim.

    >>> _translated({"max_tokens": 9, "reasoning_effort": "low", "seed": 1})
    {'max_output_tokens': 9, 'reasoning': {'effort': 'low'}, 'seed': 1}
    >>> _translated({"response_format": {"type": "json_object"}, "verbosity": "low"})
    {'text': {'format': {'type': 'json_object'}, 'verbosity': 'low'}}
    """
    out: dict[str, Any] = {}
    for key, value in params.items():
        if key == "response_format" and isinstance(value, dict):
            if value.get("type") == "json_schema":
                schema = value.get("json_schema")
                text_format = {
                    "type": "json_schema",
                    **(schema if isinstance(schema, dict) else {}),
                }
            else:
                text_format = {"type": value.get("type")}
            out.setdefault("text", {})["format"] = text_format
        elif key == "verbosity":
            out.setdefault("text", {})["verbosity"] = value
        elif key in _TOKEN_CAPS:
            out["max_output_tokens"] = value
        elif key == "reasoning_effort":
            out.setdefault("reasoning", {})["effort"] = value
        elif key == "tool_choice" and isinstance(value, dict) and "function" in value:
            out["tool_choice"] = {"type": "function", **value["function"]}
        else:
            _merge(out, {key: value})
    return out


def _merge(body: dict[str, Any], translated: Mapping[str, Any]) -> None:
    """Lay ``translated`` over ``body``; ``text`` and ``reasoning`` merge key by key, since
    several chat parameters land in each."""
    for key, value in translated.items():
        current = body.get(key)
        if key in _NESTED and isinstance(value, dict):
            body[key] = {**(current if isinstance(current, dict) else {}), **value}
        else:
            body[key] = value


def build_request(  # noqa: PLR0913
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
    """Return (url, headers, json_body) for a Responses call; parameters land as on chat.

    >>> url, _, body = build_request("https://x/v1", "m", "k", [], stream=True)
    >>> url, body
    ('https://x/v1/responses', {'model': 'm', 'input': [], 'store': False, 'stream': True})
    """
    _check_built_here(tool_params or {})
    _check_built_here(params or {})
    instructions, items = _input_items(messages)
    body: dict[str, Any] = {"model": model, "input": items, "store": False}
    if instructions is not None:
        body["instructions"] = instructions
    if tools:
        body["tools"] = [_tool(tool) for tool in tools]
        body["tool_choice"] = "auto"
    if stream:
        body["stream"] = True
    if tools:
        _merge(body, _translated(tool_params or {}))
    _merge(body, _translated(params or {}))
    return (
        f"{base_url}{_RESPONSES_PATH}",
        {"Authorization": f"Bearer {api_key}"},
        body,
    )


def _finish(response: dict, *, called: bool) -> str | None:
    """A response's status in the chat-completions finish vocabulary.

    >>> _finish({"status": "completed"}, called=True)
    'tool_calls'
    >>> _finish({"status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}},
    ...         called=False)
    'length'
    >>> _finish({"status": "incomplete", "incomplete_details": {"reason": "content_filter"}},
    ...         called=False), _finish({"status": "failed"}, called=False)
    ('content_filter', 'failed')
    """
    status = response.get("status")
    if status == "completed":
        return "tool_calls" if called else "stop"
    if status == "incomplete":
        reason = (response.get("incomplete_details") or {}).get("reason")
        if reason == "max_output_tokens":
            return "length"
        return reason if isinstance(reason, str) and reason else "incomplete"
    return status if isinstance(status, str) and status else None


def parse_usage(obj: object) -> Usage | None:
    """The token counts of a Responses body, or of a stream event carrying one, whatever
    its shape."""
    response = obj.get("response", obj) if isinstance(obj, dict) else None
    raw = response.get("usage") if isinstance(response, dict) else None
    return usage_from(raw, prompt="input_tokens", completion="output_tokens")


def _tool_calls(output: list) -> list[dict]:
    return [
        {
            "id": item["call_id"],
            "type": "function",
            "function": {"name": item["name"], "arguments": item.get("arguments") or "{}"},
        }
        for item in output
        if item.get("type") == "function_call"
    ]


def parse_completion(data: Any) -> tuple[str, list[dict] | None, Usage | None, str | None]:
    """Pull (content, tool_calls, usage, finish) out of a Responses body.

    >>> parse_completion({"status": "completed", "output": [
    ...     {"type": "message", "content": [{"type": "output_text", "text": "hi"}]}]})
    ('hi', None, None, 'stop')
    """
    output = data["output"]
    if not isinstance(output, list):
        raise TypeError("output is not a list")
    content = "".join(
        str(part.get("text") or "")
        for item in output
        if item.get("type") == "message"
        for part in item.get("content") or []
        if part.get("type") == "output_text"
    )
    calls = _tool_calls(output)
    return content, calls or None, parse_usage(data), _finish(data, called=bool(calls))


_TERMINAL_EVENTS = frozenset({"response.completed", "response.incomplete", "response.failed"})


def is_chunk(obj: dict) -> bool:
    """Every Responses stream event is typed ``response.*``; a bare ``error`` is not one."""
    kind = obj.get("type")
    return isinstance(kind, str) and kind.startswith("response.")


def parse_stream_chunk(obj: dict) -> tuple[str, Usage | None, str | None]:
    """Pull (delta, usage, finish) out of one stream event.

    >>> parse_stream_chunk({"type": "response.output_text.delta", "delta": "Hi"})
    ('Hi', None, None)
    >>> parse_stream_chunk({"type": "error", "message": "overloaded"})
    ('', None, 'error')
    """
    kind = obj.get("type")
    if kind == "response.output_text.delta":
        return str(obj.get("delta") or ""), None, None
    if kind in _TERMINAL_EVENTS:
        response = obj["response"]
        output = response.get("output") or []
        return "", parse_usage(obj), _finish(response, called=bool(_tool_calls(output)))
    if kind == "error":
        return "", None, "error"
    return "", None, None


class Responses:
    """The ``Wire`` for OpenAI's Responses API."""

    build_request = staticmethod(build_request)
    parse_completion = staticmethod(parse_completion)
    parse_usage = staticmethod(parse_usage)
    is_chunk = staticmethod(is_chunk)
    parse_stream_chunk = staticmethod(parse_stream_chunk)


RESPONSES = Responses()
