#!/usr/bin/env python3
"""Benchmark one k3code turn end to end through the real gateway, with a scripted (fake) provider.

With the model answering in 0 ms (or ``--latency-ms`` N), everything measured is k3code's own overhead: the
gateway loop, the tools, the session and usage stores. That separates harness cost from provider and routing cost
(tracker #538). Nothing here touches the network or the real ``~/.k3code``: a throwaway ``K3CODE_HOME`` is used.

    cd core && uv run python ../scripts/dev/bench_turn.py --table
    cd core && uv run python ../scripts/dev/bench_turn.py --table --latency-ms 300 --runs 5
    cd core && uv run python ../scripts/dev/bench_turn.py --scenarios a_text,c_bash --runs 1

``--live --model <id>`` runs the same scenarios against the provider entries of the real config (``K3CODE_HOME``
as set, or ``~/.k3code``) instead of the fake provider; it refuses to run without an explicit ``--model``. The
scenarios then depend on the model choosing to call the tools, so the call counts are reported, not asserted.

Scenarios (each warm, ``--runs`` times, median reported): ``a_text`` (no tools), ``b_read_edit`` (read a file,
edit it), ``c_bash`` (one bash call), ``d_20_turns`` (20 turns in one session, one small tool call each; turn 1, 10
and 20 are reported apart so growth with history shows), ``d_big_history`` (the same, on a session that starts
with a ~2 MB transcript), ``e_parallel_reads`` (8 reads in one reply, one parallel batch), ``h_<size>`` (one tool turn
on a session seeded with 50k, 200k, 1M, 2M or 3.5M tokens of history; a 4M window keeps compaction out of the way,
except ``h_3_5m`` which is past 70% of it and specifically measures that), and ``g_compact`` (the /compact command on a
300k-token session).

Metrics per scenario (milliseconds): ``ttft_ms`` (prompt RPC sent to the first streamed event), ``ttft_token_ms``
(the same to the first streamed text delta, i.e. what a reader sees first), ``wall_ms`` (prompt
RPC sent to message.complete), ``tool_rtt_ms`` (a tool.start event to the next tool.start or message.complete, i.e.
one tool run plus the next provider call), ``compact_ms`` (/compact's RPC round trip, 0 elsewhere),
``provider_calls`` (the turn's own calls; ``background_calls`` counts the
rest, e.g. the goal_judge call after each turn), ``tokens_in``/``tokens_out`` (from usage.db), and
``loop_lag_count``/``loop_lag_max_ms`` (the gateway's K3CODE_LOOP_LAG_LOG lines: event loop blocked >= 50 ms).
Cold start (gateway spawn to gateway.ready) is its own row.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

CORE = Path(__file__).resolve().parents[2] / "core"
#: Seeded-history scenarios: name -> tokens of transcript the session starts with (about 4 bytes each).
HISTORY_TOKENS = {"h_50k": 50_000, "h_200k": 200_000, "h_1m": 1_000_000, "h_2m": 2_000_000, "h_3_5m": 3_500_000}
SCENARIOS = [
    "a_text",
    "b_read_edit",
    "c_bash",
    "d_20_turns",
    "d_big_history",
    "e_parallel_reads",
    *HISTORY_TOKENS,
    "g_compact",
]
TOOL_RESULT_SCRIPT_TURNS = 20
BIG_HISTORY_BYTES = 2_000_000
#: History of the /compact scenario, in tokens: past the default 128k window's 70%.
COMPACT_HISTORY_TOKENS = 300_000
LAG_RE = re.compile(r"loop-lag: event loop blocked (\d+) ms")
USAGE = {"type": "usage", "prompt_tokens": 100, "completion_tokens": 10}


def fake_script(scenario: str, work: Path, delay_ms: int) -> list[dict[str, Any]]:
    """The fake-provider steps for a scenario. ``delay_ms`` goes on the first step of every provider call."""
    d = {"delay_ms": delay_ms} if delay_ms else {}
    target = str(work / "target.txt")
    if scenario == "a_text":
        return [{"type": "text", "text": "ok", **d}, USAGE]
    if scenario == "b_read_edit":
        return [
            {"type": "tool_call", "id": "r1", "name": "read", "arguments": {"path": target}, "when": "turn_first", **d},
            {
                "type": "tool_call",
                "id": "e1",
                "name": "edit",
                "arguments": {"path": target, "old_string": "alpha", "new_string": "beta"},
                "when": "turn_first",
            },
            {"type": "text", "text": "edited", "when": "turn_after_tool", **d},
            USAGE,
        ]
    if scenario == "e_parallel_reads":
        return [
            *(
                {
                    "type": "tool_call",
                    "id": f"r{i}",
                    "name": "read",
                    "arguments": {"path": str(work / f"r{i}.txt")},
                    "when": "turn_first",
                }
                for i in range(8)
            ),
            {"type": "text", "text": "read them", "when": "turn_after_tool", **d},
            USAGE,
        ]
    # c_bash, d_*, h_*: one small bash call, then a text answer, every turn
    return [
        {
            "type": "tool_call",
            "id": "b1",
            "name": "bash",
            "arguments": {"command": "echo hi"},
            "when": "turn_first",
            **d,
        },
        {"type": "text", "text": "done", "when": "turn_after_tool", **d},
        USAGE,
    ]


def write_home(
    home: Path,
    script: list[dict[str, Any]] | None,
    live: bool,
    *,
    model_window: int | None = None,
    autocompact: bool | None = None,
) -> None:
    home.mkdir(parents=True, exist_ok=True)
    if live:
        return
    (home / "fake.json").write_text(json.dumps(script))
    extra = ""
    if model_window:  # the seeded-history scenarios: a big window, so turn cost is not compaction cost
        extra += f"models:\n  m:\n    context_window: {model_window}\n"
    if autocompact is not None:
        extra += f"context:\n  autocompact: {str(autocompact).lower()}\n"
    (home / "config.yaml").write_text(
        "providers:\n  - {name: fake, kind: openai, base_url: 'http://fake', api_key_env: FAKE_KEY,"
        " models: {default: m}}\npermission_mode: yolo\nreliability: {flags: {netwatch: false}}\n" + extra
    )


class Gateway:
    """The real gateway (``k3code gateway --stdio``) driven over JSON-RPC, as the TUI does."""

    def __init__(self, home: Path, cwd: Path, *, live: bool) -> None:
        env = {**os.environ, "K3CODE_HOME": str(home), "K3CODE_LOOP_LAG_LOG": "1", "K3CODE_NO_DAEMON": "1"}
        if live:
            env.pop("K3CODE_FAKE_PROVIDER", None)
        else:
            env["K3CODE_FAKE_PROVIDER"] = str(home / "fake.json")
            env["FAKE_KEY"] = "x"
            env["K3CODE_FAKE_LOG"] = "0"
        self.cwd = cwd
        self.events: list[tuple[float, dict[str, Any]]] = []
        self.lags: list[tuple[float, int]] = []
        self.responses: dict[int, dict[str, Any]] = {}
        self._cond = threading.Condition()
        self._n = 0
        started = time.perf_counter()
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "k3code.cli", "gateway", "--stdio"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
            cwd=str(CORE),
        )
        threading.Thread(target=self._read_out, daemon=True).start()
        threading.Thread(target=self._read_err, daemon=True).start()
        self.wait_event("gateway.ready", 0, timeout=60)
        self.cold_start_ms = (time.perf_counter() - started) * 1000

    def _read_out(self) -> None:
        for line in self.proc.stdout:  # type: ignore[union-attr]
            now = time.perf_counter()
            try:
                frame = json.loads(line)
            except ValueError:
                continue
            with self._cond:
                if frame.get("method") == "event":
                    self.events.append((now, frame["params"]))
                elif "id" in frame:
                    self.responses[frame["id"]] = frame
                self._cond.notify_all()

    def _read_err(self) -> None:
        for line in self.proc.stderr:  # type: ignore[union-attr]
            if m := LAG_RE.search(line):
                with self._cond:
                    self.lags.append((time.perf_counter(), int(m.group(1))))

    def call(self, method: str, timeout: float = 120, **params: Any) -> dict[str, Any]:
        self._n += 1
        rid = self._n
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": rid, "method": method, "params": params}) + "\n")  # type: ignore[union-attr]
        self.proc.stdin.flush()  # type: ignore[union-attr]
        deadline = time.monotonic() + timeout
        with self._cond:
            while rid not in self.responses:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise TimeoutError(f"no response to {method}")
                self._cond.wait(left)
            frame = self.responses.pop(rid)
        if "error" in frame:
            raise RuntimeError(f"{method}: {frame['error']}")
        return frame["result"]

    def wait_event(self, etype: str, start: int, timeout: float = 120) -> int:
        """Index of the first ``etype`` event at or after position ``start``."""
        deadline = time.monotonic() + timeout
        with self._cond:
            while True:
                for i in range(start, len(self.events)):
                    if self.events[i][1].get("type") == etype:
                        return i
                left = deadline - time.monotonic()
                if left <= 0:
                    raise TimeoutError(f"no {etype} event; got {[e[1].get('type') for e in self.events[start:][-8:]]}")
                self._cond.wait(left)

    def turn(self, sid: str, text: str) -> dict[str, Any]:
        """One prompt; returns its timings in ms (the lag fields are filled in by the caller's window)."""
        with self._cond:
            start_idx = len(self.events)
        t0 = time.perf_counter()
        self.call("prompt.submit", session_id=sid, text=text)
        end_idx = self.wait_event("message.complete", start_idx)
        with self._cond:
            window = self.events[start_idx : end_idx + 1]
            lags = [ms for at, ms in self.lags if t0 <= at <= window[-1][0] + 0.5]
        first = window[0][0]
        first_token = next((at for at, e in window if e.get("type") == "message.delta"), window[-1][0])
        tool_starts = [at for at, e in window if e.get("type") == "tool.start"]
        marks = [*tool_starts, window[-1][0]]
        return {
            "ttft_ms": (first - t0) * 1000,
            "ttft_token_ms": (first_token - t0) * 1000,
            "wall_ms": (window[-1][0] - t0) * 1000,
            "tool_rtt_ms": statistics.mean((b - a) * 1000 for a, b in zip(marks, marks[1:], strict=False))
            if tool_starts
            else 0.0,
            "tool_calls": len(tool_starts),
            "loop_lag_count": len(lags),
            "loop_lag_max_ms": max(lags, default=0),
        }

    def command(self, name: str, arg: str = "", *, session_id: str | None = None) -> float:
        """Run one slash command through the gateway; its RPC round trip in ms."""
        params: dict[str, Any] = {"name": name, "arg": arg}
        if session_id:
            params["session_id"] = session_id
        t0 = time.perf_counter()
        self.call("command.dispatch", **params)
        return (time.perf_counter() - t0) * 1000

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self.proc.stdin.close()  # type: ignore[union-attr]
            self.proc.wait(timeout=15)
        if self.proc.poll() is None:
            self.proc.kill()


def usage_totals(home: Path) -> dict[str, int]:
    """Provider calls and tokens from usage.db. ``provider_calls`` is the user turn's own calls (task_kind
    interactive_turn); anything else (e.g. the cheap-tier goal_judge call after a turn) is ``background_calls``."""
    zero = {"provider_calls": 0, "background_calls": 0, "tokens_in": 0, "tokens_out": 0}
    db = home / "usage.db"
    if not db.exists():
        return zero
    time.sleep(0.5)  # background calls land just after message.complete
    con = sqlite3.connect(db)
    try:
        row = con.execute(
            "SELECT COALESCE(SUM(task_kind = 'interactive_turn'),0), COALESCE(SUM(task_kind != 'interactive_turn'),0),"
            " COALESCE(SUM(tokens_in),0), COALESCE(SUM(tokens_out),0) FROM events WHERE kind = 'call'"
        ).fetchone()
    except sqlite3.Error:
        return zero
    finally:
        con.close()
    return dict(zip(zero, row, strict=True))


def seed_history(home: Path, cwd: Path, size: int) -> str:
    """Store a session whose transcript is about ``size`` bytes, before the gateway starts; returns its id."""
    from k3code.gateway.sessions import SessionStore  # noqa: PLC0415

    store = SessionStore(home / "sessions.db")
    sess = store.create(model="m", cwd=str(cwd))
    chunk = "x" * 2000
    sess.messages = [
        {"role": "user" if i % 2 == 0 else "assistant", "content": f"history {i} {chunk}"} for i in range(size // 2000)
    ]
    store.save(sess)
    store.close()
    return sess.session_id


def run_scenario(scenario: str, runs: int, latency_ms: int, live: bool, model: str | None) -> dict[str, Any]:
    samples: list[dict[str, Any]] = []
    growth: dict[int, list[float]] = {}
    cold: list[float] = []
    for _ in range(runs):
        with tempfile.TemporaryDirectory(prefix="k3-bench-") as tmp:
            root = Path(tmp)
            home, work = root / "home", root / "work"
            work.mkdir()
            (work / "target.txt").write_text("alpha\n")
            for i in range(8):
                (work / f"r{i}.txt").write_text(f"file {i}\n" * 100)
            history_tokens = HISTORY_TOKENS.get(scenario)
            write_home(
                home,
                None if live else fake_script(scenario, work, latency_ms),
                live,
                model_window=4_000_000 if history_tokens else None,
                autocompact=False if scenario == "h_3_5m" else None,
            )
            if scenario == "d_big_history":
                seeded = seed_history(home, work, BIG_HISTORY_BYTES)
            elif scenario == "g_compact":
                seeded = seed_history(home, work, COMPACT_HISTORY_TOKENS * 4)
            elif history_tokens:
                seeded = seed_history(home, work, history_tokens * 4)
            else:
                seeded = None
            gw = Gateway(home, work, live=live)
            try:
                cold.append(gw.cold_start_ms)
                params: dict[str, Any] = {"cwd": str(work)}
                if model:
                    params["model"] = model
                if seeded:
                    sid = gw.call("session.resume", session_id=seeded)["session_id"]
                else:
                    sid = gw.call("session.create", **params)["session_id"]
                prompts = {
                    "a_text": ["Say ok."],
                    "b_read_edit": ["Read target.txt and change alpha to beta."],
                    "c_bash": ["Run echo hi."],
                    "e_parallel_reads": ["Read the 8 files."],
                }.get(scenario) or [f"Run echo hi (turn {i + 1})." for i in range(TOOL_RESULT_SCRIPT_TURNS)]
                if history_tokens or scenario == "g_compact":
                    prompts = ["Run echo hi."]
                # /compact first: a turn on a 300k history would compact on its own before the command runs
                compact_ms = gw.command("compact", "", session_id=sid) if scenario == "g_compact" else 0.0
                turns = [gw.turn(sid, p) for p in prompts]
                usage = usage_totals(home)
            finally:
                gw.close()
        if scenario.startswith("d_"):
            for n in (1, 10, 20):
                growth.setdefault(n, []).append(turns[n - 1]["wall_ms"])
        samples.append(
            {
                "ttft_ms": statistics.median(t["ttft_ms"] for t in turns),
                "ttft_token_ms": statistics.median(t["ttft_token_ms"] for t in turns),
                "wall_ms": sum(t["wall_ms"] for t in turns)
                if len(turns) == 1
                else statistics.median(t["wall_ms"] for t in turns),
                "tool_rtt_ms": statistics.mean(t["tool_rtt_ms"] for t in turns),
                "tool_calls": sum(t["tool_calls"] for t in turns),
                "compact_ms": compact_ms,
                "loop_lag_count": sum(t["loop_lag_count"] for t in turns),
                "loop_lag_max_ms": max(t["loop_lag_max_ms"] for t in turns),
                **usage,
            }
        )
    out: dict[str, Any] = {k: round(statistics.median(s[k] for s in samples), 1) for k in samples[0]}
    out["runs"] = runs
    out["cold_start_ms"] = round(statistics.median(cold), 1)
    if growth:
        out["wall_ms_by_turn"] = {str(n): round(statistics.median(v), 1) for n, v in growth.items()}
    return out


def table(result: dict[str, Any]) -> str:
    cols = [
        "ttft_ms",
        "ttft_token_ms",
        "wall_ms",
        "tool_rtt_ms",
        "compact_ms",
        "provider_calls",
        "background_calls",
        "tokens_in",
        "tokens_out",
        "loop_lag_count",
        "loop_lag_max_ms",
    ]
    lines = ["| scenario | " + " | ".join(cols) + " |", "|" + "---|" * (len(cols) + 1)]
    for name, row in result["scenarios"].items():
        lines.append(f"| {name} | " + " | ".join(str(row[c]) for c in cols) + " |")
    lines.append("")
    lines.append(f"cold start (gateway spawn to gateway.ready), median: {result['cold_start_ms']} ms")
    for name, row in result["scenarios"].items():
        if "wall_ms_by_turn" in row:
            lines.append(f"{name} wall_ms by turn: {row['wall_ms_by_turn']}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--scenarios", default=",".join(SCENARIOS), help="comma list of: " + ", ".join(SCENARIOS))
    ap.add_argument("--latency-ms", type=int, default=0, help="fake provider delay before each provider call")
    ap.add_argument("--live", action="store_true", help="use the real config's providers (needs --model)")
    ap.add_argument("--model", help="model id for --live")
    ap.add_argument("--table", action="store_true", help="also print a Markdown table")
    args = ap.parse_args(argv)
    if args.live and not args.model:
        ap.error("--live needs an explicit --model (auto-tier routing would make tools compare different models)")
    names = [s for s in args.scenarios.split(",") if s]
    unknown = [s for s in names if s not in SCENARIOS]
    if unknown:
        ap.error(f"unknown scenario(s): {unknown}")
    sys.path.insert(0, str(CORE / "src"))
    scenarios = {n: run_scenario(n, args.runs, args.latency_ms, args.live, args.model) for n in names}
    result = {
        "latency_ms": args.latency_ms,
        "live": args.live,
        "cold_start_ms": round(statistics.median(s["cold_start_ms"] for s in scenarios.values()), 1),
        "scenarios": scenarios,
    }
    print(json.dumps(result, indent=2))
    if args.table:
        print()
        print(table(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
