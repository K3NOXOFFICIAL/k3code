"""The fallback chain walk: retry/backoff/failover rules over provider×model entries.

Rules (from the M0 task spec):
- network, timeout, server, rate_limit (and unknown): retry the same entry with
  jittered backoff (max ``max_retries``), then fail over to the next entry.
- auth, quota or bad_request: no retries, fail over immediately to the next
  entry (a bad request/unknown model is entry-specific; a different
  model/provider may still work). An unknown model id also cools that model down for 5 min (persisted), so the
  next calls do not pay for the same 404 first.
- content_filter: an answer stopped as filtered/refused is dropped (``reset``) and the next entry tried, no cooldown.
- A Retry-After longer than ``max_inline_wait`` (default 20 s) never sleeps inline: the entry goes
  into cooldown until the reset and the walk fails over at once. Quota errors do the same, with
  ``quota_cooldown`` (default 1 h) when the provider declares no reset.
- A second auth failure in a row also arms a cooldown (300 s, doubling per strike, capped at 1 h) keyed to the
  rejected credential (never for a keyless entry such as claude-cli; one transient 401 arms nothing):
  later calls skip the dead entry at once, and a replaced key is tried immediately.
- context_overflow: when the error says the prompt fits and only prompt + max_tokens does not, retry the same entry
  once with max_tokens clamped to the room left; else fail over to an entry with a strictly larger known window, and
  raise :class:`ContextOverflow` (the loop compacts later) when none is left.
- Before an entry is tried, its known window (``models.<id>.context_window`` or the model family's) is checked against
  the estimated prompt: an entry that cannot hold it is passed over while a larger window is left, and max_tokens is
  clamped to the room the window leaves.
- When every entry in the chain has failed: :class:`AllProvidersUnreachable` if
  every failure was a network error, otherwise :class:`ChainExhausted` (carrying
  ``retry_after``/``until`` when every entry is cooling down).

Events go through the ``on_event`` callback (v0: dict payloads; structured
schemas come in M1+):
- ``router.attempt``: one call attempt (initial or retry) on an entry.
- ``router.retry``: a retryable failure will be retried on the *same* entry
  after a backoff delay.
- ``router.failover``: the walk is moving on to the *next* entry.
- ``router.exhausted``: every entry in the chain has failed.

The ``done`` stream event the walk yields carries ``route``: the provider and model that answered and the ``hops``
(entries passed over, with their reason) on the way.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from k3code.context_budget import family_window, message_tokens, overhead_tokens
from k3code.errors import AllProvidersUnreachable, ChainExhausted, ContextOverflow
from k3code.providers.base import Provider, ProviderDeadline
from k3code.providers.retry_utils import jittered_backoff
from k3code.providers.stall import is_stall
from k3code.providers.types import Message, StreamEvent, ToolSpec
from k3code.router.classifier import (
    ClassifiedError,
    FailoverReason,
    classify_api_error,
    summarize,
)
from k3code.router.cooldown import BREAKER_REASONS, CooldownStore, key_fingerprint

logger = logging.getLogger(__name__)

#: retries of the same entry after a stream stalled (see providers/stall.py)
STALL_RETRIES = 1
#: tokens a window keeps free besides the prompt when max_tokens is clamped to it (the prompt is an estimate)
CONTEXT_MARGIN = 1024
#: the smallest max_tokens a clamp sends: less room than this means the prompt itself does not fit
MIN_OUTPUT_TOKENS = 1024
#: stop reasons of an answer the provider filtered (openai_compat finish_reason) or the model refused (anthropic):
#: the next entry is tried, without a cooldown; the last entry's answer is passed through as it is
FILTERED_STOP_REASONS = frozenset({"content_filter", "refusal"})

# ── Chain entries ──────────────────────────────────────────────────────


@dataclass
class ChainEntry:
    """One (provider, model) leaf in the normalized fallback chain."""

    provider: Provider
    model: str
    #: Position of the provider block in the chain (for identity/cooldown keys).
    provider_index: int = 0

    @property
    def provider_name(self) -> str:
        return getattr(self.provider, "name", "") or f"provider#{self.provider_index}"

    @property
    def base_url(self) -> str:
        return getattr(self.provider, "base_url", "") or ""

    @property
    def key_fingerprint(self) -> str:
        """Fingerprint of the entry's current credential: an auth cooldown only applies to the key it was armed for."""
        return key_fingerprint(getattr(self.provider, "api_key", ""))

    @property
    def keyless(self) -> bool:
        """No API key configured (claude-cli): a rejection is fixed by logging in, which no cooldown could notice."""
        return not getattr(self.provider, "api_key", "")

    @property
    def key(self) -> tuple[str, str, str, str]:
        return (self.provider_name.lower(), self.model.lower(), self.base_url.lower(), self.key_fingerprint)


