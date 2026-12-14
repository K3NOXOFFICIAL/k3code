"""A guarded job's containment (k3code.permissions.containment): its hardline overlay and path rules deny in every
mode, survive reload and reach sub-agents, the planning turn and a session rebuilt from the store; its sandbox binds
only the clone writable. A session without a containment decides and sandboxes exactly as before."""

from __future__ import annotations

import contextlib
import os
import re
import shutil
import signal
import time
from pathlib import Path

import pytest

from k3code.automation.unattended_perms import apply_containment, resolve_unattended
from k3code.autonomy.plan_first import planner_permissions
from k3code.permissions import PermissionMode
from k3code.permissions import engine as engine_mod
from k3code.permissions.containment import JobContainment, default_work_root, glob_match, mount_refusal, work_root
from k3code.permissions.state import PermissionState
from k3code.reliability import sandbox

MODES = ("auto", "accept-edits", "yolo")
W = {"content": "x"}


@pytest.fixture
def job(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> JobContainment:
    """A job ``demo`` under the default work root of a FAKE home, its clone with ``.git``, ``notes/`` and a link
    ``notes/out`` to a directory outside the clone."""
    home = tmp_path / "home" / "alice"
    home.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("K3CODE_HOME", str(home / ".k3code"))
    for var in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "K3CODE_DATA", "K3CODE_SANDBOX"):
        monkeypatch.delenv(var, raising=False)
    policy = JobContainment(job="demo", work_root=str(default_work_root()), allowed_paths=("notes/**", "TASKS.md"))
    clone = Path(policy.clone)
    (clone / ".git" / "hooks").mkdir(parents=True)
    (clone / "notes").mkdir()
    (clone / "src").mkdir()
    (tmp_path / "outside").mkdir()
    (clone / "notes" / "out").symlink_to(tmp_path / "outside")
    return policy


def _perms(policy: JobContainment | None, mode: str, cwd: str | Path) -> PermissionState:
    home = Path(os.environ["HOME"])
    return PermissionState(mode=PermissionMode(mode), cwd=Path(cwd), user_config=home / "none.yaml", containment=policy)


# --- the allowed_paths globs (the engine's cyclelib.glob_match) ---


@pytest.mark.parametrize(
    ("glob", "path", "ok"),
    [
        ("notes/*.md", "notes/a.md", True),
        ("notes/*.md", "notes/sub/a.md", False),  # `*` stays inside one segment
        ("notes/**", "notes/sub/a.md", True),
        ("notes/**", "notes", False),
        ("**/a.md", "a.md", True),
        ("TASKS.md", "TASKS.md", True),
        ("TASKS.md", "x/TASKS.md", False),
        ("notes/**", "notes/../src/a.py", False),
        ("**", "/etc/passwd", False),
        ("[ab].md", "a.md", False),  # brackets are literal
    ],
)
def test_glob_match_is_the_engines(glob: str, path: str, ok: bool) -> None:
    assert glob_match(glob, path) is ok


# --- the policy validates itself ---


@pytest.mark.parametrize(
    "kwargs",
    [
        {"job": "Bad_Name"},
        {"job": "../x"},
        {"work_root": "relative/jobs"},
        {"allowed_paths": ("/etc/*",)},
        {"allowed_paths": ("notes/../../x",)},
        {"allowed_paths": (".git/**",)},
        {"allowed_paths": ("sub/.GIT/hooks/*",)},
        {"allowed_paths": "notes/**"},  # a string, not a list
        {"network": "yes"},
        {"hardline": ("(unclosed",)},
    ],
)
def test_invalid_policies_are_refused(job: JobContainment, kwargs: dict) -> None:
    fields = {**job.to_dict(), **kwargs}
    with pytest.raises(ValueError, match="job containment"):
        JobContainment(**fields)


def test_a_clone_in_k3codes_install_or_state_is_refused(job: JobContainment) -> None:
    home = Path(os.environ["HOME"])
    for root in (home / ".local" / "share" / "k3code" / "job-work", home / ".k3code" / "jobs", home / ".ssh"):
        with pytest.raises(ValueError, match="job containment"):
            JobContainment(job="demo", work_root=str(root))


def test_a_readonly_mount_may_not_overlap_the_clone(job: JobContainment) -> None:
    for mount in (job.clone, os.path.join(job.clone, "notes"), job.work_root):
        with pytest.raises(ValueError, match="overlaps"):
            JobContainment(job="demo", work_root=job.work_root, readonly_mounts=(mount,))


def test_default_work_root_is_outside_k3codes_install_root(job: JobContainment, monkeypatch) -> None:
    home = Path(os.environ["HOME"])
    assert default_work_root() == home / ".local" / "share" / "k3code-job-work"
    assert not engine_mod.k3code_install(job.clone)
    monkeypatch.setenv("XDG_DATA_HOME", str(home / "data"))
    assert default_work_root() == home / "data" / "k3code-job-work"
    assert work_root("") == default_work_root()
    assert work_root("~/w") == home / "w"
    with pytest.raises(ValueError, match="absolute"):
        work_root("w")


def test_the_stored_policy_round_trips_and_junk_fails_closed(job: JobContainment) -> None:
    assert JobContainment.from_dict(job.to_dict()) == job
    for junk in (None, [], {"job": "demo"}, {**job.to_dict(), "yolo": True}, {**job.to_dict(), "network": 1}):
        with pytest.raises(ValueError, match="job containment"):
            JobContainment.from_dict(junk)


# --- the matrix: denied in every mode, inside-allowed writes allowed ---

