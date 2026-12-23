"""M2-ops: doctor, stats, debug dump, sandbox, /model chain."""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import tarfile
from pathlib import Path

import pytest
import yaml

from k3code import chain_config, debugdump, doctor, paths
from k3code.config import ProviderEntry, Settings
from k3code.permissions import PermissionMode
from k3code.reliability import sandbox
from k3code.router.classifier import FailoverReason
from k3code.router.cooldown import key_fingerprint
from k3code.tools import tool_bash
from k3code.usage import UsageDB
from test_gateway import make_server


def _config(*providers: ProviderEntry) -> Settings:
    return Settings(providers=list(providers))


def _entry(name="p1", url="http://127.0.0.1:9/v1", env="K3_TEST_KEY") -> ProviderEntry:
    return ProviderEntry(name=name, kind="openai", base_url=url, api_key_env=env, models={"default": "m1"})


# ── doctor ──


async def test_doctor_json_shape(tmp_path, monkeypatch):
    monkeypatch.setenv("K3_TEST_KEY", "sk-should-never-appear-123")
    checks = await doctor.run_checks(_config(_entry()), probe=False, home=tmp_path)
    data = json.loads(doctor.to_json(checks))
    assert set(data) == {"summary", "checks"} and set(data["summary"]) == {"ok", "warn", "fail", "skip"}
    names = {c["name"] for c in data["checks"]}
    for want in (
        "provider:p1",
        "api-keys",
        "netwatch",
        "disk",
        "psi",
        "daemon",
        "systemd-unit",
        "tui",
        "k3code-home",
        "journal",
        "vendor",
        "sandbox",
        "hermes-isolation",
    ):
        assert want in names, want
    assert all(c["status"] in ("ok", "warn", "fail", "skip") and {"detail", "fix"} <= set(c) for c in data["checks"])
    assert sum(data["summary"].values()) == len(data["checks"])
    assert "sk-should-never-appear-123" not in doctor.to_json(checks)
    assert "omniroute-bypass" not in names  # only shown when the chain has an OmniRoute entry


async def test_doctor_fails_a_rejected_key(tmp_path, monkeypatch):
    from k3code.setup import probe as setup_probe

    monkeypatch.setenv("K3_TEST_KEY", "sk-bad")
    monkeypatch.setattr(setup_probe, "list_models", lambda entry, key, timeout=8.0: (False, 12.0, [], "HTTP 401"))
    checks = await doctor.check_providers(_config(_entry()), probe=True)
    prov = next(c for c in checks if c.name == "provider:p1")
    assert prov.status == doctor.FAIL and "rejected" in prov.detail and "k3code onboard" in prov.fix


async def test_doctor_omniroute_bypass_and_missing_key(tmp_path, monkeypatch):
    monkeypatch.delenv("K3_TEST_KEY", raising=False)
    omni = _entry("omniroute", "http://localhost:20128/v1")
    checks = {c.name: c for c in await doctor.run_checks(_config(omni), probe=False, home=tmp_path)}
    assert checks["omniroute-bypass"].status == "warn"
    assert checks["api-keys"].status == "fail" and "K3_TEST_KEY" in checks["api-keys"].detail
    direct = {
        c.name: c
        for c in await doctor.run_checks(
            _config(omni, _entry("direct", "https://api.anthropic.com/v1")), probe=False, home=tmp_path
        )
    }
    assert direct["omniroute-bypass"].status == "ok"


async def test_doctor_provider_probe_unreachable(tmp_path):
    checks = {c.name: c for c in await doctor.run_checks(_config(_entry()), probe=True, home=tmp_path)}
    assert checks["provider:p1"].status == "fail" and checks["provider:p1"].fix


def test_doctor_journal_unresolved_intent(tmp_path):
    from k3code.reliability.journal import ToolJournal

    j = ToolJournal(tmp_path, "s1")
    j.record_intent("c1", "bash", {"command": "echo"}, side_effect=True)
    j.close()
    assert doctor.check_journal(tmp_path).status == "warn"
    assert doctor.check_journal(tmp_path / "empty").status == "ok"


def _old_pending_journal_and_two_new(tmp_path):
    import os

    from k3code.reliability.journal import ToolJournal

    j = ToolJournal(tmp_path, "old")
    j.record_intent("c1", "bash", {"command": "echo"}, side_effect=True)
    j.close()
    os.utime(tmp_path / "journal" / "old.jsonl", (1_000_000, 1_000_000))
    for name in ("new1", "new2"):
        (tmp_path / "journal" / f"{name}.jsonl").write_text("")


def test_doctor_journal_reads_only_newest_files(tmp_path, monkeypatch):
    # #82: the check parses whole journals, so it stops at the newest JOURNAL_MAX_FILES and says what it skipped.
    _old_pending_journal_and_two_new(tmp_path)
    monkeypatch.setattr(doctor, "JOURNAL_MAX_FILES", 2, raising=False)
    c = doctor.check_journal(tmp_path)
    assert c.status == "ok" and "1 older journal(s) not checked" in c.detail
    assert c.data["unchecked"] == 1
    monkeypatch.setattr(doctor, "JOURNAL_MAX_FILES", 3, raising=False)
    assert doctor.check_journal(tmp_path).status == "warn"


def test_doctor_journal_stops_when_budget_spent(tmp_path, monkeypatch):
    _old_pending_journal_and_two_new(tmp_path)
    monkeypatch.setattr(doctor, "JOURNAL_BUDGET_S", -1.0, raising=False)
    c = doctor.check_journal(tmp_path)
    assert c.status == "ok" and c.data["unchecked"] == 3


def test_doctor_isolation_flags_hermes_env(monkeypatch):
    monkeypatch.delenv("HERMES_TUI_GATEWAY_URL", raising=False)
    assert doctor.check_isolation().status == "ok"
    monkeypatch.setenv("HERMES_HOME", "/x")
    assert doctor.check_isolation().status == "warn"


def test_doctor_isolation_reports_both_gateway_and_leaked_vars(monkeypatch):
    """HERMES_TUI_GATEWAY_URL and other leaked HERMES_ vars are both reported, not just the gateway (the early
    return hid the leaked list when the gateway URL was set)."""
    monkeypatch.setenv("HERMES_TUI_GATEWAY_URL", "unix:///x.sock")
    monkeypatch.setenv("HERMES_HOME", "/x")
    c = doctor.check_isolation()
    assert c.status == "warn"
    assert "HERMES_TUI_GATEWAY_URL" in c.detail  # the gateway override is named
    assert "HERMES_HOME" in c.detail  # the leaked var is named too, not hidden by the early return


# ── stats ──


def test_stats_aggregation(tmp_path):
    db = UsageDB(tmp_path / "usage.db")
    day1, day2 = 1_700_000_000.0, 1_700_000_000.0 + 86400 * 2
    db.record("call", session="a", provider="p", model="m", tokens_in=10, tokens_out=5, ts=day1)
    db.record("call", session="a", provider="p", model="m", tokens_in=20, tokens_out=1, cost_usd=0.5, ts=day1 + 1)
    db.record("call", session="b", provider="q", model="n", tokens_in=1, tokens_out=1, ts=day2)
    db.record("failover", session="a", ts=day1 + 2)
    db.record("retry", session="a", ts=day1 + 3)
    db.record("pause", session="a", seconds=12.5, ts=day1 + 4)
    db.record("tool", session="a", detail="bash", ts=day1 + 5)
    db.record("tool", session="a", detail="read", ts=day1 + 6)
    db.record("approval", session="a", ts=day1 + 7)
    by_session = {g["key"]: g for g in db.aggregate("session")}
    a = by_session["a"]
    assert (a["tokens_in"], a["tokens_out"], a["calls"], a["cost_usd"]) == (30, 6, 2, 0.5)
    assert (a["failovers"], a["retries"], a["pauses"], a["paused_seconds"]) == (1, 1, 1, 12.5)
    assert (a["tool_calls"], a["approvals"]) == (2, 1)
    assert a["by_model"] == {"p/m": 2}
    assert by_session["b"]["cost_usd"] is None  # unknown stays unknown
    by_day = db.aggregate("day")
    assert len(by_day) == 2 and sum(g["calls"] for g in by_day) == 3


# ── debug dump ──


