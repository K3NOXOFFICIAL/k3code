"""`k3code term run` continues one conversation per terminal: the real headless path and the real agent loop, with a
scripted model in place of the provider (no network)."""

from __future__ import annotations

import fcntl
import os
import stat
import threading
import time

import pytest
from click.testing import CliRunner

import k3code.providers
from k3code import cli, term
from k3code.providers.types import Message, ToolCall
from test_wire_clip import Recorder, make_loop, text_reply


@pytest.fixture
def home(tmp_path, monkeypatch):
    k3home = tmp_path / "k3home"
    k3home.mkdir()
    (k3home / "config.yaml").write_text(
        "providers:\n- name: fake\n  kind: openai\n  base_url: http://fake\n  api_key_env: K3_TEST_KEY\n"
        "  models: {default: m}\n"
    )
    monkeypatch.setenv("K3CODE_HOME", str(k3home))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("K3_TEST_KEY", "x")
    monkeypatch.delenv(term.KEY_ENV, raising=False)
    monkeypatch.chdir(tmp_path)
    return k3home


def _model(monkeypatch, replies) -> Recorder:
    provider = Recorder(replies)
    monkeypatch.setattr(k3code.providers, "make_providers", lambda _cfg: [provider])
    return provider


def _run(*words: str):
    return CliRunner().invoke(cli.cli, ["term", "run", "--key", "w1", "--", *words], catch_exceptions=False)


def _texts(messages) -> list[str]:
    return [m.content for m in messages if m.role in ("user", "assistant") and isinstance(m.content, str)]


def test_a_second_call_in_the_same_terminal_sees_the_first_turn(home, monkeypatch):
    provider = _model(monkeypatch, [text_reply("the answer is 42"), text_reply("you asked about 42")])
    assert _run("what is the answer?").exit_code == 0
    assert _run("what did I ask?").exit_code == 0
    second = _texts(provider.requests[1][0])
    assert "what is the answer?" in second[0]
    assert second[1] == "the answer is 42"
    assert "what did I ask?" in second[2]
    sid = term.lookup("key:w1")
    assert term.message_count(sid) == 5  # system, two prompts, two answers: `term info` counts the conversation


async def test_an_open_tool_call_is_closed_as_interrupted_and_never_run(tmp_path):
    marker = tmp_path / "ran"
    call = ToolCall(id="c1", name="bash", arguments={"command": f"touch {marker}"})
    second = Recorder([text_reply("ok")])
    loop = make_loop(tmp_path, second, session="term-000000000001")
    # what a Ctrl-C or a crash leaves: the model asked for a call that never got its result
    loop.reliability.save_transcript(
        [
            Message(role="system", content="You are a test agent."),
            Message(role="user", content="make the file"),
            Message(role="assistant", content=None, tool_calls=[call]),
        ]
    )
    async for _ in loop.run("next question", continue_session=True):
        pass
    sent = second.requests[0][0]
    tool = next(m for m in sent if m.role == "tool")
    assert tool.tool_call_id == "c1"
    assert "INTERRUPTED" in tool.content
    assert sent[-1].role == "user"
    assert sent[-1].content == "next question"
    assert not marker.exists()


async def test_a_continued_session_keeps_its_transcript_and_a_plain_run_still_clears_it(tmp_path):
    loop = make_loop(tmp_path, Recorder([text_reply("hi")]), session="term-000000000002")
    async for _ in loop.run("hello", continue_session=True):
        pass
    assert [m.role for m in loop.reliability.load_transcript()] == ["system", "user", "assistant"]
    loop = make_loop(tmp_path, Recorder([text_reply("hi")]), session="plain")
    async for _ in loop.run("hello"):
        pass
    assert loop.reliability.load_transcript() is None


# ── one call at a time per session (two at once would interleave the transcript) ──


