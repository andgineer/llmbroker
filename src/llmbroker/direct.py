"""Direct single-model client: no pool, no failover, no journal. Reuses the call
primitives in ``chat.py`` and the provider's wire."""

from collections.abc import AsyncGenerator, AsyncIterator, Generator, Iterator, Mapping
from dataclasses import dataclass
from functools import partial

import httpx

from llmbroker.chat import (
    NO_DELTA,
    aiter_chat_chunks,
    completion_from_response,
    empty_answer_error,
    iter_chat_chunks,
    make_client,
    parse_stream_chunk,
    provider_error,
)
from llmbroker.exceptions import InvalidProviderResponseError, LLMTimeoutError
from llmbroker.http_status import DETAIL_SNIPPET, ERROR_FLOOR
from llmbroker.models import DEFAULT_API, Usage
from llmbroker.wire.protocol import Wire, wire_for
from llmbroker.wire.usage import merge_usage

_DEFAULT_TIMEOUT = 60.0


@dataclass(frozen=True, slots=True)
class DirectResult:
    """The full, non-streaming reply from a direct call."""

    text: str
    usage: Usage | None = None
    tool_calls: list[dict] | None = None


@dataclass(slots=True)
class _Report:
    """What a stream's generator and its handle share: a generator holding the handle
    itself would make a cycle, and dropping the stream would no longer close it."""

    usage: Usage | None = None
    answered: bool = False

    def add(self, delta: str, usage: Usage | None) -> None:
        self.usage = merge_usage(self.usage, usage)
        self.answered = self.answered or bool(delta)

    def require_answer(self, model: str) -> None:
        if not self.answered:
            raise empty_answer_error(model, NO_DELTA)

    def add_to_error(self, exc: InvalidProviderResponseError) -> None:
        """Leave the error and the stream carrying the same counts."""
        exc.usage = self.usage = merge_usage(self.usage, exc.usage)


class AsyncDirectStream(AsyncIterator[str]):
    """Text deltas of one direct reply as they arrive. The request opens on the first pull;
    closing early closes the response without reading the rest of it."""

    def __init__(self, deltas: AsyncGenerator[str, None], report: _Report) -> None:
        self._deltas = deltas
        self._report = report

    @property
    def usage(self) -> Usage | None:
        """The counts reported so far, final once iteration ends. Still readable after an
        error, a cancellation or an early close."""
        return self._report.usage

    async def __anext__(self) -> str:
        return await anext(self._deltas)

    async def aclose(self) -> None:
        await self._deltas.aclose()


class DirectStream(Iterator[str]):
    """The synchronous twin of ``AsyncDirectStream``. Dropping it unclosed closes the
    response too, and with it the connection the provider is writing to."""

    def __init__(self, deltas: Generator[str, None, None], report: _Report) -> None:
        self._deltas = deltas
        self._report = report

    @property
    def usage(self) -> Usage | None:
        """The counts reported so far, final once iteration ends. Still readable after an
        error or an early close."""
        return self._report.usage

    def __next__(self) -> str:
        return next(self._deltas)

    def close(self) -> None:
        self._deltas.close()


def _messages(prompt: str | None, messages: list[dict] | None) -> list[dict]:
    """Normalize the input surface: exactly one of ``prompt`` or ``messages``."""
    if (prompt is None) == (messages is None):
        raise ValueError("pass exactly one of `prompt` or `messages`")
    if messages is not None:
        return messages
    return [{"role": "user", "content": prompt}]


def _result(resp: httpx.Response, model: str, wire: Wire) -> DirectResult:
    """Build a ``DirectResult`` from a completed response, raising on an error status
    and on a 200 that carried no answer."""
    if resp.status_code >= ERROR_FLOOR:
        raise provider_error(resp.status_code, resp.text[:DETAIL_SNIPPET], resp.headers)
    text, tool_calls, usage = completion_from_response(resp, model, wire)
    return DirectResult(text=text, usage=usage, tool_calls=tool_calls)


