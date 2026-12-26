"""How much context a request may use: per-model windows, the compaction threshold and in-turn elision.

Compaction used to start at a fixed 80k estimated tokens whatever the model, counted without the system prompt and
the tool schemas, and only between turns; inside a turn every old tool result was re-sent in full on every call.
"""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Mapping, Sequence
from typing import Any

from k3code.providers.types import Message, ToolSpec, is_late_result, late_result_tool, result_id

#: Built-in context windows by model family (prefix of the model id, after any "vendor/" part); see context_window.
#: sonnet, opus and haiku are the Claude Code aliases the claude-cli provider sends.
FAMILY_WINDOWS: tuple[tuple[str, int], ...] = (
    ("claude", 200_000),
    ("sonnet", 200_000),
    ("opus", 200_000),
    ("haiku", 200_000),
    ("gpt-4o", 128_000),
    ("gpt-4.1", 1_047_576),
    ("subq-savant", 4_000_000),
)
#: Window of an id with no config entry and no known family, mostly a gateway alias (auto/coding-manual) in front of a
#: large model. It was 32k, which compacted those sessions at ~22k tokens. 128k is the floor of current models; a
#: smaller model that overflows is not lost: the gateway compacts on the provider's ContextOverflow and retries once.
#: `k3code doctor` names each id that gets this value.
FALLBACK_WINDOW = 128_000
#: Compaction between turns starts at this share of the active model's window (context.compact_at_ratio).
COMPACT_AT_RATIO = 0.7
#: In a turn, old tool results are elided from the request once it passes this share of the window...
ELIDE_AT_RATIO = 0.5
#: ...except the results of the last ELIDE_KEEP_CALLS tool calls and results of at most ELIDE_MIN_CHARS chars.
ELIDE_KEEP_CALLS = 6
ELIDE_MIN_CHARS = 2000


def window_override(config: Any, model_id: str) -> int | None:
    """The user's ``context_windows.<model_id>`` (``tune.set context_window``), or None when unset."""
    tokens = (getattr(config, "context_windows", None) or {}).get(model_id)
    return int(tokens) if tokens else None


def _explicit_window(config: Any, model_id: str) -> int | None:
    """The user's override, else the ``models.<model_id>.context_window`` from config, or None when unset."""
    if (override := window_override(config, model_id)) is not None:
        return override
    entry = (getattr(config, "models", None) or {}).get(model_id) or {}
    if isinstance(entry, dict) and entry.get("context_window"):
        return int(entry["context_window"])
    return None


def context_window(config: Any, model_id: str) -> int:
    """Tokens the model ``model_id`` takes: the user's ``context_windows.<id>``, else an explicit
    ``models.<id>.context_window`` entry, else the family window, else FALLBACK_WINDOW."""
    return _explicit_window(config, model_id) or family_window(model_id) or FALLBACK_WINDOW


def router_window(config: Any, router: Any, fallback_model: str) -> int:
    """The context window of the model ``router`` tries first: the request is built for it.

    The smallest window in the chain used to win, so one small fallback model (a cheap tier, an escalated one)
    started in-turn elision at 50% of its window even when the active model had millions of tokens. A failover to a
    smaller entry stays safe without that: the router clamps ``max_tokens`` to each entry's known window and raises
    ``ContextOverflow`` when the prompt itself cannot fit, which the gateway answers by compacting and retrying once.
    ``fallback_model``: the window to use when the router's chain names no model."""
    entries = getattr(router, "chain", None) or []
    first = next((e.model for e in entries if e.model), "")
    return context_window(config, first or fallback_model)


def tool_output_chars(config: Any) -> int | None:
    """``context.tool_output_chars`` from config, or None when unset (the loop then clips at its default)."""
    return int((getattr(config, "context", None) or {}).get("tool_output_chars", 0)) or None


def has_explicit_window(config: Any, model_id: str) -> bool:
    """Whether config sets ``models.<model_id>.context_window``."""
    return _explicit_window(config, model_id) is not None


def family_window(model_id: str) -> int | None:
    """The built-in window of the model's family, or None when no family in FAMILY_WINDOWS matches."""
    name = model_id.lower().rsplit("/", 1)[-1]
    for prefix, window in FAMILY_WINDOWS:
        if name.startswith(prefix):
            return window
    return None


#: What /autocompact accepts as an explicit limit: below the floor every turn would compact (the system prompt and the
#: tool schemas alone are several thousand tokens), above the ceiling the provider rejects the request first.
MIN_COMPACT_TOKENS = 2_000
MIN_COMPACT_RATIO = 0.1
MAX_COMPACT_RATIO = 0.95