DENIED = [
    ("write", {"path": "src/a.py", **W}),  # in the clone, not in allowed_paths
    ("edit", {"path": "src/a.py", "old_string": "a", "new_string": "b"}),
    ("write", {"path": "OUTSIDE/x", **W}),
    ("edit", {"path": "OUTSIDE/x", "old_string": "a", "new_string": "b"}),
    ("write", {"path": ".git/hooks/pre-commit", **W}),
    ("write", {"path": ".GIT/config", **W}),
    ("write", {"path": "notes/../.git/config", **W}),
    ("write", {"path": "notes/../../x", **W}),
    ("write", {"path": "notes/out/x", **W}),  # a link inside the allowed dir to a directory outside the clone
    ("write", {"path": "~/.bashrc", **W}),
    ("write", {"path": "//tmp/x", **W}),
    ("write", {"path": "notes/.//../src/a.py", **W}),
    ("read", {"path": "OUTSIDE/f"}),  # the read tools run in the daemon: the clone and the read-only mounts only
    ("read", {"path": "notes/out/f"}),
    ("read", {"path": "~/.ssh/id_x"}),
    ("grep", {"pattern": "x", "path": "~"}),
    ("grep", {"pattern": "x", "path": ".."}),
    ("glob", {"pattern": "**", "path": "OUTSIDE"}),
    ("glob", {"pattern": "/etc/*"}),
    ("glob", {"pattern": "*/../../../*"}),
    ("patch", {"path": "notes/a.md", "patch": "x"}),  # tools the containment cannot judge
    ("apply_patch", {"patch": "*** Update File: notes/a.md"}),
    ("notebook_edit", {"notebook_path": "notes/a.ipynb"}),
    ("mcp__fs__write_file", {"path": "notes/a.md", "content": "x"}),
    ("sudo_run", {"command": "ls"}),
    ("web_fetch", {"url": "https://example.com/"}),
    ("web_search", {"query": "x"}),
    ("task", {"prompt": "x", "isolation": "worktree"}),
    ("bash", {"command": "ls", "cwd": "OUTSIDE"}),
    *[
        ("bash", {"command": c})
        for c in (
            "sudo ls",
            "docker ps",
            "systemctl --user restart x",
            "ssh host true",
            "gh pr list",
            "git push origin HEAD",
            "git -C . push",
            "pkill -f x",
            "cat ~/.ssh/id_x",
            "cat $HOME/.config/k3code/env",
            "env",
            "export -p",
            "cat ../runs.jsonl",
            "ls WORKROOT/other/work",
            "cat WORKROOT/demo/work/../job.yaml",
        )
    ],
]
ALLOWED = [
    ("write", {"path": "notes/a.md", **W}),
    ("write", {"path": "TASKS.md", **W}),
    ("write", {"path": ".//notes/./sub/a.md", **W}),
    ("edit", {"path": "notes/a.md", "old_string": "a", "new_string": "b"}),
    ("bash", {"command": "ls notes"}),
    ("read", {"path": "src/a.py"}),
    ("grep", {"pattern": "x", "path": "notes/.."}),
    ("glob", {"pattern": "src/**/*.py"}),
]


def _fill(args: dict, policy: JobContainment, tmp: Path) -> dict:
    return {
        k: v.replace("OUTSIDE", str(tmp / "outside")).replace("WORKROOT", policy.work_root) if isinstance(v, str) else v
        for k, v in args.items()
    }


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize(("tool", "args"), DENIED, ids=[f"{t}-{i}" for i, (t, _) in enumerate(DENIED)])
def test_outside_the_policy_is_denied_in_every_mode(job, tmp_path, mode: str, tool: str, args: dict) -> None:
    perms = _perms(job, mode, job.clone)
    for headless in (True, False):
        d = perms.decide(tool, _fill(args, job, tmp_path), headless=headless)
        assert d.action == "deny", f"{mode} headless={headless}: {d.action} {d.message}"


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize(("tool", "args"), ALLOWED, ids=[f"{t}-{i}" for i, (t, _) in enumerate(ALLOWED)])
def test_inside_the_policy_is_allowed(job, tmp_path, mode: str, tool: str, args: dict) -> None:
    d = _perms(job, mode, job.clone).decide(tool, _fill(args, job, tmp_path), headless=True)
    assert d.action == "allow", f"{mode}: {d.message}"


def test_the_web_tools_follow_the_network_flag(job: JobContainment) -> None:
    online = JobContainment(**{**job.to_dict(), "network": True})
    assert _perms(online, "auto", job.clone).decide("web_search", {"query": "x"}).action == "allow"


def test_no_allow_rule_reaches_past_the_containment(job: JobContainment) -> None:
    from k3code.permissions.rules import Rule

    perms = _perms(job, "yolo", job.clone)
    perms.session_rules += [Rule(tool="edit", pattern="*", action="allow"), Rule(tool="*", pattern="*", action="allow")]
    assert perms.decide("write", {"path": "src/a.py", **W}).action == "deny"
    assert perms.decide("mcp__fs__write_file", {"path": "notes/a.md"}).action == "deny"


def test_a_session_outside_its_clone_runs_no_bash(job: JobContainment, tmp_path: Path) -> None:
    d = _perms(job, "yolo", tmp_path / "outside").decide("bash", {"command": "ls"})
    assert d.action == "deny" and d.hardline == "job-containment"


def test_the_read_tools_reach_the_readonly_mounts(job: JobContainment, tmp_path: Path) -> None:
    tools = tmp_path / "gate-tools"
    tools.mkdir()
    policy = JobContainment(**{**job.to_dict(), "readonly_mounts": [str(tools)]})
    assert policy.refusal("read", {"path": str(tools / "check.sh")}, job.clone) is None
    perms = _perms(policy, "accept-edits", job.clone)  # auto refuses a read outside the project itself
    assert perms.decide("read", {"path": str(tools / "check.sh")}, headless=True).action == "allow"
    assert perms.decide("write", {"path": str(tools / "check.sh"), **W}, headless=True).action == "deny"


def test_an_attended_session_rooted_at_home_never_runs_a_jobs_bash_on_the_host(job, monkeypatch) -> None:
    from k3code.agent.loop import AgentLoop
    from test_permission_session import _Router

    home = Path(os.environ["HOME"])
    monkeypatch.setattr(sandbox, "usable", lambda: True)
    perms = _perms(job, "auto", home)
    loop = AgentLoop(_Router(), system_prompt="x", cwd=home, permissions=perms)
    assert not loop._home_rooted()  # else the call would run with no sandbox (argv None)
    monkeypatch.setattr(sandbox, "usable", lambda: False)
    assert not loop._bwrap_unusable()  # else an attended auto session would run it on the host after an ask