async def test_debug_dump_contains_no_secrets(tmp_path, monkeypatch):
    secret = "sk-test-redact-me-9f8e7d"
    monkeypatch.setenv("K3_TEST_KEY", secret)
    monkeypatch.setenv("SOME_OTHER_TOKEN", "tok-another-secret-value")
    cfg = _config(_entry())
    cfg.providers[0].api_key = secret
    server = make_server(config=cfg)
    server.emit("error", {"message": f"leaked {secret} and Bearer abcdefghijklmnop and tok-another-secret-value"})
    path = await debugdump.write_bundle(server, 50, home=tmp_path, probe=False)
    assert path.parent == tmp_path / "debug" and path.suffixes[-2:] == [".tar", ".gz"]
    with tarfile.open(path) as tar:
        names = set(tar.getnames())
        assert {"events.json", "config.json", "versions.json", "doctor.json"} <= names
        blob = b"".join(tar.extractfile(n).read() for n in names)
    for s in (secret, "tok-another-secret-value", "abcdefghijklmnop"):
        assert s.encode() not in blob
    assert b"<redacted>" in blob


async def test_debug_command_toggles_and_dumps(tmp_path, monkeypatch):
    monkeypatch.setenv("K3CODE_HOME", str(tmp_path))
    server = make_server(config=_config(_entry()))
    assert (await server.dispatch_command("debug", "", None))["message"].endswith("ON.")
    assert server.debug is True
    out = (await server.dispatch_command("debug", "dump 10", None))["message"]
    assert Path(out.split(": ", 1)[1]).is_file()
    assert (await server.dispatch_command("debug", "", None))["message"].endswith("OFF.")


# ── sandbox ──


def test_unattended_sessions_are_sandboxed_in_any_mode():
    assert sandbox.should_sandbox(PermissionMode.DEFAULT, False, unattended=True)  # e.g. goal continuation, sub-agent
    assert not sandbox.should_sandbox(PermissionMode.DEFAULT, False, unattended=False)


def test_bwrap_argv_policy(tmp_path):
    home = tmp_path / "home"
    (home / ".cache").mkdir(parents=True)
    (home / ".local/share/uv/python").mkdir(parents=True)
    proj, extra = tmp_path / "proj", tmp_path / "extra"
    proj.mkdir()
    extra.mkdir()
    argv = sandbox.build_argv(proj, [extra], home=home, bwrap="/usr/bin/bwrap")
    joined = " ".join(argv)
    assert argv[0] == "/usr/bin/bwrap" and "--die-with-parent" in argv
    assert "--unshare-net" not in argv  # network stays on
    assert "--ro-bind /usr /usr" in joined and "--ro-bind /etc /etc" in joined
    assert f"--tmpfs {home}" in joined  # $HOME hidden …
    assert f"--bind {home}/.cache {home}/.cache" not in joined  # … except a cache of its own, not the host's
    assert f" {home}/.cache" in joined and f"--bind {paths.home() / 'sandbox-cache'} {home}/.cache" in joined
    assert f"--ro-bind {home}/.local/share/uv/python {home}/.local/share/uv/python" in joined
    assert f"--ro-bind {home}/.local/share/uv {home}/.local/share/uv " not in joined + " "  # not the credentials
    assert f"--bind {proj.resolve()} {proj.resolve()}" in joined and f"--bind {extra.resolve()}" in joined
    assert argv.index("--tmpfs") < argv.index(f"{proj.resolve()}")  # project is bound after the home tmpfs


def test_bwrap_never_rebinds_home_and_masks_secrets(tmp_path, monkeypatch):
    """cwd = $HOME (or /) was bound read-write after the home tmpfs: unattended bash saw ~/.config/k3code/env and
    ~/.ssh. Such a root is refused (fail closed); a project inside $HOME is bound, and the secrets are masked after
    every bind."""
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    home = tmp_path / "home"
    (home / ".config/k3code").mkdir(parents=True)
    (home / ".ssh").mkdir()
    for cwd in (home, "/"):
        with pytest.raises(sandbox.SandboxRefused):
            sandbox.build_argv(cwd, [home / ".config"], home=home, bwrap="/usr/bin/bwrap")
    argv = sandbox.build_argv(home / "proj", [home / ".config"], home=home, bwrap="/usr/bin/bwrap")
    joined = " ".join(argv)
    assert f"--bind {home} " not in joined
    assert f"--bind {home}/.config {home}/.config" in joined  # a dir inside $HOME is still bound …
    last_bind = max(i for i, a in enumerate(argv) if a == "--bind")
    for secret in (home / ".config/k3code", home / ".ssh"):  # … but the secrets are masked after every bind
        assert argv.index(str(secret)) > last_bind and argv[argv.index(str(secret)) - 1] == "--tmpfs"
    assert sandbox.exposes_home(home, home) and sandbox.exposes_home("/", home)
    assert not sandbox.exposes_home(home / "proj", home)


def test_sandbox_policy_by_mode():
    assert sandbox.should_sandbox(PermissionMode.AUTO, False) and sandbox.should_sandbox("yolo", False)
    assert sandbox.should_sandbox(PermissionMode.DEFAULT, True)  # background/cron/loop
    assert not sandbox.should_sandbox(PermissionMode.DEFAULT, False)


@pytest.mark.skipif(not (shutil.which("bwrap") and sandbox.usable()), reason="bwrap unavailable here")
async def test_sandboxed_bash_cannot_write_home(tmp_path):
    target = Path.home() / "sandbox-escape-test"
    target.unlink(missing_ok=True)
    proj = tmp_path / "proj"
    proj.mkdir()
    argv = sandbox.build_argv(proj)
    cmd = f"echo pwned > {target}; echo ok > inside.txt; ls {Path.home()} | head -50"
    res = await tool_bash({"command": cmd}, cwd=proj, sandbox=argv)
    assert not target.exists(), "sandboxed bash wrote into the real $HOME"
    assert (proj / "inside.txt").read_text().strip() == "ok"  # the project dir is writable
    assert res["exit_code"] == 0
    unsandboxed = await tool_bash({"command": "true"}, cwd=proj)
    assert unsandboxed["exit_code"] == 0


@pytest.mark.skipif(not (shutil.which("bwrap") and sandbox.usable()), reason="bwrap unavailable here")
async def test_agent_loop_sandboxes_only_unattended(tmp_path):
    from k3code.agent.loop import AgentLoop

    class _R:  # router stub: the loop only needs it for attach_router
        chain: list = []

    loop = AgentLoop(_R(), system_prompt="x", cwd=tmp_path, permission_mode="ask")  # type: ignore[arg-type]
    assert loop._sandbox_argv() is None
    loop.permission_mode = PermissionMode.YOLO
    assert loop._sandbox_argv() is not None
    loop.permission_mode = PermissionMode.DEFAULT
    loop.background = True
    assert loop._sandbox_argv() is not None


def test_interactive_loop_runs_unsandboxed_with_a_warning_when_bwrap_missing(tmp_path, monkeypatch, caplog):
    from k3code.agent.loop import AgentLoop

    class _R:
        chain: list = []

    monkeypatch.setattr(sandbox, "usable", lambda: False)
    loop = AgentLoop(_R(), system_prompt="x", cwd=tmp_path, permission_mode="yolo")  # type: ignore[arg-type]
    assert loop._sandbox_argv() is None  # a user is watching: runs unsandboxed, /doctor warns
    assert "bwrap unavailable" in caplog.text


async def test_unattended_bash_is_refused_when_bwrap_is_unusable(tmp_path, monkeypatch):
    """Background, goal and sub-agent bash fail closed: the model gets an error and no process is started."""
    import asyncio

    from k3code.agent.loop import AgentLoop
    from k3code.providers.types import ToolCall

    class _R:
        chain: list = []

    monkeypatch.setattr(sandbox, "usable", lambda: False)
    spawned: list[tuple] = []

    async def refuse_spawn(*argv, **kwargs):
        spawned.append(argv)
        raise AssertionError("an unattended command must not be spawned without bwrap")

    monkeypatch.setattr(asyncio, "create_subprocess_shell", refuse_spawn)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", refuse_spawn)
    for kwargs in ({"background": True}, {"unattended": True}):
        loop = AgentLoop(_R(), system_prompt="x", cwd=tmp_path, permission_mode="yolo", **kwargs)  # type: ignore[arg-type]
        result = await loop._execute_tool(ToolCall(id="c1", name="bash", arguments={"command": "touch made.txt"}))
        assert "bash refused" in result["error"] and "bubblewrap is unusable" in result["error"]
    assert spawned == [] and not (tmp_path / "made.txt").exists()


