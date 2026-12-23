"""repair_text_calls: a tool call the model wrote as text becomes a real tool call (only for a tool the request
advertised). The strings are the shapes a local model (Maya/Inkling) ended real-task runs with on 2026-12-03."""

import json

import httpx
import pytest

from k3code.providers.anthropic import AnthropicProvider
from k3code.providers.openai_compat import OpenAICompatProvider
from k3code.providers.textcalls import parse_text_tool_calls
from k3code.providers.types import Message, ToolSpec

NAMES = {"bash", "read", "edit"}


def test_json_call():
    calls = parse_text_tool_calls('{"name":"bash","args":{"command":"ls -la"}}', NAMES)
    assert [(n, a) for n, a, _ in calls] == [("bash", {"command": "ls -la"})]


def test_stray_colon_spelling():
    text = '{"name":":"bash","args":{"command":"find /x -name \\".venv\\" | head"}}'
    calls = parse_text_tool_calls(text, NAMES)
    assert [(n, a) for n, a, _ in calls] == [("bash", {"command": 'find /x -name ".venv" | head'})]


def test_doubled_quote_spelling():
    text = 'What I should do instead:{"name":"bash"","args":{"command":"sed -n 80,92p a.py"}}'
    ((name, args, start),) = parse_text_tool_calls(text, NAMES)
    assert (name, args) == ("bash", {"command": "sed -n 80,92p a.py"}) and text[:start].endswith("instead:")


def test_arguments_key_variants_and_prose_before():
    text = 'Let me look.\n{"name": "read", "arguments": {"path": "a.py"}}'
    ((name, args, start),) = parse_text_tool_calls(text, NAMES)
    assert (name, args) == ("read", {"path": "a.py"}) and text[:start].strip() == "Let me look."


def test_glm_style():
    text = "Let me just wrap up.<tool_call>bash<arg_key>command</arg_key><arg_value>ls -la</arg_value></tool_call>"
    ((name, args, start),) = parse_text_tool_calls(text, NAMES)
    assert (name, args) == ("bash", {"command": "ls -la"}) and text[:start] == "Let me just wrap up."


def test_glm_style_json_value():
    text = (
        "<tool_call>edit<arg_key>path</arg_key><arg_value>a.py</arg_value>"
        "<arg_key>n</arg_key><arg_value>3</arg_value></tool_call>"
    )
    ((name, args, _),) = parse_text_tool_calls(text, NAMES)
    assert (name, args) == ("edit", {"path": "a.py", "n": 3})


def test_only_the_last_call_counts():
    text = '{"name":"read","args":{"path":"a"}}\nthen\n{"name":"bash","args":{"command":"ls"}}'
    assert [(n, a) for n, a, _ in parse_text_tool_calls(text, NAMES)] == [("bash", {"command": "ls"})]


@pytest.mark.parametrize(
    "text",
    [
        "",
        "The fix is in core/src/x.py.",
        '{"name":"deploy","args":{"target":"prod"}}',  # not an advertised tool
        '{"name":"bash","args":"ls"}',  # arguments are not an object
        '{"name":"bash"}',  # no arguments
        '{"config": {"name": "bash"}}',  # a JSON example, not a call
        "<tool_call>deploy<arg_key>a</arg_key><arg_value>b</arg_value></tool_call>",
        "<tool_call>bash<arg_key>command</arg_key><arg_value>ls</arg_value>",  # no closing tag: may be cut off
        'A call looks like {"name":"bash","args":{"command":"ls"}} and nothing else is needed.',  # quoted in prose
        '```json\n{"name":"bash","args":{"command":"ls"}}\n```',  # inside a code fence
        '{"outer": {"name":"bash","args":{"command":"ls"}}}',  # nested inside another object
        '{"name":"bash","args":{"command":"ls"}} and then it stops',  # text follows the call
    ],
)
def test_not_a_call(text):
    assert parse_text_tool_calls(text, NAMES) == []


def test_no_advertised_tools_means_no_calls():
    assert parse_text_tool_calls('{"name":"bash","args":{"command":"ls"}}', set()) == []


def _provider(text: str, repair: bool) -> OpenAICompatProvider:
    chunk = {"choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}]}
    stop = {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}
    body = f"data: {json.dumps(chunk)}\n\ndata: {json.dumps(stop)}\n\ndata: [DONE]\n\n"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body.encode())

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return OpenAICompatProvider(
        name="o", base_url="https://o.test/v1", api_key="k", client=client, repair_text_calls=repair
    )


async def _final(provider) -> Message:
    tools = [ToolSpec(name="bash", description="run", parameters={"type": "object", "properties": {}})]
    events = [e async for e in provider.stream([Message(role="user", content="go")], tools, "m")]
    assert events[-1].type == "done"
    return events[-1].message


TEXT = 'Let me check.\n{"name":"bash","args":{"command":"ls"}}'


async def test_provider_turns_text_call_into_tool_call():
    msg = await _final(_provider(TEXT, True))
    assert [(c.name, c.arguments) for c in msg.tool_calls] == [("bash", {"command": "ls"})]
    assert msg.content == "Let me check." and msg.stop_reason == "tool_calls"


async def test_provider_off_by_default():
    msg = await _final(_provider(TEXT, False))
    assert msg.tool_calls == [] and msg.content == TEXT


async def test_provider_leaves_a_real_answer_alone():
    msg = await _final(_provider("Done. Nothing to change.", True))
    assert msg.tool_calls == [] and msg.content == "Done. Nothing to change."


def _anthropic(text: str, repair: bool) -> AnthropicProvider:
    events = [
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text}},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 5}},
        {"type": "message_stop"},
    ]
    body = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body.encode())

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return AnthropicProvider(name="a", base_url="https://a.test", api_key="k", client=client, repair_text_calls=repair)


async def test_anthropic_turns_text_call_into_tool_call():
    first, second = await _final(_anthropic(TEXT, True)), await _final(_anthropic(TEXT, True))
    assert [(c.name, c.arguments) for c in first.tool_calls] == [("bash", {"command": "ls"})]
    assert first.content == "Let me check." and first.stop_reason == "tool_use"
    assert first.tool_calls[0].id != second.tool_calls[0].id  # the API refuses a conversation with a repeated id


async def test_anthropic_leaves_text_alone_when_off_or_not_a_call():
    off, answer = await _final(_anthropic(TEXT, False)), await _final(_anthropic("Done.", True))
    assert off.tool_calls == [] and off.content == TEXT and off.stop_reason == "end_turn"
    assert answer.tool_calls == [] and answer.content == "Done." and answer.stop_reason == "end_turn"
