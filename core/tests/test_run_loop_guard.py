"""Run-level loop guard: refusals routed around, wandering without progress, replies that keep hitting the output cap.

A session whose tool calls all differed (no exact repeat, no same failure) read a refused file through one tool after
another, made hundreds of calls toward nothing, and wrote replies of 200k characters that ran to max_tokens every
time; no guard noticed. These pin the triggers that stop such a run, and that the stop waits for the user."""

from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace

from k3code.agent import loop as agent_loop
from k3code.agent.loop import GUARD_SKIPPED, RUN_NOTE_META, AgentLoop
from k3code.gateway.server import _run_level_stop
from k3code.providers.types import Message, StreamEvent, ToolCall, ToolSpec, Usage, is_continuation
from k3code.reliability import Reliability, ReliabilitySettings, loopguard
from k3code.reliability.hooks import loop_guard_from, reliability_settings
from k3code.reliability.loopguard import LoopGuard, Verdict
from k3code.router import Router, build_chain


class _Steps:
    """Plays one scripted reply per model call: (tool calls, text, stop_reason); then a final "done"."""

    name = "fake"
    base_url = "https://fake.test"

    def __init__(self, steps: list[tuple[list[ToolCall], str | None, str | None]]) -> None:
        self.steps, self.n = steps, 0
        self.seen: list[list[Message]] = []

    async def stream(self, messages, tools, model, *, max_tokens=8192, temperature=None):
        self.seen.append(list(messages))
        calls, text, stop = self.steps[self.n] if self.n < len(self.steps) else ([], "done", None)
        self.n += 1
        msg = Message(role="assistant", content=text, tool_calls=calls, stop_reason=stop)
        yield StreamEvent(type="done", message=msg, usage=Usage())

    async def aclose(self) -> None:
        pass


def _loop(tmp: Path, steps, *, limits: dict | None = None, max_tool_errors: int = 0) -> tuple[AgentLoop, _Steps]:
    provider = _Steps(steps)
    settings = ReliabilitySettings(loop_limits=limits or {})
    settings.flags.netwatch = settings.flags.persistent_retry = settings.flags.journal = False
    loop = AgentLoop(
        Router(build_chain([provider], [["m"]]), max_retries=0),
        system_prompt="t",
        permission_mode="yolo",
        cwd=tmp,
        max_turns=60,
        max_tool_errors=max_tool_errors,
        reliability=Reliability.from_settings(settings),
    )

    async def probe(arguments, *, cwd=None):
        return {"content": f"looked at {arguments['n']}"}

    spec = ToolSpec(
        name="probe", description="", parameters={"type": "object", "properties": {"n": {"type": "integer"}}}
    )
    loop.tools.register(spec, probe)
    return loop, provider


def _call(i: int, name: str, **args) -> ToolCall:
    return ToolCall(id=f"c{i}", name=name, arguments=args)


async def _run(loop: AgentLoop, prompt: str = "go", meta: dict | None = None) -> list[StreamEvent]:
    return [e async for e in loop.run(prompt, prompt_meta=meta)]


def _answered(messages: list[Message]) -> bool:
    """Every assistant tool call has a tool result (an unanswered one is a 400 on OpenAI-compatible providers)."""
    asked = {c.id for m in messages if m.role == "assistant" for c in m.tool_calls}
    return asked <= {m.tool_call_id for m in messages if m.role == "tool"}


# ── the guard itself ──


def test_a_refusal_gets_a_note_and_the_second_stops_the_run():
    g = LoopGuard()
    first = g.observe_denial("Hardline deny (sensitive-path): .env")
    assert first.verdict is Verdict.NOTE and "Do not try to reach the same thing" in first.note
    assert ".env" in first.note and not g.needs_input
    second = g.observe_denial("Hardline deny (dotenv-cat): cat .env")
    assert second.verdict is Verdict.STOP and second.key == "deny:" and g.needs_input
    assert "2 calls were refused" in second.note