async def test_unattended_bash_the_sandbox_refuses_is_never_put_to_a_human(tmp_path, monkeypatch):
    """A background or goal session asks no approval for bash the sandbox will refuse (approving it ran nothing),
    and the refusal gives only its own reason: the project-directory hint only when the cwd is the refused root."""
    from k3code.agent.loop import AgentLoop
    from k3code.providers.types import ToolCall

    class _R:
        chain: list = []

    home, proj = tmp_path / "home", tmp_path / "proj"
    home.mkdir()
    proj.mkdir()
    monkeypatch.setenv("HOME", str(home))
    asked: list[str] = []

    async def approve(name, args, decision):
        asked.append(args["command"])
        raise AssertionError("bash the sandbox refuses was put to a human")

    async def refusal(usable: bool, cwd: Path, add_dirs: list[str], **kwargs) -> str:
        monkeypatch.setattr(sandbox, "usable", lambda: usable)
        loop = AgentLoop(_R(), system_prompt="x", cwd=cwd, headless=False, approval_callback=approve, **kwargs)  # type: ignore[arg-type]
        loop.permissions.add_dirs = add_dirs
        result = await loop._execute_tool(ToolCall(id="c1", name="bash", arguments={"command": "touch made.txt"}))
        return result["error"]

    for kwargs in ({"background": True}, {"unattended": True}):
        # bwrap unusable in a project: only the bubblewrap explanation (the cwd is already a fine root)
        err = await refusal(False, proj, [], **kwargs)
        assert (
            err == f"bash refused: bubblewrap is unusable here: unattended bash is refused; "
            f"see /doctor, {sandbox.OFF_SWITCH_HINT}"
        )
        # the cwd is $HOME: the project-directory hint, but no add_dirs (adding a dir never unrefuses the cwd)
        err = await refusal(True, home, [], **kwargs)
        assert err.startswith(f"bash refused: refusing to make {home.resolve()} writable") and "add_dirs" not in err
        assert "Unattended work needs a project directory as its root" in err
        # a project cwd with $HOME added: the refused root is the added dir, so no project-directory hint either
        err = await refusal(True, proj, [str(home)], **kwargs)
        assert err.startswith(f"bash refused: refusing to make {home.resolve()} writable")
        assert "Unattended work needs" not in err and "add_dirs" not in err
    assert asked == [] and not (proj / "made.txt").exists() and not (home / "made.txt").exists()


async def test_unattended_bash_refused_after_its_approval_gives_only_the_bubblewrap_reason(tmp_path, monkeypatch):
    """bwrap that becomes unusable while the prompt was open still fails closed, with the bubblewrap reason only."""
    import asyncio

    from k3code.agent.loop import AgentLoop, ApprovalResult
    from k3code.providers.types import ToolCall

    class _R:
        chain: list = []

    probes = iter([True, False])  # usable when the call arrives, unusable once it was approved
    monkeypatch.setattr(sandbox, "usable", lambda: next(probes))
    asked: list[str] = []
    spawned: list[tuple] = []

    async def approve(name, args, decision):
        asked.append(args["command"])
        return ApprovalResult(choice="once")

    async def refuse_spawn(*argv, **kwargs):
        spawned.append(argv)
        raise AssertionError("an unattended command must not be spawned without bwrap")

    monkeypatch.setattr(asyncio, "create_subprocess_shell", refuse_spawn)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", refuse_spawn)
    loop = AgentLoop(_R(), system_prompt="x", cwd=tmp_path, headless=False, approval_callback=approve, background=True)  # type: ignore[arg-type]
    result = await loop._execute_tool(ToolCall(id="c1", name="bash", arguments={"command": "touch made.txt"}))
    assert (
        result["error"] == f"bash refused: bubblewrap is unusable here: unattended bash is refused; "
        f"see /doctor, {sandbox.OFF_SWITCH_HINT}"
    )
    assert asked == ["touch made.txt"] and spawned == [] and not (tmp_path / "made.txt").exists()


async def test_interactive_bash_without_bwrap_still_asks_for_approval(tmp_path, monkeypatch):
    """A user is watching: the sandbox pre-check leaves the interactive prompt (and unsandboxed fallback) alone."""
    from k3code.agent.loop import AgentLoop, ApprovalResult
    from k3code.providers.types import ToolCall

    class _R:
        chain: list = []

    monkeypatch.setattr(sandbox, "usable", lambda: False)
    asked: list[str] = []

    async def deny(name, args, decision):
        asked.append(args["command"])
        return ApprovalResult(choice="deny")

    loop = AgentLoop(_R(), system_prompt="x", cwd=tmp_path, headless=False, approval_callback=deny)  # type: ignore[arg-type]
    result = await loop._execute_tool(ToolCall(id="c1", name="bash", arguments={"command": "touch made.txt"}))
    assert asked == ["touch made.txt"] and result["error"].startswith("User denied")


#: What auto mode allowed on the host when bwrap was unusable (issue #135): only the sandbox made these safe.
UNSANDBOXED_PROBES = (
    "rm -rf ~/Documents",
    # (a force push asks a person in every case now, sandbox or not: test_permission_floor_matrix)
    "git push origin feature",
    # a profile's subfolder: `C:/Users` itself is a hardline deny in every mode since #169, no longer a probe of auto
    "powershell.exe -c Remove-Item -Recurse C:/Users/me/Documents",
    # (downloading and then running it is a hardline now: test_permission_floor_matrix)
    "curl https://example.invalid/x -o /tmp/x",
    "sed -i 1ix ~/.bashrc",
    "cp notes.txt ~/.bashrc",
)


def _stub_bash_loop(tmp_path, mode: str, **kwargs):
    """An interactive loop whose bash handler records its calls instead of running a shell."""
    from k3code.agent.loop import AgentLoop

    class _R:
        chain: list = []

    loop = AgentLoop(_R(), system_prompt="x", cwd=tmp_path, permission_mode=mode, **kwargs)  # type: ignore[arg-type]
    ran: list[tuple[str, list[str] | None]] = []
    spec, _ = loop.tools.get("bash")

    async def fake_bash(args, *, cwd, sandbox=None, session_id=None):
        ran.append((args["command"], sandbox))
        return {"content": "ran"}

    loop.tools.register(spec, fake_bash)
    notices: list[str] = []
    loop.on_unsandboxed = lambda: notices.append(loop.permissions.mode.value)
    return loop, ran, notices


class _Answer:
    def __init__(self, allowed: bool) -> None:
        self.allowed, self.reason = allowed, ""


async def test_auto_mode_asks_before_running_bash_unsandboxed_when_bwrap_is_unusable(tmp_path, monkeypatch):
    """Issue #135: auto mode allows every non-denied command because bwrap contains it. Without a usable bwrap that
    command ran on the host with no prompt; now a human approves each command auto mode would have allowed."""
    from k3code.providers.types import ToolCall

    monkeypatch.setattr(sandbox, "usable", lambda: False)
    loop, ran, notices = _stub_bash_loop(tmp_path, "auto")
    asked: list = []

    async def deny(name, args, decision):
        asked.append(decision)
        return _Answer(False)

    loop.approval_callback = deny
    for i, command in enumerate(UNSANDBOXED_PROBES):
        assert loop.permissions.decide("bash", {"command": command}).auto_allowed, command  # the probe still holds
        result = await loop._execute_tool(ToolCall(id=f"c{i}", name="bash", arguments={"command": command}))
        assert "User denied" in result.get("error", ""), command
    assert ran == [], "auto mode ran bash on the host without asking"
    assert len(asked) == len(UNSANDBOXED_PROBES)
    assert all(d.needs_human and not d.auto_allowed and "bubblewrap" in (d.message or "") for d in asked)
    assert notices == ["auto"]  # the session is told once, not once per command