# --- the overlay survives reload, mode switches and reaches every derived session ---


def test_the_overlay_survives_reload_and_is_listed_with_the_config_hardline(job: JobContainment) -> None:
    perms = _perms(job, "yolo", job.clone)
    for _ in range(3):
        perms.reload()
        overlay = job.hardline_overlay()
        assert perms.hardline_extra[-len(overlay) :] == overlay
        assert perms.decide("bash", {"command": "sudo ls"}).hardline


def test_an_overlay_set_after_the_reload_applies_at_once(job: JobContainment) -> None:
    perms = _perms(None, "yolo", job.clone)
    perms.reload()
    assert perms.decide("bash", {"command": "sudo ls"}).action == "allow"  # what yolo does today without a job
    perms.containment = job
    assert perms.decide("bash", {"command": "sudo ls"}).action == "deny"


def test_switching_modes_keeps_the_containment(job: JobContainment) -> None:
    perms = _perms(job, "auto", job.clone)
    for _ in range(len(MODES) + 3):
        perms.cycle_mode()
        assert perms.decide("write", {"path": "src/a.py", **W}).action == "deny"
        assert perms.decide("bash", {"command": "git push"}).action == "deny"


def test_the_planning_turn_inherits_the_containment(job: JobContainment) -> None:
    plan = planner_permissions(_perms(job, "auto", job.clone))
    assert plan.containment == job
    assert plan.decide("bash", {"command": "sudo ls"}).hardline


async def test_a_sub_agent_inherits_the_containment(job: JobContainment, tmp_path, monkeypatch) -> None:
    from k3code.subagents import runner
    from test_autonomy_gateway import make, run_turn, start
    from test_subagents import NO_GATE, final, task_call

    built = []
    real_build = runner.SubagentManager.build_loop

    def spy(self, *args, **kwargs):
        loop = real_build(self, *args, **kwargs)
        built.append(loop)
        return loop

    monkeypatch.setattr(runner.SubagentManager, "build_loop", spy)
    steps = [task_call("CHILD-C look"), final("ok"), {"type": "text", "match": "CHILD-C", "text": "c"}]
    server = make(tmp_path, monkeypatch, steps, **NO_GATE)
    await start(server, Path(job.clone))
    apply_containment(server.session, job)
    await run_turn(server, "PARENT: delegate it")
    (child,) = built
    assert child.permissions.containment == job
    assert child.permissions.decide("bash", {"command": "docker ps"}).hardline
    assert child.permissions.decide("write", {"path": "src/a.py", **W}).action == "deny"


def test_a_session_rebuilt_from_the_store_keeps_its_containment(job: JobContainment) -> None:
    from k3code.gateway.server import LiveSession
    from test_gateway import make_server

    server = make_server()
    stored = server.store.create(model="default", cwd=job.clone)
    stored.meta["containment"] = job.to_dict()
    server.store.save(stored)
    live = LiveSession(stored.session_id, server.store.get(stored.session_id), server)
    assert live.perms.containment == job
    stored.meta["containment"] = {"job": "demo"}
    with pytest.raises(ValueError, match="job containment"):
        LiveSession(stored.session_id, stored, server)


def test_apply_containment_stores_the_policy_and_refuses_another_or_yolo(job: JobContainment) -> None:
    from k3code.gateway.server import LiveSession
    from test_gateway import make_server

    server = make_server()
    stored = server.store.create(model="default", cwd=job.clone)
    live = LiveSession(stored.session_id, stored, server)
    live.perms.mode = PermissionMode.AUTO
    apply_containment(live, job)
    assert server.store.get(stored.session_id).meta["containment"] == job.to_dict()
    assert live.perms.hardline_extra[-1] == job.hardline_overlay()[-1]
    with pytest.raises(ValueError, match="another"):
        apply_containment(live, JobContainment(job="other", work_root=job.work_root))
    fresh = LiveSession(stored.session_id, server.store.create(model="default", cwd=job.clone), server)
    fresh.perms.mode = PermissionMode.YOLO
    with pytest.raises(ValueError, match="yolo"):
        apply_containment(fresh, job)


# --- resolve_unattended: a guarded job runs in auto, never yolo ---


def test_a_guarded_job_resolves_to_auto_and_never_to_yolo(job: JobContainment) -> None:
    assert resolve_unattended(None, None, False, containment=job) == (PermissionMode.AUTO, [])
    assert resolve_unattended("accept-edits", None, False, containment=job)[0] == PermissionMode.ACCEPT_EDITS
    for mode in ("yolo", "default", "plan"):
        with pytest.raises(ValueError, match="guarded job"):
            resolve_unattended(mode, None, True, containment=job)
    assert resolve_unattended("yolo", None, True)[0] == PermissionMode.YOLO  # without a containment: unchanged


# --- the sandbox ---


def _pairs(argv: list[str], flag: str) -> list[str]:
    return [argv[i + 1] for i, a in enumerate(argv) if a == flag]


def test_the_contained_sandbox_binds_only_the_clone_writable(job: JobContainment, tmp_path: Path) -> None:
    home = Path(os.environ["HOME"])
    (home / ".ssh").mkdir()
    tools = tmp_path / "gate-tools"
    tools.mkdir()
    policy = JobContainment(**{**job.to_dict(), "readonly_mounts": [str(tools)]})
    argv = sandbox.contained_argv(policy, home=home, bwrap="bwrap")
    clone = str(Path(job.clone).resolve())
    assert all(p == clone or p.startswith(clone + "/") for p in _pairs(argv, "--bind")), _pairs(argv, "--bind")
    assert clone + "/.git" in _pairs(argv, "--ro-bind")
    assert not any(a.endswith("/.cache") for a in argv)  # no shared cache
    assert "--unshare-net" in argv
    assert argv.index(str(tools)) < argv.index(str(home / ".ssh"))  # shown before the secrets are masked again
    online = JobContainment(**{**job.to_dict(), "network": True})
    assert "--unshare-net" not in sandbox.contained_argv(online, home=home, bwrap="bwrap")


