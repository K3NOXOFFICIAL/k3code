"""`k3code term run` continues one conversation per terminal: the real headless path and the real agent loop, with a
scripted model in place of the provider (no network)."""

from __future__ import annotations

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
