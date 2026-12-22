"""Doom-loop guard: detect stuck repetitions and break them.

Triggers:
- the same tool + normalized args called 3+ times in a row;
- an identical assistant message (without tool calls) repeated 2+ times;
- on results (a reminder only, once per pattern and turn): the same failure signature 3 tool calls in a row, whatever
  their args, and ABABAB alternation of two calls (with their outcomes) over the last 6 calls.

Run-level triggers count across a goal's continuation turns (only a fresh user prompt resets them). They catch loops
whose steps all differ, which nothing above sees:
- denials: a call the permission policy refused (hardline, deny rule, classifier, unattended approval). The first gets
  a note not to route around it; the ``deny_stop``-th stops the run. Trying the same read through another tool after a
  refusal is the loop;
- wandering: ``wander_note`` tool calls without a successful write/edit of a file the run had not changed yet get a
  note, ``wander_stop`` stop the run (hundreds of distinct reads and searches that lead nowhere);
- output cap: the ``cut_note``-th model reply in a row cut off at ``max_tokens`` gets a note, the ``cut_stop``-th stops
  the run (degenerate output that runs to the cap every time).
A threshold of 0 turns that trigger off. These stops end the turn as ``needs_input``; they never climb a tier. A /goal
goes on after a wandering stop with a note to change approach; the third in a row pauses it (``resume_after_wander``).

Behavior on first trigger: inject a corrective system note telling the model
what it is repeating and to try a different approach (once). On a second
consecutive trigger: stop the turn and mark the session ``needs_input``.

Arg normalization: JSON-dump with sorted keys; strings are stripped of
trailing whitespace; numeric-like values are compared by canonical JSON
encoding so ``30`` and ``30.0`` count as the same.
"""

from __future__ import annotations

import json
from collections import deque
from dataclasses import dataclass
from enum import Enum
from typing import Any

TOOL_REPEATS = 3  # same tool+args N times in a row
TEXT_REPEATS = 2  # identical assistant text N times in a row

CORRECTIVE_NOTE = (
    "[loop guard] You have repeated the same {what} {n} times in a row. "
    "Stop and reconsider: try a different approach, inspect the result of the "
    "last call (it may already contain the answer), or ask the user for help. "
    "Repeating it again will end the turn."
)

FAILURE_REPEATS = 3  # the same failure signature N tool calls in a row (the args may differ)
ALTERNATION_WINDOW = 6  # ABABAB over the last N calls (call and outcome alike)
DENY_STOP = 2  # policy refusals in one run before it stops
WANDER_NOTE = 60  # tool calls without progress (a newly changed file) before a note
WANDER_STOP = 120  # ... and before the run stops
CUT_NOTE = 2  # model replies in a row cut off at max_tokens before a note
CUT_STOP = 4  # ... and before the run stops
#: run-level stop kinds (escalation reason ``loop_guard:<kind>``): a stronger tier hits the same wall, so the turn
#: waits for the user instead of climbing
RUN_STOP_KINDS = frozenset({"deny", "wander", "cut"})

DENY_NOTE = (
    "[loop guard] That call was refused by the permission policy ({reason}). Do not try to reach the same thing "
    "another way (another tool, command, path or copy): that is refused too, and the next refusal ends the turn. "
    "Go on with what does not need it, or ask the user."
)
DENY_STOP_NOTE = (
    "I stopped because {n} calls were refused by the permission policy in this run (last: {reason}). "
    "I will not work around a refusal. Please tell me how to proceed, or allow what is needed."
)
WANDER_NOTE_TEXT = (
    "[loop guard] {n} tool calls in this run without changing a new file. Check what you have against the task: if "
    "you have the answer, give it; if the task has no clear end, say what you found and ask. More calls without "
    "progress end the turn."
)
WANDER_STOP_NOTE = (
    "I stopped because I made {n} tool calls without progress (no file changed through write/edit; edits made through "
    "bash do not count). Please tell me what you need next, or narrow the task. The limit is "
    "reliability.loop_limits.wander_stop (0 turns it off)."
)
CUT_NOTE_TEXT = (
    "[loop guard] Your last {n} replies all ran to the output limit. If a reply repeats what it already said, stop and "
    "answer briefly; otherwise continue, and write long content with the write tool, not in the reply."
)
CUT_STOP_NOTE = (
    "I stopped because {n} replies in a row ran to the output token limit; the model may be producing degenerate "
    "output. Please check the last reply and tell me how to proceed."
)