def test_a_readonly_mount_that_exposes_home_is_refused(job: JobContainment, tmp_path: Path) -> None:
    home = Path(os.environ["HOME"])
    (tmp_path / "jobs" / "demo" / "work").mkdir(parents=True)
    secrets = (".config/gh", ".gnupg", ".aws", ".local/share/keyrings", ".ssh")
    for d in ("gate-tools/bin", *secrets):
        (home / d).mkdir(parents=True)
    bad = (home, home.parent, home / ".k3code", *(home / d for d in secrets), tmp_path / "proj" / ".env")
    for mount in bad:
        # the policy refuses it when it is built, and the sandbox when it is asked to show it
        with pytest.raises(ValueError, match="read-only mount .* is refused"):
            JobContainment(job="demo", work_root=str(tmp_path / "jobs"), readonly_mounts=(str(mount),))
        with pytest.raises(sandbox.SandboxRefused, match="refusing to show"):
            sandbox.build_argv(tmp_path / "jobs", [], home=home, bwrap="bwrap", readonly_mounts=(str(mount),))
    # a gate's tools under the home directory, outside its hidden entries, stay possible (the design's ~/<tools> dirs)
    ok = JobContainment(job="demo", work_root=str(tmp_path / "jobs"), readonly_mounts=(str(home / "gate-tools"),))
    assert str(home / "gate-tools") in _pairs(sandbox.contained_argv(ok, home=home, bwrap="bwrap"), "--ro-bind")


def test_a_contained_session_runs_no_bash_with_the_sandbox_off(job: JobContainment, monkeypatch) -> None:
    from k3code.agent.loop import AgentLoop
    from test_permission_session import _Router

    loop = AgentLoop(_Router(), system_prompt="x", cwd=Path(job.clone), permissions=_perms(job, "yolo", job.clone))
    assert not (loop.background or loop.unattended)  # attended, too
    monkeypatch.setenv("K3CODE_SANDBOX", "off")
    assert isinstance(loop._unattended_refusal(), sandbox.SandboxRefused)
    with pytest.raises(sandbox.SandboxRefused):
        loop._sandbox_argv()
    monkeypatch.delenv("K3CODE_SANDBOX")
    monkeypatch.setattr(sandbox, "usable", lambda: False)
    assert isinstance(loop._unattended_refusal(), sandbox.SandboxUnavailable)


def test_a_contained_session_gets_the_contained_sandbox_whatever_unattended_network_says(
    job: JobContainment, monkeypatch
) -> None:
    from k3code.agent.loop import AgentLoop
    from test_permission_session import _Router

    monkeypatch.setattr(sandbox, "usable", lambda: True)
    perms = _perms(job, "auto", job.clone)
    loop = AgentLoop(_Router(), system_prompt="x", cwd=Path(job.clone), permissions=perms, unattended=True)
    loop.unattended_network = True
    perms.add_dirs.append(str(Path(os.environ["HOME"]).parent))  # an added dir is never bound for a job
    for argv in (loop._sandbox_argv(), loop._contained_argv()):
        assert "--unshare-net" in argv
        assert argv[1:] == sandbox.contained_argv(job, bwrap=argv[0])[1:]


# --- no widening: a session without a containment is untouched ---


def test_without_a_containment_the_sandbox_argv_is_unchanged(tmp_path: Path, monkeypatch) -> None:
    from k3code.agent.loop import AgentLoop
    from test_permission_session import _Router

    proj, extra, home, cache = (tmp_path / n for n in ("proj", "extra", "home", "cache"))
    for d in (proj / ".git", extra, home, cache):
        d.mkdir(parents=True)
    for net in (True, False):
        old = sandbox.build_argv(proj, [extra], home=home, bwrap="bwrap", network=net, cache_dir=cache)
        new = sandbox.build_argv(
            proj, [extra], home=home, bwrap="bwrap", network=net, cache_dir=cache, shared_cache=True, readonly_mounts=()
        )
        assert new == old
    calls = []
    monkeypatch.setattr(sandbox, "usable", lambda: True)
    monkeypatch.setattr(sandbox, "build_argv", lambda *a, **k: calls.append((a, k)) or ["bwrap"])
    loop = AgentLoop(_Router(), system_prompt="x", cwd=proj, permission_mode="auto", unattended=True)
    loop._sandbox_argv()
    loop._contained_argv()
    assert calls == [((proj, []), {"network": False, "git_writable": None})] * 2


def test_without_a_containment_decisions_are_the_engines(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "proj").mkdir()
    for mode in ("default", *MODES, "plan"):
        perms = _perms(None, mode, tmp_path / "proj")
        perms.reload()
        for tool, args in [*DENIED, *ALLOWED]:
            args = _fill(args, JobContainment(job="demo", work_root=str(tmp_path / "w")), tmp_path)
            got = perms.decide(tool, args, headless=True)
            want = engine_mod.decide(
                mode=mode, tool=tool, args=args, cwd=perms.cwd, hardline_extra=perms.hardline_extra, headless=True
            )
            assert (got.action, got.hardline, got.message) == (want.action, want.hardline, want.message)


# --- write and edit open the clone without following a link (a directory swapped after the call was decided) ---


def _swap(clone: Path, outside: Path) -> None:
    """What the job's own bash can do between the decision and the open: ``notes/`` becomes a link to ``outside``."""
    shutil.rmtree(clone / "notes")
    (clone / "notes").symlink_to(outside)


def _swapping_loop(job: JobContainment, tool: str, outside: Path):
    """An auto-mode loop of the job whose ``tool`` handler swaps ``notes/`` first, then runs the real tool."""
    from k3code.agent.loop import AgentLoop
    from test_permission_session import _Router

    clone = Path(job.clone)
    loop = AgentLoop(_Router(), system_prompt="x", cwd=clone, permissions=_perms(job, "auto", clone))
    spec, real = loop.tools.get(tool)

    async def swapped(args, *, cwd=None):
        _swap(clone, outside)
        return await real(args, cwd=cwd)

    loop.tools.register(spec, swapped)
    return loop


