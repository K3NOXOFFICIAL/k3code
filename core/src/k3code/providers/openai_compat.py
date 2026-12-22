"""OpenAI chat-completions compatible provider (async httpx, streaming, tools)."""

from __future__ import annotations

import fnmatch
import json
from collections.abc import AsyncIterator
from typing import Any

import httpx

from k3code.providers.base import (
    Provider,
    ProviderError,
    error_body_and_message,
    request_headers,
    to_provider_error,
)
from k3code.providers.effort import NO_THINKING, openai_effort
from k3code.providers.stall import StreamWatchdog
from k3code.providers.textcalls import parse_text_tool_calls
from k3code.providers.types import (
    Message,
    StreamEvent,
    ToolCall,
    ToolSpec,
    messages_to_openai,
    with_cache_breakpoint,
)

_TIMEOUT = httpx.Timeout(connect=15.0, read=300.0, write=60.0, pool=15.0)


class OpenAICompatProvider(Provider):
    """Talks to any chat-completions endpoint (OpenAI, OmniRoute, vLLM, ...)."""

    def __init__(
        self,
        *,
        name: str,
        base_url: str,
        api_key: str,
        keyless: bool = False,
        client: httpx.AsyncClient | None = None,
        prompt_cache: str = "auto",
        cache_models: list[str] | None = None,
        reasoning_effort: str | None = None,
        tool_profile: str = "full",
        repair_text_calls: bool = False,
        first_event_timeout: float | None = None,
        idle_timeout: float | None = None,
    ) -> None:
        self.name = name
        #: stall limits in seconds (see stall.py); None = the defaults for the model
        self._first_event_timeout = first_event_timeout
        self._idle_timeout = idle_timeout
        self.base_url = base_url.rstrip("/")
        #: Anthropic-style cache_control inside messages for Claude model ids. "auto" sends it to every endpoint but
        #: OpenAI's own (which caches by itself): a Claude id there means a relay to Anthropic (OpenRouter, LiteLLM,
        #: OmniRoute), where an uncached turn re-bills the whole prompt. A relay that rejects the field turns it off.
        #: "on" marks every model id (a gateway alias such as auto/coding-manual hides the Claude behind it);
        #: ``cache_models`` globs opt further ids in under "auto".
        self._cache_auto = prompt_cache == "auto"
        self._cache_always = prompt_cache == "on"
        self._cache_models = list(cache_models or [])
        #: static effort for a local server that takes one (ProviderEntry.reasoning_effort); /effort wins per turn
        self._reasoning_effort = reasoning_effort
        self._no_tool_name: set[str] = set()  # models whose endpoint rejected `name` on role:tool messages
        self._tool_profile = tool_profile  # "slim": shorter tool schemas (providers/slim.py)
        #: turn a tool call the model wrote as text into a real one (providers/textcalls.py)
        self._repair_text_calls = repair_text_calls
        self.prompt_cache = prompt_cache == "on" or (
            self._cache_auto and httpx.URL(self.base_url).host != "api.openai.com"
        )
        self.api_key = api_key
        self.keyless = keyless  # api_key_env "": the endpoint takes no key (Ollama), send no key header
        self._client = client or httpx.AsyncClient(timeout=_TIMEOUT)
        self._owns_client = client is None

    def __repr__(self) -> str:  # never leak the key
        return f"OpenAICompatProvider(name={self.name!r}, base_url={self.base_url!r})"

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    def _marks(self, model: str) -> bool:
        """Whether this request carries cache breakpoints."""
        if not self.prompt_cache:
            return False
        name = model.lower()
        return (
            self._cache_always
            or "claude" in name
            or any(fnmatch.fnmatchcase(name, pat.lower()) for pat in self._cache_models)
        )

    def _url(self) -> str:
        return f"{self.base_url}/chat/completions"

    def _payload(
        self,
        messages: list[Message],
        tools: list[ToolSpec],
        model: str,
        *,
        max_tokens: int,
        temperature: float | None,
    ) -> dict[str, Any]:
        wire = messages_to_openai(messages)
        if model in self._no_tool_name:
            for entry in wire:
                if entry["role"] == "tool":
                    entry.pop("name", None)
        if tools and self._marks(model):  # a tool-less side call is never read back: no write premium
            _add_cache_breakpoints(wire)
        # Reasoning models (gpt-5, o-series) on api.openai.com reject max_tokens (#171): send
        # max_completion_tokens instead, matching takes_effort (relay-prefixed ids like openai/gpt-5 covered).
        from k3code.providers.effort import NO_THINKING
        from k3code.providers.effort import takes_effort as _takes_effort

        payload: dict[str, Any] = {
            "model": model,
            "messages": wire,
            "stream": True,
            "stream_options": {"include_usage": True},
            ("max_completion_tokens" if _takes_effort(model, "openai") else "max_tokens"): max_tokens,
        }
        if temperature is not None:
            payload["temperature"] = temperature
        if effort := openai_effort(model):
            payload["reasoning_effort"] = effort
        elif self._reasoning_effort:
            from k3code.providers.effort import current as _current_effort

            payload["reasoning_effort"] = _current_effort() or self._reasoning_effort
        # a local server (llama.cpp) takes the template flag; a hosted API may reject a field it does not know
        if NO_THINKING.get() and httpx.URL(self.base_url).host in ("127.0.0.1", "localhost", "::1"):
            payload["chat_template_kwargs"] = {"enable_thinking": False}
        if tools:
            if self._tool_profile == "slim":
                from k3code.providers.slim import slim_tool_specs

                tools = slim_tool_specs(tools)
            payload["tools"] = [
                {
                    "type": "function",
                    "function": {"name": t.name, "description": t.description, "parameters": t.parameters},
                }
                for t in tools
            ]
        return payload

    async def stream(
        self,
        messages: list[Message],
        tools: list[ToolSpec],
        model: str,
        *,
        max_tokens: int = 8192,
        temperature: float | None = None,
    ) -> AsyncIterator[StreamEvent]:
        while True:
            cached = bool(tools) and self._marks(model)
            request = self._client.build_request(
                "POST",
                self._url(),
                headers=request_headers("openai", self.api_key, keyless=self.keyless),
                json=self._payload(messages, tools, model, max_tokens=max_tokens, temperature=temperature),
            )
            watchdog = StreamWatchdog.for_model(
                "openai", model, first_event=self._first_event_timeout, idle=self._idle_timeout
            )
            try:
                response = await watchdog.guard(self._client.send(request, stream=True))
            except httpx.HTTPError as exc:
                raise to_provider_error(exc, kind="openai") from exc
            if response.status_code < 400:
                break
            error = await _error_from_response(response)
            await response.aclose()
            rejected = response.status_code == 400 and "cache_control" in f"{error.message} {error.body}"
            if cached and self._cache_auto and rejected:
                self.prompt_cache = False  # an auto guess this relay refuses: drop it for good, resend once
                continue
            text = f"{error.message} {error.body}".lower()
            if response.status_code == 400 and "unsupported field: name" in text and model not in self._no_tool_name:
                self._no_tool_name.add(model)  # resend once without it, and leave it out from now on
                continue
            raise error
        try:
            tool_calls: dict[int, dict[str, Any]] = {}
            content_parts: list[str] = []
            usage = None
            complete = False  # [DONE] or a finish_reason arrived: the answer is whole
            finish_reason: str | None = None
            guard = _StrayThinkGuard(active=not NO_THINKING.get())
            try:
                async for line in watchdog.lines(response):
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        complete = True
                        break
                    try:
                        chunk = json.loads(data)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(chunk, dict) and chunk.get(
                        "error"
                    ):  # also OpenRouter's error + finish_reason "error" shape
                        raise _inband_error(chunk)  # the upstream failed after answering 200
                    if _made_progress(chunk):
                        watchdog.progress()
                    choices = chunk.get("choices") or []
                    if choices:
                        if choices[0].get("finish_reason"):
                            complete = True
                            finish_reason = choices[0]["finish_reason"]
                        delta = choices[0].get("delta") or {}
                        if text := guard.feed(delta.get("content") or ""):
                            content_parts.append(text)
                            yield StreamEvent(type="text_delta", text=text)
                        for tc in delta.get("tool_calls") or []:
                            idx = tc.get("index", 0)
                            # Some relays number every parallel call 0 (#171): a different non-empty id on the
                            # same wire index opens a new slot instead of merging into the first call. Repeated
                            # whole names (a retried name chunk) still de-duplicate into the open slot.
                            slot = tool_calls.get(idx)
                            tc_id = tc.get("id") or ""
                            if slot is None:
                                slot = tool_calls[idx] = {"id": "", "name": "", "args": []}
                            elif tc_id and slot["id"] and tc_id != slot["id"]:
                                idx = max(tool_calls) + 1 if tool_calls else 0
                                slot = tool_calls[idx] = {"id": "", "name": "", "args": []}
                            if tc_id and not slot["id"]:
                                slot["id"] = tc_id
                            fn = tc.get("function") or {}
                            if (fn_name := fn.get("name")) and fn_name not in slot["name"]:
                                slot["name"] += fn_name
                            if args := fn.get("arguments"):
                                slot["args"].append(args)
                    if chunk_usage := chunk.get("usage"):
                        usage = _parse_usage(chunk_usage)
                    if guard.repeated and not tool_calls:  # a second stray </think>: the rest is one more repeat
                        complete, finish_reason = True, finish_reason or "stop"
                        break
            except httpx.HTTPError:
                if not complete:
                    raise
                # The answer is whole: a connection that drops while we wait for the trailing usage chunk (or the
                # close) must not discard it and trigger a re-request; usage stays whatever arrived so far.
            if not complete:
                # A proxy closing early or an upstream dying mid-answer ends the body cleanly: without this the
                # half sentence became a successful turn, was saved to history and never failed over.
                raise to_provider_error(
                    httpx.RemoteProtocolError(
                        "peer closed connection: stream ended before the completion finished (no [DONE]/finish_reason)"
                    ),
                    kind="openai",
                )
            if held := guard.flush():  # a reply that ends on "<" or "</": not a tag after all
                content_parts.append(held)
                yield StreamEvent(type="text_delta", text=held)
            final_calls: list[ToolCall] = []
            for idx in sorted(tool_calls):
                slot = tool_calls[idx]
                raw = "".join(slot["args"]) or None
                arguments = _parse_args(raw)
                final_calls.append(
                    ToolCall(id=slot["id"] or f"call_{idx}", name=slot["name"], arguments=arguments, raw_arguments=raw)
                )
            if self._repair_text_calls and not final_calls:
                text = "".join(content_parts)
                for n, (name, args, start) in enumerate(parse_text_tool_calls(text, {t.name for t in tools})):
                    final_calls.append(
                        ToolCall(id=f"repair_{n}", name=name, arguments=args, raw_arguments=json.dumps(args))
                    )
                    if n == 0:
                        content_parts[:] = [text[:start].rstrip()]  # keep the prose before the call
                if final_calls and finish_reason in (None, "stop"):
                    finish_reason = "tool_calls"
            final = Message(
                role="assistant",
                content="".join(content_parts) or None,
                tool_calls=final_calls,
                usage=usage,
                stop_reason="max_tokens" if finish_reason == "length" else finish_reason,
            )
            yield StreamEvent(type="done", message=final, usage=usage)
        except httpx.HTTPError as exc:
            raise to_provider_error(exc, kind="openai") from exc
        finally:
            await response.aclose()


