"""scripts/dev/bench_turn.py keeps working (rot guard, no timing thresholds), and the loop-lag log is opt-in."""

from __future__ import annotations

import asyncio
import json
import logging
import subprocess
import sys
import time
from pathlib import Path

import pytest

from k3code.gateway import server as gateway_server
from k3code.providers.fake import FakeProvider
from k3code.providers.types import Message

BENCH = Path(__file__).resolve().parents[2] / "scripts" / "dev" / "bench_turn.py"
METRICS = {
    "ttft_ms",
    "wall_ms",
    "tool_rtt_ms",
    "provider_calls",
    "background_calls",
    "tokens_in",
    "tokens_out",
    "loop_lag_count",
    "loop_lag_max_ms",
}


@pytest.mark.serial
def test_bench_turn_reports_every_metric():
    out = subprocess.run(
        [sys.executable, str(BENCH), "--runs", "1", "--scenarios", "a_text,c_bash"],
        capture_output=True,
        text=True,
        timeout=180,
        check=True,
    ).stdout
    result = json.loads(out)
    rows = result["scenarios"]
    assert set(rows) == {"a_text", "c_bash"}
    for row in rows.values():
        assert set(row) >= METRICS
        assert row["wall_ms"] > 0
    assert rows["a_text"]["provider_calls"] == 1
    assert rows["c_bash"]["provider_calls"] == 2


def test_bench_turn_live_needs_a_model():
    proc = subprocess.run([sys.executable, str(BENCH), "--live"], capture_output=True, text=True, timeout=60)
    assert proc.returncode != 0
    assert "--model" in proc.stderr


async def _first_event_after(steps) -> float:
    start = time.perf_counter()
    async for _ in FakeProvider(steps=steps).stream([Message(role="user", content="hi")], [], "m"):
        break
    return time.perf_counter() - start


async def test_fake_provider_delay_ms_delays_first_event():
    assert await _first_event_after([{"type": "text", "text": "x", "delay_ms": 50}]) >= 0.045
    assert await _first_event_after([{"type": "text", "text": "x"}]) < 0.045


def test_loop_lag_log_is_off_by_default(monkeypatch):
    monkeypatch.delenv(gateway_server.LOOP_LAG_ENV, raising=False)

    async def go():
        return gateway_server.start_loop_lag_log()

    assert asyncio.run(go()) is None


def test_loop_lag_log_reports_a_blocked_loop(monkeypatch, caplog):
    monkeypatch.setenv(gateway_server.LOOP_LAG_ENV, "1")

    async def go():
        task = gateway_server.start_loop_lag_log()
        assert task is not None
        await asyncio.sleep(0.05)
        time.sleep(0.15)  # a synchronous call on the loop
        await asyncio.sleep(0.05)
        task.cancel()

    with caplog.at_level(logging.WARNING, logger=gateway_server.logger.name):
        asyncio.run(go())
    assert [r for r in caplog.records if "loop-lag:" in r.getMessage()]