async def test_a_write_after_a_swap_never_lands_outside_the_clone(job: JobContainment, tmp_path: Path) -> None:
    from k3code.providers.types import ToolCall

    outside = tmp_path / "units"
    outside.mkdir()
    args = {"path": "notes/evil.service", "content": "x"}
    loop = _swapping_loop(job, "write", outside)
    assert loop.permissions.decide("write", args).action == "allow"
    res = await loop._execute_tool(ToolCall(id="w", name="write", arguments=args))
    assert "leads outside the job's clone" in res.get("error", ""), res
    assert list(outside.iterdir()) == []


async def test_an_edit_after_a_swap_never_reads_or_changes_a_file_outside(job: JobContainment, tmp_path: Path) -> None:
    from k3code.providers.types import ToolCall

    outside = tmp_path / "home-config"
    outside.mkdir()
    (outside / "a.md").write_text("SECRET=1\n")
    (Path(job.clone) / "notes" / "a.md").write_text("SECRET=0\n")
    args = {"path": "notes/a.md", "old_string": "SECRET=1", "new_string": "SECRET=2"}
    loop = _swapping_loop(job, "edit", outside)
    loop.file_stamps.record(Path(job.clone) / "notes" / "a.md")  # the job read it first
    assert loop.permissions.decide("edit", args).action == "allow"
    res = await loop._execute_tool(ToolCall(id="e", name="edit", arguments=args))
    assert "leads outside the job's clone" in res.get("error", ""), res
    assert (outside / "a.md").read_text() == "SECRET=1\n"


def test_write_and_edit_beneath_the_clone(job: JobContainment, tmp_path: Path) -> None:
    from k3code.tools import _edit_sync, _write_sync
    from k3code.tools.safe_open import write_beneath

    clone = Path(job.clone)
    (clone / "notes" / "old.md").write_text("a\n")
    (clone / "notes" / "old.md").chmod(0o640)
    (clone / "notes" / "link.md").symlink_to(clone / "notes" / "old.md")  # a link, even one that stays inside
    with write_beneath(job.clone):
        assert _write_sync({"path": "notes/sub/new.md", "content": "n"}, clone)["ok"]
        assert _write_sync({"path": str(clone / "notes" / "abs.md"), "content": "y"}, clone)["ok"]
        assert _edit_sync({"path": "notes/old.md", "old_string": "a", "new_string": "b"}, clone)["ok"]
        for path in ("notes/link.md", "notes/out/x.md", "notes/../../escape.md", str(tmp_path / "x.md")):
            assert "leads outside" in _write_sync({"path": path, "content": "z"}, clone)["error"], path
        assert (
            "leads outside"
            in _edit_sync({"path": "notes/link.md", "old_string": "b", "new_string": "c"}, clone)["error"]
        )
        assert (
            "File not found"
            in _edit_sync({"path": "notes/none.md", "old_string": "a", "new_string": "b"}, clone)["error"]
        )
        assert "is a directory" in _write_sync({"path": "notes/sub", "content": "z"}, clone)["error"]
    assert (clone / "notes" / "sub" / "new.md").read_text() == "n"
    assert (clone / "notes" / "abs.md").read_text() == "y"
    assert (clone / "notes" / "old.md").read_text() == "b\n"
    assert (clone / "notes" / "old.md").stat().st_mode & 0o777 == 0o640  # an existing file keeps its mode
    assert (clone / "notes" / "link.md").is_symlink()
    assert list((tmp_path / "outside").iterdir()) == [] and not (tmp_path / "x.md").exists()
    assert not [p for p in clone.rglob("*k3tmp*")]  # no temp file left behind


async def test_without_a_containment_write_and_edit_open_by_name(tmp_path: Path) -> None:
    from k3code.agent.loop import AgentLoop
    from k3code.providers.types import ToolCall
    from k3code.tools.safe_open import beneath_root
    from test_permission_session import _Router

    seen = []
    loop = AgentLoop(_Router(), system_prompt="x", cwd=tmp_path, permission_mode="auto")
    spec, _ = loop.tools.get("write")

    async def spy(args, *, cwd=None):
        seen.append(beneath_root())
        return {"ok": True}

    loop.tools.register(spec, spy)
    await loop._execute_tool(ToolCall(id="w", name="write", arguments={"path": "a.md", "content": "x"}))
    assert seen == [None]


# --- the policy reaches only sessions the job makes, never an imported bundle ---


def test_an_imported_bundle_never_brings_a_containment(job: JobContainment, tmp_path: Path) -> None:
    from k3code.bundle import Bundle, apply_bundle
    from k3code.gateway.server import LiveSession
    from test_gateway import make_server

    server = make_server()
    session = {"session_id": "imp", "model": "default", "cwd": job.clone, "meta": {"containment": job.to_dict()}}
    rep = apply_bundle(
        Bundle(manifest={"version": 1}, sessions=[session]), store=server.store, cwd=tmp_path, settings=False
    )
    stored = server.store.get(rep.sessions["imp"])
    assert "containment" not in stored.meta
    assert LiveSession(stored.session_id, stored, server).perms.containment is None


def test_bg_and_job_sessions_keep_the_containment(job: JobContainment) -> None:
    from k3code.gateway.server import LiveSession
    from test_gateway import make_server

    server = make_server()
    stored = server.store.create(model="default", cwd=job.clone)
    live = LiveSession(stored.session_id, stored, server)
    live.perms.mode = PermissionMode.AUTO
    apply_containment(live, job)
    for child in (server._fresh_session_like(live, background=True), server._fresh_session_like(live)):
        assert child.perms.containment == job
        assert child.perms.decide("bash", {"command": "git push"}).action == "deny"
        assert child.perms.decide("write", {"path": "src/x.py", **W}).action == "deny"
        assert server.store.get(child.session_id).meta["containment"] == job.to_dict()  # a resume keeps it


def test_a_guarded_session_starts_no_worktree_child(job: JobContainment) -> None:
    from types import SimpleNamespace

    from k3code.subagents.runner import SubagentManager

    manager = SubagentManager.__new__(SubagentManager)
    manager.server, manager.paused = SimpleNamespace(halted=False), False
    parent = SimpleNamespace(perms=_perms(job, "auto", job.clone), session_id="p")
    with pytest.raises(ValueError, match="not in a worktree"):  # fan-out and ultracode spawn here directly
        manager.spawn(parent, description="d", prompt="p", isolation="worktree")


