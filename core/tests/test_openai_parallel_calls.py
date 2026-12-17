"""Parallel tool calls that a relay numbers all index 0 are kept apart (issue #171).

The OpenAI wire identifies a streamed tool call by its ``index``. Some relays send every parallel
call with ``index: 0``, which used to merge two calls into one: the second name was glued onto
the first and both argument fragments landed in one call.
"""

from __future__ import annotations

import httpx

from k3code.providers.openai_compat import OpenAICompatProvider
from k3code.providers.types import Message, ToolSpec

MSGS = [Message(role="user", content="hi")]
TOOLS = [
    ToolSpec(name="read", description="read a file", parameters={}, side_effect=False),
    ToolSpec(name="bash", description="run a command", parameters={}, side_effect=False),
]


def provider(chunks: list[bytes]) -> OpenAICompatProvider:
    body = b"".join(chunks)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body)

    return OpenAICompatProvider(
        name="o",
        base_url="https://o.test/v1",
        api_key="k",
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )


async def calls(chunks: list[bytes]) -> list:
    done = [e async for e in provider(chunks).stream(MSGS, TOOLS, "m") if e.type == "done"]
    assert len(done) == 1
    return done[0].message.tool_calls


def line(payload: str) -> bytes:
    return f"data: {payload}\n\n".encode()


DONE = line('{"choices":[{"delta":{},"finish_reason":"tool_calls"}]}') + b"data: [DONE]\n\n"


async def test_two_parallel_calls_both_numbered_index_zero_are_kept():
    got = await calls(
        [
            line(
                '{"choices":[{"delta":{"tool_calls":[{"index":0,"id":"call_a","type":"function",'
                '"function":{"name":"read","arguments":"{\\"path\\": \\"a.txt\\"}"}}]}}]}'
            ),
            line(
                '{"choices":[{"delta":{"tool_calls":[{"index":0,"id":"call_b","type":"function",'
                '"function":{"name":"bash","arguments":"{\\"command\\": \\"ls\\"}"}}]}}]}'
            ),
            DONE,
        ]
    )
    assert [(c.id, c.name, c.arguments) for c in got] == [
        ("call_a", "read", {"path": "a.txt"}),
        ("call_b", "bash", {"command": "ls"}),
    ]


async def test_a_call_numbered_index_zero_keeps_its_own_argument_fragments():
    """The arguments of the second call do not land in the first, also when they arrive split."""
    got = await calls(
        [
            line(
                '{"choices":[{"delta":{"tool_calls":[{"index":0,"id":"call_a","type":"function",'
                '"function":{"name":"bash","arguments":"{\\"command\\": "}}]}}]}'
            ),
            line(
                '{"choices":[{"delta":{"tool_calls":[{"index":0,"id":"call_b","type":"function",'
                '"function":{"name":"read","arguments":"{\\"path\\": \\"b.txt\\"}"}}]}}]}'
            ),
            line('{"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"arguments":"\\"ls\\"}"}}]}}]}'),
            DONE,
        ]
    )
    assert [(c.id, c.name, c.arguments) for c in got] == [
        ("call_a", "bash", {"command": "ls"}),
        ("call_b", "read", {"path": "b.txt"}),
    ]