def build_chain(providers: Sequence[Provider], models: Sequence[str | Sequence[str]]) -> list[ChainEntry]:
    """Expand provider blocks × model lists into a flat ordered walk.

    ``models[i]`` is the model list for ``providers[i]``: a single model or several
    (per-provider fallback order). Later provider blocks only run after every model
    of every earlier block has been tried.
    """
    chain: list[ChainEntry] = []
    for provider_index, (provider, model_spec) in enumerate(zip(providers, models, strict=False)):
        model_list = [model_spec] if isinstance(model_spec, str) else list(model_spec or [])
        for model in model_list:
            chain.append(ChainEntry(provider=provider, model=model, provider_index=provider_index))
    return chain


# ── Events ─────────────────────────────────────────────────────────────


@dataclass
class RouterEvent:
    """One structured router event for the callback / event log."""

    kind: str  # "router.attempt" | "router.retry" | "router.failover" | "router.exhausted"
    provider: str = ""
    model: str = ""
    attempt: int = 0
    reason: str = ""
    detail: str = ""
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def name(self) -> str:
        return self.kind

    def as_dict(self) -> dict[str, Any]:
        data = {
            "event": self.kind,
            "provider": self.provider,
            "model": self.model,
            "attempt": self.attempt,
            "reason": self.reason,
            "detail": self.detail,
        }
        if self.extra:
            data.update(self.extra)
        return data


EventCallback = Callable[[RouterEvent], None]


# ── Router ─────────────────────────────────────────────────────────────