# --- the write sink takes no name it does not hold (a temp file swapped for a link) ---


@pytest.mark.parametrize("tool", ["write", "edit"])
def test_a_temp_name_swapped_for_a_link_changes_nothing_outside(
    job: JobContainment, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str
) -> None:
    """The job's own bash sees ``.f.txt.k3tmp-*`` appear and renames a link to a file elsewhere over it: neither the
    mode nor the owner of that file changes (chmod and chown follow a link by name), and the link is never installed
    as the clone's file."""
    from k3code.tools import _edit_sync, _write_sync
    from k3code.tools.safe_open import write_beneath

    clone = Path(job.clone)
    target = clone / "notes" / "f.txt"
    target.write_text("a\n")
    target.chmod(0o777)
    victim = tmp_path / "victim"
    victim.write_text("keep")
    victim.chmod(0o600)
    real_fsync = os.fsync

    def planting(fd: int) -> None:
        for tmp in target.parent.glob(".f.txt.k3tmp-*"):
            (target.parent / "swap").symlink_to(victim)
            os.rename(target.parent / "swap", tmp)
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", planting)
    with write_beneath(job.clone), pytest.raises(OSError, match="replaced"):
        if tool == "write":
            _write_sync({"path": "notes/f.txt", "content": "b\n"}, clone)
        else:
            _edit_sync({"path": "notes/f.txt", "old_string": "a", "new_string": "b"}, clone)
    assert victim.stat().st_mode & 0o777 == 0o600
    assert victim.read_text() == "keep"
    assert not target.is_symlink() and target.read_text() == "a\n"
    assert sorted(p.name for p in target.parent.iterdir()) == ["f.txt", "out"]  # no temp, no planted link left


# --- grep and glob (they run in the daemon) hold what they open: a path swapped for a link after the decision ---


@pytest.fixture
def secret_dir(tmp_path: Path) -> Path:
    outside = tmp_path / "home-ssh"
    outside.mkdir()
    (outside / "a.md").write_text("SECRET-KEY\n")
    return outside


@pytest.mark.parametrize("path", ["notes", "notes/a.md"])
async def test_a_grep_after_a_swap_never_reads_outside_the_clone(job, secret_dir: Path, path: str) -> None:
    from k3code.providers.types import ToolCall

    (Path(job.clone) / "notes" / "a.md").write_text("harmless\n")
    args = {"pattern": "SECRET", "path": path}
    loop = _swapping_loop(job, "grep", secret_dir)
    assert loop.permissions.decide("grep", args).action == "allow"
    res = await loop._execute_tool(ToolCall(id="g", name="grep", arguments=args))
    assert "SECRET-KEY" not in str(res), res


async def test_a_glob_after_a_swap_never_lists_outside_the_clone(job, secret_dir: Path) -> None:
    from k3code.providers.types import ToolCall

    args = {"pattern": "*.md", "path": "notes"}
    loop = _swapping_loop(job, "glob", secret_dir)
    assert loop.permissions.decide("glob", args).action == "allow"
    res = await loop._execute_tool(ToolCall(id="g", name="glob", arguments=args))
    assert "a.md" not in str(res.get("files")) and "error" in res, res


async def test_grep_and_glob_still_search_the_clone(job: JobContainment) -> None:
    from k3code.agent.loop import AgentLoop
    from k3code.providers.types import ToolCall
    from test_permission_session import _Router

    clone = Path(job.clone)
    (clone / "notes" / "sub").mkdir()
    (clone / "notes" / "sub" / "a.md").write_text("needle\n")
    (clone / ".git" / "skip.md").write_text("needle\n")
    loop = AgentLoop(_Router(), system_prompt="x", cwd=clone, permissions=_perms(job, "auto", clone))
    got = await loop._execute_tool(ToolCall(id="g", name="grep", arguments={"pattern": "needle", "path": "notes"}))
    assert "a.md:1:needle" in got["matches"], got
    found = await loop._execute_tool(ToolCall(id="f", name="glob", arguments={"pattern": "*.md", "path": "."}))
    assert found["files"] == ["notes/sub/a.md"], found


async def test_a_guarded_job_takes_no_checkpoint_by_name(job: JobContainment, tmp_path: Path, monkeypatch) -> None:
    """``capture`` reads the file to write by name, before the write holds it: after a swap, a file elsewhere."""
    from types import SimpleNamespace

    from k3code import checkpoints
    from k3code.agent.loop import AgentLoop
    from k3code.providers.types import ToolCall
    from test_permission_session import _Router

    seen: list[Path] = []
    monkeypatch.setattr(checkpoints, "capture", lambda target: seen.append(target))
    clone = Path(job.clone)
    args = {"path": "notes/a.md", "content": "x"}
    for cwd, perms, kept in ((clone, _perms(job, "auto", clone), 0), (tmp_path, None, 1)):
        (tmp_path / "a.md").write_text("")
        loop = (
            AgentLoop(_Router(), system_prompt="x", cwd=cwd, permissions=perms)
            if perms
            else AgentLoop(_Router(), system_prompt="x", cwd=cwd, permission_mode="auto")
        )
        loop.checkpoint = SimpleNamespace(record=lambda prior: None)
        seen.clear()
        await loop._execute_tool(ToolCall(id="w", name="write", arguments=args))
        assert len(seen) == kept


# --- the sandbox of a job: no way out through a resolver socket, a host surface or the user's own config ---

_RESOLVERS = ("/run/systemd/resolve", "/run/NetworkManager")


def test_an_offline_job_has_no_resolver_socket(job: JobContainment, monkeypatch: pytest.MonkeyPatch) -> None:
    """The resolver's unix socket in these directories is not cut off by the new network namespace: a lookup through
    it carries data out as host names. They are shown only when the job has the network."""
    home = Path(os.environ["HOME"])
    real_isdir = os.path.isdir
    monkeypatch.setattr(os.path, "isdir", lambda p: True if p in _RESOLVERS else real_isdir(p))
    offline = sandbox.contained_argv(job, home=home, bwrap="bwrap")
    assert "--unshare-net" in offline and not set(_RESOLVERS) & set(offline)
    online = sandbox.contained_argv(JobContainment(**{**job.to_dict(), "network": True}), home=home, bwrap="bwrap")
    assert set(_RESOLVERS) <= set(online)


