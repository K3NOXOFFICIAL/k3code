"""#495: a broken event sink is reported at the default log level, once per failure streak, and never stops the loop."""

from __future__ import annotations

import logging
from pathlib import Path

from k3code.agent.loop import AgentLoop
from k3code.reliability import Reliability, ReliabilitySettings
from k3code.reliability.events import EventEmitter
from k3code.router import Router, build_chain


class _P:
    name = "fake"
    base_url = "https://fake.test"

    async def stream(self, *a, **k):  # pragma: no cover - never called
        yield

    async def aclose(self) -> None:
        pass


def _loop(tmp: Path, on_event) -> AgentLoop:
    settings = ReliabilitySettings()
    settings.flags.netwatch = settings.flags.persistent_retry = settings.flags.journal = False
    return AgentLoop(
        Router(build_chain([_P()], [["m"]]), max_retries=0),
        system_prompt="t",
        permission_mode="yolo",
        cwd=tmp,
        reliability=Reliability.from_settings(settings),
        on_event=on_event,
    )


def _warnings(caplog, name: str):
    return [r for r in caplog.records if r.levelno >= logging.WARNING and r.name == name]


def test_broken_loop_sink_warns_once_then_again_after_recovery(tmp_path, caplog):
    fail = {"on": True}

    def sink(event):
        if fail["on"]:
            raise RuntimeError("boom")

    loop = _loop(tmp_path, sink)
    with caplog.at_level(logging.DEBUG):
        loop.reliability.events.emit("net.state", "down")
        recs = _warnings(caplog, "k3code.agent.loop")
        assert len(recs) == 1 and recs[0].exc_info and "net.state" in recs[0].getMessage()
        loop.reliability.events.emit("net.state", "down")
        assert len(_warnings(caplog, "k3code.agent.loop")) == 1
        fail["on"] = False
        loop.reliability.events.emit("net.state", "up")
        fail["on"] = True
        loop.reliability.events.emit("net.state", "down")
    assert len(_warnings(caplog, "k3code.agent.loop")) == 2


def test_emitter_failing_sink_is_logged_and_others_still_run(caplog):
    got = []

    def bad(event):
        raise ValueError("nope")

    em = EventEmitter(bad, got.append)
    with caplog.at_level(logging.WARNING):
        ev = em.emit("reliability.paused", "x")
    assert got == [ev]
    recs = _warnings(caplog, "k3code.reliability.events")
    assert len(recs) == 1 and recs[0].exc_info and "reliability.paused" in recs[0].getMessage()