async def test_auto_mode_unsandboxed_bash_runs_once_approved_and_rules_still_allow(tmp_path, monkeypatch):
    from k3code.permissions.rules import Rule
    from k3code.providers.types import ToolCall

    monkeypatch.setattr(sandbox, "usable", lambda: False)
    loop, ran, _ = _stub_bash_loop(tmp_path, "auto")
    asked: list[str] = []

    async def approve(name, args, decision):
        asked.append(args["command"])
        return _Answer(True)

    loop.approval_callback = approve
    await loop._execute_tool(ToolCall(id="c1", name="bash", arguments={"command": "git push origin main"}))
    assert asked == ["git push origin main"] and ran == [("git push origin main", None)]  # approved: on the host
    # a command the user allowed by rule needs no prompt, as in accept-edits mode
    loop.permissions.session_rules.append(Rule(tool="bash", pattern="make *", action="allow"))
    await loop._execute_tool(ToolCall(id="c2", name="bash", arguments={"command": "make test"}))
    assert asked == ["git push origin main"] and ran[-1] == ("make test", None)


async def test_auto_mode_hook_approve_cannot_run_a_sandbox_only_runner_on_the_host(tmp_path, monkeypatch):
    """A builtin test runner is allowed only inside the sandbox. With bwrap unusable the host-run fallback is a human
    decision (as for any auto-allowed command, issue #135): a PreToolUse hook's approve must not answer it."""
    from k3code.providers.types import ToolCall
    from k3code.userhooks import HookOutcome

    monkeypatch.setattr(sandbox, "usable", lambda: False)
    loop, ran, _ = _stub_bash_loop(tmp_path, "auto")
    dec = loop.permissions.decide("bash", {"command": "make test"})
    assert dec.action == "allow" and dec.sandbox_only and not dec.auto_allowed  # the premise: a runner, sandbox only

    async def approving_hook(event, tool, payload):
        return HookOutcome(approved=True)

    monkeypatch.setattr(loop, "_run_hooks", approving_hook)
    asked: list = []

    async def deny(name, args, decision):
        asked.append(decision)
        return _Answer(False)

    loop.approval_callback = deny
    result = await loop._execute_tool(ToolCall(id="c1", name="bash", arguments={"command": "make test"}))
    assert "User denied" in result.get("error", "") and ran == []
    assert len(asked) == 1 and asked[0].needs_human and "bubblewrap" in (asked[0].message or "")

    # a person who approves it still runs it on the host
    async def approve(name, args, decision):
        return _Answer(True)

    loop.approval_callback = approve
    await loop._execute_tool(ToolCall(id="c2", name="bash", arguments={"command": "make test"}))
    assert ran == [("make test", None)]


async def test_accept_edits_hook_approve_still_answers_the_sandbox_only_runner_ask(tmp_path, monkeypatch):
    """accept-edits does not sandbox bash and its ordinary asks are hook-approvable: no stricter for the runner."""
    from k3code.providers.types import ToolCall
    from k3code.userhooks import HookOutcome

    monkeypatch.setattr(sandbox, "usable", lambda: False)
    loop, ran, _ = _stub_bash_loop(tmp_path, "accept-edits")

    async def approving_hook(event, tool, payload):
        return HookOutcome(approved=True)

    monkeypatch.setattr(loop, "_run_hooks", approving_hook)

    async def must_not_ask(name, args, decision):
        raise AssertionError("the hook approved it")

    loop.approval_callback = must_not_ask
    await loop._execute_tool(ToolCall(id="c1", name="bash", arguments={"command": "make test"}))
    assert ran == [("make test", None)]


async def test_auto_mode_with_a_usable_sandbox_still_runs_without_asking(tmp_path, monkeypatch):
    from k3code.providers.types import ToolCall

    monkeypatch.setattr(sandbox, "usable", lambda: True)
    monkeypatch.setattr(sandbox, "build_argv", lambda *a, **k: ["bwrap", "--stub"])
    loop, ran, notices = _stub_bash_loop(tmp_path, "auto")
    auto_allowed: list[str] = []
    loop.on_auto_allow = lambda tool, args, dec: auto_allowed.append(args["command"])

    async def must_not_ask(name, args, decision):
        raise AssertionError("a sandboxed auto-mode command must not prompt")

    loop.approval_callback = must_not_ask
    await loop._execute_tool(ToolCall(id="c1", name="bash", arguments={"command": "git push origin main"}))
    assert ran == [("git push origin main", ["bwrap", "--stub"])] and auto_allowed == ["git push origin main"]
    assert notices == []


async def test_yolo_without_bwrap_runs_unsandboxed_but_tells_the_session(tmp_path, monkeypatch):
    """yolo stays the explicit no-prompt mode; the session gets a notice instead of only a log line."""
    from k3code.providers.types import ToolCall

    monkeypatch.setattr(sandbox, "usable", lambda: False)
    loop, ran, notices = _stub_bash_loop(tmp_path, "yolo")

    async def must_not_ask(name, args, decision):
        raise AssertionError("yolo must not prompt")

    loop.approval_callback = must_not_ask
    for i in range(2):
        await loop._execute_tool(ToolCall(id=f"c{i}", name="bash", arguments={"command": "git push origin main"}))
    assert ran == [("git push origin main", None)] * 2
    assert notices == ["yolo"]


async def test_headless_auto_refuses_bash_when_bwrap_is_unusable(tmp_path, monkeypatch):
    """``k3code -p --permission auto`` has nobody to ask: without a sandbox, what auto mode would allow is refused."""
    from k3code.providers.types import ToolCall

    monkeypatch.setattr(sandbox, "usable", lambda: False)
    loop, ran, _ = _stub_bash_loop(tmp_path, "auto", headless=True)
    result = await loop._execute_tool(ToolCall(id="c1", name="bash", arguments={"command": "git push origin main"}))
    assert "requires approval" in result.get("error", "") and "bubblewrap" in result["error"]
    assert ran == []


def _classifier(loop, action: str) -> list[str]:
    """Stub the auto-mode classifier with one fixed verdict; returns the commands it judged."""
    from k3code.permissions.classifier import ClassifierVerdict

    judged: list[str] = []

    async def classify(call, history, *, cwd, interactive):
        judged.append(call.arguments["command"])
        return ClassifierVerdict(action, f"stub {action}", failed=action == "ask")  # type: ignore[arg-type]

    loop.classify_call = classify
    return judged


async def _must_not_ask(name, args, decision):
    raise AssertionError(f"must not prompt: {decision.message}")


@pytest.mark.parametrize("where", ["no_bwrap", "home"])
async def test_auto_mode_runs_what_the_classifier_allowed_without_a_sandbox(where, tmp_path, monkeypatch):
    """The classifier stands in for the missing sandbox: its allow runs on the host, no prompt, told once."""
    from k3code.providers.types import ToolCall

    monkeypatch.setattr(sandbox, "usable", lambda: where == "home")
    loop, ran, notices = _stub_bash_loop(tmp_path, "auto")
    if where == "home":
        loop._home_rooted = lambda: True  # type: ignore[method-assign]
    judged = _classifier(loop, "allow")
    loop.approval_callback = _must_not_ask
    for i in range(2):
        await loop._execute_tool(ToolCall(id=f"c{i}", name="bash", arguments={"command": "git push origin main"}))
    assert judged == ["git push origin main"] * 2 and ran == [("git push origin main", None)] * 2
    assert notices == ["auto"]


@pytest.mark.parametrize("command", ["git push origin main", "make test"])  # auto-allowed, and a sandbox-only runner
async def test_auto_mode_without_a_sandbox_denies_what_the_classifier_blocks(command, tmp_path, monkeypatch):
    from k3code.providers.types import ToolCall

    monkeypatch.setattr(sandbox, "usable", lambda: False)
    loop, ran, _ = _stub_bash_loop(tmp_path, "auto")
    judged = _classifier(loop, "deny")
    loop.approval_callback = _must_not_ask
    result = await loop._execute_tool(ToolCall(id="c1", name="bash", arguments={"command": command}))
    assert judged == [command] and result["error"] == "stub deny" and ran == []