def test_calls_without_a_newly_changed_file_note_then_stop():
    g = LoopGuard(wander_note=3, wander_stop=5, wander_recoveries=0)
    outcomes = [g.observe_tool_result("probe", {"n": i}, None) for i in range(3)]
    g.delivered(outcomes[-1])  # the caller put the note into the conversation
    outcomes += [g.observe_tool_result("probe", {"n": i}, None) for i in range(3, 5)]
    assert [o.verdict for o in outcomes] == [Verdict.OK, Verdict.OK, Verdict.NOTE, Verdict.OK, Verdict.STOP]
    assert g.needs_input


def test_a_wandering_note_a_same_failure_reminder_took_the_place_of_still_comes():
    g = LoopGuard(wander_note=3, wander_stop=50)
    keys = [g.observe_tool_result("bash", {"command": f"x{i}"}, "exit 1").key for i in range(5)]
    assert keys[2].startswith("fail:") and "wander:" in keys[3:]  # not lost behind the reminder


async def test_a_wandering_note_held_back_by_a_reminder_in_the_same_step_comes_next_time(tmp_path):
    steps = [([_call(i, "probe", n=i)], None, None) for i in range(12)]
    loop, provider = _loop(tmp_path, steps, limits={"wander_note": 3, "wander_stop": 40})
    loop.reliability.loop_guard.observe_tool_result = _shadow_first_note(loop.reliability.loop_guard)
    await _run(loop)
    seen = [any("without changing a new file" in (m.content or "") for m in msgs) for msgs in provider.seen]
    assert any(seen)


def _shadow_first_note(guard):
    """The first wandering NOTE is swallowed (as when a reminder in the same step holds it back)."""
    real, state = guard.observe_tool_result, {"shadowed": False}

    def observe(*a, **k):
        out = real(*a, **k)
        if out.key == "wander:" and not state["shadowed"]:
            state["shadowed"] = True
            return type(out)(Verdict.OK, key="ok")
        return out

    return observe


def test_only_a_file_not_changed_before_counts_as_progress():
    g = LoopGuard(wander_note=0, wander_stop=3, wander_recoveries=0)
    g.observe_tool_result("probe", {"n": 1}, None)
    g.observe_tool_result("probe", {"n": 2}, None)
    assert g.observe_tool_result("write", {"path": "a"}, None, changed="a").verdict is Verdict.OK  # progress: resets
    g.observe_tool_result("probe", {"n": 3}, None)
    g.observe_tool_result("write", {"path": "a"}, None, changed="a")  # the same file again is not progress
    assert g.observe_tool_result("probe", {"n": 4}, None).verdict is Verdict.STOP


def test_replies_cut_off_in_a_row_note_then_stop_and_a_full_reply_resets():
    g = LoopGuard()
    assert [g.observe_cut(True).verdict for _ in range(2)] == [Verdict.OK, Verdict.NOTE]
    assert g.observe_cut(False).verdict is Verdict.OK  # a reply that ended on its own breaks the streak
    assert [g.observe_cut(True).verdict for _ in range(4)] == [Verdict.OK, Verdict.NOTE, Verdict.OK, Verdict.STOP]


def test_a_zero_threshold_turns_a_trigger_off():
    g = LoopGuard(deny_stop=0, cut_stop=0, cut_note=0, wander_note=0, wander_stop=0)
    assert all(g.observe_denial("x").verdict is Verdict.OK for _ in range(5))
    assert all(g.observe_cut(True).verdict is Verdict.OK for _ in range(9))
    assert all(g.observe_tool_result("probe", {"n": i}, None).verdict is Verdict.OK for i in range(300))


def test_a_continuation_turn_keeps_the_run_counts_and_a_fresh_prompt_clears_them():
    g = LoopGuard(deny_stop=2)
    g.observe_denial("x")
    g.reset(run=False)  # a goal's next turn: the same run
    assert g.observe_denial("y").verdict is Verdict.STOP
    g.reset()  # the user's next prompt
    assert g.observe_denial("z").verdict is Verdict.NOTE and not g.needs_input


