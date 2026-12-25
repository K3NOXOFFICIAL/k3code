"""``ask_user_question`` in ``k3code acp``: the questions go to the client as an ACP form elicitation."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from k3code.ask_user import NAME
from k3code.providers.types import Message, StreamEvent, ToolCall, Usage
from test_acp import Client, _config, _new, _prompt, _settings_client
from test_ask_user_question import TWO, _parsed, q

FORM = {"elicitation": {"form": {}}}
DISMISSED = {"error": "User dismissed the questions"}


class _AskingProvider:
    """The first model call asks ``questions``, the next one ends the turn; keeps the tools and results it was sent."""

    name, base_url = "fake", "https://fake.test"

    def __init__(self, questions: list[dict[str, Any]]) -> None:
        self.call = ToolCall(id="call_q", name=NAME, arguments={"questions": questions})
        self.tools: list[list[str]] = []
        self.results: list[dict[str, Any]] = []

    async def stream(self, messages, tools, model, *, max_tokens=8192, temperature=None):
        self.tools.append([t.name for t in tools or []])
        self.results = [_parsed(m.content) for m in messages if m.role == "tool"]
        calls = [] if self.results else [self.call]
        text = None if calls else "done"
        yield StreamEvent(type="done", message=Message(role="assistant", content=text, tool_calls=calls), usage=Usage())

    async def aclose(self) -> None:
        pass


class _Asked:
    """One session whose model asks ``questions``; ``reply`` answers each elicitation (None: leave it open)."""

    def __init__(self, client: Client, provider: _AskingProvider, sid: str, reply: dict[str, Any] | None) -> None:
        self.client, self.provider, self.sid = client, provider, sid
        self.asked: list[dict[str, Any]] = []
        self.opened = asyncio.Event()
        receive = client.server._write

        def write(data: bytes) -> None:
            receive(data)
            msg = json.loads(data)
            if msg.get("method") != "elicitation/create":
                return
            self.asked.append(msg)
            self.opened.set()
            if reply is not None:
                line = json.dumps({"jsonrpc": "2.0", "id": msg["id"], **reply}).encode()
                asyncio.get_running_loop().call_soon(client.server.handle_line, line)

        client.server._write = write

    def sent(self, method: str) -> list[dict[str, Any]]:
        return [m for m in self.client.sent if m.get("method") == method]


async def _session(
    tmp_path: Path, monkeypatch, questions: list[dict[str, Any]], reply: dict[str, Any] | None, caps: Any = FORM
) -> _Asked:
    import k3code.cli
    import k3code.providers

    provider = _AskingProvider(questions)
    monkeypatch.setattr(k3code.providers, "make_providers", lambda _cfg: [provider])
    monkeypatch.setattr(k3code.cli, "_resolve_model_specs", lambda _cfg: [["fake-model"]])
    client = _settings_client(_config(tmp_path))
    await client.request("initialize", {"protocolVersion": 1, "clientCapabilities": caps})
    sid, _ = await _new(client, tmp_path)
    return _Asked(client, provider, sid, reply)


def _accept(**content: Any) -> dict[str, Any]:
    return {"result": {"action": "accept", "content": content}}


async def _result(s: _Asked) -> dict[str, Any]:
    """Runs the turn; what the model was handed for its question."""
    assert (await _prompt(s.client, s.sid))["result"] == {"stopReason": "end_turn"}
    (result,) = s.provider.results
    return result


async def test_two_questions_are_one_form(tmp_path: Path, monkeypatch):
    s = await _session(tmp_path, monkeypatch, TWO, _accept(q1="Postgres", q2=["Auth", "Cache"]))
    result = await _result(s)

    (request,) = s.asked
    params = request["params"]
    meta = params.pop("_meta")
    assert params == {
        "sessionId": s.sid,
        "mode": "form",
        "message": "2 questions",
        "requestedSchema": {
            "type": "object",
            "properties": {
                "q1": {
                    "type": "string",
                    "title": "Database",
                    "description": "Which db?",
                    "oneOf": [{"const": "Postgres", "title": "Postgres"}, {"const": "SQLite", "title": "SQLite"}],
                },
                "q1_custom": {"type": "string", "title": "Other"},
                "q2": {
                    "type": "array",
                    "title": "Extras",
                    "description": "Which extras?",
                    "items": {
                        "anyOf": [
                            {"const": "Auth", "title": "Auth"},
                            {"const": "Cache", "title": "Cache"},
                            {"const": "Metrics", "title": "Metrics"},
                        ]
                    },
                },
                "q2_custom": {"type": "string", "title": "Other"},
            },
            "required": [],
        },
    }
    assert list(params["requestedSchema"]["properties"]) == ["q1", "q1_custom", "q2", "q2_custom"]
    assert [w["descriptions"] for w in meta["k3code/questions"]] == [
        ["use Postgres", "use SQLite"],
        ["use Auth", "use Cache", "use Metrics"],
    ]
    assert result == {
        "answers": [
            {"header": "Database", "question": "Which db?", "answer": "Postgres", "custom": False},
            {"header": "Extras", "question": "Which extras?", "answers": ["Auth", "Cache"], "custom": False},
        ]
    }
    assert not s.client.asked  # asking a question needs no permission


async def test_one_question_is_the_message_of_its_form(tmp_path: Path, monkeypatch):
    s = await _session(tmp_path, monkeypatch, [q()], _accept(q1="SQLite", q1_custom=""))
    result = await _result(s)
    assert s.asked[0]["params"]["message"] == "Which db?"
    assert result["answers"] == [{"header": "Database", "question": "Which db?", "answer": "SQLite", "custom": False}]


async def test_typed_text_replaces_a_single_pick_and_joins_a_multi_one(tmp_path: Path, monkeypatch):
    content = _accept(q1="SQLite", q1_custom="DuckDB", q2=["Auth"], q2_custom=" Billing ")
    first, second = (await _result(await _session(tmp_path, monkeypatch, TWO, content)))["answers"]
    assert first["answer"] == "DuckDB" and first["custom"] is True
    assert second["answers"] == ["Auth", "Billing"] and second["custom"] is True


async def test_typed_text_alone_answers_and_the_rest_is_unanswered(tmp_path: Path, monkeypatch):
    s = await _session(tmp_path, monkeypatch, TWO, _accept(q1=None, q2_custom="Billing"))
    result = await _result(s)
    assert [a["answers"] for a in result["answers"]] == [["Billing"]]
    assert result["unanswered"] == ["Database"]


@pytest.mark.parametrize(
    "answer",
    [
        {"action": "decline"},
        {"action": "cancel", "content": {"q1": "SQLite"}},  # content counts for accept only
        {"action": "accept"},
        {"action": "accept", "content": {"q1": 3, "q1_custom": ["x"]}},  # not what the form asked for
        None,
    ],
)
async def test_no_answer_is_a_dismissal(tmp_path: Path, monkeypatch, answer: Any):
    assert await _result(await _session(tmp_path, monkeypatch, [q()], {"result": answer})) == DISMISSED


@pytest.mark.parametrize(
    "caps",
    [
        None,
        {},
        {"elicitation": None},
        {"elicitation": {}},
        {"elicitation": {"form": None, "url": {}}},
        {"elicitation": True},
    ],
)
async def test_a_client_without_forms_is_not_asked(tmp_path: Path, monkeypatch, caps: Any):
    s = await _session(tmp_path, monkeypatch, [q()], _accept(q1="SQLite"), caps)
    result = await _result(s)
    assert not s.asked
    assert "cannot show questions" in result["error"] and "plain text" in result["error"]
    assert all(NAME in tools for tools in s.provider.tools)  # the tools array does not depend on the client


async def test_a_client_error_is_a_tool_error(tmp_path: Path, monkeypatch):
    s = await _session(tmp_path, monkeypatch, [q()], {"error": {"code": -32602, "message": "no forms here"}})
    assert "could not be shown: no forms here" in (await _result(s))["error"]


async def test_no_answer_in_time_is_a_tool_error_and_withdraws_the_request(tmp_path: Path, monkeypatch):
    s = await _session(tmp_path, monkeypatch, [q()], None)
    s.client.server.answer_timeout_s = 0.05
    error = (await _result(s))["error"]
    assert "did not answer" in error and "timed out" in error
    assert [m["params"] for m in s.sent("$/cancel_request")] == [{"requestId": s.asked[0]["id"]}]
    assert not s.client.server._calls


async def test_cancel_ends_the_wait_and_withdraws_the_request(tmp_path: Path, monkeypatch):
    s = await _session(tmp_path, monkeypatch, [q()], None)
    turn = asyncio.ensure_future(_prompt(s.client, s.sid))
    await asyncio.wait_for(s.opened.wait(), 10)
    s.client.notify("session/cancel", {"sessionId": s.sid})

    assert (await turn)["result"] == {"stopReason": "cancelled"}
    request_id = s.asked[0]["id"]
    assert [m["params"] for m in s.sent("$/cancel_request")] == [{"requestId": request_id}]
    assert not s.client.server._calls
    assert len(s.provider.tools) == 1  # the model was not called again
    late = {"jsonrpc": "2.0", "id": request_id, **_accept(q1="SQLite")}
    s.client.server.handle_line(json.dumps(late).encode())  # the client answered too late: ignored
    assert "result" in await s.client.request("initialize", {})


async def test_invalid_questions_are_refused_before_the_client_is_asked(tmp_path: Path, monkeypatch):
    s = await _session(tmp_path, monkeypatch, [q(labels=("Only",))], _accept(q1="Only"))
    assert "2-4 options" in (await _result(s))["error"] and not s.asked


async def test_an_answer_with_a_null_error_is_an_answer(tmp_path: Path, monkeypatch):
    s = await _session(tmp_path, monkeypatch, [q()], {**_accept(q1="SQLite"), "error": None})
    assert (await _result(s))["answers"][0]["answer"] == "SQLite"
