"""One provider API, as the call path sees it: five functions behind one caller shape."""

from collections.abc import Mapping
from typing import Any, Protocol

from llmbroker.models import Usage, check_api
from llmbroker.wire.chat_completions import CHAT_COMPLETIONS
from llmbroker.wire.responses import RESPONSES


class Wire(Protocol):
    """Translates the chat-completions-shaped request into one provider API and back.
    A finish reason comes back in the chat-completions vocabulary."""

    def build_request(  # noqa: PLR0913
        self,
        base_url: str,
        model: str,
        api_key: str,
        messages: list[dict],
        tools: list[dict] | None = None,
        *,
        stream: bool = False,
        params: Mapping[str, object] | None = None,
        tool_params: Mapping[str, object] | None = None,
    ) -> tuple[str, dict[str, str], dict[str, Any]]: ...

    def parse_completion(
        self,
        data: Any,
    ) -> tuple[str, list[dict] | None, Usage | None, str | None]: ...

    def parse_usage(self, obj: object) -> Usage | None:
        """The counts a body or a stream event reports; never raises, whatever its shape."""
        ...

    def is_chunk(self, obj: dict) -> bool: ...

    def parse_stream_chunk(self, obj: dict) -> tuple[str, Usage | None, str | None]: ...


_WIRES: dict[str, Wire] = {"chat": CHAT_COMPLETIONS, "responses": RESPONSES}


def wire_for(api: str) -> Wire:
    """The wire a config's ``api`` names.

    >>> wire_for("chat") is CHAT_COMPLETIONS
    True
    >>> wire_for("soap")
    Traceback (most recent call last):
    ValueError: unknown provider api 'soap' — known: chat, responses
    """
    check_api(api)
    return _WIRES[api]