@dataclasses.dataclass(frozen=True)
class AutoCompact:
    """When a session is compacted on its own: never (``enabled`` False), at ``tokens`` estimated tokens, at ``ratio``
    of the model's window, or (both None) at COMPACT_AT_RATIO of it."""

    enabled: bool = True
    tokens: int | None = None
    ratio: float | None = None

    @property
    def mode(self) -> str:
        """``off``, ``tokens`` (a fixed limit), ``ratio`` (a share of the window) or ``auto`` (the default share)."""
        if not self.enabled:
            return "off"
        return "tokens" if self.tokens else "ratio" if self.ratio else "auto"


def _positive_int(value: Any) -> int | None:
    try:
        n = int(value)
    except (TypeError, ValueError):
        return None
    return n if n > 0 else None


def _share(value: Any) -> float | None:
    try:
        r = float(value)
    except (TypeError, ValueError):
        return None
    return r if 0 < r <= 1 else None


def autocompact_policy(config: Any, override: Mapping[str, Any] | None = None) -> AutoCompact:
    """The automatic-compaction policy: ``override`` (a session's own setting, see /autocompact --session) replaces the
    config's ``context.autocompact`` / ``compact_at_tokens`` / ``compact_at_ratio`` as a whole. A value that is no
    positive number counts as unset: a bad hand-edit must not break a turn."""
    src: Mapping[str, Any] = override or dict(getattr(config, "context", None) or {})
    key = "enabled" if override else "autocompact"
    tokens_key, ratio_key = ("tokens", "ratio") if override else ("compact_at_tokens", "compact_at_ratio")
    return AutoCompact(
        enabled=bool(src.get(key, True)), tokens=_positive_int(src.get(tokens_key)), ratio=_share(src.get(ratio_key))
    )


def session_defaults(config: Any) -> dict[str, Any]:
    """The context settings a session starts with and keeps (``meta["defaults"]``), whatever the config becomes later.
    What is chosen in the session itself (``meta["context_windows"]``, ``meta["autocompact"]``) goes before them."""
    now = autocompact_policy(config)
    return {
        "context_windows": dict(getattr(config, "context_windows", None) or {}),
        "autocompact": {"enabled": now.enabled, "tokens": now.tokens, "ratio": now.ratio},
    }


def compact_threshold(config: Any, model_id: str, policy: AutoCompact | None = None) -> int:
    """Estimated tokens at which a session is compacted: the policy's absolute limit (``context.compact_at_tokens``)
    when set, else its ratio (``context.compact_at_ratio``, default COMPACT_AT_RATIO) of the model's window."""
    policy = policy or autocompact_policy(config)
    if policy.tokens:
        return policy.tokens
    return int(context_window(config, model_id) * (policy.ratio or COMPACT_AT_RATIO))


def _text_tokens(text: str) -> int:
    """Estimated tokens of ``text`` (~4 chars per token for ascii; CJK chars are 3 bytes in utf-8)."""
    return len(text.encode("utf-8")) // 4


def overhead_tokens(system_prompt: str, specs: Sequence[ToolSpec]) -> int:
    """Estimated tokens of what every request carries besides the conversation: system prompt and tool schemas."""
    schemas = [{"name": s.name, "description": s.description, "parameters": s.parameters} for s in specs]
    return _text_tokens(system_prompt) + _text_tokens(json.dumps(schemas, ensure_ascii=False))


def message_tokens(messages: Sequence[Message]) -> int:
    """Estimated tokens of messages as sent (~4 chars per token for ascii, byte-weighted), tool calls included."""
    nbytes = 0
    for m in messages:
        nbytes += len((m.content or "").encode("utf-8"))
        for tc in m.tool_calls:
            nbytes += len(tc.name.encode("utf-8")) + len(
                (tc.raw_arguments or json.dumps(tc.arguments, ensure_ascii=False)).encode("utf-8")
            )
    return nbytes // 4


#: Chars of a decision-model note rendered after the elide marker
#: (mirrors context_select.NOTE_CHARS; local to avoid a cycle).
_NOTE_CHARS = 300


def elide_marker(name: str | None, chars: int) -> str:
    return (
        f"[earlier {name or 'tool'} result elided: {chars} chars — re-run if needed] "
        "(new arguments only; never re-run just to recover this text)"
    )


def _old_results(messages: Sequence[Message]) -> list[int]:
    """Where the tool results (late ones included) older than the last ELIDE_KEEP_CALLS are."""
    return [i for i, m in enumerate(messages) if m.role == "tool" or is_late_result(m)][:-ELIDE_KEEP_CALLS]