def _hold(home, sid: str) -> int:
    fd = os.open(home / "journal" / f"{sid}.lock", os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return fd


def test_a_second_call_waits_for_the_first_and_gives_up_as_busy(home, monkeypatch):
    _model(monkeypatch, [text_reply("one"), text_reply("two"), text_reply("three")])
    assert _run("first").exit_code == 0
    assert _run("second").exit_code == 0  # sequential calls still work
    sid = term.lookup("key:w1")
    lock = home / "journal" / f"{sid}.lock"
    assert stat.S_IMODE(lock.stat().st_mode) == 0o600
    monkeypatch.setattr(term, "BUSY_WAIT", 0.5)
    fd = _hold(home, sid)
    try:
        started = time.monotonic()
        result = CliRunner().invoke(cli.cli, ["term", "run", "--key", "w1", "--", "third"])
        assert time.monotonic() - started >= 0.4  # it waited before giving up
    finally:
        os.close(fd)
    assert result.exit_code == 75
    assert "session busy: another `@k3` call is still running in this session" in result.stderr
    assert "Traceback" not in result.output


def test_a_waiting_call_runs_once_the_first_finishes(home, monkeypatch):
    provider = _model(monkeypatch, [text_reply("one"), text_reply("two")])
    assert _run("first").exit_code == 0
    fd = _hold(home, term.lookup("key:w1"))
    threading.Timer(0.3, os.close, args=(fd,)).start()
    assert _run("second").exit_code == 0
    assert len(provider.requests) == 2


def test_the_session_lock_is_released_when_the_run_raises(home, monkeypatch):
    def boom(**_kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(cli, "main", boom)
    with pytest.raises(RuntimeError):
        _run("first")
    sid = term.lookup("key:w1")
    os.close(_hold(home, sid))  # would raise BlockingIOError if the failed run still held it


# ── a continued session gets the current system prompt ──


def test_a_continued_call_sends_the_current_system_prompt_and_keeps_the_conversation(home, monkeypatch, tmp_path):
    provider = _model(monkeypatch, [text_reply("the answer is 42"), text_reply("ok")])
    first, second = tmp_path / "dir-aaa", tmp_path / "dir-bbb"
    first.mkdir()
    second.mkdir()
    monkeypatch.chdir(first)
    assert _run("what is the answer?").exit_code == 0
    monkeypatch.chdir(second)  # `cd` in the same terminal
    assert _run("and now?").exit_code == 0
    sent = provider.requests[1][0]
    assert sent[0].role == "system"
    assert "dir-bbb" in sent[0].content  # shown as ~/dir-bbb: HOME is tmp_path
    assert "dir-aaa" not in sent[0].content
    assert [m.role for m in sent].count("system") == 1
    assert _texts(sent)[1] == "the answer is 42"


async def test_a_saved_transcript_without_a_system_message_gets_one(tmp_path):
    second = Recorder([text_reply("ok")])
    loop = make_loop(tmp_path, second, session="term-000000000003")
    loop.reliability.save_transcript([Message(role="user", content="hello"), Message(role="assistant", content="hi")])
    async for _ in loop.run("next question", continue_session=True):
        pass
    sent = second.requests[0][0]
    assert [m.role for m in sent] == ["system", "user", "assistant", "user"]
    assert sent[0].content == "You are a test agent."


async def test_only_the_unanswered_call_of_a_step_is_closed_as_interrupted(tmp_path):
    marker = tmp_path / "ran"
    done = ToolCall(id="c1", name="bash", arguments={"command": "true"})
    open_ = ToolCall(id="c2", name="bash", arguments={"command": f"touch {marker}"})
    second = Recorder([text_reply("ok")])
    loop = make_loop(tmp_path, second, session="term-000000000004")
    loop.reliability.save_transcript(
        [
            Message(role="system", content="You are a test agent."),
            Message(role="user", content="two calls"),
            Message(role="assistant", content=None, tool_calls=[done, open_]),
            Message(role="tool", content="done", tool_call_id="c1", name="bash"),
        ]
    )
    async for _ in loop.run("next question", continue_session=True):
        pass
    sent = second.requests[0][0]
    tools = [m for m in sent if m.role == "tool"]
    assert [m.tool_call_id for m in tools] == ["c1", "c2"]
    assert tools[0].content == "done"
    assert "INTERRUPTED" in tools[1].content
    assert sent[-1].role == "user"
    assert sent[-1].content == "next question"
    assert not marker.exists()


def test_a_long_session_drops_its_oldest_turns_and_keeps_calls_paired(home, monkeypatch):
    import k3code.agent.loop as agent_loop

    monkeypatch.setattr(agent_loop, "CONTINUE_MAX_CHARS", len(k3code_system_prompt(home, monkeypatch)) + 600)
    provider = _model(monkeypatch, [text_reply("a" * 500), text_reply("b" * 500), text_reply("c")])
    for words in ("first", "second", "third"):
        assert _run(words).exit_code == 0
    third = provider.requests[2][0]
    assert third[0].role == "system"
    assert [t for t in _texts(third) if t in ("first", "second", "third")] == ["second", "third"]


def k3code_system_prompt(home, monkeypatch) -> str:
    provider = _model(monkeypatch, [text_reply("x")])
    assert CliRunner().invoke(cli.cli, ["term", "run", "--key", "probe", "--", "x"]).exit_code == 0
    return provider.requests[0][0][0].content


def test_the_cap_cuts_only_before_a_user_message():
    from k3code.agent.loop import _cap_transcript

    call = ToolCall(id="c1", name="bash", arguments={"command": "true"})
    old = [
        Message(role="user", content="o" * 100),
        Message(role="assistant", content=None, tool_calls=[call]),
        Message(role="tool", content="r" * 100, tool_call_id="c1", name="bash"),
    ]
    new = [Message(role="user", content="n")]
    system = Message(role="system", content="s")
    assert _cap_transcript([system, *old, *new], 150) == [system, *new]
    assert _cap_transcript([system, *old, *new], 10_000) == [system, *old, *new]