def test_loop_limits_come_from_config_and_bad_values_are_skipped(caplog):
    settings = reliability_settings(SimpleNamespace(reliability={"loop_limits": {"wander_stop": 40, "deny_stop": 3}}))
    assert settings.loop_limits == {"wander_stop": 40, "deny_stop": 3}
    guard = Reliability.from_settings(settings).loop_guard
    assert (guard.wander_stop, guard.deny_stop, guard.cut_stop) == (40, 3, 4)
    with caplog.at_level(logging.WARNING):
        g = loop_guard_from({"wander_stop": -1, "cut_stop": "4", "deny_stop": True, "nope": 1, "cut_note": 0})
    assert (g.wander_stop, g.cut_stop, g.deny_stop, g.cut_note) == (120, 4, 2, 0)
    assert caplog.text.count("ignoring") == 4
    assert loop_guard_from({"tool_repeats": 0, "failure_repeats": 0}).tool_repeats == 3  # 0 there is not "off"


def test_run_level_stops_never_climb_a_tier():
    assert all(_run_level_stop(f"loop_guard:{kind}") for kind in ("deny", "wander", "cut"))
    assert not _run_level_stop("loop_guard")  # an exact repeat may still climb, as before
    assert not _run_level_stop("tool_errors") and not _run_level_stop("")


# ── in the agent loop ──


async def test_a_refused_read_tried_again_through_another_tool_stops_the_turn(tmp_path):
    steps = [
        ([_call(1, "read", path=".env")], None, None),
        ([_call(2, "bash", command="cat .env")], None, None),  # the same secret, another route
        ([_call(3, "bash", command="head .env")], None, None),
    ]
    loop, provider = _loop(tmp_path, steps)
    await _run(loop)
    messages = loop.turn_messages
    assert provider.n == 2  # the third route was never asked for
    assert loop.escalation_reason == "loop_guard:deny" and loop.reliability.needs_input
    assert messages[-1].role == "assistant" and "refused by the permission policy" in (messages[-1].content or "")
    assert any("Do not try to reach the same thing" in (m.content or "") for m in provider.seen[1])
    assert _answered(messages)


async def test_a_stop_inside_a_step_answers_the_steps_other_calls(tmp_path):
    steps = [
        ([_call(1, "read", path=".env"), _call(2, "bash", command="cat .env"), _call(3, "probe", n=1)], None, None)
    ]
    loop, provider = _loop(tmp_path, steps)
    await _run(loop)
    results = {m.tool_call_id: m.content or "" for m in loop.turn_messages if m.role == "tool"}
    assert loop.escalation_reason == "loop_guard:deny" and provider.n == 1
    assert GUARD_SKIPPED in results["c3"]  # answered, not run
    assert _answered(loop.turn_messages)


async def test_wandering_distinct_calls_stop_the_turn(tmp_path):
    steps = [([_call(i, "probe", n=i)], None, None) for i in range(30)]
    loop, provider = _loop(tmp_path, steps, limits={"wander_note": 4, "wander_stop": 8, "wander_recoveries": 0})
    await _run(loop)
    assert provider.n == 8 and loop.escalation_reason == "loop_guard:wander"
    assert any("tool calls in this run without changing a new file" in (m.content or "") for m in provider.seen[4])
    assert _answered(loop.turn_messages)
    stop = loop.turn_messages[-1].content or ""
    assert "reliability.loop_limits.wander_stop" in stop and "8 probe" in stop  # the user can lift it


async def test_writing_new_files_is_progress(tmp_path):
    steps = []
    for i in range(12):
        steps.append(([_call(2 * i, "probe", n=i)], None, None))
        steps.append(([_call(2 * i + 1, "write", path=f"f{i}.txt", content="x")], None, None))
    loop, provider = _loop(tmp_path, steps, limits={"wander_note": 0, "wander_stop": 3})
    await _run(loop)
    assert loop.escalation_reason is None and provider.n == len(steps) + 1  # ran to the final answer


async def test_a_goal_cannot_reset_wandering_by_starting_a_continuation_turn(tmp_path):
    steps = [([_call(i, "probe", n=i)], None, None) if i % 4 != 3 else ([], "turn over", None) for i in range(20)]
    loop, _ = _loop(tmp_path, steps, limits={"wander_note": 0, "wander_stop": 5, "wander_recoveries": 0})
    await _run(loop)  # 3 calls, then an answer
    assert loop.escalation_reason is None
    await _run(loop, "keep going", meta={"continuation": True})  # 3 more: 6 >= 5
    assert loop.escalation_reason == "loop_guard:wander"