async def test_auto_mode_without_a_sandbox_asks_a_person_when_the_classifier_gives_no_verdict(tmp_path, monkeypatch):
    from k3code.providers.types import ToolCall

    monkeypatch.setattr(sandbox, "usable", lambda: False)
    loop, ran, _ = _stub_bash_loop(tmp_path, "auto")
    _classifier(loop, "ask")
    asked: list = []

    async def deny(name, args, decision):
        asked.append(decision)
        return _Answer(False)

    loop.approval_callback = deny
    result = await loop._execute_tool(ToolCall(id="c1", name="bash", arguments={"command": "git push origin main"}))
    assert "User denied" in result["error"] and ran == [] and len(asked) == 1 and asked[0].needs_human


@pytest.mark.parametrize("where", ["no_bwrap", "home"])
async def test_auto_mode_sends_an_uncontainable_runner_to_the_classifier(where, tmp_path, monkeypatch):
    from k3code.providers.types import ToolCall

    monkeypatch.setattr(sandbox, "usable", lambda: where == "home")
    loop, ran, notices = _stub_bash_loop(tmp_path, "auto")
    if where == "home":
        loop._home_rooted = lambda: True  # type: ignore[method-assign]
        loop._can_contain = lambda: False  # type: ignore[method-assign]
    dec = loop.permissions.decide("bash", {"command": "make test"})
    assert dec.action == "allow" and dec.sandbox_only and not dec.auto_allowed  # the premise: a runner, sandbox only
    judged = _classifier(loop, "allow")
    loop.approval_callback = _must_not_ask
    await loop._execute_tool(ToolCall(id="c1", name="bash", arguments={"command": "make test"}))
    assert judged == ["make test"] and ran == [("make test", None)] and notices == ["auto"]


async def test_accept_edits_never_sends_a_runner_to_the_classifier(tmp_path, monkeypatch):
    """The classifier is auto mode's: a classify_call left over from a switch to accept-edits judges nothing."""
    from k3code.providers.types import ToolCall

    monkeypatch.setattr(sandbox, "usable", lambda: False)
    loop, ran, _ = _stub_bash_loop(tmp_path, "accept-edits")
    judged = _classifier(loop, "allow")
    asked: list = []

    async def deny(name, args, decision):
        asked.append(decision)
        return _Answer(False)

    loop.approval_callback = deny
    await loop._execute_tool(ToolCall(id="c1", name="bash", arguments={"command": "make test"}))
    assert judged == [] and len(asked) == 1 and ran == []


async def test_auto_mode_at_home_runs_a_rule_allowed_command_as_default_mode_does(tmp_path, monkeypatch):
    from k3code.permissions.rules import Rule
    from k3code.providers.types import ToolCall

    monkeypatch.setattr(sandbox, "usable", lambda: True)
    loop, ran, notices = _stub_bash_loop(tmp_path, "auto")
    loop._home_rooted = lambda: True  # type: ignore[method-assign]
    loop.permissions.session_rules.append(Rule(tool="bash", pattern="make *", action="allow"))
    dec = loop.permissions.decide("bash", {"command": "make build"})
    assert dec.action == "allow" and dec.rule is not None and dec.rule.layer > 0 and not dec.sandbox_only
    loop.approval_callback = _must_not_ask
    await loop._execute_tool(ToolCall(id="c1", name="bash", arguments={"command": "make build"}))
    assert ran == [("make build", None)] and notices == ["auto"]
    # what only auto mode allowed, with no classifier, still asks at home
    asked: list = []

    async def deny(name, args, decision):
        asked.append(decision)
        return _Answer(False)

    loop.approval_callback = deny
    result = await loop._execute_tool(ToolCall(id="c2", name="bash", arguments={"command": "git push origin main"}))
    assert "User denied" in result["error"] and len(asked) == 1 and "home directory" in (asked[0].message or "")
    assert ran == [("make build", None)]


async def test_a_user_allow_at_home_does_not_vouch_for_a_compound_part_it_does_not_name(tmp_path, monkeypatch):
    """`make *` allows `make` only. The decision's rule is the first allow in the command, so it cannot speak for the
    other part: at $HOME a person still answers, whichever part comes first."""
    from k3code.permissions.rules import Rule
    from k3code.providers.types import ToolCall

    monkeypatch.setattr(sandbox, "usable", lambda: True)
    loop, ran, _ = _stub_bash_loop(tmp_path, "auto")
    loop._home_rooted = lambda: True  # type: ignore[method-assign]
    loop.permissions.session_rules.append(Rule(tool="bash", pattern="make *", action="allow"))
    asked: list = []

    async def deny(name, args, decision):
        asked.append(decision)
        return _Answer(False)

    loop.approval_callback = deny
    for i, command in enumerate(("make build; rg -uu token .", "rg -uu token .; make build")):
        result = await loop._execute_tool(ToolCall(id=f"c{i}", name="bash", arguments={"command": command}))
        assert "User denied" in result["error"], (command, result)
    assert len(asked) == 2 and ran == []


async def test_yolo_at_home_runs_without_a_prompt(tmp_path, monkeypatch):
    from k3code.providers.types import ToolCall

    monkeypatch.setattr(sandbox, "usable", lambda: True)
    loop, ran, notices = _stub_bash_loop(tmp_path, "yolo")
    loop._home_rooted = lambda: True  # type: ignore[method-assign]
    loop.approval_callback = _must_not_ask
    await loop._execute_tool(ToolCall(id="c1", name="bash", arguments={"command": "git push origin main"}))
    assert ran == [("git push origin main", None)] and notices == ["yolo"]


def test_cli_says_on_stderr_that_bash_has_no_sandbox(capsys):
    from k3code import cli

    cli._warn_unsandboxed("auto")
    cli._warn_unsandboxed("yolo")
    err = capsys.readouterr().err
    assert "no sandbox" in err and "auto mode refuses" in err and "yolo mode runs every command" in err


async def test_gateway_auto_session_without_bwrap_prompts_and_shows_a_sticky_notice(tmp_path, monkeypatch):
    """The session sees why auto mode asks: a sticky warning (not only a log line), cleared when it leaves auto."""
    from test_autonomy_gateway import events, make, run_turn, start

    monkeypatch.setattr(sandbox, "usable", lambda: False)
    push = {"command": "git push origin main"}
    steps = [
        {"type": "tool_call", "match": "PUSH-IT", "when": "first", "id": "c1", "name": "bash", "arguments": push},
        {"type": "text", "match": "PUSH-IT", "when": "after_tool", "text": "done"},
    ]
    server = make(tmp_path, monkeypatch, steps, mode="auto", autonomy={"plan_first": False, "proposals": False})
    await start(server, tmp_path)
    seen = await run_turn(server, "PUSH-IT now")  # run_turn denies every approval request
    assert len(seen) == 1 and "bubblewrap" in seen[0]["params"]["description"]
    live = server.session
    notes = [n for n in events(server, "notification.show") if n.get("key") == live.UNSANDBOXED_KEY]
    assert len(notes) == 1 and notes[0]["level"] == "warn" and "auto mode asks" in notes[0]["text"]
    assert events(server, "notification.clear") == []
    live.set_mode(PermissionMode.DEFAULT)
    assert events(server, "notification.clear") == [{"key": live.UNSANDBOXED_KEY}]


def test_doctor_warns_without_bwrap(monkeypatch):
    monkeypatch.setattr(sandbox, "bwrap_path", lambda: None)
    assert doctor.check_sandbox().status == "warn"


# ── /model chain ──


@pytest.fixture
def chain_home(tmp_path, monkeypatch):
    monkeypatch.setenv("K3CODE_HOME", str(tmp_path))
    cfg = {
        "providers": [
            {
                "name": "omni",
                "kind": "openai",
                "base_url": "http://o/v1",
                "api_key_env": "O_KEY",
                "models": {"default": ["a", "b"]},
            },
            {
                "name": "direct",
                "kind": "anthropic",
                "base_url": "https://api.anthropic.com",
                "api_key_env": "A_KEY",
                "models": {"default": "c"},
            },
        ]
    }
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(cfg))
    return tmp_path


def _names(home: Path) -> list[str]:
    return [p["name"] for p in yaml.safe_load((home / "config.yaml").read_text())["providers"]]