_THINK_OPEN = "<think>"
_THINK_CLOSE = "</think>"


class _StrayThinkGuard:
    """Drops a stray ``</think>`` inside ``content`` and the repeated answer after it.

    A local model (llama-server, Qwopus3.6) sometimes closes its reasoning a second time in the reply; the text after
    that tag repeats the answer. Off for a no-thinking turn and once the content opens its own ``<think>`` (inline
    reasoning is legitimate). A trailing prefix of the tag is held back, so a tag split across chunks is still seen.
    """

    def __init__(self, *, active: bool) -> None:
        self.active = active
        self.cut = False  # a stray tag arrived: the rest of the content is dropped, tool calls still count
        self.repeated = False  # a second stray tag arrived: the stream can end
        self._held = ""  # a trailing prefix of the tag, not shown yet
        self._tail = ""  # the last characters shown, to see a <think> split across chunks
        self._spoke = False  # non-whitespace content was shown

    def feed(self, text: str) -> str:
        """The part of ``text`` to show and store."""
        if not self.active:
            return text
        buf, self._held = self._held + text, ""
        close = buf.find(_THINK_CLOSE)
        if self.cut:  # dropping the repeat: only watch for a second tag
            self.repeated = self.repeated or close >= 0
            if not self.repeated:
                self._held = buf[len(buf) - _tag_prefix(buf) :]
            return ""
        opened = (self._tail + buf).find(_THINK_OPEN)
        if opened >= 0 and (close < 0 or opened - len(self._tail) < close):
            self.active = False  # the model reasons inline: its own </think> is part of the reply
            return buf
        if close < 0:
            keep = len(buf) - _tag_prefix(buf)
            self._held = buf[keep:]
            return self._shown(buf[:keep])
        before, rest = buf[:close], buf[close + len(_THINK_CLOSE) :]
        if self._spoke or before.strip():  # a tag with only whitespace before it ends reasoning: drop just the tag
            self.cut = True
        return self._shown(before) + self.feed(rest)

    def flush(self) -> str:
        """The held-back text when the stream ends: a prefix that never became a tag."""
        held, self._held = self._held, ""
        return "" if self.cut else held

    def _shown(self, text: str) -> str:
        self._tail = (self._tail + text)[-(len(_THINK_OPEN) - 1) :]
        self._spoke = self._spoke or bool(text.strip())
        return text