async def test_a_fresh_user_prompt_starts_the_counts_again(tmp_path):
    steps = [([_call(i, "probe", n=i)], None, None) if i % 4 != 3 else ([], "turn over", None) for i in range(20)]
    loop, _ = _loop(tmp_path, steps, limits={"wander_note": 0, "wander_stop": 5})
    await _run(loop)
    await _run(loop, "next question")  # the user's own prompt: 3 calls, under the limit
    assert loop.escalation_reason is None


async def test_replies_that_keep_running_to_the_cap_stop_instead_of_ending_as_done(tmp_path):
    steps = [([], "repeat повтор rép " * 50, "max_tokens") for _ in range(8)]
    loop, provider = _loop(tmp_path, steps)
    await _run(loop)
    # 3 continuations, then the 4th cut reply used to be accepted as the finished answer
    assert provider.n == 4 and loop.escalation_reason == "loop_guard:cut" and loop.reliability.needs_input
    assert "ran to the output token limit" in (loop.turn_messages[-1].content or "")
    continues = [m.content or "" for m in provider.seen[-1] if m.role == "user"][1:]
    assert len(continues) == 3 and "Your last 2 replies all ran to the output limit" in continues[1]


async def test_skipped_calls_do_not_turn_a_refusal_stop_into_a_tool_error_climb(tmp_path):
    """On a cheap tier 3 failed calls in a row stop the turn as tool_errors (which climbs): the guard's "not run"
    answers must not count, or the 4th call is left unanswered and the stop climbs to a stronger model."""
    calls = [_call(1, "read", path=".env"), _call(2, "bash", command="cat .env"), _call(3, "probe", n=1)]
    loop, _ = _loop(tmp_path, [([*calls, _call(4, "probe", n=2)], None, None)], max_tool_errors=3)
    await _run(loop)
    assert loop.escalation_reason == "loop_guard:deny"
    assert _answered(loop.turn_messages)
    assert "tool calls in a row failed" not in (loop.turn_messages[-1].content or "")


async def test_a_tier_climb_keeps_counting_the_same_run(tmp_path):
    steps = [([_call(i, "probe", n=i)], None, None) if i % 4 != 3 else ([], "turn over", None) for i in range(20)]
    loop, _ = _loop(tmp_path, steps, limits={"wander_note": 0, "wander_stop": 5, "wander_recoveries": 0})
    await _run(loop)
    loop.continues_run = True  # what the gateway sets on the loop that re-runs a stalled task one tier up
    await _run(loop, "The previous attempt stalled (tool_errors). Continue the task.")
    assert loop.escalation_reason == "loop_guard:wander"


def test_a_run_level_note_does_not_hold_back_a_same_failure_reminder(tmp_path):
    loop, _ = _loop(tmp_path, [])
    tc = _call(1, "probe", n=1)
    notes: list[Message] = []
    for _ in range(3):
        notes = [Message(role="system", content="[loop guard] refused", meta=dict(RUN_NOTE_META))]
        loop._observe_result(tc, {"error": "connection refused"}, notes, object())
    assert any("failed the same way" in (n.content or "") for n in notes)


def test_respelling_a_path_is_not_progress(tmp_path):
    loop, _ = _loop(tmp_path, [], limits={"wander_note": 0, "wander_stop": 2, "wander_recoveries": 0})
    for i, path in enumerate(["a.txt", "./a.txt", str(tmp_path / "a.txt")]):  # progress once, then two respellings
        loop._observe_result(_call(i, "write", path=path, content="x"), {"content": "ok"}, [], object())
    assert loop._guard_stop is not None and loop._guard_stop.key == "wander:"


def test_a_bash_result_can_be_observed_before_the_first_wander_batch(tmp_path):
    loop, _ = _loop(tmp_path, [])  # no run() yet
    assert loop._observe_result(_call(1, "bash", command="cat a.txt"), {"content": "x"}, [], object()) is None