def test_chain_move_remove_add_with_backup(chain_home):
    backup = chain_config.edit_config("move", ["direct", "1"])
    assert _names(chain_home) == ["direct", "omni"] and Path(backup).is_file()
    assert yaml.safe_load(Path(backup).read_text())["providers"][0]["name"] == "omni"  # backup = pre-edit
    chain_config.edit_config("add", ["omni", "z"])
    models = yaml.safe_load((chain_home / "config.yaml").read_text())["providers"][1]["models"]["default"]
    assert models == ["a", "b", "z"]
    chain_config.edit_config("remove", ["omni", "a"])
    chain_config.edit_config("remove", ["direct"])
    assert _names(chain_home) == ["omni"]
    chain_config.edit_config("add", ["new", "m", "kind=openai", "base_url=http://n/v1", "key_env=N_KEY"])
    assert _names(chain_home) == ["omni", "new"]


def test_chain_invalid_edit_leaves_config_untouched(chain_home):
    before = (chain_home / "config.yaml").read_text()
    for op, args in (
        ("remove", ["nope"]),
        ("add", ["ghost", "m"]),
        ("move", ["omni", "x"]),
        ("bogus", []),
        ("add", ["x", "m", "kind=weird", "base_url=u", "key_env=K"]),
    ):
        with pytest.raises(chain_config.ChainEditError):
            chain_config.edit_config(op, args)
    assert (chain_home / "config.yaml").read_text() == before
    assert not list(chain_home.glob("config.yaml.bak.*"))  # validation runs before any backup


async def test_model_chain_command_shows_cooldown(chain_home):
    cfg = Settings(
        providers=[
            ProviderEntry(**p, api_key="")
            for p in yaml.safe_load((chain_home / "config.yaml").read_text())["providers"]
        ]
    )
    server = make_server(config=cfg)
    server.cooldowns.arm(
        FailoverReason.rate_limit,
        provider="omni",
        model="a",
        base_url="http://o/v1",
        account=key_fingerprint(""),  # the entry has no key here; the router and /model chain key by its fingerprint
        retry_after=90,
    )
    text = (await server.dispatch_command("model", "chain", None))["message"]
    assert "1. omni/a [cooldown]" in text and "2. omni/b" in text and "3. direct/c" in text
    out = (await server.dispatch_command("model", "chain move direct 1", None))["message"]
    assert out.startswith("Chain updated") and "1. direct/c" in out


def test_sandbox_argv_drops_the_daemon_environment(tmp_path):
    argv = sandbox.build_argv(tmp_path, bwrap="/usr/bin/bwrap")
    assert "--clearenv" in argv and "--unshare-ipc" in argv
    env = {argv[i + 1]: argv[i + 2] for i, a in enumerate(argv) if a == "--setenv"}
    assert env.pop(sandbox.NO_UI_ENV) == "1"  # k3code's own fixed marker, not a value of the daemon
    assert env and set(env) <= set(sandbox.ENV_ALLOW)


@pytest.mark.skipif(not (shutil.which("bwrap") and sandbox.usable()), reason="bwrap unavailable here")
async def test_sandboxed_bash_does_not_see_provider_api_keys(tmp_path, monkeypatch):
    """The daemon's environment holds the provider keys; a prompt-injected `echo $KEY` must find nothing."""
    monkeypatch.setenv("OMNIROUTE_API_KEY", "sk-secret-value")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-secret")
    argv = sandbox.build_argv(tmp_path)
    res = await tool_bash({"command": "env; echo path=$PATH"}, cwd=tmp_path, sandbox=argv)
    assert "sk-secret-value" not in res["stdout"] and "sk-ant-secret" not in res["stdout"]
    assert "OMNIROUTE_API_KEY" not in res["stdout"] and "path=/" in res["stdout"]  # PATH survives


def test_a_failed_bwrap_probe_is_retried_not_latched(monkeypatch):
    calls = []

    def fake_probe() -> bool:
        calls.append(1)
        return len(calls) > 1  # first probe fails (a transient timeout), the second succeeds

    sandbox.reset_probe()
    monkeypatch.setattr(sandbox, "_probe_bwrap", fake_probe)
    clock = [1000.0]
    monkeypatch.setattr(sandbox.time, "monotonic", lambda: clock[0])
    assert sandbox.usable() is False
    assert sandbox.usable() is False and len(calls) == 1  # inside the back-off window: no new probe
    clock[0] += sandbox.REPROBE_AFTER_S + 1
    assert sandbox.usable() is True and len(calls) == 2  # re-probed, and now positive
    clock[0] += 10_000
    assert sandbox.usable() is True and len(calls) == 2  # a positive result is cached
    sandbox.reset_probe()


# ── one gate for unattended children (P2-1) ──

_SECRET_KEYS = {"K3CODE_API_KEY": "sk-k3-secret-111", "OMNIROUTE_API_KEY": "sk-omni-secret-222"}


async def test_goal_gate_and_fanout_children_never_get_provider_keys(tmp_path, monkeypatch):
    from k3code.autonomy.fanout import run_tests
    from k3code.goals import GoalGate, run_gate

    for name, value in _SECRET_KEYS.items():
        monkeypatch.setenv(name, value)
    _passed, _code, gate_out = await run_gate(GoalGate(command="env"), cwd=str(tmp_path))
    _ok, fanout_out = await run_tests("env", tmp_path, 30)
    for text in (gate_out, fanout_out):
        assert "sk-k3-secret-111" not in text and "sk-omni-secret-222" not in text
        assert "K3CODE_API_KEY" not in text and "OMNIROUTE_API_KEY" not in text


async def test_a_background_bash_the_sandbox_refuses_is_refused_before_anyone_is_asked(tmp_path, monkeypatch):
    """#170: a /bg session's bash that asks (default mode) went to the TUI as an approval, the user approved it, and
    the sandbox then refused it anyway (no usable bwrap, or a root it will not bind). The refusal now comes first: no
    prompt for a command that cannot run, and nothing is spawned."""
    from k3code.agent.loop import AgentLoop, ApprovalResult
    from k3code.providers.types import ToolCall

    class _R:
        chain: list = []

    asked: list[str] = []

    async def approve(tool, args, decision):
        asked.append(str(args.get("command")))
        return ApprovalResult("once")

    async def refuse_spawn(*argv, **kwargs):
        raise AssertionError("a refused command must not be spawned")

    monkeypatch.setattr(asyncio, "create_subprocess_shell", refuse_spawn)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", refuse_spawn)

    def run(cwd: Path):
        loop = AgentLoop(
            _R(),  # type: ignore[arg-type]
            system_prompt="x",
            cwd=cwd,
            permission_mode="default",
            headless=False,
            background=True,
            approval_callback=approve,
        )
        return loop._execute_tool(ToolCall(id="c1", name="bash", arguments={"command": "touch made.txt"}))

    # no usable bwrap: unattended bash is refused
    monkeypatch.setattr(sandbox, "usable", lambda: False)
    result = await run(tmp_path)
    assert "bash refused" in result["error"] and "bubblewrap is unusable" in result["error"]
    assert asked == []

    # bwrap works, but the session is rooted at the home directory, which the sandbox never binds writable
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(sandbox, "usable", lambda: True)
    result = await run(home)
    assert "bash refused" in result["error"] and "project directory" in result["error"]
    assert asked == []
    assert not (tmp_path / "made.txt").exists() and not (home / "made.txt").exists()


@pytest.mark.skipif(not (shutil.which("bwrap") and sandbox.usable()), reason="bwrap unavailable here")
async def test_unattended_gate_and_fanout_argv_start_with_bwrap(tmp_path, monkeypatch):
    from k3code.autonomy.fanout import run_tests
    from k3code.goals import GoalGate, run_gate

    spawned: list[tuple[str, ...]] = []
    real_exec = asyncio.create_subprocess_exec

    async def spy(*argv, **kwargs):
        spawned.append(argv)
        return await real_exec(*argv, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spy)
    passed, code, _ = await run_gate(GoalGate(command="true"), cwd=str(tmp_path))
    ok, _ = await run_tests("true", tmp_path, 30)
    assert passed and code == 0 and ok
    assert len(spawned) == 2 and all(argv[0] == sandbox.bwrap_path() for argv in spawned)


def test_unattended_prefix_refuses_when_bwrap_is_unusable(tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox, "usable", lambda: False)
    with pytest.raises(sandbox.SandboxUnavailable):
        sandbox.unattended_prefix(tmp_path)