def _tag_prefix(text: str) -> int:
    """Length of the longest end of ``text`` that begins ``</think>`` (at most 7 characters)."""
    for size in range(min(len(text), len(_THINK_CLOSE) - 1), 0, -1):
        if text.endswith(_THINK_CLOSE[:size]):
            return size
    return 0


async def _error_from_response(response: httpx.Response) -> ProviderError:
    body, message = await error_body_and_message(response, _error_message)  # #505: non-JSON bodies survive
    message = message or f"HTTP {response.status_code}"
    headers = dict(response.headers)
    return ProviderError(message=message, status_code=response.status_code, headers=headers, body=body)


#: Delta fields that carry the model's output; reasoning_content/reasoning are what reasoning models stream first.
_OUTPUT_FIELDS = ("content", "reasoning_content", "reasoning", "refusal", "tool_calls", "function_call")


def _made_progress(chunk: dict[str, Any]) -> bool:
    """Whether a data chunk holds model output, a finish reason or usage; an empty delta (the opening role chunk, a
    relay's keepalive) holds none of them."""
    if chunk.get("usage"):
        return True
    for choice in chunk.get("choices") or []:
        delta = choice.get("delta") or {}
        if choice.get("finish_reason") or any(delta.get(field) for field in _OUTPUT_FIELDS):
            return True
    return False