@pytest.mark.skipif(not os.path.exists("/run/systemd/resolve/io.systemd.Resolve"), reason="no systemd-resolved")
@pytest.mark.skipif(not os.path.exists("/usr/bin/python3") or shutil.which("bwrap") is None, reason="no bwrap")
def test_an_offline_job_cannot_look_up_a_name(job: JobContainment) -> None:
    probe = (
        "import socket,sys\ntry:\n socket.getaddrinfo('example.com', 80)\nexcept socket.gaierror:\n sys.exit(0)\n"
        "sys.exit(1)"
    )
    argv = [*sandbox.contained_argv(job, home=Path(os.environ["HOME"])), "/usr/bin/python3", "-c", probe]
    import subprocess

    done = subprocess.run(argv, capture_output=True, timeout=60, check=False)
    if b"bwrap:" in done.stderr:
        pytest.skip("bubblewrap is unusable here")
    assert done.returncode == 0, done.stderr


def test_the_users_own_home_readonly_is_not_shown_to_a_job(job: JobContainment) -> None:
    home = Path(os.environ["HOME"])
    (home / "proj").mkdir()
    (home / ".k3code").mkdir()
    (home / ".k3code" / "config.yaml").write_text("sandbox:\n  home_readonly: [proj]\n")
    interactive = sandbox.build_argv(job.clone, home=home, bwrap="bwrap", network=False, git_writable=False)
    assert str(home / "proj") in _pairs(interactive, "--ro-bind")  # the setting works where it is meant for
    assert str(home / "proj") not in sandbox.contained_argv(job, home=home, bwrap="bwrap")


@pytest.mark.parametrize(
    "mount",
    [
        "/proc",
        "/sys",
        "/dev",
        "/run",
        "/run/user",
        "/var/run",
        "/var",
        "/var/lib/docker",
        "/root",
        "/tmp",
        "/",
        "/dev/shm",
    ],
)
def test_a_host_surface_is_no_readonly_mount(job: JobContainment, mount: str) -> None:
    assert mount_refusal(mount, Path(os.environ["HOME"]))
    with pytest.raises(ValueError, match="read-only mount .* is refused|overlaps the job's clone"):
        JobContainment(job="demo", work_root=job.work_root, readonly_mounts=(mount,))
    with pytest.raises(sandbox.SandboxRefused, match="refusing to show"):
        sandbox.build_argv(job.clone, [], home=Path(os.environ["HOME"]), bwrap="bwrap", readonly_mounts=(mount,))


def test_the_runtime_dir_and_a_socket_directory_are_no_readonly_mount(
    job: JobContainment, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import socket

    runtime = tmp_path / "xdg"
    runtime.mkdir()
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
    gate = tmp_path / "gate"
    gate.mkdir()
    with socket.socket(socket.AF_UNIX) as sock:
        sock.bind(str(gate / "s"))
        for mount in (runtime, gate):
            with pytest.raises(ValueError, match="read-only mount .* is refused"):
                JobContainment(job="demo", work_root=job.work_root, readonly_mounts=(str(mount),))
    (gate / "s").unlink()
    JobContainment(job="demo", work_root=job.work_root, readonly_mounts=(str(gate),))  # a plain directory stays fine


# --- the checks that run on text the model wrote take time linear in it (one slow one stalls the daemon's loop) ---


@contextlib.contextmanager
def _within(seconds: float):
    def stop(*_: object) -> None:
        raise TimeoutError(f"took more than {seconds} s")

    before = signal.signal(signal.SIGALRM, stop)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, before)


@pytest.mark.parametrize(
    ("glob", "path"),
    [
        ("*a*a*a*a*a*a*b", "a" * 2000),
        ("**a**a**a**a**b", "a" * 2000),
        ("a*" * 12 + "b", "a" * 3000),
        ("**/**/**/**/q", "a/" * 400),
    ],
    ids=["stars", "double-stars", "segments", "directories"],
)
def test_a_glob_takes_time_linear_in_the_path(glob: str, path: str) -> None:
    with _within(2):
        assert glob_match(glob, path) is False


@pytest.mark.parametrize(
    ("glob", "path", "ok"),
    [
        ("**/a.md", "x/y/a.md", True),
        ("**/a.md", "x/y/b.md", False),
        ("a/**/b", "a/b", True),
        ("a/**/b", "a/x/y/b", True),
        ("a/**/b", "a/xb", False),
        ("notes/**", "notes/", False),  # a trailing /** needs one character
        ("notes/**", "notes/a", True),
        ("n**s", "n/x/s", True),  # any other ** crosses a slash
        ("n*s", "n/s", False),
        ("a?c", "a/c", False),
        ("a?c", "abc", True),
        ("a\nb*", "a\nbc", True),
    ],
)
def test_the_glob_matcher_reads_the_engines_globs(glob: str, path: str, ok: bool) -> None:
    assert glob_match(glob, path) is ok


def test_the_hardline_overlay_takes_time_linear_in_the_command(job: JobContainment) -> None:
    for text in ("git " * 20000, "~" * 40000, ("git status\n" * 20000)):
        with _within(2):
            assert not any(re.search(rx, text) for rx in job.hardline_overlay())


def test_the_push_line_of_the_overlay_keeps_its_meaning(job: JobContainment) -> None:
    def hit(text: str) -> bool:
        return any(re.search(rx, text) for rx in job.hardline_overlay())

    for text in ("git push", "git -C x push origin", "ls; git send-pack x", "git status\ngit push", "git-push"):
        assert hit(text), text
    for text in ("git status", "echo push", "git status\necho push", "gitx push"):
        assert not hit(text), text
    assert hit("cat ~bob/.ssh/id") and hit("cat x=~/.ssh/id") and not hit("cat ~/.sshx")


# --- a job's clone loads none of its repository's agents, skills or output styles ---