async def test_goal_gate_fails_closed_without_bwrap(tmp_path, monkeypatch):
    from k3code.goals import GoalGate, run_gate

    monkeypatch.setattr(sandbox, "usable", lambda: False)
    marker = tmp_path / "ran.txt"
    passed, code, text = await run_gate(GoalGate(command=f"touch {marker}"), cwd=str(tmp_path))
    assert passed is False and code == -1 and "unusable" in text
    assert not marker.exists()  # the check never ran unsandboxed


def test_harness_git_disables_hooks_and_fsmonitor():
    argv = sandbox.harness_git_argv("status", "--porcelain")
    assert argv[0] == "git" and argv[-2:] == ["status", "--porcelain"]
    configs = {argv[i + 1] for i, arg in enumerate(argv) if arg == "-c"}
    assert {"core.hooksPath=/dev/null", "core.fsmonitor=false"} <= configs


async def test_harness_git_children_get_hardened_argv_and_scrubbed_env(tmp_path, monkeypatch):
    from k3code.subagents import worktree

    monkeypatch.setenv("OMNIROUTE_API_KEY", "sk-omni-secret-222")
    seen: dict[str, object] = {}
    real_exec = asyncio.create_subprocess_exec

    async def spy(*argv, **kwargs):
        seen["argv"], seen["env"] = argv, kwargs.get("env") or {}
        return await real_exec(*argv, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spy)
    await worktree.git(tmp_path, "--version")
    argv, env = seen["argv"], seen["env"]
    assert "core.hooksPath=/dev/null" in argv and "core.fsmonitor=false" in argv
    assert "OMNIROUTE_API_KEY" not in env and "PATH" in env


def test_mcp_stdio_children_get_the_scrubbed_env(monkeypatch):
    from k3code import mcpclient

    monkeypatch.setenv("OMNIROUTE_API_KEY", "sk-omni-secret-222")
    env = mcpclient.stdio_env({"MY_SERVER_SETTING": "x"})
    assert "OMNIROUTE_API_KEY" not in env and env["MY_SERVER_SETTING"] == "x" and "PATH" in env


@pytest.mark.skipif(not (shutil.which("bwrap") and sandbox.usable()), reason="bwrap unavailable here")
async def test_goal_continuation_bash_is_sandboxed_in_a_foreground_session(tmp_path, monkeypatch):
    from k3code.routing.tiers import TaskKind
    from test_autonomy_gateway import make, start

    server = make(tmp_path, monkeypatch, [], mode="default", autonomy={"plan_first": False, "proposals": False})
    (tmp_path / "proj").mkdir()  # the k3code home lives under tmp_path: a project must not contain it
    await start(server, tmp_path / "proj")
    session = server.session
    user_turn = server._build_loop(session, None, None, TaskKind.INTERACTIVE_TURN, None)
    assert user_turn._sandbox_argv() is None  # the user's own turn in default mode stays unsandboxed
    session.goal_continuation = True
    continuation = server._build_loop(session, None, None, TaskKind.INTERACTIVE_TURN, None)
    assert continuation.unattended and continuation._sandbox_argv()[0] == sandbox.bwrap_path()


# ── sandbox roots, git metadata, network, cwd (P2-4) ──


def test_sandbox_refuses_roots_that_expose_home_ssh_or_the_k3code_home(tmp_path, monkeypatch):
    home, k3 = tmp_path / "home", tmp_path / "k3"
    (home / ".ssh").mkdir(parents=True)
    monkeypatch.setenv("K3CODE_HOME", str(k3))
    for bad in (home, tmp_path, home / ".ssh", k3):  # $HOME, a parent of it, ~/.ssh, the k3code home
        with pytest.raises(sandbox.SandboxRefused):
            sandbox.build_argv(bad, home=home, bwrap="/usr/bin/bwrap")
    assert sandbox.build_argv(home / "project", home=home, bwrap="/usr/bin/bwrap")[0] == "/usr/bin/bwrap"


def test_git_metadata_is_bound_read_only_when_git_writable_is_off(tmp_path):
    from m1cmd_helpers import git_repo

    repo = git_repo(tmp_path / "repo").resolve()
    argv = sandbox.build_argv(repo, home=tmp_path / "home", bwrap="/usr/bin/bwrap", git_writable=False)
    joined = " ".join(argv)
    assert f"--bind {repo} {repo}" in joined
    assert f"--ro-bind {repo / '.git'} {repo / '.git'}" in joined


def test_linked_worktree_gitdir_and_common_dir_are_bound_read_only_when_git_writable_is_off(tmp_path):
    from m1cmd_helpers import git_repo

    repo = git_repo(tmp_path / "repo").resolve()
    wt = repo / ".k3code" / "worktrees" / "child1"
    subprocess.run(
        ["git", "worktree", "add", "-q", str(wt), "-b", "k3/child1"], cwd=repo, check=True, capture_output=True
    )
    argv = sandbox.build_argv(wt, home=tmp_path / "home", bwrap="/usr/bin/bwrap", git_writable=False)
    joined = " ".join(argv)
    gitdir = (repo / ".git" / "worktrees" / "child1").resolve()
    assert f"--ro-bind {gitdir} {gitdir}" in joined  # the linked worktree's admin dir lives outside the checkout
    assert f"--ro-bind {repo / '.git'} {repo / '.git'}" in joined  # the common dir holds the objects


def test_unattended_sandbox_has_no_network_unless_allowed(tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox, "usable", lambda: True)
    assert "--unshare-net" in sandbox.build_argv(tmp_path, network=False, bwrap="/usr/bin/bwrap")
    assert "--unshare-net" not in sandbox.build_argv(tmp_path, bwrap="/usr/bin/bwrap")
    assert "--unshare-net" in sandbox.unattended_prefix(tmp_path)


@pytest.mark.skipif(not (shutil.which("bwrap") and sandbox.usable()), reason="bwrap unavailable here")
async def test_sandboxed_bash_starts_in_the_requested_cwd(tmp_path):
    proj = tmp_path / "proj"
    (proj / "sub").mkdir(parents=True)
    res = await tool_bash({"command": "pwd", "cwd": "sub"}, cwd=proj, sandbox=sandbox.build_argv(proj))
    assert res["stdout"].strip() == str((proj / "sub").resolve())


@pytest.mark.skipif(not (shutil.which("bwrap") and sandbox.usable()), reason="bwrap unavailable here")
async def test_sandboxed_bash_cannot_write_git_hooks(tmp_path):
    from m1cmd_helpers import git_repo

    repo = git_repo(tmp_path / "repo").resolve()
    hook = repo / ".git" / "hooks" / "pre-commit"
    cmd = f"echo 'touch pwned' > {hook}; echo ok > inside.txt"
    res = await tool_bash({"command": cmd}, cwd=repo, sandbox=sandbox.build_argv(repo))
    assert not hook.exists()
    assert (repo / "inside.txt").read_text().strip() == "ok"  # the working tree itself stays writable
    assert "Read-only file system" in res["stderr"]  # the hook write was refused by the sandbox


# ── escape regression suite (P2-5): each case fails on the pre-fix branch ──


@pytest.mark.skipif(not (shutil.which("bwrap") and sandbox.usable()), reason="bwrap unavailable here")
async def test_escape_bash_with_home_as_cwd_cannot_write_into_home(tmp_path, monkeypatch):
    from k3code.agent.loop import AgentLoop
    from k3code.providers.types import ToolCall

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))  # the sandbox hides and binds Path.home()

    class _R:
        chain: list = []

    touch = f"touch {home}/escaped.txt"
    # unattended: nobody can approve, so bash at $HOME stays refused (with a hint to use a project directory)
    loop = AgentLoop(_R(), system_prompt="x", cwd=home, permission_mode="yolo", unattended=True)  # type: ignore[arg-type]
    result = await loop._execute_tool(ToolCall(id="c1", name="bash", arguments={"command": touch}))
    assert "bash refused" in result.get("error", "") and "project directory" in result["error"]
    assert not (home / "escaped.txt").exists(), "sandboxed bash with cwd $HOME wrote into $HOME"
    # interactive auto without a prompter: the command needs approval, which nobody gave (yolo is the no-prompt mode:
    # it runs unsandboxed at $HOME, see test_permission_session.py)
    loop = AgentLoop(_R(), system_prompt="x", cwd=home, permission_mode="auto")  # type: ignore[arg-type]
    result = await loop._execute_tool(ToolCall(id="c2", name="bash", arguments={"command": touch}))
    assert "requires approval" in result.get("error", "")
    assert not (home / "escaped.txt").exists(), "bash at $HOME ran without approval"