SAME_FAILURE_NOTE = (
    "[loop guard] The last {n} tool calls failed the same way. Last call: {call}. Error: {error}. "
    "Trying it again, or a small variation of it, will fail again: take a different approach (another command or "
    "tool, fix what the error names first, check the arguments), or ask the user."
)
ALTERNATION_NOTE = (
    "[loop guard] You are alternating between the same two tool calls ({n} times each, with the same results "
    "each time). That is a loop: use what those results already tell you and change approach, or ask the user."
)


def normalize_args(args: Any) -> str:
    """Canonical fingerprint of tool-call arguments for repetition detection."""
    return json.dumps(_normalize(args), sort_keys=True, default=str)


def _normalize(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _normalize(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_normalize(v) for v in value]
    if isinstance(value, str):
        return value.rstrip()
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return float(value)
    return value


#: blocked repeats one run may make before it ends (``--max-tool-repetitions``): the next one stops the run
REPEAT_BLOCK_STOP = 3
REPEAT_BLOCKED = (
    "blocked: identical call repeated {n} times in a row; change approach. This call was not run, and more blocked "
    "repeats end the run."
)


@dataclass
class RepeatBlocker:
    """``k3code -p --max-tool-repetitions N``: the N-th call in a row of one tool with identical (normalized)
    arguments is not run, and neither is the next identical one; a different call starts the count afresh. More than
    ``REPEAT_BLOCK_STOP`` blocked calls in one run end it. ``limit`` 0 = off."""

    limit: int = 0

    def __post_init__(self) -> None:
        self._key: str | None = None
        self._run = 0
        self.blocked = 0  # blocked calls in this run

    def blocks(self, tool: str, args: Any) -> bool:
        """Record a requested call; True when it must not run."""
        if not self.limit:
            return False
        key = f"{tool}:{normalize_args(args)}"
        self._run = self._run + 1 if key == self._key else 1
        self._key = key
        if self._run < self.limit:
            return False
        self.blocked += 1
        return True

    @property
    def exhausted(self) -> bool:
        return self.blocked > REPEAT_BLOCK_STOP


class Verdict(Enum):
    OK = "ok"  # nothing suspicious
    NOTE = "note"  # first trigger: inject a corrective system note
    STOP = "stop"  # second trigger: stop the turn, mark needs_input


@dataclass
class GuardOutcome:
    verdict: Verdict
    note: str = ""  # corrective note for NOTE verdicts
    key: str = ""  # fingerprint of what repeated


@dataclass
class LoopGuard:
    """Stateful repetition detector for one session/turn."""

    tool_repeats: int = TOOL_REPEATS
    text_repeats: int = TEXT_REPEATS
    failure_repeats: int = FAILURE_REPEATS
    deny_stop: int = DENY_STOP
    wander_note: int = WANDER_NOTE
    wander_stop: int = WANDER_STOP
    cut_note: int = CUT_NOTE
    cut_stop: int = CUT_STOP

    def __post_init__(self) -> None:
        self._last_tool_key: str | None = None
        self._tool_run = 0
        self._last_text_key: str | None = None
        self._text_run = 0
        self._note_injected = False  # one note per repeated pattern
        self._note_key: str | None = None
        self.needs_input = False
        self.stop_kind = ""  # the run-level stop that ended this turn (RUN_STOP_KINDS), "" for none
        self.progress = 0  # newly changed files over the guard's life: a caller compares it to see progress
        self._reset_results()
        self._reset_run()

    def _reset_run(self) -> None:
        self._denies = 0
        self._idle_calls = 0  # tool calls since the last newly changed file
        self._changed: set[str] = set()  # files this run changed: rewriting one is not progress
        self._wander_noted = False
        self._wander_stops = 0  # wandering stops a goal went on after, since the last newly changed file
        self._cut_run = 0

    def _reset_results(self) -> None:
        self._recent: deque[str] = deque(maxlen=ALTERNATION_WINDOW)  # call+outcome keys, newest last
        self._fail_key: str | None = None
        self._fail_run = 0
        self._result_notes: set[str] = set()  # result patterns already reminded about this turn

    def reset(self, *, run: bool = True) -> None:
        """Start a fresh turn; ``run=False`` keeps the run-level counts (a goal's continuation turn, a tier climb)."""
        self._last_tool_key = None
        self._tool_run = 0
        self._last_text_key = None
        self._text_run = 0
        self._note_injected = False
        self._note_key = None
        self.needs_input = False
        self.stop_kind = ""
        self._reset_results()
        if run:
            self._reset_run()

    def observe_tool_call(self, tool: str, args: Any) -> GuardOutcome:
        """Record a tool call; detect same-tool+args runs."""
        key = f"tool:{tool}:{normalize_args(args)}"
        if key == self._last_tool_key:
            self._tool_run += 1
        else:
            self._last_tool_key = key
            self._tool_run = 1
            self._note_injected = False
            self._note_key = None
        # A tool call breaks any text run.
        self._last_text_key = None
        self._text_run = 0
        return self._verdict(key, self._tool_run, self.tool_repeats, what=f"tool call `{tool}`")

    def observe_tool_result(
        self, tool: str, args: Any, failure: str | None, call: str = "", *, changed: str | None = None
    ) -> GuardOutcome:
        """Record a tool call's outcome (``failure``: its error signature, None on success); NOTE once per pattern.

        Requests alone miss loops whose calls differ: the same failing command with tweaked args, and ABAB
        alternation between two calls. ``call`` names the call in the reminder (``bash `npm test` ``). ``changed``:
        the file a successful write/edit changed (the wandering check's progress mark). A wandering STOP wins over
        the reminders; a wandering note comes after them.
        """
        wander = self._observe_progress(changed if failure is None else None)
        if wander.verdict is Verdict.STOP:
            return wander
        key = f"{tool}:{normalize_args(args)}->{failure or 'ok'}"
        self._recent.append(key)
        if failure is None:
            self._fail_key, self._fail_run = None, 0
        else:
            fail_key = f"{tool}:{failure}"
            self._fail_run = self._fail_run + 1 if fail_key == self._fail_key else 1
            self._fail_key = fail_key
            if self._fail_run >= self.failure_repeats and fail_key not in self._result_notes:
                self._result_notes.add(fail_key)
                return GuardOutcome(
                    Verdict.NOTE,
                    note=SAME_FAILURE_NOTE.format(n=self._fail_run, call=call or tool, error=failure),
                    key=f"fail:{fail_key}",
                )
        r = list(self._recent)
        if len(r) == ALTERNATION_WINDOW and r[0] != r[1] and all(r[i] == r[i % 2] for i in range(len(r))):
            pair = "|".join(sorted(r[:2]))
            if pair not in self._result_notes:
                self._result_notes.add(pair)
                return GuardOutcome(Verdict.NOTE, note=ALTERNATION_NOTE.format(n=len(r) // 2), key=f"abab:{pair}")
        return wander if wander.verdict is Verdict.NOTE else GuardOutcome(Verdict.OK, key=key)

    def _observe_progress(self, changed: str | None) -> GuardOutcome:
        if changed and changed not in self._changed:
            self._changed.add(changed)
            self._idle_calls, self._wander_noted, self._wander_stops = 0, False, 0
            self.progress += 1
            return GuardOutcome(Verdict.OK)
        self._idle_calls += 1
        n = self._idle_calls
        if self.wander_stop and n >= self.wander_stop:
            self.needs_input = True
            self.stop_kind = self.stop_kind or "wander"  # as in the loop: a refusal or output-cap stop wins
            return GuardOutcome(Verdict.STOP, note=WANDER_STOP_NOTE.format(n=n), key="wander:")
        if self.wander_note and n >= self.wander_note and not self._wander_noted:
            # pending until delivered(): a same-failure/ABAB reminder may win this call, and the note must still come
            return GuardOutcome(Verdict.NOTE, note=WANDER_NOTE_TEXT.format(n=n), key="wander:")
        return GuardOutcome(Verdict.OK)

    @property
    def wander_stops(self) -> int:
        """Wandering stops a goal already went on after, since the last newly changed file."""
        return self._wander_stops

    def resume_after_wander(self) -> int:
        """A goal goes on after a wandering stop: count its calls from zero. Returns the stops in a row without a newly
        changed file between them, this one included."""
        self._wander_stops += 1
        self._idle_calls, self._wander_noted, self.stop_kind = 0, False, ""
        return self._wander_stops

    def delivered(self, outcome: GuardOutcome) -> None:
        """The caller put ``outcome``'s note into the conversation: a wandering note is then not repeated."""
        if outcome.verdict is Verdict.NOTE and outcome.key == "wander:":
            self._wander_noted = True

    def observe_denial(self, reason: str) -> GuardOutcome:
        """Record a call the permission policy refused: a note the first time, STOP at ``deny_stop`` in one run."""
        if not self.deny_stop:
            return GuardOutcome(Verdict.OK)
        self._denies += 1
        lines = (reason or "").strip().splitlines()
        first = lines[0][:160] if lines else "denied"
        if self._denies >= self.deny_stop:
            self.needs_input = True
            self.stop_kind = "deny"
            return GuardOutcome(Verdict.STOP, note=DENY_STOP_NOTE.format(n=self._denies, reason=first), key="deny:")
        return GuardOutcome(Verdict.NOTE, note=DENY_NOTE.format(reason=first), key="deny:")

    def observe_cut(self, cut: bool) -> GuardOutcome:
        """Record whether a model reply was cut off at max_tokens: a note at ``cut_note`` in a row, STOP at
        ``cut_stop``."""
        self._cut_run = self._cut_run + 1 if cut else 0
        n = self._cut_run
        if self.cut_stop and n >= self.cut_stop:
            self.needs_input = True
            return GuardOutcome(Verdict.STOP, note=CUT_STOP_NOTE.format(n=n), key="cut:")
        if self.cut_note and n == self.cut_note:
            return GuardOutcome(Verdict.NOTE, note=CUT_NOTE_TEXT.format(n=n), key="cut:")
        return GuardOutcome(Verdict.OK)

    def observe_message(self, content: str | None) -> GuardOutcome:
        """Record an assistant message without tool calls (or None → skip)."""
        if content is None:
            return GuardOutcome(Verdict.OK)
        key = f"text:{content.rstrip()}"
        if key == self._last_text_key:
            self._text_run += 1
        else:
            self._last_text_key = key
            self._text_run = 1
            self._note_injected = False
            self._note_key = None
        # A text message resets the tool run (interleaving means not "in a row").
        self._last_tool_key = None
        self._tool_run = 0
        return self._verdict(key, self._text_run, self.text_repeats, what="message")

    def _verdict(self, key: str, run: int, threshold: int, *, what: str) -> GuardOutcome:
        if run < threshold:
            return GuardOutcome(Verdict.OK, key=key)
        if self._note_key != key:
            # Fresh pattern: first trigger → corrective note.
            self._note_key = key
            self._note_injected = True
            return GuardOutcome(
                Verdict.NOTE,
                note=CORRECTIVE_NOTE.format(what=what, n=run),
                key=key,
            )
        if self._note_injected:
            # Already warned for this pattern → stop the turn.
            self.needs_input = True
            return GuardOutcome(
                Verdict.STOP,
                note=f"[loop guard] {what} repeated again after the warning; stopping the turn.",
                key=key,
            )
        self._note_injected = True
        return GuardOutcome(Verdict.NOTE, note=CORRECTIVE_NOTE.format(what=what, n=run), key=key)