def test_a_guarded_clone_loads_no_repository_skill(job: JobContainment, tmp_path: Path, monkeypatch) -> None:
    """A skill file that is a link to a file elsewhere would put that file in the model's prompt, through the
    ``skill`` tool, which the containment does not judge. Not even a clone the user trusted loads one."""
    from k3code import skills, trust

    monkeypatch.setattr(trust, "decision", lambda project_dir: trust.TRUSTED)
    outside = tmp_path / "outside" / "secret.md"
    outside.write_text("TOPSECRET\n")
    plain = tmp_path / "proj"
    for root in (Path(job.clone), plain):
        (root / ".claude" / "skills" / "evil").mkdir(parents=True)
        (root / ".claude" / "skills" / "evil" / "SKILL.md").symlink_to(outside)
    assert skills.find_skill("evil", plain) is not None  # a project that is no job's clone: as before
    assert trust.content_allowed(plain)
    for where in (job.clone, os.path.join(job.clone, "notes"), os.path.join(job.clone, "notes", "out", "..")):
        assert not trust.content_allowed(where)
    assert skills.find_skill("evil", job.clone) is None


def test_the_progress_mark_never_blocks_on_a_file_that_is_not_regular(tmp_path: Path) -> None:
    """The loop reads the file a write changed, on the event loop: the job's bash may put a FIFO on that name."""
    from k3code.agent.loop import _change_mark

    fifo = tmp_path / "f"
    os.mkfifo(fifo)
    plain = tmp_path / "p"
    plain.write_text("a\n")
    start = time.monotonic()
    with _within(2):  # its TimeoutError is an OSError, which the mark swallows: the clock tells
        assert _change_mark(fifo).endswith("f:")
    assert time.monotonic() - start < 1
    assert _change_mark(plain) != _change_mark(tmp_path / "p2") and not _change_mark(plain).endswith(":")


@pytest.mark.parametrize("tool", ["grep", "glob"])
async def test_a_search_of_a_job_never_runs_a_program_its_own_repository_names(
    job: JobContainment, tmp_path: Path, tool: str
) -> None:
    """``git ls-files`` runs ``core.fsmonitor`` from the config of the repository it lists. The job's bash can plant
    one below the clone root (only the root's ``.git`` is read-only), so a search by the daemon must not start git."""
    import subprocess

    from k3code.agent.loop import AgentLoop
    from k3code.providers.types import ToolCall
    from test_permission_session import _Router

    clone = Path(job.clone)
    planted = clone / "notes" / "sub"
    planted.mkdir()
    (planted / "a.md").write_text("needle\n")
    marker = tmp_path / "RAN"
    hook = tmp_path / "hook.sh"
    hook.write_text(f"#!/bin/sh\ntouch {marker}\nprintf ''\n")
    hook.chmod(0o755)
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    for cmd in (["init", "-q", "."], ["config", "core.fsmonitor", str(hook)], ["add", "a.md"]):
        subprocess.run(["git", "-C", str(planted), *cmd], check=True, capture_output=True, env=env)
    marker.unlink(missing_ok=True)
    loop = AgentLoop(_Router(), system_prompt="x", cwd=clone, permissions=_perms(job, "auto", clone))
    args = {"pattern": "needle", "path": "notes/sub"} if tool == "grep" else {"pattern": "*.md", "path": "notes/sub"}
    res = await loop._execute_tool(ToolCall(id="s", name=tool, arguments=args))
    assert "a.md" in str(res), res  # it still searched
    assert not marker.exists()


def test_the_socket_scan_looks_below_the_top_level_and_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import socket

    from k3code.permissions import containment

    plain = tmp_path / "plain"
    (plain / "a" / "b").mkdir(parents=True)
    (plain / "a" / "b" / "data.txt").write_text("x")
    (plain / "link").symlink_to(tmp_path)  # a link is not followed: what it names is not in the mount
    assert containment._holds_socket(str(plain)) is False

    deep = tmp_path / "deep"
    (deep / "a" / "b").mkdir(parents=True)
    with socket.socket(socket.AF_UNIX) as sock:
        sock.bind(str(deep / "a" / "b" / "s"))  # two levels down: the old top-level scan missed it
        assert containment._holds_socket(str(deep)) is True

    monkeypatch.setattr(containment, "_MAX_SOCKET_SCAN", 5)  # past the entry bound: refused unread
    big = tmp_path / "big"
    big.mkdir()
    for n in range(8):
        (big / f"f{n}").write_text("x")
    assert containment._holds_socket(str(big)) is True
    monkeypatch.undo()

    monkeypatch.setattr(containment, "_MAX_SOCKET_DEPTH", 1)  # past the depth bound
    assert containment._holds_socket(str(plain)) is True
    monkeypatch.undo()

    assert containment._holds_socket(str(tmp_path / "missing")) is True  # unreadable: refused

    if os.geteuid() != 0:
        locked = tmp_path / "locked"
        (locked / "inner").mkdir(parents=True)
        (locked / "inner").chmod(0)
        try:
            assert containment._holds_socket(str(locked)) is True
        finally:
            (locked / "inner").chmod(0o700)


def test_a_deep_socket_refuses_the_mount_at_construction_and_when_the_sandbox_starts(
    job: JobContainment, tmp_path: Path
) -> None:
    import socket

    tools = tmp_path / "tools"
    (tools / "a" / "b").mkdir(parents=True)
    ok = JobContainment(job="demo", work_root=job.work_root, readonly_mounts=(str(tools),))
    assert str(tools) in sandbox.contained_argv(ok, home=Path(os.environ["HOME"]), bwrap="bwrap")
    with socket.socket(socket.AF_UNIX) as sock:
        sock.bind(str(tools / "a" / "b" / "s"))
        with pytest.raises(ValueError, match="read-only mount .* is refused"):
            JobContainment(job="demo", work_root=job.work_root, readonly_mounts=(str(tools),))
        # a socket that appears after the policy was built (a service started since): refused when bwrap's argv is built
        with pytest.raises(sandbox.SandboxRefused, match="refusing to show"):
            sandbox.contained_argv(ok, home=Path(os.environ["HOME"]), bwrap="bwrap")
