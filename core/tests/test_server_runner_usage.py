"""ServerRunner.run_prompt reports what a tick spent and marks held (not failed) results for the job manager."""

from __future__ import annotations

from k3code.automation.server_runner import ServerRunner
from m1cmd_helpers import make_server, new_session


async def test_result_extra_carries_tokens_cost_and_tool_calls(tmp_path, monkeypatch):
    server, _ = make_server(tmp_path, monkeypatch, ["ok"])
    sid = await new_session(server, tmp_path)
    server.usage.record("call", session=sid, tokens_in=100, tokens_out=20, cost_usd=0.5)  # before the tick: not counted
    real = server._run_turn_locked

    async def spend(session, text):
        server.usage.record("call", session=sid, tokens_in=10, tokens_out=5, cost_usd=0.25)
        server.usage.record("call", session=sid, tokens_in=1, tokens_out=1)  # cost unknown counts as 0
        server.usage.record("tool", session=sid, detail="bash")
        server.usage.record("call", session="other", tokens_in=999, tokens_out=999, cost_usd=9.0)
        return await real(session, text)

    server._run_turn_locked = spend  # type: ignore[method-assign]
    result = await ServerRunner(server).run_prompt("tick", session_id=sid, kind="job_tick")
    assert result.extra["tokens"] == 17
    assert result.extra["cost_usd"] == 0.25
    assert result.extra["tool_calls"] == ["bash"]
    assert not result.extra.get("held")


async def test_halted_and_safe_mode_results_are_marked_held(tmp_path, monkeypatch):
    server, _ = make_server(tmp_path, monkeypatch, ["ok"])
    sid = await new_session(server, tmp_path)
    runner = ServerRunner(server)
    server.halt = {"reason": "test"}  # type: ignore[assignment]
    assert (await runner.run_prompt("tick", session_id=sid)).extra["held"] is True
    server.halt = None
    server.background_paused = True
    assert (await runner.run_prompt("tick", session_id=sid)).extra["held"] is True