def test_config_validation_rejects_bad_loop_limits():
    import pytest

    from k3code.confio import ConfigError, validate

    validate({"reliability": {"loop_limits": {"wander_stop": 300, "cut_stop": 0}}})
    for bad in ({"wander_stopp": 300}, {"deny_stop": -1}, {"cut_stop": True}, {"wander_note": "60"}, [1]):
        with pytest.raises(ConfigError, match="reliability.loop_limits"):
            validate({"reliability": {"loop_limits": bad}})


async def test_rewriting_one_file_with_new_content_is_progress_but_flipping_back_is_not(tmp_path):
    new = [([_call(i, "write", path="a.txt", content=f"v{i}")], None, None) for i in range(12)]
    loop, _ = _loop(tmp_path, new, limits={"wander_note": 0, "wander_stop": 4})
    await _run(loop)
    assert loop.escalation_reason is None  # an edit/test cycle on one file keeps going
    flip = [([_call(i, "write", path="a.txt", content="AB"[i % 2])], None, None) for i in range(12)]
    (sub := tmp_path / "flip").mkdir()
    loop, _ = _loop(sub, flip, limits={"wander_stop": 4})
    await _run(loop)
    assert loop.escalation_reason == "loop_guard:wander"


async def test_a_home_path_is_hashed_where_the_tool_wrote_it(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    steps = [([_call(i, "write", path="~/notes.md", content=f"v{i}")], None, None) for i in range(10)]
    loop, _ = _loop(tmp_path, steps, limits={"wander_note": 0, "wander_stop": 3})
    await _run(loop)
    assert loop.escalation_reason is None  # each new content of ~/notes.md is progress


# ── wandering: what counts as progress, the checkpoint, the stop after it ──


def _page(i: int, lines: int = 8) -> str:
    return "\n".join(f"source line {i}-{n}: something" for n in range(lines))


def test_new_information_holds_the_wander_count_back_but_not_for_ever():
    g = LoopGuard(wander_note=0, wander_stop=10, wander_recoveries=0)
    verdicts = [g.observe_tool_result("read", {"n": i}, None, output=_page(i)).verdict for i in range(20)]
    assert verdicts.index(Verdict.STOP) == 19  # twice the calls, then endless reading ends as well


def test_re_reading_and_small_answers_are_not_new_information_when_wandering():
    g = LoopGuard(wander_note=0, wander_stop=5, wander_recoveries=0)
    g.observe_tool_result("read", {"n": 0}, None, output=_page(0))
    outputs = [_page(0), _page(0, 5), "2 passed in 0.31s", "2 passed in 0.44s", _page(0) + "\none more new line here"]
    assert [g.observe_tool_result("bash", {"n": o}, None, output=o).verdict for o in outputs][-1] is Verdict.STOP


async def test_editing_through_bash_is_not_wandering(tmp_path):
    (tmp_path / "sub").mkdir()
    edits = [f"cd sub && echo v{i} > app.py && false" for i in range(12)]  # the edit counts, whatever the exit code
    loop, _ = _loop(
        tmp_path,
        [([_call(i, "bash", command=c)], None, None) for i, c in enumerate(edits)],
        limits={"wander_note": 0, "wander_stop": 3, "wander_recoveries": 0},
    )
    await _run(loop)
    assert loop.escalation_reason is None and (tmp_path / "sub/app.py").read_text() == "v11\n"


async def test_bash_that_changes_nothing_new_is_wandering(tmp_path):
    (tmp_path / "a.txt").write_text("x")
    outside = tmp_path.parent / f"{tmp_path.name}-scratch.txt"
    flips = [f"echo {'AB'[i % 2]} > a.txt; cat a.txt {i}" for i in range(12)]
    scratch = [f"echo {i} > {outside}" for i in range(12)]
    try:
        for commands in (flips, scratch, [f"cat a.txt; true {i}" for i in range(12)]):
            steps = [([_call(i, "bash", command=c)], None, None) for i, c in enumerate(commands)]
            loop, _ = _loop(tmp_path, steps, limits={"wander_stop": 4, "wander_recoveries": 0})
            await _run(loop)
            assert loop.escalation_reason == "loop_guard:wander", commands[0]
    finally:
        outside.unlink(missing_ok=True)


async def _wanders(tmp_path: Path, commands: list[str], **limits: int) -> bool:
    """Whether a run of these bash commands ends in the wandering stop."""
    steps = [([_call(i, "bash", command=c)], None, None) for i, c in enumerate(commands)]
    loop, _ = _loop(tmp_path, steps, limits={"wander_note": 0, "wander_stop": 4, "wander_recoveries": 0, **limits})
    await _run(loop)
    return loop.escalation_reason == "loop_guard:wander"


async def test_run_output_written_to_a_file_is_not_progress_for_ever(tmp_path, monkeypatch):
    monkeypatch.setattr(loopguard, "BASH_RESETS", 5)
    logs = ["out.log", "out.log", "other.log"]  # two logs in turn do not renew each other
    assert await _wanders(tmp_path, [f"(true {i}; date +%s%N) > {logs[i % 3]}" for i in range(40)])


async def test_the_bash_cap_starts_again_with_other_progress(tmp_path, monkeypatch):
    monkeypatch.setattr(loopguard, "BASH_RESETS", 1)
    g = LoopGuard(wander_note=0, wander_stop=2, wander_recoveries=0)
    n = iter(range(100))

    def bash(path: str) -> Verdict:
        return g.observe_tool_result("bash", {"n": next(n)}, None, edited=[f"{path}:{next(n)}"]).verdict

    for i in range(6):  # a write, or a path new to the run, after every few edits of one file
        assert [bash("a.py") for _ in range(4)] == [Verdict.OK] * 4
        if i % 2:
            g.observe_tool_result("write", {"n": i}, None, changed=f"w.py:{i}")
        else:
            bash(f"new{i}.py")
    assert Verdict.STOP in [bash("a.py") for _ in range(6)]


async def test_a_log_another_process_writes_is_not_progress_for_ever(tmp_path, monkeypatch):
    monkeypatch.setattr(loopguard, "BASH_RESETS", 5)
    log = tmp_path / "server.log"
    log.write_text("start\n")
    marks_before = agent_loop._marks_before

    def server_writes(command: str, cwd: Path, workdir: str) -> dict[Path, str]:
        marks = marks_before(command, cwd, workdir)
        with log.open("a") as f:
            f.write("request\n")
        return marks

    monkeypatch.setattr(agent_loop, "_marks_before", server_writes)
    assert await _wanders(tmp_path, [f"tail -n {i + 1} server.log" for i in range(40)])


async def test_touching_files_and_naming_other_subsets_is_not_progress(tmp_path):
    assert await _wanders(tmp_path, [f"touch f{i}.py" for i in range(12)])
    names = [f"g{i}.py" for i in range(12)]
    for name in names:
        (tmp_path / name).write_text(name)
    assert await _wanders(tmp_path, [f"touch {name}" for name in names])  # the time is new, the content is not
    subsets = [" ".join(names[: i + 1]) for i in range(12)]
    flips = [f"for f in {s}; do echo {'AB'[i % 2]} > $f; done" for i, s in enumerate(subsets[::-1])]
    assert await _wanders(tmp_path, flips)  # each file only flips between two contents


def test_every_file_of_a_bash_command_is_a_mark_of_its_own():
    g = LoopGuard(wander_note=0, wander_stop=3, wander_recoveries=0)
    subsets = [["a:1", "b:1", "c:1"], ["a:1", "b:1"], ["b:1", "c:1"], ["c:1"]]
    verdicts = [g.observe_tool_result("bash", {"n": i}, None, edited=e).verdict for i, e in enumerate(subsets)]
    assert verdicts == [Verdict.OK, Verdict.OK, Verdict.OK, Verdict.STOP]


def _probes(start: int, n: int) -> list:
    return [([_call(i, "probe", n=i)], None, None) for i in range(start, start + n)]


async def test_the_first_wander_stop_is_a_checkpoint_and_the_run_goes_on(tmp_path):
    steps = [*_probes(0, 4), ([], "Learned X. Next: write it.", None), *_probes(4, 3), ([], "all done", None)]
    loop, provider = _loop(tmp_path, steps, limits={"wander_note": 0, "wander_stop": 4})
    detected = []
    loop.reliability.events.add(lambda e: detected.append(e.kind))
    await _run(loop)
    assert loop.escalation_reason is None and not loop.reliability.needs_input
    assert "reliability.loop_detected" not in detected
    assert "Checkpoint" in (provider.seen[4][-1].content or "") and "4 probe" in (provider.seen[4][-1].content or "")
    follow = provider.seen[5][-2:]
    assert follow[0].content == "Learned X. Next: write it." and follow[1].content == agent_loop.CHECKPOINT_CONTINUE
    assert loop.turn_messages[-1].content == "all done" and _answered(loop.turn_messages)


async def test_no_tool_runs_in_the_wander_checkpoint(tmp_path):
    steps = [*_probes(0, 4), ([_call(9, "write", path="x.txt", content="x")], "Learned X.", None)]
    loop, _ = _loop(tmp_path, steps, limits={"wander_note": 0, "wander_stop": 4})
    await _run(loop)
    results = {m.tool_call_id: m.content or "" for m in loop.turn_messages if m.role == "tool"}
    assert agent_loop.CHECKPOINT_SKIPPED in results["c9"] and not (tmp_path / "x.txt").exists()
    assert loop.escalation_reason is None and _answered(loop.turn_messages)


async def test_the_second_wander_stop_says_what_was_tried_and_a_reply_continues(tmp_path):
    steps = [*_probes(0, 4), ([], "Learned X.", None), *_probes(4, 4), *_probes(8, 3), ([], "all done", None)]
    loop, provider = _loop(tmp_path, steps, limits={"wander_note": 0, "wander_stop": 4})
    detected = []
    loop.reliability.events.add(lambda e: detected.append((e.kind, e.detail)))
    await _run(loop)
    stop = loop.turn_messages[-1].content or ""
    assert loop.escalation_reason == "loop_guard:wander" and loop.reliability.needs_input and provider.n == 9
    assert all(part in stop for part in ("after 1 checkpoint", "4 probe", "Last calls: probe", "Reply to continue"))
    assert ("reliability.loop_detected", stop) in detected  # what the client shows, not a bare "wander:"
    kept = [m for m in loop.turn_messages if m.role != "system"]
    _ = [e async for e in loop.run("continue", history=kept)]
    assert loop.escalation_reason is None and loop.turn_messages[-1].content == "all done"
    assert stop in [m.content for m in provider.seen[9]] and "Learned X." in [m.content for m in provider.seen[9]]


async def test_a_goal_gets_one_wander_checkpoint_over_all_its_turns_and_resumes_after_the_stop(tmp_path):
    turn = [*_probes(0, 3), ([], "turn over", None)]
    steps = [*turn, *_probes(4, 1), ([], "Learned X.", None), *_probes(5, 4), *_probes(20, 3), ([], "done", None)]
    loop, _ = _loop(tmp_path, steps, limits={"wander_note": 0, "wander_stop": 4})
    await _run(loop)
    await _run(loop, "keep going", meta={"continuation": True})  # the checkpoint, then the stop
    assert loop.escalation_reason == "loop_guard:wander"
    await _run(loop, "keep going", meta={"continuation": True})  # /goal resume: not into the same stop at once
    assert loop.escalation_reason is None and loop.turn_messages[-1].content == "done"


def test_the_number_of_wander_recoveries_is_configurable():
    assert loop_guard_from({}).wander_recoveries == 1
    g = loop_guard_from({"wander_recoveries": 2, "wander_stop": 2, "wander_note": 0})
    verdicts = [g.observe_tool_result("probe", {"n": i}, None).verdict for i in range(6)]
    assert verdicts[1::2] == [Verdict.RECOVER, Verdict.RECOVER, Verdict.STOP]


def test_the_wandering_note_names_concrete_next_steps():
    g = LoopGuard(wander_note=1)
    note = g.observe_tool_result("probe", {"n": 1}, None).note
    assert all(part in note for part in ("what you found", "next concrete change", "ask the user"))


async def test_a_bash_edit_in_the_calls_own_cwd_is_progress_only_below_the_session_root(tmp_path):
    root = tmp_path / "root"
    (root / "sub").mkdir(parents=True)
    for cwd, stops in (("sub", False), (str(root / "sub"), False), (str(tmp_path), True)):
        steps = [([_call(i, "bash", command=f"echo {cwd}{i} > app.py", cwd=cwd)], None, None) for i in range(12)]
        loop, _ = _loop(root, steps, limits={"wander_note": 0, "wander_stop": 3, "wander_recoveries": 0})
        await _run(loop)
        assert (loop.escalation_reason == "loop_guard:wander") is stops, cwd


async def test_a_final_answer_or_question_in_the_checkpoint_may_end_the_turn(tmp_path):
    for reply in ("All tests pass; the bug was in a.py.", "Should I drop the old table?"):
        loop, provider = _loop(
            tmp_path,
            [*_probes(0, 4), ([], reply, None), ([], reply, None)],
            limits={"wander_note": 0, "wander_stop": 4},
        )
        await _run(loop)
        follow = provider.seen[5][-1].content or ""
        assert "repeat the final answer" in follow and "ask for it" in follow and "Continue the task" not in follow
        assert provider.n == 6 and loop.turn_messages[-1].content == reply  # the repeat is no doom loop
        assert loop.escalation_reason is None and not loop.reliability.needs_input


async def test_the_rest_of_the_step_does_not_stop_the_turn_before_its_checkpoint(tmp_path):
    step = ([_call(i, "probe", n=i) for i in range(9)], None, None)
    loop, provider = _loop(tmp_path, [step, ([], "Learned X.", None)], limits={"wander_note": 0, "wander_stop": 4})
    await _run(loop)
    assert loop.escalation_reason is None and "Checkpoint: answer" in (provider.seen[1][-1].content or "")


async def test_a_stop_in_a_parallel_batch_is_reported_once(tmp_path):
    for i in range(6):
        (tmp_path / f"n{i}.txt").write_text(f"{i}")
    step = ([_call(i, "read", path=f"n{i}.txt") for i in range(6)], None, None)
    loop, _ = _loop(tmp_path, [step], limits={"wander_note": 0, "wander_stop": 3, "wander_recoveries": 0})
    kinds = []
    loop.reliability.events.add(lambda e: kinds.append(e.kind))
    await _run(loop)
    assert kinds.count("reliability.loop_detected") == 1 and loop.escalation_reason == "loop_guard:wander"
    assert _answered(loop.turn_messages)


async def test_the_cut_off_note_comes_with_the_checkpoint_answer(tmp_path):
    first = ([_call(1, "probe", n=1)], None, "max_tokens")
    limits = {"wander_note": 0, "wander_stop": 1, "cut_note": 2}
    loop, provider = _loop(tmp_path, [first, ([], "Learned X, and", "max_tokens")], limits=limits)
    await _run(loop)
    follow = provider.seen[2][-1]
    assert "ran to the output limit" in (follow.content or "")
    # the harness's words, not the user's: every part is tagged, and /undo and the classifier skip the message
    assert is_continuation(follow.meta) and follow.content.startswith(agent_loop.CHECKPOINT_CONTINUE)
    assert follow.content.count("<system-reminder>") == follow.content.count("</system-reminder>") == 2
    assert follow.content.endswith("</system-reminder>")


def test_going_on_keeps_the_checkpoint_spent_and_a_resume_after_the_final_stop_renews_it_and_the_count():
    g = LoopGuard(wander_note=0, wander_stop=1, wander_recoveries=1)

    def step() -> Verdict:
        return g.observe_tool_result("glob", {}, None).verdict

    assert [step(), step()] == [Verdict.RECOVER, Verdict.STOP]
    assert g.resume_after_wander() == 1  # the goal goes on by itself
    g.reset(run=False)
    assert step() is Verdict.STOP and g.wander_stops == 1
    g.reset(run=False)  # nobody went on after this stop: the next turn is the user's /goal resume
    assert g.wander_stops == 0 and step() is Verdict.RECOVER