def _inband_error(chunk: dict[str, Any]) -> ProviderError:
    """An ``{"error": {...}}`` data chunk inside a 200 stream, as a ProviderError the classifier understands.

    No numeric status in the chunk means no status: a forced 502 would settle the class as ``server`` before the
    error-code and message stages see ``insufficient_quota`` or ``rate_limit_exceeded``."""
    err = chunk.get("error")
    status = None
    if isinstance(err, dict):
        for key in ("status", "status_code", "code"):
            value = err.get(key)
            if isinstance(value, int) and 400 <= value < 600:
                status = value
                break
            if isinstance(value, str) and value.isdigit() and 400 <= int(value) < 600:
                status = int(value)
                break
    return ProviderError(message=_error_message(chunk) or "error in stream", status_code=status, headers={}, body=chunk)


def _error_message(body: dict[str, Any]) -> str:
    err = body.get("error")
    if isinstance(err, dict) and err.get("message"):
        return str(err["message"])
    if isinstance(err, str):
        return err
    for key in ("message", "detail"):
        if body.get(key):
            return str(body[key])
    return ""


def _add_cache_breakpoints(wire: list[dict[str, Any]]) -> None:
    """Anthropic-style breakpoints for a relay to Claude: the last leading system message, the newest message, and the
    message before the newest assistant message (where the previous request ended). Without that third one a step
    with many parallel tool calls appends more than the ~20 blocks the API looks back from the newest breakpoint, and
    the whole conversation is written to the cache again instead of read (#168, the same fix as the native provider)."""
    leading = 0
    while leading < len(wire) and wire[leading]["role"] == "system":
        leading += 1
    newest_assistant = next((i for i in range(len(wire) - 1, -1, -1) if wire[i]["role"] == "assistant"), -1)
    marks = {leading - 1, len(wire) - 1, newest_assistant - 1 if newest_assistant >= leading else -1} - {-1}
    for i in marks:
        if isinstance(wire[i].get("content"), str):
            wire[i] = {**wire[i], "content": with_cache_breakpoint(wire[i]["content"])}


def _parse_usage(chunk_usage: dict[str, Any]) -> Any:
    from k3code.providers.types import Usage

    details = chunk_usage.get("prompt_tokens_details") or {}
    cache_creation = int(
        details.get("cache_write_tokens")
        or details.get("cache_creation_tokens")
        or chunk_usage.get("cache_creation_input_tokens")
        or 0
    )
    prompt_tokens = int(chunk_usage.get("prompt_tokens") or 0)
    # OmniRoute leaves cache writes out of prompt_tokens and says so; Usage counts them in
    if details.get("cache_creation_in_prompt") is False:
        prompt_tokens += cache_creation
    return Usage(
        prompt_tokens=prompt_tokens,
        completion_tokens=int(chunk_usage.get("completion_tokens") or 0),
        # OpenAI reports cache hits in prompt_tokens_details; relays to Anthropic pass its own fields on
        cache_read_tokens=int(details.get("cached_tokens") or chunk_usage.get("cache_read_input_tokens") or 0),
        cache_creation_tokens=cache_creation,
    )


def _parse_args(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {"_raw": parsed}
    except json.JSONDecodeError:
        return {"_unparsed": raw}