class Router:
    """Stream one completion through the fallback chain.

    ``max_retries`` is the per-entry retry budget for retryable reasons
    (network/timeout/server/rate_limit/unknown) before failing over.
    """

    def __init__(
        self,
        chain: Sequence[ChainEntry],
        *,
        max_retries: int = 2,
        base_delay: float = 2.0,
        max_delay: float = 30.0,
        cooldowns: CooldownStore | None = None,
        on_event: EventCallback | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
        tier: str = "main",
        max_inline_wait: float = 20.0,
        quota_cooldown: float = 3600.0,
        context_windows: Mapping[str, int] | None = None,
    ) -> None:
        self.chain = list(chain)
        #: ``models.<id>.context_window`` from config; ids without one use their family's window (or none is known)
        self.context_windows = dict(context_windows or {})
        #: longest Retry-After (seconds) worth sleeping on; longer ones cool the entry down and fail over
        self.max_inline_wait = max_inline_wait
        #: cooldown for quota errors that declare no reset
        self.quota_cooldown = quota_cooldown
        #: M4a: model tier this router serves; tagged on every event.
        self.tier = tier
        self.max_retries = max_retries
        self.base_delay = base_delay
        self.max_delay = max_delay
        self.cooldowns = cooldowns if cooldowns is not None else CooldownStore()
        self.on_event = on_event
        self._sleep = sleep if sleep is not None else asyncio.sleep

    # ── public API ──

    async def stream(
        self,
        messages: list[Message],
        tools: list[ToolSpec],
        *,
        model: str | None = None,
        max_tokens: int = 8192,
        temperature: float | None = None,
    ) -> AsyncIterator[StreamEvent]:
        """Yield stream events from the first entry that completes its handshake.

        The walk state machine runs while yielding: any ProviderError after
        streaming started terminates the stream (partial outputs are not replayed).
        """
        # aclosing: leaving after "done" (or an error) closes the walk now, so the provider's `finally` returns its
        # connection to the pool at once instead of whenever the GC finalizes the async generator
        walk = self._walk(messages, tools, model=model, max_tokens=max_tokens, temperature=temperature)
        async with contextlib.aclosing(walk):
            async for event in walk:
                if event.type == "error":
                    # Providers may surface mid-stream failures as error events; treat
                    # them like raised exceptions.
                    exc = event.message and event.message.content or "provider stream error"
                    raise ProviderStreamError(str(exc))  # type: ignore[arg-type]
                yield event
                if event.type == "done":
                    return
        # _walk raising an exception propagates naturally.

    async def complete(
        self,
        messages: list[Message],
        tools: list[ToolSpec],
        *,
        model: str | None = None,
        max_tokens: int = 8192,
        temperature: float | None = None,
    ) -> Message:
        """Drain the stream and return the final assistant message."""
        stream = self.stream(messages, tools, model=model, max_tokens=max_tokens, temperature=temperature)
        async for event in stream:
            if event.type == "done" and event.message is not None:
                return event.message
        raise ChainExhausted("provider stream ended without a final message", last_reason="unknown")

    # ── the walk ──

    async def _walk(
        self,
        messages: list[Message],
        tools: list[ToolSpec],
        *,
        model: str | None = None,
        max_tokens: int,
        temperature: float | None,
    ) -> AsyncIterator[StreamEvent]:
        last_reason: FailoverReason | None = None
        last_detail = ""
        failure_hint = ""  # a TLS hint outlives the failovers that follow it: it is what the user must fix
        all_network = True  # tracks "every failure so far was a network failure"
        all_auth = True  # tracks "every failure and every cooldown seen so far was an auth rejection"
        auth_failed: set[int] = set()  # entries rejected in this walk (a first rejection arms no cooldown)
        skipped = False  # an entry was passed over for a cooldown armed before this walk
        tried: set[int] = set()  # chain indices already attempted this walk (failover never repeats one)
        estimate = message_tokens(messages) + overhead_tokens("", tools)  # the prompt, for the window checks
        overflowed = 0  # largest window that overflowed in this walk: only a larger one is worth trying
        overflow_detail = ""
        hops: list[dict[str, str]] = []  # entries passed over, in order, and why: the "done" event carries them
        chain_index = self._first_entry(model, tried)  # first try stays chain order; health picks failover targets
        for i in range(chain_index or 0):  # earlier entries are cooling down: the first try passed over them
            target = self._target_model(i, model)
            entry = self.chain[i]
            fp = entry.key_fingerprint
            cooled = self.cooldowns.reason_of(
                provider=entry.provider_name, model=target, base_url=entry.base_url, account=fp, fingerprint=fp
            )
            hops.append(_hop(entry, target, cooled.value if cooled else "cooldown"))
        while chain_index is not None:
            entry = self.chain[chain_index]
            target_model = model if chain_index == 0 and model else entry.model
            skip_reason = self._skip_in_cooldown(entry, target_model)
            if skip_reason is not None:
                skipped = True
                logger.debug(
                    "skipping %s/%s: cooldown %.0fs remaining (%s)",
                    entry.provider_name,
                    entry.model,
                    skip_reason,
                    "cooldown",
                )
                cooled = self.cooldowns.reason_of(
                    provider=entry.provider_name,
                    model=target_model,
                    base_url=entry.base_url,
                    account=entry.key_fingerprint,
                    fingerprint=entry.key_fingerprint,
                )
                if cooled is not None:
                    last_reason = cooled
                    all_network = all_network and cooled is FailoverReason.network
                    all_auth = all_auth and cooled is FailoverReason.auth
                hops.append(_hop(entry, target_model, cooled.value if cooled else "cooldown"))
                tried.add(chain_index)
                chain_index = self._next_target(model, tried)
                continue
            window = self._window(chain_index, model)
            if overflowed:  # an entry overflowed: only a strictly larger known window can hold this prompt
                too_small = (window or 0) <= overflowed
            else:
                too_small = bool(window) and estimate + CONTEXT_MARGIN > (window or 0)
            if too_small:
                if self._larger_left(model, tried | {chain_index}, max(window or 0, overflowed)):
                    self._emit(
                        "router.failover",
                        entry,
                        reason=FailoverReason.context_overflow.value,
                        detail=f"~{estimate} prompt tokens do not fit the {window or 'unknown'}-token window",
                    )
                    hops.append(_hop(entry, target_model, FailoverReason.context_overflow.value))
                    tried.add(chain_index)
                    chain_index = self._next_target(model, tried)
                    continue
                if overflowed:  # no larger window is left: only compaction helps
                    raise ContextOverflow(overflow_detail)
            entry_max = self._entry_max_tokens(window, max_tokens, estimate)
            clamped = False  # the one overflow retry with a smaller max_tokens is spent
            tried.add(chain_index)
            attempt = 0
            while True:
                self._emit("router.attempt", entry, attempt=attempt + 1)
                streamed = False  # this attempt already yielded output the consumer has collected
                try:
                    async for event in entry.provider.stream(
                        messages, tools, target_model, max_tokens=entry_max, temperature=temperature
                    ):
                        streamed = True
                        if event.type == "done":  # the consumer stops reading here: record the success first
                            stop = event.message.stop_reason if event.message is not None else None
                            if stop in FILTERED_STOP_REASONS and self._next_target(model, tried) is not None:
                                raise AnswerFiltered(f"the answer stopped with stop reason {stop!r}")
                            self.cooldowns.record_success(
                                provider=entry.provider_name,
                                model=target_model,
                                base_url=entry.base_url,
                                account=entry.key_fingerprint,
                            )
                            route = {"provider": entry.provider_name, "model": target_model, "hops": hops}
                            event = dataclasses.replace(event, route=route)
                        yield event
                    # The provider yields its "done" event then closes normally.
                    return
                except Exception as exc:  # noqa: BLE001 - classified below
                    if isinstance(exc, AnswerFiltered):
                        classified = ClassifiedError(
                            FailoverReason.content_filter, provider=entry.provider_name, model=target_model
                        )
                    else:
                        classified = classify_api_error(exc, provider=entry.provider_name, model=target_model)
                    last_reason = classified.reason
                    last_detail = summarize(exc)
                    self.cooldowns.record_failure(
                        provider=entry.provider_name,
                        model=target_model,
                        base_url=entry.base_url,
                        account=entry.key_fingerprint,
                    )
                    failure_hint = classified.hint or failure_hint
                    all_network = all_network and classified.reason is FailoverReason.network
                    all_auth = all_auth and classified.reason is FailoverReason.auth
                    if classified.reason is FailoverReason.auth:
                        auth_failed.add(chain_index)
                    if classified.reason is FailoverReason.context_overflow:
                        room = None if clamped else self._overflow_room(classified, window, entry_max)
                        if room is not None:  # the prompt fits: the same entry answers with less output room
                            clamped, entry_max = True, room
                            if streamed:
                                yield StreamEvent(type="reset")
                            self._emit(
                                "router.retry",
                                entry,
                                attempt=attempt + 1,
                                reason=classified.reason.value,
                                detail=f"retrying with max_tokens={room}: {summarize(exc)}",
                                extra={"delay": 0.0, "max_tokens": room},
                            )
                            continue
                        failed_window = classified.context_limit or window
                        if not failed_window or not self._larger_left(model, tried, failed_window):
                            raise ContextOverflow(summarize(exc, limit=500)) from exc
                        overflowed = max(overflowed, failed_window)
                        overflow_detail = summarize(exc, limit=500)
                    if streamed:
                        # The next attempt (same entry or the next one) streams the answer from the start: tell the
                        # consumer to drop what it has, or it would see "Hello Hello world".
                        streamed = False
                        yield StreamEvent(type="reset")
                    cooldown = self._cooldown_seconds(classified)
                    if (
                        cooldown is not None
                        or classified.reason is FailoverReason.context_overflow
                        or (classified.immediate_failover and not self._honor_inline(classified))
                    ):
                        hops.append(_hop(entry, target_model, classified.reason.value))
                        self._failover(
                            entry,
                            target_model,
                            classified.reason,
                            attempt,
                            exc,
                            entry_index=chain_index,
                            retry_after=cooldown,
                            model_override=model,
                            tried=tried,
                            model_missing=classified.model_missing,
                        )
                        break
                    # retryable: same entry with backoff, max_retries times, then fail over. A stalled stream is not a
                    # blip: it cost its whole stall limit, so it gets one retry, not max_retries.
                    breaker = classified.reason in BREAKER_REASONS
                    if isinstance(exc, ProviderDeadline):
                        retries = 0
                    elif is_stall(exc):
                        retries = min(self.max_retries, STALL_RETRIES)
                    elif classified.connect_failed:
                        # nothing is listening: the backoff and the retry would only delay the failover
                        retries = 0
                    elif breaker and self.cooldowns.tripped(
                        provider=entry.provider_name,
                        model=target_model,
                        base_url=entry.base_url,
                        account=entry.key_fingerprint,
                    ):
                        retries = 0  # the half-open probe failed: one request, then the breaker reopens (doubled)
                    else:
                        retries = self.max_retries
                    if attempt >= retries:
                        hops.append(_hop(entry, target_model, classified.reason.value))
                        self._failover(
                            entry,
                            target_model,
                            classified.reason,
                            attempt,
                            exc,
                            entry_index=chain_index,
                            retry_after=classified.retry_after if breaker else None,
                            model_override=model,
                            tried=tried,
                        )
                        break
                    attempt += 1
                    delay = self._backoff_for(classified, attempt)
                    logger.info(
                        "retry %d/%d on %s/%s in %.1fs (%s)",
                        attempt,
                        self.max_retries,
                        entry.provider_name,
                        target_model,
                        delay,
                        classified.reason.value,
                    )
                    self._emit(
                        "router.retry",
                        entry,
                        attempt=attempt,
                        reason=classified.reason.value,
                        detail=f"retrying in {delay:.1f}s: {summarize(exc)}",
                        extra={"delay": delay},
                    )
                    await self._sleep(delay)
            chain_index = self._next_target(model, tried)
        # every entry exhausted
        if overflowed:  # the larger windows failed for other reasons: compaction lets the smaller ones answer
            raise ContextOverflow(overflow_detail)
        self._emit_exhausted(last_reason, last_detail)
        if all_network and last_reason is not None:
            raise AllProvidersUnreachable(
                "all provider entries are unreachable (network errors)", attempts=len(self.chain)
            )
        reason_name = last_reason.value if last_reason else "unknown"
        wait = self.earliest_reset(model, auth_failed=auth_failed)
        if wait is not None and last_reason in BREAKER_REASONS and not skipped:
            # Every entry failed in this very walk: the call reports its failure now, as before the breaker (an
            # interactive turn fails fast, an unattended run parks on its own ladder). The windows just armed only
            # change the next calls: they skip the entry, or wait for its window when it is the only one.
            wait = None
        if last_reason is FailoverReason.auth and all_auth:
            # Not a rate limit: waiting does not help, only a new key does (the entries are cooling down so the next
            # call does not hammer them). No retry_after, so the persistent retry layer fails now instead of parking.
            # A chain that also saw a rate limit falls through to the wait below: that entry resets by itself.
            detail = f": {last_detail}" if last_detail else ""
            raise ChainExhausted(
                f"provider authentication failed (last reason: auth){detail}. Hint: check the API keys "
                "with `k3code doctor`",
                last_reason=reason_name,
            )
        if wait is not None:
            until = self.cooldowns.wall() + wait
            clock = time.strftime("%H:%M", time.localtime(until))
            state = "cooling down after failures" if last_reason in BREAKER_REASONS else "rate-limited"
            raise ChainExhausted(
                f"all providers {state} until {clock} ({reason_name})",
                last_reason=reason_name,
                retry_after=wait,
                until=until,
            )
        detail = f": {last_detail}" if last_detail else ""
        hint = f". Hint: {failure_hint}" if failure_hint else ""
        raise ChainExhausted(
            f"all provider entries failed (last reason: {reason_name}){detail}{hint}", last_reason=reason_name
        )

    # ── helpers ──

    def _honor_inline(self, classified) -> bool:
        """Whether a declared Retry-After is short enough to sleep on instead of cooling down.

        Quota and rate-limit resets within ``max_inline_wait`` are honored inline with a
        same-entry retry; longer (or missing) windows arm a cooldown and fail over at once.
        """
        declared = classified.retry_after
        return (
            classified.reason in (FailoverReason.quota, FailoverReason.rate_limit)
            and declared is not None
            and 0 < declared <= self.max_inline_wait
        )

    def _cooldown_seconds(self, classified) -> float | None:
        """Cooldown to arm (and fail over immediately) instead of retrying inline; None = retry as usual."""
        declared = classified.retry_after
        if classified.reason is FailoverReason.quota and not self._honor_inline(classified):
            return float(declared) if declared and declared > 0 else self.quota_cooldown
        if classified.reason is FailoverReason.rate_limit and declared and declared > self.max_inline_wait:
            return float(declared)
        return None

    def earliest_reset(self, model: str | None = None, *, auth_failed: Collection[int] = ()) -> float | None:
        """Seconds until the first chain entry leaves cooldown, when *every* entry is cooling down. ``model`` is the
        override the walk runs the first entry with: cooldowns are keyed by the model actually called.
        ``auth_failed`` are the chain indices the walk just saw rejected (a first rejection arms no cooldown): waiting
        on the others still makes sense, those entries only come back with a new key."""
        if not self.chain or self.cooldowns is None:
            return None
        remaining = []
        auth_remaining = []  # auth cooldowns only end with a new key: they must not set the "until" of a rate limit
        for index, entry in enumerate(self.chain):
            target = model if index == 0 and model else entry.model
            fp = entry.key_fingerprint
            if not self.cooldowns.in_cooldown(
                provider=entry.provider_name,
                model=target,
                base_url=entry.base_url,
                account=fp,
                fingerprint=fp,
            ):
                if index in auth_failed:
                    continue
                return None
            left = self.cooldowns.remaining_seconds(
                provider=entry.provider_name,
                model=target,
                base_url=entry.base_url,
                account=fp,
                fingerprint=fp,
            )
            cooled = self.cooldowns.reason_of(
                provider=entry.provider_name,
                model=target,
                base_url=entry.base_url,
                account=fp,
                fingerprint=fp,
            )
            if cooled is FailoverReason.bad_request:
                continue  # an unknown model id: it does not come back by waiting, and must not make the call wait
            (auth_remaining if cooled is FailoverReason.auth else remaining).append(left)
        if not (remaining or auth_remaining):
            return None
        return min(remaining or auth_remaining)

    def _backoff_for(self, classified, attempt: int) -> float:
        """Jittered backoff, or the Retry-After window (when short enough to sleep on)."""
        if classified.retry_after is not None and classified.retry_after <= self.max_inline_wait:
            return max(0.0, float(classified.retry_after))
        return jittered_backoff(attempt, base_delay=self.base_delay, max_delay=self.max_delay)

    def _skip_in_cooldown(self, entry: ChainEntry, model: str) -> float | None:
        if self.cooldowns is None:
            return None
        fp = entry.key_fingerprint
        if self.cooldowns.in_cooldown(
            provider=entry.provider_name,
            model=model,
            base_url=entry.base_url,
            account=fp,
            fingerprint=fp,
        ):
            return self.cooldowns.remaining_seconds(
                provider=entry.provider_name,
                model=model,
                base_url=entry.base_url,
                account=fp,
                fingerprint=fp,
            )
        return None

    def _target_model(self, index: int, model: str | None) -> str:
        """Model the walk uses for chain entry ``index`` (an explicit override wins on the first entry)."""
        entry = self.chain[index]
        return model if index == 0 and model else entry.model

    def _window(self, index: int, model: str | None) -> int | None:
        """Known context window of chain entry ``index``: config, else the model family's; None when only guessed."""
        target = self._target_model(index, model)
        return self.context_windows.get(target) or family_window(target)

    def _larger_left(self, model: str | None, tried: Collection[int], window: int) -> bool:
        """Whether an untried, non-cooling entry has a known window strictly larger than ``window``."""
        return any(
            i not in tried and not self._cooling(i, model) and (self._window(i, model) or 0) > window
            for i in range(len(self.chain))
        )

    @staticmethod
    def _entry_max_tokens(window: int | None, requested: int, estimate: int) -> int:
        """max_tokens for an entry: the request's, clamped to the room its known window leaves next to the prompt."""
        if not window:
            return requested
        return min(requested, max(window - estimate - CONTEXT_MARGIN, MIN_OUTPUT_TOKENS))

    @staticmethod
    def _overflow_room(classified, window: int | None, sent: int) -> int | None:
        """max_tokens that fits the window an overflow error names next to its prompt, or None when the prompt
        itself does not fit (or the error does not say how large it is)."""
        limit = classified.context_limit or window
        prompt = classified.prompt_tokens
        if prompt is None and classified.requested_tokens is not None:
            prompt = classified.requested_tokens - sent  # "you requested N tokens": the prompt plus max_tokens
        if not limit or prompt is None or prompt <= 0:
            return None
        room = limit - prompt - CONTEXT_MARGIN
        return room if MIN_OUTPUT_TOKENS <= room < sent else None

    def _entry_health(self, index: int, model: str | None) -> tuple[int, int, float, int]:
        """Failover-target sort key: last-known-good first, then fewest consecutive failures,
        then most-recent success, then chain order. Cooling entries are filtered before sorting
        (they are skipped, never tried), so the key only ranks working candidates.
        """
        entry = self.chain[index]
        target = self._target_model(index, model)
        is_good = (
            self.cooldowns is not None
            and self.cooldowns.last_good is not None
            and (entry.provider_name.lower(), target.lower(), entry.base_url.lower(), entry.key_fingerprint)
            == self.cooldowns.last_good
        )
        failures = (
            self.cooldowns.failure_count(
                provider=entry.provider_name,
                model=target,
                base_url=entry.base_url,
                account=entry.key_fingerprint,
            )
            if self.cooldowns is not None
            else 0
        )
        last_ok = (
            self.cooldowns.last_success_at(
                provider=entry.provider_name,
                model=target,
                base_url=entry.base_url,
                account=entry.key_fingerprint,
            )
            if self.cooldowns is not None
            else None
        )
        return (0 if is_good else 1, failures, -(last_ok or 0.0), index)

    def _cooling(self, index: int, model: str | None) -> bool:
        """Whether chain entry ``index`` is in active cooldown (failover skips it)."""
        if self.cooldowns is None:
            return False
        entry = self.chain[index]
        target = self._target_model(index, model)
        fp = entry.key_fingerprint
        return self.cooldowns.in_cooldown(
            provider=entry.provider_name,
            model=target,
            base_url=entry.base_url,
            account=fp,
            fingerprint=fp,
        )

    def _first_entry(self, model: str | None, tried: set[int]) -> int | None:
        """First entry to try: chain order, skipping cooling entries (existing behavior)."""
        for i in range(len(self.chain)):
            if i not in tried and not self._cooling(i, model):
                return i
        for i in range(len(self.chain)):
            if i not in tried:
                return i
        return None

    def _next_target(self, model: str | None, tried: set[int]) -> int | None:
        """Next-best WORKING failover target: untried, not cooling, last-known-good first,
        then fewest consecutive failures, then most-recent success, then chain order."""
        candidates = [i for i in range(len(self.chain)) if i not in tried and not self._cooling(i, model)]
        if not candidates:
            return None
        candidates.sort(key=lambda i: self._entry_health(i, model))
        return candidates[0]

    def _failover(
        self,
        entry: ChainEntry,
        target_model: str,
        reason: FailoverReason,
        attempt: int,
        exc: BaseException,
        *,
        entry_index: int,
        retry_after: float | None = None,
        model_override: str | None = None,
        tried: Collection[int] | None = None,
        model_missing: bool = False,
    ) -> None:
        # Without a declared long window jittered_backoff already separated the retries; the cooldown
        # then uses its own ladder.
        armed = self.cooldowns.arm(
            reason,
            provider=entry.provider_name,
            model=target_model,
            base_url=entry.base_url,
            account=entry.key_fingerprint,
            retry_after=retry_after,
            fingerprint=entry.key_fingerprint,
            keyless=entry.keyless,
            model_missing=model_missing,
        )
        if armed and (retry_after is not None or reason in BREAKER_REASONS or reason is FailoverReason.bad_request):
            self._emit(
                "router.cooldown",
                entry,
                attempt=attempt + 1,
                reason=reason.value,
                detail=f"cooling down {armed:.0f}s: {summarize(exc)}",
                extra={"seconds": armed, "until": self.cooldowns.wall() + armed},
            )
        # The event names the entry the walk will actually try next (health-aware target,
        # not just the next chain position).
        next_entry: ChainEntry | None = None
        if tried is not None:
            nxt = self._next_target(model_override, set(tried))
            next_entry = self.chain[nxt] if nxt is not None else None
        else:
            nxt = entry_index + 1
            next_entry = self.chain[nxt] if nxt < len(self.chain) else None
        self._emit(
            "router.failover",
            entry,
            attempt=attempt + 1,
            reason=reason.value,
            detail=summarize(exc),
            extra={"model": next_entry.model} if next_entry is not None else {},
        )

    def _emit_exhausted(self, last_reason: FailoverReason | None, last_detail: str = "") -> None:
        tried = f"{len(self.chain)} provider{'s' if len(self.chain) != 1 else ''} tried"
        self._emit(
            "router.exhausted",
            None,  # walk-level event, no single entry
            attempt=len(self.chain),
            reason=last_reason.value if last_reason else "unknown",
            detail=f"{tried}; last error: {last_detail}" if last_detail else tried,
        )

    def _emit(
        self,
        kind: str,
        entry: ChainEntry | None = None,
        *,
        attempt: int = 0,
        reason: str = "",
        detail: str = "",
        extra: dict[str, Any] | None = None,
    ) -> None:
        if self.on_event is None:
            return
        event = RouterEvent(
            kind=kind,
            provider=entry.provider_name if entry else "",
            model=(entry.model if entry else "") or (extra or {}).get("model", ""),
            attempt=attempt,
            reason=reason,
            detail=detail,
            extra={**(extra or {}), "tier": self.tier},
        )
        try:
            self.on_event(event)
        except Exception:  # noqa: BLE001 - a sink that fails (a client gone mid-turn) must not abort the walk (#148)
            logger.warning("router event sink failed on %s", kind, exc_info=True)


def _hop(entry: ChainEntry, model: str, reason: str) -> dict[str, str]:
    """One entry the walk passed over, as the "done" event's ``route.hops`` lists it."""
    return {"provider": entry.provider_name, "model": model, "reason": reason}


class ProviderStreamError(Exception):
    """A provider surfaced a mid-stream failure as an error event."""


class AnswerFiltered(Exception):
    """The entry answered with a filtered or refused completion while another entry is left to try."""
