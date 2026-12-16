"""Provider adapter interface and the provider error type the router classifies."""

from __future__ import annotations

import abc
import json
import re
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any

from k3code.providers.types import Message, StreamEvent, ToolSpec


@dataclass
class ProviderError(Exception):
    """An HTTP/API failure raised by a provider adapter.

    Carries everything ``error_classifier`` needs: status code, response
    headers, structured body. Never includes the API key.
    """

    message: str
    status_code: int | None = None
    headers: dict[str, str] = field(default_factory=dict)
    body: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        super().__init__(self.message)

    def __str__(self) -> str:  # pragma: no cover - trivial
        return self.message


class ProviderDeadline(ProviderError):
    """A call that used its whole wall-clock limit and was killed. A ``timeout`` (408), and the router fails over at
    once instead of retrying: a retry would spend the same limit again on a call that just spent all of it."""

    def __init__(self, message: str) -> None:
        super().__init__(message=message, status_code=408)


class Provider(abc.ABC):
    """One provider entry: a base_url, a credential and a chat API flavor."""

    name: str
    base_url: str
    api_key: str

    @abc.abstractmethod
    def stream(
        self,
        messages: list[Message],
        tools: list[ToolSpec],
        model: str,
        *,
        max_tokens: int = 8192,
        temperature: float | None = None,
    ) -> AsyncIterator[StreamEvent]:
        """Stream one completion; yields text deltas, tool calls and a final done event."""

    @abc.abstractmethod
    async def aclose(self) -> None:
        """Release the underlying HTTP client."""


def redact(value: str | None) -> str:
    """Guard against ever logging a key: collapses it to a marker."""
    if not value:
        return ""
    return "***" if len(value) <= 4 else f"***{value[-2:]}"


def request_headers(
    kind: str, api_key: str, *, keyless: bool = False, anthropic_beta: str | None = None
) -> dict[str, str]:
    """Headers for one API call. The key goes only here — never into logs. A ``keyless`` entry (``api_key_env: ""``,
    e.g. Ollama) sends no key header; for any other entry an empty key is a configuration error."""
    has_key = bool(api_key.strip())
    if not has_key and not keyless:
        raise ProviderError(
            # Short on purpose: the router cuts an entry's error at 160 characters, and the fix is at the end.
            "No API key configured for this provider. Run `k3code onboard`, or put KEY=value in ~/.config/k3code/env.",
            status_code=401,
        )
    if kind == "anthropic":
        headers = {"anthropic-version": "2023-06-01", "content-type": "application/json"}
        if has_key:
            headers["x-api-key"] = api_key
        if anthropic_beta:
            headers["anthropic-beta"] = anthropic_beta
        return headers
    headers = {"content-type": "application/json"}
    if has_key:
        headers["Authorization"] = f"Bearer {api_key}"
    return headers


def http_status_of(exc: BaseException) -> int | None:
    """HTTP status from an httpx exception, when it carries one."""
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    return status if isinstance(status, int) else None


def headers_of(exc: BaseException) -> dict[str, str]:
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None)
    if headers is None:
        return {}
    try:
        return dict(headers)
    except Exception:  # pragma: no cover - defensive
        return {}


#: Characters of a non-JSON error body kept as the message (#505).
_RAW_BODY_CHARS = 200


def strip_html(text: str) -> str:
    """Tag soup -> plain text (script/style bodies removed too), for the message of a non-JSON error body."""
    text = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", text, flags=re.S | re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    return " ".join(text.split())


async def error_body_and_message(
    response: Any, error_message: Callable[[dict[str, Any]], str]
) -> tuple[dict[str, Any], str]:
    """Parse one error response: ``(body, message)`` (#505, shared by the anthropic and openai_compat adapters).

    A JSON body keeps its ``error_message`` reading. A non-JSON body (HTML or plain text from a relay) used to be
    dropped entirely, so the error became a bare ``HTTP <status>`` and a 401 auth wall was indistinguishable from a
    502 outage: the first ``_RAW_BODY_CHARS`` characters of the decoded text (tags stripped) become the message, and
    the raw text is kept in ``body`` under ``raw``.
    """
    try:
        text = await response.aread()
    except Exception:  # pragma: no cover - defensive
        text = b""
    body: dict[str, Any] = {}
    try:
        body = json.loads(text) if text else {}
        if not isinstance(body, dict):
            body = {"message": str(body)}
    except Exception:
        body = {}
        raw = text.decode("utf-8", errors="replace")
        if raw.strip():
            body["raw"] = raw
            message = strip_html(raw)[:_RAW_BODY_CHARS]
            if message:
                return body, message
    return body, error_message(body)


def to_provider_error(exc: BaseException, *, kind: str) -> ProviderError:
    """Convert an httpx (or other transport) exception into a ProviderError."""
    if isinstance(exc, ProviderError):
        return exc
    status = http_status_of(exc)
    headers = headers_of(exc)
    body: dict[str, Any] = {}
    response = getattr(exc, "response", None)
    if response is not None:
        try:
            parsed = response.json()
            if isinstance(parsed, dict):
                body = parsed
        except Exception:
            body = {}
    type_name = type(exc).__name__
    message = f"{type_name}: {exc}" if str(exc) else type_name
    err = ProviderError(message=message, status_code=status, headers=headers, body=body)
    err.__cause__ = exc  # the classifier reads the transport type from the chain
    return err