def _elided(m: Message, note: str) -> Message:
    """``m`` with its content replaced by the marker and ``note``."""
    late = is_late_result(m)
    marker = elide_marker(late_result_tool(m) if late else m.name, len(m.content or ""))
    text = f"{marker}\nStill relevant: {note}" if note else marker
    if late:  # still a user message: fenced as before, or it would read as the user's words
        from k3code.tools.mcpcalls import late_message  # local: k3code.tools is heavy and this module is not

        text = late_message(str((m.meta or {})["late_result"]), late_result_tool(m), text, ELIDE_MIN_CHARS)
    elif note and "untrusted" in (m.meta or {}):  # the note quotes what a page or a server wrote
        from k3code.tools.mcpcalls import fence

        text = fence(text)
    return dataclasses.replace(m, content=text)


def elision_candidates(
    messages: Sequence[Message], *, elided: set[str], keep: set[str] | frozenset[str] = frozenset()
) -> list[Message]:
    """The tool results a request over the threshold would newly elide (see elide_old_results), in order."""
    return [
        messages[i]
        for i in _old_results(messages)
        if result_id(messages[i])  # an id-less result is never elided (see elide_old_results): not a candidate
        and result_id(messages[i]) not in keep
        and result_id(messages[i]) not in elided
        and len(messages[i].content or "") > ELIDE_MIN_CHARS
    ]


def elide_old_results(
    messages: Sequence[Message],
    *,
    over: bool,
    elided: set[str],
    keep: set[str] | frozenset[str] = frozenset(),
    notes: dict[str, str] | None = None,
) -> list[Message]:
    """The request with old tool results replaced by a marker; ``messages`` itself is not changed.

    Results older than the last ELIDE_KEEP_CALLS tool results and longer than ELIDE_MIN_CHARS are elided while the
    request is ``over`` the threshold. A result once elided stays elided for the rest of the turn (its id is added to
    ``elided``), so the request prefix does not flip back and forth around the threshold. Ids in ``keep`` are never
    elided (a later "unchanged since" read points at them). ``notes`` (from the decision model, see
    k3code.context_select) holds what is still worth knowing of an elided result; it follows the marker.
    """
    old = set(_old_results(messages))
    out: list[Message] = []
    for i, m in enumerate(messages):
        # A result with no id cannot be tracked across requests: eliding it rewrites the prefix every step for no
        # gain (every id-less result collapses to "" in `elided`). Leave it whole.
        rid = result_id(m)
        candidate = i in old and bool(rid) and rid not in keep and bool(m.content)
        if candidate and (rid in elided or (over and len(m.content or "") > ELIDE_MIN_CHARS)):
            elided.add(rid)
            m = _elided(m, ((notes or {}).get(rid) or "")[:_NOTE_CHARS])
        out.append(m)
    return out


#: How much a new provider report moves the calibration, and the range it may take (a report far outside it is a
#: different tokenizer or an image, not a trend).
CALIBRATION_ALPHA = 0.3
CALIBRATION_MIN, CALIBRATION_MAX = 0.5, 2.0
#: Tokens kept free for the reply on top of ``max_tokens`` (see elide_threshold).
RESERVE_MARGIN = 1024


class TokenCalibration:
    """Real tokens per estimated token. The estimate is bytes/4, which is off by a lot for code, JSON or non-English
    text; every provider reply carries the real prompt size, so the first report sets the ratio and later ones move it
    (an exponential moving average, clamped). A session shares one across its turns and tiers."""

    def __init__(self) -> None:
        self.ratio = 1.0
        self.samples = 0

    def observe(self, real_tokens: int, estimate: int) -> None:
        """One request: the provider counted ``real_tokens`` where the estimate said ``estimate``."""
        if real_tokens <= 0 or estimate <= 0:
            return
        r = min(CALIBRATION_MAX, max(CALIBRATION_MIN, real_tokens / estimate))
        self.ratio = r if self.samples == 0 else (1 - CALIBRATION_ALPHA) * self.ratio + CALIBRATION_ALPHA * r
        self.samples += 1

    def correct(self, estimate: int) -> int:
        """``estimate`` as the provider would count it."""
        return round(estimate * self.ratio)


def elide_threshold(window: int, ratio: float, max_tokens: int) -> float:
    """Estimated request size past which old tool results are elided: ``ratio`` of the window, or less when the reply
    needs room: a request must leave ``max_tokens`` (plus RESERVE_MARGIN) free, which on a small window is more than the
    share the ratio leaves. A window the reply alone would fill keeps the plain share."""
    limit = window - max_tokens - RESERVE_MARGIN
    plain = window * ratio
    return min(plain, limit) if limit > 0 else plain