class AsyncDirectClient:
    """Async direct client for one named model — ``stream()``, ``ask()`` and ``chat()``.
    Pass an ``httpx.AsyncClient`` to share a connection pool, or let it open and close
    its own; ``tool_params`` ride every ``chat`` that carries tools, under ``params``."""

    def __init__(  # noqa: PLR0913 - where the model is, and how to reach it
        self,
        *,
        base_url: str,
        model: str,
        api_key: str,
        timeout: float = _DEFAULT_TIMEOUT,
        client: httpx.AsyncClient | None = None,
        tool_params: Mapping[str, object] | None = None,
        api: str = DEFAULT_API,
    ) -> None:
        self._model = model
        self._timeout = timeout
        self._http = client
        self._owns_http = client is None
        self._wire = wire_for(api)
        self._request = partial(
            self._wire.build_request,
            base_url,
            model,
            api_key,
            tool_params=tool_params,
        )

    def _ensure_http(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = make_client(self._timeout)
        return self._http

    async def ask(
        self,
        prompt: str | None = None,
        *,
        messages: list[dict] | None = None,
        timeout: float | None = None,
        params: Mapping[str, object] | None = None,
    ) -> DirectResult:
        return await self.chat(_messages(prompt, messages), timeout=timeout, params=params)

    async def chat(
        self,
        messages: list[dict],
        *,
        tools: list[dict] | None = None,
        timeout: float | None = None,
        params: Mapping[str, object] | None = None,
    ) -> DirectResult:
        """One complete reply, which may be tool calls and no text."""
        url, headers, body = self._request(messages, tools, params=params)
        try:
            resp = await self._ensure_http().post(
                url,
                headers=headers,
                json=body,
                timeout=timeout or self._timeout,
            )
        except httpx.TimeoutException as exc:
            raise LLMTimeoutError("direct call timed out") from exc
        return _result(resp, self._model, self._wire)

    def stream(
        self,
        prompt: str | None = None,
        *,
        messages: list[dict] | None = None,
        timeout: float | None = None,
        params: Mapping[str, object] | None = None,
    ) -> AsyncDirectStream:
        report = _Report()
        deltas = self._deltas(report, prompt, messages=messages, timeout=timeout, params=params)
        return AsyncDirectStream(deltas, report)

    async def _deltas(
        self,
        report: _Report,
        prompt: str | None,
        *,
        messages: list[dict] | None,
        timeout: float | None,
        params: Mapping[str, object] | None,
    ) -> AsyncGenerator[str, None]:
        url, headers, body = self._request(
            _messages(prompt, messages),
            stream=True,
            params=params,
        )
        try:
            async with self._ensure_http().stream(
                "POST",
                url,
                headers=headers,
                json=body,
                timeout=timeout or self._timeout,
            ) as resp:
                if resp.status_code >= ERROR_FLOOR:
                    detail = (await resp.aread()).decode(errors="replace")[:DETAIL_SNIPPET]
                    raise provider_error(resp.status_code, detail, resp.headers)
                async for chunk in aiter_chat_chunks(resp, self._model, self._wire):
                    delta, usage, _ = parse_stream_chunk(chunk, self._model, self._wire)
                    report.add(delta, usage)
                    if delta:
                        yield delta
                report.require_answer(self._model)
        except InvalidProviderResponseError as exc:
            report.add_to_error(exc)
            raise
        except httpx.TimeoutException as exc:
            raise LLMTimeoutError("direct stream timed out") from exc

    async def aclose(self) -> None:
        if self._owns_http and self._http is not None:
            await self._http.aclose()
            self._http = None

    async def __aenter__(self) -> "AsyncDirectClient":
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()


class DirectClient:
    """Synchronous direct client for one named model — ``stream()``, ``ask()`` and
    ``chat()``, none needing an event loop. ``client`` and ``tool_params`` mean what
    they do on ``AsyncDirectClient``."""

    def __init__(  # noqa: PLR0913 - where the model is, and how to reach it
        self,
        *,
        base_url: str,
        model: str,
        api_key: str,
        timeout: float = _DEFAULT_TIMEOUT,
        client: httpx.Client | None = None,
        tool_params: Mapping[str, object] | None = None,
        api: str = DEFAULT_API,
    ) -> None:
        self._model = model
        self._timeout = timeout
        self._http = client
        self._owns_http = client is None
        self._wire = wire_for(api)
        self._request = partial(
            self._wire.build_request,
            base_url,
            model,
            api_key,
            tool_params=tool_params,
        )

    def _ensure_http(self) -> httpx.Client:
        if self._http is None:
            self._http = httpx.Client(timeout=self._timeout)
        return self._http

    def ask(
        self,
        prompt: str | None = None,
        *,
        messages: list[dict] | None = None,
        timeout: float | None = None,
        params: Mapping[str, object] | None = None,
    ) -> DirectResult:
        return self.chat(_messages(prompt, messages), timeout=timeout, params=params)

    def chat(
        self,
        messages: list[dict],
        *,
        tools: list[dict] | None = None,
        timeout: float | None = None,
        params: Mapping[str, object] | None = None,
    ) -> DirectResult:
        """One complete reply, which may be tool calls and no text."""
        url, headers, body = self._request(messages, tools, params=params)
        try:
            resp = self._ensure_http().post(
                url,
                headers=headers,
                json=body,
                timeout=timeout or self._timeout,
            )
        except httpx.TimeoutException as exc:
            raise LLMTimeoutError("direct call timed out") from exc
        return _result(resp, self._model, self._wire)

    def stream(
        self,
        prompt: str | None = None,
        *,
        messages: list[dict] | None = None,
        timeout: float | None = None,
        params: Mapping[str, object] | None = None,
    ) -> DirectStream:
        report = _Report()
        deltas = self._deltas(report, prompt, messages=messages, timeout=timeout, params=params)
        return DirectStream(deltas, report)

    def _deltas(
        self,
        report: _Report,
        prompt: str | None,
        *,
        messages: list[dict] | None,
        timeout: float | None,
        params: Mapping[str, object] | None,
    ) -> Generator[str, None, None]:
        url, headers, body = self._request(
            _messages(prompt, messages),
            stream=True,
            params=params,
        )
        try:
            with self._ensure_http().stream(
                "POST",
                url,
                headers=headers,
                json=body,
                timeout=timeout or self._timeout,
            ) as resp:
                if resp.status_code >= ERROR_FLOOR:
                    detail = resp.read().decode(errors="replace")[:DETAIL_SNIPPET]
                    raise provider_error(resp.status_code, detail, resp.headers)
                for chunk in iter_chat_chunks(resp, self._model, self._wire):
                    delta, usage, _ = parse_stream_chunk(chunk, self._model, self._wire)
                    report.add(delta, usage)
                    if delta:
                        yield delta
                report.require_answer(self._model)
        except InvalidProviderResponseError as exc:
            report.add_to_error(exc)
            raise
        except httpx.TimeoutException as exc:
            raise LLMTimeoutError("direct stream timed out") from exc

    def close(self) -> None:
        if self._owns_http and self._http is not None:
            self._http.close()
            self._http = None

    def __enter__(self) -> "DirectClient":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


__all__ = [
    "AsyncDirectClient",
    "AsyncDirectStream",
    "DirectClient",
    "DirectResult",
    "DirectStream",
]