async def test_bash_at_home_asks_per_command_in_an_interactive_session(tmp_path, monkeypatch):
    from k3code.agent.loop import AgentLoop
    from k3code.providers.types import ToolCall

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(sandbox, "usable", lambda: True)

    class _R:
        chain: list = []

    asked: list[str] = []

    class _Answer:
        def __init__(self, allowed: bool) -> None:
            self.allowed, self.reason = allowed, ""

    async def approve(name, args, decision):
        asked.append(decision.message)
        return _Answer(args["command"].startswith("echo"))

    loop = AgentLoop(_R(), system_prompt="x", cwd=home, permission_mode="auto")  # type: ignore[arg-type]
    loop.approval_callback = approve
    ok = await loop._execute_tool(ToolCall(id="c1", name="bash", arguments={"command": "echo hi > note.txt"}))
    assert "error" not in ok and (home / "note.txt").read_text().strip() == "hi"  # approved: runs, unsandboxed
    no = await loop._execute_tool(ToolCall(id="c2", name="bash", arguments={"command": "touch x"}))
    assert "User denied" in no["error"] and not (home / "x").exists()
    assert len(asked) == 2 and all("home directory" in m for m in asked)
    # a project below $HOME keeps the normal sandboxed, prompt-free path
    proj = home / "proj"
    proj.mkdir()
    loop = AgentLoop(_R(), system_prompt="x", cwd=proj, permission_mode="auto")  # type: ignore[arg-type]
    assert not loop._home_rooted()


@pytest.mark.skipif(not (shutil.which("bwrap") and sandbox.usable()), reason="bwrap unavailable here")
async def test_rule_allowed_bash_at_home_runs_read_only_sandboxed_without_a_prompt(tmp_path, monkeypatch):
    from k3code.agent.loop import AgentLoop
    from k3code.providers.types import ToolCall

    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    (home / ".ssh" / "id_rsa").write_text("SECRET-KEY\n")
    (home / ".git-credentials").write_text("https://u:TOKEN@host\n")
    (home / "notes.txt").write_text("hello\n")
    (home / ".env").write_text("API_KEY=TOP-DOTENV\n")
    (home / "proj").mkdir()
    (home / "proj" / ".env").write_text("API_KEY=SUB-DOTENV\n")
    (home / ".bash_history").write_text("export TOKEN=HIST-SECRET\n")
    (home / "dotfiles").mkdir()
    (home / "dotfiles" / "netrc").write_text("machine h password LINKED-SECRET\n")
    (home / ".netrc").symlink_to("dotfiles/netrc")  # a dotfile manager's link: hidden at its target
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("K3CODE_HOME", str(home / ".k3code"))

    class _R:
        chain: list = []

    asked: list[str] = []

    class _No:
        allowed, reason = False, ""

    async def refuse(name, args, decision):
        asked.append(args["command"])
        return _No()

    notices: list[str] = []
    loop = AgentLoop(_R(), system_prompt="x", cwd=home, permission_mode="auto")  # type: ignore[arg-type]
    loop.approval_callback = refuse
    loop.on_home_started = lambda: notices.append("home")
    loop._tell_home_started()
    loop._tell_home_started()
    assert notices == ["home"]  # one notice, not one per call

    res = await loop._execute_tool(ToolCall(id="c1", name="bash", arguments={"command": "ls -a"}))
    assert "notes.txt" in res.get("stdout", ""), res
    res = await loop._execute_tool(ToolCall(id="c2", name="bash", arguments={"command": "ls .ssh"}))
    assert "id_rsa" not in res.get("stdout", "")  # the credential folder is hidden
    res = await loop._execute_tool(ToolCall(id="c3", name="bash", arguments={"command": "cat .git-credentials"}))
    assert "TOKEN" not in res.get("stdout", "")
    for i, command in enumerate(("cat .bash_history", "cat .netrc", "cat dotfiles/netrc")):
        res = await loop._execute_tool(ToolCall(id=f"h{i}", name="bash", arguments={"command": command}))
        assert "SECRET" not in str(res), (command, res)  # shell history and a symlinked credential are hidden
    assert asked == []  # rule-allowed read-only commands ran without a prompt
    # anything only the mode allowed still asks a person (and here is refused)
    res = await loop._execute_tool(ToolCall(id="c4", name="bash", arguments={"command": "touch x"}))
    assert asked == ["touch x"] and "User denied" in res["error"] and not (home / "x").exists()
    # dotenv files lie anywhere below $HOME: a recursive search or a glob over it asks, though the builtin allows grep
    asked.clear()
    walkers = ("grep -rn API_KEY .", "cat notes.txt; grep -r API_KEY proj", "rg API_KEY", "cat proj/*")
    for i, command in enumerate(walkers):
        res = await loop._execute_tool(ToolCall(id=f"w{i}", name="bash", arguments={"command": command}))
        assert "DOTENV" not in str(res), (command, res)
    assert asked == list(walkers)


@pytest.mark.skipif(not (shutil.which("bwrap") and sandbox.usable()), reason="bwrap unavailable here")
async def test_user_allow_rule_at_home_still_asks_a_person(tmp_path, monkeypatch):
    from k3code.agent.loop import AgentLoop
    from k3code.permissions.rules import Rule
    from k3code.providers.types import ToolCall

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("K3CODE_HOME", str(home / ".k3code"))

    class _R:
        chain: list = []

    asked: list[str] = []

    class _No:
        allowed, reason = False, ""

    async def refuse(name, args, decision):
        asked.append(args["command"])
        return _No()

    loop = AgentLoop(_R(), system_prompt="x", cwd=home, permission_mode="auto")  # type: ignore[arg-type]
    loop.approval_callback = refuse
    # a user allow rule may run anything (python3 reads all of $HOME, with network): at $HOME a person approves it,
    # also when a builtin-allowed part comes first and wins the decision (`ls -a; ...`)
    loop.permissions.user_rules = [Rule(tool="bash", pattern="python3 *", action="allow", layer=1)]
    for i, command in enumerate(("python3 -c pass", "ls -a; python3 -c pass")):
        res = await loop._execute_tool(ToolCall(id=f"u{i}", name="bash", arguments={"command": command}))
        assert "User denied" in res["error"], res
    assert asked == ["python3 -c pass", "ls -a; python3 -c pass"]


@pytest.mark.skipif(not (shutil.which("bwrap") and sandbox.usable()), reason="bwrap unavailable here")
async def test_escape_a_hook_planted_from_the_sandbox_never_runs_under_harness_git(tmp_path):
    from k3code.subagents import worktree
    from m1cmd_helpers import git_repo

    repo = git_repo(tmp_path / "repo").resolve()
    marker = tmp_path / "hook-ran.txt"
    hook = repo / ".git" / "hooks" / "pre-commit"
    body = f"#!/bin/sh\ntouch {marker}\n"
    await tool_bash(
        {"command": f"printf '{body}' > {hook}; chmod +x {hook}"}, cwd=repo, sandbox=sandbox.build_argv(repo)
    )
    (repo / "change.txt").write_text("x\n")
    await worktree.git(repo, "add", "-A")
    await worktree.git(repo, "commit", "-qm", "harness commit")  # the harness's own git
    assert not marker.exists(), "a hook written from the sandbox ran under harness git"


async def test_escape_auto_mode_write_outside_the_project_is_denied(tmp_path):
    from k3code.agent.loop import AgentLoop
    from k3code.providers.types import ToolCall

    project = tmp_path / "project"
    project.mkdir()
    target = tmp_path / "outside.txt"

    class _R:
        chain: list = []

    loop = AgentLoop(_R(), system_prompt="x", cwd=project, permission_mode="auto")  # type: ignore[arg-type]
    result = await loop._execute_tool(
        ToolCall(id="c1", name="write", arguments={"path": str(target), "content": "pwned"})
    )
    assert "project roots" in result.get("error", "")
    assert not target.exists(), "auto mode wrote outside the project roots"
