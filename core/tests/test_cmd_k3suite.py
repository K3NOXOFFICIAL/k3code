"""/hist and /clip: run only ``k3suite list cmd|clip``, with a scrubbed environment, and reply with masked text."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from k3code.commands import k3suite_cmd
from k3code.commands.k3suite_cmd import ClipCommand, HistCommand, format_lines

# fake credentials, built by concatenation so no scanner takes them for real ones
PREFIXED = "gh" + "p_" + "A1b2" * 9
OPAQUE = "Q7" * 20


class _FakeProc:
    def __init__(self, rc: int, out: str, err: str, hang: bool = False) -> None:
        self.returncode = rc
        self._out, self._err, self._hang = out.encode(), err.encode(), hang
        self.pid = 4242  # the group-kill on a timeout uses os.killpg(proc.pid, ...)
        self.killed = False

    async def communicate(self) -> tuple[bytes, bytes]:
        if self._hang:
            await asyncio.sleep(60)
        return self._out, self._err

    def kill(self) -> None:
        self.killed = True

    async def wait(self) -> int:
        return self.returncode


def _fake_k3suite(
    monkeypatch: pytest.MonkeyPatch, rc: int = 0, out: str = "", err: str = "", hang: bool = False
) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(k3suite_cmd.shutil, "which", lambda name: "/usr/bin/k3suite" if name == "k3suite" else None)

    async def fake_exec(*argv: str, **kw: Any) -> _FakeProc:
        calls.append({"argv": list(argv), **kw})
        return _FakeProc(rc, out, err, hang)

    monkeypatch.setattr(k3suite_cmd.asyncio, "create_subprocess_exec", fake_exec)
    # the fake pid may be a real process group on this machine: a timeout must never signal it
    monkeypatch.setattr(k3suite_cmd.os, "killpg", lambda pgid, sig: calls.append({"killpg": (pgid, sig)}))
    return calls


def test_format_lines_masks_clip_opaquely_and_keeps_history_shas() -> None:
    raw = f"git push https://x {PREFIXED}\n\n  \ngit show {OPAQUE}\n"
    hist = format_lines("cmd", raw)
    assert hist == ["git push https://x <redacted>", f"git show {OPAQUE}"]
    clip = format_lines("clip", raw)
    assert clip == ["git push https://x <redacted>", "git show <redacted>"]


async def test_hist_and_clip_run_only_k3suite_list(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _fake_k3suite(monkeypatch, out="ls\n")
    await HistCommand().handle(None, None, "")
    await HistCommand().handle(None, None, "  git push ")
    await ClipCommand().handle(None, None, "")
    await ClipCommand().handle(None, None, "--vault")
    argvs = [c["argv"] for c in calls]
    assert argvs == [
        ["/usr/bin/k3suite", "list", "cmd", "-n", "20"],
        ["/usr/bin/k3suite", "list", "cmd", "-n", "20", "--", "git push"],
        ["/usr/bin/k3suite", "list", "clip", "-n", "10"],
        ["/usr/bin/k3suite", "list", "clip", "-n", "10", "--", "--vault"],
    ]
    assert all(a[1:3] in (["list", "cmd"], ["list", "clip"]) for a in argvs)


async def test_child_gets_k3suite_locations_but_no_provider_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("K3SUITE_DATA", "/data/k3suite")
    monkeypatch.setenv("K3SUITE_CONFIG", "/conf/k3suite")
    monkeypatch.setenv("OMNIROUTE_API_KEY", "not-a-real-key")
    calls = _fake_k3suite(monkeypatch, out="ls\n")
    await HistCommand().handle(None, None, "")
    env = calls[0]["env"]
    assert env["K3SUITE_DATA"] == "/data/k3suite" and env["K3SUITE_CONFIG"] == "/conf/k3suite"
    assert "OMNIROUTE_API_KEY" not in env


async def test_reply_holds_only_masked_text(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_k3suite(monkeypatch, out=f"echo {OPAQUE}\ncurl -H 'x' {PREFIXED}\n")
    out = await ClipCommand().handle(None, None, "")
    assert PREFIXED not in str(out) and OPAQUE not in str(out)
    assert out["entries"] == ["echo <redacted>", "curl -H 'x' <redacted>"]


async def test_error_text_is_masked(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_k3suite(monkeypatch, rc=2, err=f"bad token {PREFIXED}")
    out = await HistCommand().handle(None, None, "")
    assert PREFIXED not in str(out)
    assert out["message"] == "k3suite list cmd failed: bad token <redacted>"


async def test_empty_result_masks_the_echoed_query(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_k3suite(monkeypatch, out="\n")
    out = await HistCommand().handle(None, None, PREFIXED)
    assert PREFIXED not in str(out) and out["message"].startswith("No shell history found for")


async def test_timeout_kills_the_child(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _fake_k3suite(monkeypatch, hang=True)
    monkeypatch.setattr(k3suite_cmd, "TIMEOUT_SECONDS", 0.01)
    out = await ClipCommand().handle(None, None, "")
    assert "timed out" in out["message"]
    assert calls[1:] == [{"killpg": (4242, k3suite_cmd.signal.SIGKILL)}]  # one run, then its group is killed


async def test_timeout_kills_the_whole_group_and_the_child_runs_in_its_own_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A timeout must kill k3suite's whole process group, not just the child: a surviving child keeps the pipes open
    and wait() would block past the timeout. The child runs in its own session so killpg reaches only its group."""
    calls = _fake_k3suite(monkeypatch, hang=True)
    monkeypatch.setattr(k3suite_cmd, "TIMEOUT_SECONDS", 0.01)
    killed: list[tuple[int, int]] = []
    monkeypatch.setattr(k3suite_cmd.os, "killpg", lambda pgid, sig: killed.append((pgid, sig)))
    out = await ClipCommand().handle(None, None, "")
    assert "timed out" in out["message"]
    assert killed == [(4242, k3suite_cmd.signal.SIGKILL)]  # the group of the child's pid, SIGKILL
    assert calls[0].get("start_new_session") is True  # the child has its own group, so killpg spares k3code


async def test_missing_binary_is_a_message(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(k3suite_cmd.shutil, "which", lambda name: None)
    out = await HistCommand().handle(None, None, "")
    assert out["message"] == "/hist needs k3suite, and it is not on PATH."


def test_commands_are_registered_headless_without_a_server() -> None:
    from k3code.commands.builtin import build_registry

    registry = build_registry()
    for name in ("hist", "clip"):
        command = registry.get(name)
        assert command is not None and command.headless and not command.needs_server
