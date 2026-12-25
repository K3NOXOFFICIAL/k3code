"""The local CI and release scripts that replaced the GitHub Actions workflows (scripts/ci, scripts/release, .githooks).

Every git repository these tests touch is a temporary one; the environment passed to the scripts has no GIT_* variables
and a fake HOME, and the GitHub CLI is a stub that records its calls.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import platform
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path
from typing import Any

import pytest

from k3code import update as upd

REPO = Path(__file__).resolve().parents[2]
CHECK = REPO / "scripts" / "ci" / "check.sh"
MERGE_PR = REPO / "scripts" / "ci" / "merge-pr.sh"
RELEASE = REPO / "scripts" / "release" / "release.sh"
PRE_PUSH = REPO / ".githooks" / "pre-push"
INSTALL_HOOKS = REPO / "scripts" / "dev" / "install-hooks.sh"
AREAS = ["shell", "vendor", "secrets", "core", "panes", "rust", "tui"]
ZERO = "0" * 40

pytestmark = pytest.mark.skipif(shutil.which("bash") is None or shutil.which("git") is None, reason="needs bash, git")


def _env(tmp: Path, **extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") and not k.startswith("K3CODE_")}
    home = tmp / "home"
    home.mkdir(exist_ok=True)
    (home / ".gitconfig").write_text("[user]\n\tname = Test\n\temail = test@example.invalid\n")
    env["HOME"] = str(home)
    env.update(extra)
    return env


def _run(args: list[str], cwd: Path, env: dict[str, str], stdin: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, cwd=cwd, env=env, input=stdin, capture_output=True, text=True, timeout=300)


def _git(cwd: Path, env: dict[str, str], *args: str) -> str:
    assert Path(env["HOME"]).parent in (cwd, *cwd.parents)  # only ever a repository under the test's tmp_path
    return _run(["git", *args], cwd, env).stdout.strip()


def _repo(tmp: Path, env: dict[str, str], files: dict[str, str]) -> Path:
    repo = tmp / "repo"
    repo.mkdir()
    _git(repo, env, "init", "-q", "-b", "Main")
    for name, text in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text)
    _git(repo, env, "add", "-A")
    _git(repo, env, "commit", "-q", "-m", "init")
    return repo


def _stub_bin(tmp: Path, fail: tuple[str, ...] = ()) -> Path:
    """Stand-ins for every tool check.sh runs: they succeed (or fail, for the names in `fail`) and do nothing, except
    `npm ci`, which creates node_modules. gh records its arguments in gh.log."""
    bindir = tmp / "bin"
    bindir.mkdir()
    for tool in ("uv", "node", "npx", "go", "cargo", "rustc", "gitleaks", "shellcheck", "bwrap", "python3", "cc"):
        (bindir / tool).write_text(f"#!/bin/sh\nexit {1 if tool in fail else 0}\n")
    (bindir / "npm").write_text('#!/bin/sh\n[ "$1" = ci ] && mkdir -p node_modules\nexit 0\n')
    (bindir / "gh").write_text(
        "#!/bin/sh\n"
        f'printf "%s\\n" "$*" >> "{tmp}/gh.log"\n'
        'case "$1 $2" in\n'
        '  "repo view") echo owner/repo ;;\n'
        '  "pr view") printf "%s\\n" "$FAKE_PR_TSV" ;;\n'
        "esac\n"
    )
    for f in bindir.iterdir():
        f.chmod(0o755)
    return bindir


def _gh_calls(tmp: Path) -> list[str]:
    log = tmp / "gh.log"
    return log.read_text().splitlines() if log.exists() else []


# --- check.sh ------------------------------------------------------------------------------------------------------


def test_the_full_core_check_never_skips_the_sandbox_tests() -> None:
    text = CHECK.read_text()
    assert "export K3CODE_REQUIRE_SANDBOX=1" in text
    assert text.index("export K3CODE_REQUIRE_SANDBOX=1") < text.index("pytest -q -n ")


def test_full_plan_runs_every_former_ci_job(tmp_path: Path) -> None:
    """ci.yml ran core, tui, panes and vendor_check, gitleaks.yml the secret scan: check.sh runs the same commands."""
    out = _run(["bash", str(CHECK), "--plan"], REPO, _env(tmp_path)).stdout
    assert out.splitlines()[0] == "mode: full; areas: " + " ".join(AREAS)
    for cmd in (
        "(cd core && uv run ruff check . ../scripts)",
        "(cd core && uv run ruff format --check . ../scripts)",
        # a stalled run fails (issue #42); the suite runs in parallel, the `serial` tests alone after it
        "(cd core && timeout --kill-after=30 2700 uv run pytest -q -n ",
        " -m not serial --basetemp ",
        "(cd core && timeout --kill-after=30 2700 uv run pytest -q -m serial --basetemp ",
        "(cd tui && npm run build:ink)",
        "(cd tui && npm run typecheck)",
        "(cd tui && npm run lint)",
        "(cd tui && npx prettier --check .)",
        "(cd tui && tui_vitest)",
        "go vet ./internal/k3keys/... ./internal/harness/... ./cmd/k3/",
        "go test -race ./internal/k3keys/... ./internal/harness/...",
        "go test -timeout 30m ./internal/input/ ./internal/app/",
        "python3 scripts/vendor_check.py",
        "python3 scripts/release/third_party_notices.py check-wheel --repo . --build",
        "gitleaks detect --source . --config .gitleaks.toml",
        "--log-opts=origin/Main..HEAD",
        "(cd . && shell_lint)",
        "(cd rust && cargo fmt --check)",
        "(cd rust && cargo clippy --all-targets -- -D warnings)",
        "(cd rust && cargo test)",
    ):
        assert cmd in out, cmd
    assert "go test ./..." not in out  # panes' upstream remote-sync tests recurse without bound


def test_pytest_basetemp_stays_short_whatever_tmpdir_is(tmp_path: Path) -> None:
    """A Unix socket path caps at 108 bytes and an xdist worker adds popen-gwN/: a long TMPDIR (the Multica runtime's
    /tmp/multica-task-<id>) must not lengthen the --basetemp of the pytest lanes."""
    long_tmp = tmp_path / ("t" * 60)
    long_tmp.mkdir()
    out = _run(["bash", str(CHECK), "--plan", "--only", "core"], REPO, _env(tmp_path, TMPDIR=str(long_tmp))).stdout
    bases = [w for line in out.splitlines() for w in line.split() if w.startswith("/") and "/k3ci-" in w]
    assert len(bases) == 2 and all(b.startswith("/tmp/k3ci-") and len(b) < 30 for b in bases), bases


def test_quick_plan_has_no_builds_or_test_suites(tmp_path: Path) -> None:
    out = _run(["bash", str(CHECK), "--plan", "--quick"], REPO, _env(tmp_path)).stdout
    assert "uv run ruff check" in out and "npx prettier --check" in out and "go vet" in out and "shell_lint" in out
    for slow in ("pytest", "vitest", "go test", "go build", "npm run build", "typecheck"):
        assert slow not in out, slow


def test_bad_options_and_partial_post_are_refused(tmp_path: Path) -> None:
    env = _env(tmp_path)
    r = _run(["bash", str(CHECK), "--only", "nope"], REPO, env)
    assert r.returncode == 2 and "unknown area: nope" in r.stderr
    for partial in (["--quick"], ["--only", "core"], ["--changed"]):
        r = _run(["bash", str(CHECK), "--post", *partial], REPO, env)
        assert r.returncode == 2 and "--post needs the full check" in r.stderr


def test_changed_selects_the_areas_of_the_changed_files(tmp_path: Path) -> None:
    env = _env(tmp_path)
    repo = _repo(tmp_path, env, {"README.md": "x\n"})
    _git(repo, env, "update-ref", "refs/remotes/origin/Main", "HEAD")
    env["K3CODE_CI_ROOT"] = str(repo)

    def areas() -> str:
        r = _run(["bash", str(CHECK), "--plan", "--changed"], REPO, env)
        assert r.returncode == 0, r.stderr
        return r.stdout.splitlines()[0]

    assert areas() == "mode: full; areas: secrets"
    (repo / "tui").mkdir()
    (repo / "tui" / "a.ts").write_text("x\n")  # untracked
    assert areas() == "mode: full; areas: vendor secrets tui"
    (repo / "core").mkdir()
    (repo / "core" / "b.py").write_text("x\n")
    _git(repo, env, "add", "core/b.py")
    _git(repo, env, "commit", "-q", "-m", "core")  # committed on the branch, not on origin/Main
    assert areas() == "mode: full; areas: vendor secrets core tui"
    (repo / "install").mkdir()
    (repo / "install" / "x.sh").write_text("true\n")
    assert areas() == "mode: full; areas: shell vendor secrets core tui"


def _ci_repo(tmp: Path, env: dict[str, str]) -> Path:
    repo = _repo(
        tmp,
        env,
        {
            ".gitignore": "node_modules/\n",
            "tui/package-lock.json": "{}\n",
            "core/k": "",
            "panes/k": "",
            "rust/k": "",
            "README.md": "x\n",
        },
    )
    _git(repo, env, "update-ref", "refs/remotes/origin/Main", "HEAD")
    return repo


def test_post_sets_the_local_ci_status_after_a_full_run(tmp_path: Path) -> None:
    env = _env(tmp_path)
    repo = _ci_repo(tmp_path, env)
    env.update(PATH=f"{_stub_bin(tmp_path)}:{env['PATH']}", K3CODE_CI_ROOT=str(repo))
    env["K3CODE_CI_LOG_DIR"] = str(tmp_path / "logs")
    r = _run(["bash", str(CHECK), "--post"], REPO, env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "local-ci: PASS" in r.stdout
    sha = _git(repo, env, "rev-parse", "HEAD")
    api = [c for c in _gh_calls(tmp_path) if c.startswith("api")]
    assert len(api) == 1
    assert f"repos/owner/repo/statuses/{sha}" in api[0]
    assert "state=success" in api[0] and "context=local-ci" in api[0]
    assert "description=shell,vendor,secrets,core,panes,rust,tui passed on" in api[0]
    assert (tmp_path / "logs" / "summary.txt").is_file()


def test_post_reports_a_failed_area_as_failure(tmp_path: Path) -> None:
    env = _env(tmp_path)
    repo = _ci_repo(tmp_path, env)
    env.update(PATH=f"{_stub_bin(tmp_path, fail=('go',))}:{env['PATH']}", K3CODE_CI_ROOT=str(repo))
    env["K3CODE_CI_LOG_DIR"] = str(tmp_path / "logs")
    r = _run(["bash", str(CHECK), "--post"], REPO, env)
    assert r.returncode == 1
    assert "local-ci: FAIL: panes" in r.stdout
    api = [c for c in _gh_calls(tmp_path) if c.startswith("api")]
    assert len(api) == 1 and "state=failure" in api[0] and "description=failed: panes on" in api[0]


def test_post_refuses_a_dirty_tree_or_a_commit_not_on_origin(tmp_path: Path) -> None:
    env = _env(tmp_path)
    repo = _ci_repo(tmp_path, env)
    env.update(PATH=f"{_stub_bin(tmp_path)}:{env['PATH']}", K3CODE_CI_ROOT=str(repo))
    env["K3CODE_CI_LOG_DIR"] = str(tmp_path / "logs")
    (repo / "README.md").write_text("changed\n")
    r = _run(["bash", str(CHECK), "--post"], REPO, env)
    assert r.returncode == 2 and "uncommitted or untracked" in r.stderr
    _git(repo, env, "commit", "-q", "-am", "local only")
    r = _run(["bash", str(CHECK), "--post"], REPO, env)
    assert r.returncode == 2 and "is on no origin branch" in r.stderr
    assert _gh_calls(tmp_path) == []  # nothing ran, nothing was posted
    assert not (tmp_path / "logs").exists()


def test_a_failed_npm_ci_fails_tui_and_leaves_no_stamp(tmp_path: Path) -> None:
    env = _env(tmp_path)
    repo = _ci_repo(tmp_path, env)
    bindir = _stub_bin(tmp_path)
    # a partial install: node_modules exists, but npm ci failed
    (bindir / "npm").write_text('#!/bin/sh\n[ "$1" = ci ] && { mkdir -p node_modules/partial; exit 1; }\nexit 0\n')
    env.update(PATH=f"{bindir}:{env['PATH']}", K3CODE_CI_ROOT=str(repo), K3CODE_CI_LOG_DIR=str(tmp_path / "logs"))
    for _ in range(2):  # the second run must retry npm ci, not trust the broken node_modules
        r = _run(["bash", str(CHECK), "--only", "tui", "--quick"], REPO, env)
        assert r.returncode == 1, r.stdout + r.stderr
        assert "FAILED: npm ci (exit 1)" in r.stderr
        assert "npm ci skipped" not in (tmp_path / "logs" / "tui.log").read_text()
        assert not (repo / "tui" / "node_modules" / ".k3ci-lock").exists()


def _changelog_run(tmp: Path, files: dict[str, str], message: str = "change") -> subprocess.CompletedProcess[str]:
    """Commit `files` on top of origin/Main in a temporary repository and run the core area's quick check."""
    env = _env(tmp)
    repo = _ci_repo(tmp, env)
    _git(repo, env, "checkout", "-q", "-b", "topic")
    for name, text in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text)
    _git(repo, env, "add", "-A")
    _git(repo, env, "commit", "-q", "-m", message)
    env.update(PATH=f"{_stub_bin(tmp)}:{env['PATH']}", K3CODE_CI_ROOT=str(repo), K3CODE_CI_LOG_DIR=str(tmp / "logs"))
    return _run(["bash", str(CHECK), "--only", "core", "--quick"], REPO, env)


SENSITIVE = "core/src/k3code/permissions/state.py"


def test_the_changelog_gate_fails_security_code_without_a_changelog_line_and_says_what_to_do(tmp_path: Path) -> None:
    r = _changelog_run(tmp_path, {SENSITIVE: "x = 1\n"})
    assert r.returncode == 1, r.stdout + r.stderr
    assert "FAILED: changelog line" in r.stderr
    log = (tmp_path / "logs" / "core.log").read_text()
    assert SENSITIVE in log
    assert 'under "## Unreleased" in CHANGELOG.md' in log
    assert "Changelog: none - <why>" in log


@pytest.mark.parametrize(
    "path",
    [
        "core/src/k3code/permissions/hardline.py",
        "core/src/k3code/commands/permissions_cmd.py",
        "core/src/k3code/reliability/sandbox.py",
        "core/src/k3code/daemon.py",
        "core/src/k3code/redact.py",
        "core/src/k3code/bundle.py",
        "core/src/k3code/update.py",
    ],
)
def test_the_changelog_gate_covers_each_security_sensitive_path_of_contributing(tmp_path: Path, path: str) -> None:
    assert _changelog_run(tmp_path, {path: "x = 1\n"}).returncode == 1


def test_the_changelog_gate_passes_with_a_changelog_line(tmp_path: Path) -> None:
    r = _changelog_run(tmp_path, {SENSITIVE: "x = 1\n", "CHANGELOG.md": "# Changelog\n"})
    assert r.returncode == 0, r.stdout + r.stderr


@pytest.mark.parametrize(
    "files",
    [
        {"docs/a.md": "x\n", "README.md": "y\n"},
        {"core/tests/test_permissions_state.py": "x = 1\n"},
        {"core/src/k3code/config.py": "x = 1\n"},
    ],
)
def test_the_changelog_gate_ignores_docs_tests_and_other_code(tmp_path: Path, files: dict[str, str]) -> None:
    r = _changelog_run(tmp_path, files)
    assert r.returncode == 0, r.stdout + r.stderr


def test_the_changelog_gate_accepts_a_changelog_none_commit_for_a_refactor(tmp_path: Path) -> None:
    r = _changelog_run(tmp_path, {SENSITIVE: "x = 1\n"}, "permissions: rename a helper\n\nChangelog: none - a rename")
    assert r.returncode == 0, r.stdout + r.stderr


def test_the_changelog_gate_does_not_count_main_merged_into_the_branch(tmp_path: Path) -> None:
    env = _env(tmp_path)
    repo = _ci_repo(tmp_path, env)
    _git(repo, env, "checkout", "-q", "-b", "topic")
    (repo / "README.md").write_text("topic\n")
    _git(repo, env, "commit", "-q", "-am", "docs")
    _git(repo, env, "checkout", "-q", "Main")
    (repo / SENSITIVE).parent.mkdir(parents=True)
    (repo / SENSITIVE).write_text("x = 1\n")  # a change that landed on Main meanwhile, with its own line elsewhere
    _git(repo, env, "add", "-A")
    _git(repo, env, "commit", "-q", "-m", "permissions: on Main")
    _git(repo, env, "update-ref", "refs/remotes/origin/Main", "HEAD")
    _git(repo, env, "checkout", "-q", "topic")
    _git(repo, env, "merge", "-q", "--no-edit", "Main")
    env.update(
        PATH=f"{_stub_bin(tmp_path)}:{env['PATH']}", K3CODE_CI_ROOT=str(repo), K3CODE_CI_LOG_DIR=str(tmp_path / "logs")
    )
    r = _run(["bash", str(CHECK), "--only", "core", "--quick"], REPO, env)
    assert r.returncode == 0, r.stdout + r.stderr


def _changelog_topic(tmp: Path, base: dict[str, str]) -> tuple[Path, dict[str, str]]:
    """A ci repository whose origin/Main also holds `base`, on a new branch `topic`; check.sh pointed at it."""
    env = _env(tmp)
    repo = _ci_repo(tmp, env)
    for name, text in base.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text)
    _git(repo, env, "add", "-A")
    _git(repo, env, "commit", "-q", "-m", "base")
    _git(repo, env, "update-ref", "refs/remotes/origin/Main", "HEAD")
    _git(repo, env, "checkout", "-q", "-b", "topic")
    env.update(PATH=f"{_stub_bin(tmp)}:{env['PATH']}", K3CODE_CI_ROOT=str(repo), K3CODE_CI_LOG_DIR=str(tmp / "logs"))
    return repo, env


def _core_quick(env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return _run(["bash", str(CHECK), "--only", "core", "--quick"], REPO, env)


def test_the_changelog_gate_sees_a_security_file_renamed_to_an_unlisted_path(tmp_path: Path) -> None:
    repo, env = _changelog_topic(tmp_path, {SENSITIVE: "x = 1\n" * 20})
    _git(repo, env, "mv", SENSITIVE, "core/src/k3code/moved_state.py")
    _git(repo, env, "commit", "-q", "-m", "move")
    r = _core_quick(env)
    assert r.returncode == 1, r.stdout + r.stderr
    assert SENSITIVE in (tmp_path / "logs" / "core.log").read_text()


@pytest.mark.parametrize("text", ["\n", " \n\t\n"])
def test_the_changelog_gate_needs_an_added_line_not_just_a_touched_changelog(tmp_path: Path, text: str) -> None:
    r = _changelog_run(tmp_path, {SENSITIVE: "x = 1\n", "CHANGELOG.md": text})
    assert r.returncode == 1, r.stdout + r.stderr
    assert "FAILED: changelog line" in r.stderr


def test_the_changelog_gate_does_not_count_a_removed_changelog_line(tmp_path: Path) -> None:
    repo, env = _changelog_topic(tmp_path, {"CHANGELOG.md": "# Changelog\n\n- old\n"})
    (repo / "CHANGELOG.md").write_text("# Changelog\n\n")
    (repo / SENSITIVE).parent.mkdir(parents=True)
    (repo / SENSITIVE).write_text("x = 1\n")
    _git(repo, env, "add", "-A")
    _git(repo, env, "commit", "-q", "-m", "change")
    assert _core_quick(env).returncode == 1


@pytest.mark.parametrize("message", ["permissions: x\n\nChangelog: none", "permissions: x\n\nChangelog: none -  "])
def test_a_changelog_none_commit_without_a_reason_does_not_pass(tmp_path: Path, message: str) -> None:
    r = _changelog_run(tmp_path, {SENSITIVE: "x = 1\n"}, message)
    assert r.returncode == 1, r.stdout + r.stderr


def test_a_changelog_none_escape_is_found_when_the_commit_messages_are_large(tmp_path: Path) -> None:
    repo, env = _changelog_topic(tmp_path, {})
    (repo / SENSITIVE).parent.mkdir(parents=True)
    (repo / SENSITIVE).write_text("x = 1\n")
    _git(repo, env, "add", "-A")
    message = tmp_path / "message.txt"
    message.write_text("permissions: x\n\nChangelog: none - a rename\n" + "filler line of the body\n" * 200_000)
    _git(repo, env, "commit", "-q", "-F", str(message))
    r = _core_quick(env)
    assert r.returncode == 0, r.stdout + r.stderr


def test_a_branch_without_a_merge_base_warns_once_and_keeps_the_exit_code(tmp_path: Path) -> None:
    repo, env = _changelog_topic(tmp_path, {})
    _git(repo, env, "checkout", "-q", "--orphan", "unrelated")
    (repo / "docs").mkdir()
    (repo / "docs" / "a.md").write_text("x\n")
    _git(repo, env, "add", "-A")
    _git(repo, env, "commit", "-q", "-m", "docs")
    r = _core_quick(env)
    assert r.returncode == 0, r.stdout + r.stderr
    log = (tmp_path / "logs" / "core.log").read_text()
    assert log.count("no merge base") == 1
    assert "shallow" in log


def test_a_missing_tool_fails_its_area_with_an_install_hint(tmp_path: Path) -> None:
    env = _env(tmp_path)
    repo = _ci_repo(tmp_path, env)
    bindir = _stub_bin(tmp_path)
    (bindir / "shellcheck").unlink()
    # PATH: the stubs plus the system tools check.sh itself needs, without any real shellcheck
    sysbin = tmp_path / "sysbin"
    sysbin.mkdir()
    for tool in (
        "bash",
        "git",
        "nice",
        "date",
        "find",
        "sort",
        "head",
        "tail",
        "tee",
        "sed",
        "cat",
        "mkdir",
        "dirname",
    ):
        src = shutil.which(tool)
        assert src, tool
        (sysbin / tool).symlink_to(src)
    env.update(PATH=f"{bindir}:{sysbin}", K3CODE_CI_ROOT=str(repo), K3CODE_CI_LOG_DIR=str(tmp_path / "logs"))
    r = _run([shutil.which("bash") or "bash", str(CHECK), "--only", "shell"], REPO, env)
    assert r.returncode == 1
    assert "shellcheck is not installed: install shellcheck:" in r.stderr
    assert "missing shellcheck" in r.stdout


# --- hooks ---------------------------------------------------------------------------------------------------------


def _hook_repo(tmp: Path, env: dict[str, str]) -> Path:
    stub = '#!/bin/sh\nprintf "%s\\n" "check $*" >> "$(dirname "$0")/../../check.log"\n'
    repo = _repo(tmp, env, {"scripts/ci/check.sh": stub, "README.md": "x\n"})
    return repo


@pytest.mark.parametrize(
    ("remote_ref", "expect"),
    [
        ("refs/heads/feat/x", "check --quick"),
        ("refs/heads/Main", "check "),
        ("refs/tags/v1.0.0", "check "),
    ],
)
def test_pre_push_runs_the_full_check_for_main_and_tags(tmp_path: Path, remote_ref: str, expect: str) -> None:
    env = _env(tmp_path)
    repo = _hook_repo(tmp_path, env)
    sha = _git(repo, env, "rev-parse", "HEAD")
    r = _run(["bash", str(PRE_PUSH), "origin", "url"], repo, env, stdin=f"refs/heads/x {sha} {remote_ref} {ZERO}\n")
    assert r.returncode == 0, r.stderr
    assert (repo / "check.log").read_text() == expect + "\n"


def test_pre_push_full_wins_when_main_is_one_of_several_refs(tmp_path: Path) -> None:
    env = _env(tmp_path)
    repo = _hook_repo(tmp_path, env)
    sha = _git(repo, env, "rev-parse", "HEAD")
    lines = f"refs/heads/a {sha} refs/heads/a {ZERO}\nrefs/heads/Main {sha} refs/heads/Main {ZERO}\n"
    _run(["bash", str(PRE_PUSH), "origin", "url"], repo, env, stdin=lines)
    assert (repo / "check.log").read_text() == "check \n"


def test_pre_push_skips_deletions_and_honours_k3code_skip_hooks(tmp_path: Path) -> None:
    env = _env(tmp_path)
    repo = _hook_repo(tmp_path, env)
    sha = _git(repo, env, "rev-parse", "HEAD")
    r = _run(["bash", str(PRE_PUSH), "origin", "url"], repo, env, stdin=f"(delete) {ZERO} refs/heads/old {sha}\n")
    assert r.returncode == 0 and not (repo / "check.log").exists()
    env["K3CODE_SKIP_HOOKS"] = "1"
    line = f"refs/heads/Main {sha} refs/heads/Main {ZERO}\n"
    r = _run(["bash", str(PRE_PUSH), "origin", "url"], repo, env, stdin=line)
    assert r.returncode == 0 and not (repo / "check.log").exists()
    assert "SKIPPED" in r.stderr


def test_install_hooks_sets_a_repo_local_hooks_path_idempotently(tmp_path: Path) -> None:
    env = _env(tmp_path)
    repo = _repo(tmp_path, env, {".githooks/pre-push": "#!/bin/sh\n"})
    r = _run(["sh", str(INSTALL_HOOKS)], repo, env)
    assert r.returncode == 0, r.stderr
    assert _git(repo, env, "config", "--local", "core.hooksPath") == ".githooks"
    assert "already installed" in _run(["sh", str(INSTALL_HOOKS)], repo, env).stdout
    assert not (Path(env["HOME"]) / ".gitconfig").read_text().count("hooksPath")  # never the global config
    _run(["sh", str(INSTALL_HOOKS), "--uninstall"], repo, env)
    assert _git(repo, env, "config", "--local", "core.hooksPath") == ""


# --- merge-pr.sh ---------------------------------------------------------------------------------------------------


def _pr_setup(tmp: Path, files: dict[str, str] | None = None, merges: int = 0) -> tuple[Path, dict[str, str], str]:
    """A bare origin with Main and a PR branch (one commit each side, so origin/Main must be merged in), a clone of it,
    and stub tools on PATH. The PR adds `files` (feature.txt by default) and `merges` merge commits of side branches."""
    env = _env(tmp)
    origin = tmp / "origin.git"
    _run(["git", "init", "-q", "--bare", "-b", "Main", str(origin)], tmp, env)
    repo = _repo(
        tmp,
        env,
        {
            ".gitignore": "node_modules/\n.k3dev/\n",
            "tui/package-lock.json": "{}\n",
            "core/k": "",
            "panes/k": "",
            "rust/k": "",
        },
    )
    _git(repo, env, "remote", "add", "origin", str(origin))
    _git(repo, env, "push", "-q", "origin", "Main")
    _git(repo, env, "switch", "-q", "-c", "feat/x")
    for name, text in (files or {"feature.txt": "f\n"}).items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text)
    _git(repo, env, "add", "-A")
    _git(repo, env, "commit", "-q", "-m", "feature")
    for i in range(merges):
        _git(repo, env, "switch", "-q", "-c", f"side{i}", "Main")
        (repo / f"side{i}.txt").write_text("s\n")
        _git(repo, env, "add", "-A")
        _git(repo, env, "commit", "-q", "-m", f"side {i}")
        _git(repo, env, "switch", "-q", "feat/x")
        _git(repo, env, "merge", "-q", "--no-ff", "--no-edit", f"side{i}")
    _git(repo, env, "push", "-q", "origin", "feat/x")
    head = _git(repo, env, "rev-parse", "HEAD")
    _git(repo, env, "switch", "-q", "Main")
    (repo / "main.txt").write_text("m\n")
    _git(repo, env, "add", "-A")
    _git(repo, env, "commit", "-q", "-m", "main moved")
    _git(repo, env, "push", "-q", "origin", "Main")
    env["PATH"] = f"{_stub_bin(tmp)}:{env['PATH']}"
    return repo, env, head


def _pr_tsv(
    head: str,
    *,
    state: str = "OPEN",
    base: str = "Main",
    cross: str = "false",
    draft: str = "true",
    title: str = "fix: a thing",
    labels: str = "",
) -> str:
    return "\t".join([state, base, "feat/x", head, cross, draft, "https://example.invalid/pr/7", title, labels])


@pytest.mark.parametrize(
    ("kw", "message"),
    [({"state": "CLOSED"}, "is CLOSED, not open"), ({"base": "dev"}, "based on dev"), ({"cross": "true"}, "fork")],
)
def test_merge_pr_refuses_a_pr_it_cannot_merge(tmp_path: Path, kw: dict[str, str], message: str) -> None:
    repo, env, head = _pr_setup(tmp_path)
    env["FAKE_PR_TSV"] = _pr_tsv(head, **kw)
    r = _run(["bash", str(MERGE_PR), "7"], repo, env)
    assert r.returncode == 2 and message in r.stderr


def test_merge_pr_dry_run_merges_main_checks_and_pushes_nothing(tmp_path: Path) -> None:
    repo, env, head = _pr_setup(tmp_path)
    env["FAKE_PR_TSV"] = _pr_tsv(head)
    r = _run(["bash", str(MERGE_PR), "--dry-run", "7"], repo, env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "merged origin/Main into feat/x" in r.stdout and "local-ci: PASS" in r.stdout
    assert "gh pr ready 7" in r.stdout and "gh pr merge 7 --merge --match-head-commit" in r.stdout
    assert _git(repo, env, "ls-remote", "origin", "refs/heads/feat/x").split()[0] == head  # nothing pushed
    assert [c for c in _gh_calls(tmp_path) if not c.startswith("pr view")] == []
    assert len(_git(repo, env, "worktree", "list").splitlines()) == 1  # the temporary worktree is gone


def test_merge_pr_pushes_the_checked_merge_posts_and_merges(tmp_path: Path) -> None:
    repo, env, head = _pr_setup(tmp_path)
    env["FAKE_PR_TSV"] = _pr_tsv(head)
    r = _run(["bash", str(MERGE_PR), "7"], repo, env)
    assert r.returncode == 0, r.stdout + r.stderr
    merged = _git(repo, env, "ls-remote", "origin", "refs/heads/feat/x").split()[0]
    assert merged != head
    assert _git(repo, env, "rev-parse", f"{merged}^1") == head  # a fast-forward of the PR branch
    calls = [c for c in _gh_calls(tmp_path) if not c.startswith(("pr view", "repo view"))]
    assert calls[0].startswith(f"api --silent repos/owner/repo/statuses/{merged} ")
    assert "state=success" in calls[0] and "context=local-ci" in calls[0]
    assert "description=scoped: secrets passed on " in calls[0]  # the status says what was checked
    assert calls[1:] == ["pr ready 7", f"pr merge 7 --merge --match-head-commit {merged}"]


def test_merge_pr_stops_when_the_check_fails(tmp_path: Path) -> None:
    repo, env, head = _pr_setup(tmp_path, files={"core/feature.py": "x\n"})  # core is in the scoped check
    env["FAKE_PR_TSV"] = _pr_tsv(head)
    (tmp_path / "bin" / "uv").write_text("#!/bin/sh\nexit 1\n")
    r = _run(["bash", str(MERGE_PR), "7"], repo, env)
    assert r.returncode == 2 and "the scoped (secrets,core) check failed" in r.stderr and "Logs: " in r.stderr
    assert _git(repo, env, "ls-remote", "origin", "refs/heads/feat/x").split()[0] == head
    assert [c for c in _gh_calls(tmp_path) if not c.startswith("pr view")] == []


ALL = ",".join(AREAS)


def _scope(
    tmp: Path,
    files: list[str],
    *,
    force: str = "0",
    title: str = "fix: x",
    labels: str = "",
    lines: int = 10,
    merges: int = 0,
) -> list[str]:
    """merge_scope (lib.sh) on these inputs: [full|scoped, areas, reason]."""
    script = f'. "{REPO}/scripts/ci/lib.sh"; merge_scope "$@"'
    args = ["bash", "-c", script, "merge_scope", force, title, labels, str(lines), str(merges)]
    r = _run(args, tmp, _env(tmp), stdin="".join(f + "\n" for f in files))
    assert r.returncode == 0, r.stderr
    return r.stdout.rstrip("\n").split("\t")


@pytest.mark.parametrize(
    ("files", "areas"),
    [
        (["core/src/k3code/doctor.py", "tui/shared/x.ts", "README.md"], "vendor,secrets,core,tui"),
        (["README.md", "docs/x.md"], "secrets"),
        (["panes/internal/app/a.go"], "vendor,secrets,panes"),
        (["rust/crates/k3-rpc/src/lib.rs"], "secrets,rust"),
        (["scripts/dev/install-hooks.sh", ".githooks/pre-push"], "shell,secrets,core"),
        # what decides the wheel's license files also runs the vendor area, which builds the wheel and checks them
        (["core/hatch_build.py"], "vendor,secrets,core"),
        (["scripts/release/third_party_notices.py", "LICENSE"], "vendor,secrets,core"),
        ([f"core/f{i}.py" for i in range(40)], "secrets,core"),  # 40 files is still small
    ],
)
def test_merge_scope_runs_only_the_areas_a_small_pr_touches(tmp_path: Path, files: list[str], areas: str) -> None:
    scope, got, why = _scope(tmp_path, files, lines=1500)
    assert (scope, got) == ("scoped", areas)
    assert why == f"{len(files)} files, 1500 changed lines, nothing that needs the full check"


@pytest.mark.parametrize(
    ("files", "kw", "why"),
    [
        (["core/a.py"], {"force": "1"}, "--full"),
        (["core/a.py"], {"labels": "bug,full-ci"}, "label full-ci"),
        (["core/a.py"], {"title": "feat(tui): a pane"}, "the title names a feature"),
        (["core/a.py"], {"title": "Add the Feature flag"}, "the title names a feature"),
        ([f"core/f{i}.py" for i in range(41)], {}, "41 files (over 40)"),
        (["core/a.py"], {"lines": 1501}, "1501 changed lines (over 1500)"),
        (["core/a.py"], {"merges": 2}, "2 merge commits over Main (an integration branch)"),
        (["README.md", "scripts/ci/check.sh"], {}, "touches scripts/ci/check.sh"),
        (["install/install.sh"], {}, "touches install/install.sh"),
        (["VENDOR.toml"], {}, "touches VENDOR.toml"),
        (["core/uv.lock"], {}, "touches core/uv.lock"),
        (["tui/package-lock.json"], {}, "touches tui/package-lock.json"),
        (["panes/go.mod"], {}, "touches panes/go.mod"),
        (["panes/go.sum"], {}, "touches panes/go.sum"),
    ],
)
def test_merge_scope_runs_the_full_check_for_big_or_risky_prs(
    tmp_path: Path, files: list[str], kw: dict[str, Any], why: str
) -> None:
    assert _scope(tmp_path, files, **kw) == ["full", ALL, why]


def test_merge_scope_names_every_reason_and_honours_the_threshold_variables(tmp_path: Path) -> None:
    scope, _, why = _scope(tmp_path, ["install/x.sh"], force="1", merges=3)
    assert why == "--full; 3 merge commits over Main (an integration branch); touches install/x.sh"
    assert _scope(tmp_path, ["core/a.py"], merges=1)[0] == "scoped"  # one merge of Main into the branch is normal
    env = _env(tmp_path, K3CODE_CI_FULL_FILES="1", K3CODE_CI_FULL_LINES="5")
    script = f'. "{REPO}/scripts/ci/lib.sh"; merge_scope 0 fix "" 6 0'
    r = _run(["bash", "-c", script], tmp_path, env, stdin="a\nb\n")
    assert r.stdout.split("\t")[2] == "2 files (over 1); 6 changed lines (over 5)\n"


@pytest.mark.parametrize(
    ("setup", "args", "tsv", "extra_env", "expect"),
    [
        ({"files": {"core/a.py": "x\n"}}, [], {}, {}, "scoped (secrets,core) check: 1 files, 1 changed lines"),
        ({}, ["--full"], {}, {}, "full check: --full"),
        ({}, [], {"labels": "full-ci"}, {}, "full check: label full-ci"),
        ({}, [], {"title": "feat: x"}, {}, "full check: the title names a feature"),
        ({"merges": 2}, [], {}, {}, "full check: 2 merge commits over Main"),
        ({"files": {"core/a.py": "1\n2\n3\n"}}, [], {}, {"K3CODE_CI_FULL_LINES": "2"}, "full check: 3 changed lines"),
    ],
)
def test_merge_pr_dry_run_prints_the_scope_and_checks_only_that(
    tmp_path: Path,
    setup: dict[str, Any],
    args: list[str],
    tsv: dict[str, str],
    extra_env: dict[str, str],
    expect: str,
) -> None:
    repo, env, head = _pr_setup(tmp_path, **setup)
    env.update(extra_env, FAKE_PR_TSV=_pr_tsv(head, **tsv))
    r = _run(["bash", str(MERGE_PR), "--dry-run", *args, "7"], repo, env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert f"merge-pr: {expect}" in r.stdout
    header = next(line for line in r.stdout.splitlines() if line.startswith("check.sh: full check of "))
    if expect.startswith("scoped"):
        assert header.split(": ")[2].split(" (logs")[0] == "secrets core"
        assert "set local-ci=success on " in r.stdout and ": scoped: secrets,core passed on " in r.stdout
    else:
        assert header.split(": ")[2].split(" (logs")[0] == " ".join(AREAS)
        assert ": full: local check passed on " in r.stdout


# --- release.sh and the updater ------------------------------------------------------------------------------------


def _assets(ver: str) -> list[str]:
    r = subprocess.run(["bash", str(RELEASE), "--list-assets", ver], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    return [n.replace("*", ver) for n in r.stdout.split()]  # the wheel is listed as a pattern


def test_release_ships_what_release_yml_shipped() -> None:
    names = _assets("1.2.3")
    assert names == [
        "k3code-1.2.3-py3-none-any.whl",
        "k3code-1.2.3-requirements.txt",
        "k3code-tui-1.2.3.tar.gz",
        "k3-linux-amd64",
        "k3-linux-arm64",
        "k3-darwin-amd64",
        "k3-darwin-arm64",
        "THIRD_PARTY_NOTICES.txt",
        "SHA256SUMS",
    ]
    text = RELEASE.read_text()
    for needle in (
        "uv build --wheel",
        "check-wheel --repo",  # a wheel without LICENSE, NOTICE and LICENSES/ stops the release (issue #165)
        "go list -deps -json=Module",  # never go test
        "CGO_ENABLED=0",
        "uv export --quiet --locked",
        "gh release create",
        "--prerelease",
    ):
        assert needle in text


def _release_changelog_setup(tmp: Path, changelog: str) -> tuple[Path, dict[str, str]]:
    """A copy of release.sh in a repository on Main with a bare origin, VERSION 1.2.3 and the given CHANGELOG.md. The
    check it would run next fails, so a run that gets past the preconditions stops there and builds nothing."""
    env = _env(tmp)
    origin = tmp / "origin.git"
    _run(["git", "init", "-q", "--bare", "-b", "Main", str(origin)], tmp, env)
    files = {
        ".gitignore": ".k3dev/\n",
        "VERSION": "1.2.3\n",
        "CHANGELOG.md": changelog,
        "scripts/ci/check.sh": "#!/bin/sh\nexit 1\n",
    }
    for rel in ("scripts/ci/lib.sh", "scripts/release/release.sh"):
        files[rel] = (REPO / rel).read_text()
    repo = _repo(tmp, env, files)
    _git(repo, env, "remote", "add", "origin", str(origin))
    _git(repo, env, "push", "-q", "origin", "Main")
    env["PATH"] = f"{_stub_bin(tmp)}:{env['PATH']}"
    return repo, env


_FOLDED = "# Changelog\n\n## Unreleased\n\n## [1.2.3] - 2026-01-01\n\n- a change\n"
_UNFOLDED = "# Changelog\n\n## Unreleased\n\n### Fixed\n\n- not in the notes\n\n## [1.2.3] - 2026-01-01\n\n- a change\n"


@pytest.mark.parametrize("dry", [False, True])
def test_release_refuses_while_changelog_unreleased_has_content(tmp_path: Path, dry: bool) -> None:
    """The notes are the '## [X.Y.Z]' section only, so whatever '## Unreleased' holds would be left out of them."""
    repo, env = _release_changelog_setup(tmp_path, _UNFOLDED)
    r = _run(["bash", str(repo / "scripts/release/release.sh"), *(["--dry-run"] if dry else []), "1.2.3"], repo, env)
    verb = "a real release would refuse" if dry else "refused"
    assert f"{verb}: CHANGELOG.md '## Unreleased' still holds 1 line" in r.stderr, r.stderr
    assert "## [1.2.3] - <date>" in r.stderr  # it says what to do
    if not dry:
        assert r.returncode == 2 and "1 precondition(s) failed; nothing was built or published" in r.stderr
        assert "the full check failed" not in r.stderr  # it stopped before the check


@pytest.mark.parametrize("dry", [False, True])
@pytest.mark.parametrize(
    "text", [_FOLDED, _FOLDED.replace("## Unreleased\n", "## [Unreleased]\n\n### Added\n\n### Fixed\n")]
)
def test_release_accepts_an_empty_changelog_unreleased(tmp_path: Path, dry: bool, text: str) -> None:
    """Folded: '## Unreleased' is empty (blank lines and '###' subheadings only), so the preconditions pass."""
    repo, env = _release_changelog_setup(tmp_path, text)
    r = _run(["bash", str(repo / "scripts/release/release.sh"), *(["--dry-run"] if dry else []), "1.2.3"], repo, env)
    assert "Unreleased" not in r.stderr and "precondition" not in r.stderr, r.stderr
    assert "the full check failed" in r.stderr  # past the preconditions, stopped at the stubbed check


@pytest.mark.parametrize(("plat", "machine", "arch"), [("linux", "x86_64", "amd64"), ("darwin", "arm64", "arm64")])
def test_update_installs_the_assets_release_sh_publishes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, plat: str, machine: str, arch: str
) -> None:
    """k3code update (update.install_release) finds the wheel, the TUI and this platform's k3 among the release's
    assets by name, and verifies them against SHA256SUMS."""
    monkeypatch.setenv("K3CODE_DATA", str(tmp_path / "data"))
    monkeypatch.setenv("K3CODE_HOME", str(tmp_path / "home"))
    ver = "1.2.3"
    names = _assets(ver)
    assert any(n.endswith(getattr(upd, "REQUIREMENTS_SUFFIX", "-requirements.txt")) for n in names)
    tui = io.BytesIO()
    with tarfile.open(fileobj=tui, mode="w:gz") as t:
        info = tarfile.TarInfo("dist/entry.js")
        info.size = 2
        t.addfile(info, io.BytesIO(b"//"))
    content = {n: (tui.getvalue() if n.startswith("k3code-tui-") else n.encode()) for n in names if n != "SHA256SUMS"}
    content["SHA256SUMS"] = "".join(f"{hashlib.sha256(b).hexdigest()}  {n}\n" for n, b in content.items()).encode()
    monkeypatch.setattr(upd, "_download", lambda url, dest, token: dest.write_bytes(content[url]))
    calls: list[list[str]] = []
    monkeypatch.setattr(upd.subprocess, "run", lambda cmd, **kw: calls.append([str(c) for c in cmd]))
    monkeypatch.setattr(sys, "platform", plat)
    monkeypatch.setattr(platform, "machine", lambda: machine)
    rel = upd.Release(tag=f"v{ver}", version=ver, body="", prerelease=False, assets={n: n for n in names})
    vdir = upd.install_release(rel, None, uv="uv")
    assert any(c[-1].endswith(f"k3code-{ver}-py3-none-any.whl") for c in calls if "install" in c)
    assert (vdir / "tui" / "dist" / "entry.js").read_text() == "//"
    assert (vdir / "bin" / "k3").read_bytes() == f"k3-{plat}-{arch}".encode()
    assert (vdir / ".complete").is_file()


def test_update_rejects_an_asset_that_does_not_match_sha256sums(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("K3CODE_DATA", str(tmp_path / "data"))
    monkeypatch.setenv("K3CODE_HOME", str(tmp_path / "home"))
    names = _assets("1.2.3")
    sums = "".join(f"{hashlib.sha256(n.encode()).hexdigest()}  {n}\n" for n in names if n != "SHA256SUMS")
    content = {n: n.encode() for n in names} | {"SHA256SUMS": sums.encode(), "k3-linux-amd64": b"tampered"}
    monkeypatch.setattr(upd, "_download", lambda url, dest, token: dest.write_bytes(content[url]))
    rel = upd.Release(tag="v1.2.3", version="1.2.3", body="", prerelease=False, assets={n: n for n in names})
    with pytest.raises(ValueError, match="k3-linux-amd64"):
        upd.install_release(rel, None, uv="uv")


# --- release.sh: a failed publish leaves no tag behind -------------------------------------------------------------

_RELEASE_TOOLS = {
    # `uv build` makes a wheel the way core/hatch_build.py does: k3code/LICENSE, NOTICE and LICENSES/ from the
    # repository root (cwd is core/), or without them when FAKE_WHEEL_BARE is set.
    "uv": f"""#!{sys.executable}
import os, sys, zipfile
from pathlib import Path
args = sys.argv[1:]
if args[0] == "build":
    out = Path(args[args.index("--out-dir") + 1])
    out.mkdir(parents=True, exist_ok=True)
    root = Path.cwd().parent
    with zipfile.ZipFile(out / "k3code-1.2.3-py3-none-any.whl", "w") as z:
        z.writestr("k3code/__init__.py", "")
        if not os.environ.get("FAKE_WHEEL_BARE"):
            for name in ("LICENSE", "NOTICE"):
                z.write(root / name, "k3code/" + name)
            for p in sorted((root / "LICENSES").iterdir()):
                z.write(p, "k3code/LICENSES/" + p.name)
elif args[0] == "export":
    Path(args[args.index("-o") + 1]).write_text("requirements\\n")
""",
    # `npm ci` installs the one production package of the fake lock, with its license file
    "npm": """#!/bin/sh
mkdir -p dist
if [ "$1" = ci ]; then mkdir -p node_modules/dep && echo "dep license text" > node_modules/dep/LICENSE; fi
""",
    # `go list -deps -json=Module` names a module in a fake module cache, `go env GOROOT` a fake Go installation
    "go": """#!/bin/sh
case "$1" in
  build) while [ $# -gt 0 ]; do [ "$1" = -o ] && out=$2; shift; done; echo k3 > "$out" ;;
  list) printf '{"Module": {"Path": "example.com/godep", "Version": "v1.0.0", "Dir": "%s"}}\\n' \\
          "$FAKE_GO_MODCACHE/godep"
        printf '{}\\n{"Module": {"Path": "github.com/Gaurav-Gosain/tuios", "Main": true}}\\n' ;;
  env) echo "$FAKE_GOROOT" ;;
esac
""",
    # The part of GitHub release.sh depends on: a draft release has no tag, publishing it creates the tag in the origin
    # at the draft's target. State: $FAKE_GH_DIR/draft-<tag> (the target, then one asset name per line).
    # `release list` prints what the script's --jq leaves of the list: the tags of the drafts. `release view` leaves
    # out the asset named by FAKE_GH_HIDE (an upload that did not arrive).
    "gh": """#!/bin/sh
d=$FAKE_GH_DIR
printf '%s\\n' "$*" >> "$d/gh.log"
tag=$3
publish() {
  git --git-dir "$FAKE_GH_ORIGIN" rev-parse -q --verify "refs/tags/$tag" >/dev/null ||
    git --git-dir "$FAKE_GH_ORIGIN" tag "$tag" "$(head -n 1 "$d/draft-$tag")"
  rm "$d/draft-$tag"
}
case "$1 $2" in
  "release list") for f in "$d"/draft-*; do [ -f "$f" ] && basename "$f" | sed 's/^draft-//'; done; exit 0 ;;
  "release view") tail -n +2 "$d/draft-$tag" | grep -v -x -e "${FAKE_GH_HIDE:-}" || exit 1 ;;
  "release delete") rm "$d/draft-$tag" || exit 1 ;;
  "release edit") [ "$FAKE_GH_FAIL" = edit ] && exit 1; publish ;;
  "release create")
    [ -f "$d/draft-$tag" ] && { echo "release $tag already exists" >&2; exit 1; }
    shift 3; draft=0; : > "$d/new"; : > "$d/target"
    while [ $# -gt 0 ]; do
      case $1 in
        --target) echo "$2" > "$d/target"; shift ;;
        --title | --notes-file) shift ;;
        --draft) draft=1 ;;
        -*) ;;
        *) [ -f "$1" ] && basename "$1" >> "$d/new" ;;
      esac
      shift
    done
    { cat "$d/target"; cat "$d/new"; } > "$d/draft-$tag"; rm "$d/new" "$d/target"
    [ "$FAKE_GH_FAIL" = create ] && exit 1  # an upload that fails leaves the draft behind
    [ "$draft" = 1 ] || publish ;;
esac
exit 0
""",
}


_FAKE_LOCK = {
    "lockfileVersion": 3,
    "packages": {
        "": {"name": "@k3code/tui"},
        "node_modules/dep": {"version": "2.0.0", "license": "MIT"},
        "node_modules/devtool": {"version": "9.9.9", "license": "MIT", "dev": True},
    },
}


def _release_setup(tmp: Path) -> tuple[Path, dict[str, str], Path]:
    """A copy of the release scripts in a repository on Main with a bare origin, and stand-ins for uv, npm, go, gh."""
    env = _env(tmp)
    origin = tmp / "origin.git"
    _run(["git", "init", "-q", "--bare", "-b", "Main", str(origin)], tmp, env)
    files = {
        ".gitignore": "node_modules/\n.k3dev/\ntui/dist/\n",
        "VERSION": "1.2.3\n",
        "CHANGELOG.md": "# Changelog\n\n## [1.2.3] - 2026-01-01\n\n- a change\n",
        "core/k": "",
        "tui/k": "",
        "panes/k": "",
        "LICENSE": "k3code MIT license text\n",
        "NOTICE": "k3code NOTICE text\n",
        "LICENSES/vendored-MIT.txt": "vendored license text\n",
        "tui/package-lock.json": json.dumps(_FAKE_LOCK),
        "scripts/ci/check.sh": "#!/bin/sh\nexit 0\n",
        "scripts/release/build_release.sh": "#!/bin/sh\nexit 0\n",
    }
    for rel in ("scripts/ci/lib.sh", "scripts/release/release.sh", "scripts/release/third_party_notices.py"):
        files[rel] = (REPO / rel).read_text()
    repo = _repo(tmp, env, files)
    _git(repo, env, "remote", "add", "origin", str(origin))
    _git(repo, env, "push", "-q", "origin", "Main")
    bindir = _stub_bin(tmp)
    for tool, text in _RELEASE_TOOLS.items():
        (bindir / tool).write_text(text)
        (bindir / tool).chmod(0o755)
    (bindir / "python3").unlink()  # the notices are generated and checked for real
    (bindir / "python3").symlink_to(sys.executable)
    for d, text in (("gomod/godep", "godep license text"), ("goroot", "Go runtime license text")):
        (tmp / d).mkdir(parents=True)
        (tmp / d / "LICENSE").write_text(text + "\n")
    (tmp / "gh-state").mkdir()
    env.update(PATH=f"{bindir}:{env['PATH']}", FAKE_GH_DIR=str(tmp / "gh-state"), FAKE_GH_ORIGIN=str(origin))
    env.update(FAKE_GO_MODCACHE=str(tmp / "gomod"), FAKE_GOROOT=str(tmp / "goroot"))
    return repo, env, origin


def _release_calls(env: dict[str, str]) -> list[str]:
    log = Path(env["FAKE_GH_DIR"]) / "gh.log"
    return log.read_text().splitlines() if log.exists() else []


def _remote_tags(env: dict[str, str], origin: Path) -> list[str]:
    return _git(origin, env, "tag", "--list").split()


def test_release_creates_the_tag_only_by_publishing_a_complete_draft(tmp_path: Path) -> None:
    repo, env, origin = _release_setup(tmp_path)
    r = _run(["bash", str(repo / "scripts/release/release.sh"), "1.2.3"], repo, env)
    assert r.returncode == 0, r.stdout + r.stderr
    sha = _git(repo, env, "rev-parse", "HEAD")
    calls = [c for c in _release_calls(env) if c.startswith("release")]
    assert [c.split()[1] for c in calls] == ["list", "create", "view", "edit"]
    create = calls[1].split()
    assert "--draft" in create and create[create.index("--target") + 1] == sha  # the tag will name the checked commit
    assert "--verify-tag" not in create  # there is no tag yet to verify
    assert calls[3] == "release edit v1.2.3 --draft=false"
    assert _remote_tags(env, origin) == ["v1.2.3"]  # created by publishing...
    assert _git(origin, env, "rev-parse", "v1.2.3") == sha
    assert _git(repo, env, "tag", "--list") == ""  # ...not pushed by the script


@pytest.mark.parametrize("failing_step", ["create", "edit"])
def test_release_failing_before_the_publish_leaves_no_tag_and_can_be_rerun(tmp_path: Path, failing_step: str) -> None:
    """A tag that exists blocks a rerun (release.sh refuses an existing tag) and is what install.sh takes as the
    newest version. A gh failure must leave neither."""
    repo, env, origin = _release_setup(tmp_path)
    script = str(repo / "scripts/release/release.sh")
    r = _run(["bash", script, "1.2.3"], repo, {**env, "FAKE_GH_FAIL": failing_step})
    assert r.returncode != 0
    assert _remote_tags(env, origin) == [] and _git(repo, env, "tag", "--list") == ""
    assert _git(repo, env, "ls-remote", "--tags", "origin") == ""
    assert (Path(env["FAKE_GH_DIR"]) / "draft-v1.2.3").is_file()  # the half-made release is still a draft
    r = _run(["bash", script, "1.2.3"], repo, env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "replacing the draft release v1.2.3" in r.stderr
    assert "release delete v1.2.3 --yes" in _release_calls(env)  # the draft only: never --cleanup-tag
    assert _remote_tags(env, origin) == ["v1.2.3"]


def test_release_refuses_a_draft_that_lacks_an_asset(tmp_path: Path) -> None:
    repo, env, origin = _release_setup(tmp_path)
    r = _run(["bash", str(repo / "scripts/release/release.sh"), "1.2.3"], repo, {**env, "FAKE_GH_HIDE": "SHA256SUMS"})
    assert r.returncode == 2 and "stays a draft" in r.stderr
    assert not any(c.startswith("release edit") for c in _release_calls(env))
    assert _remote_tags(env, origin) == []


def test_release_ships_license_files_and_third_party_notices(tmp_path: Path) -> None:
    """Issue #165: the TUI tarball held only dist/ and the k3 binaries shipped bare. The tarball now carries LICENSE,
    NOTICE, LICENSES/ and the notices of its npm packages; THIRD_PARTY_NOTICES.txt beside the binaries adds the Go
    modules and runtime linked into k3. Both are uploaded and listed in SHA256SUMS."""
    repo, env, _ = _release_setup(tmp_path)
    r = _run(["bash", str(repo / "scripts/release/release.sh"), "1.2.3"], repo, env)
    assert r.returncode == 0, r.stdout + r.stderr
    assets = repo / ".k3dev/release/1.2.3/assets"
    with tarfile.open(assets / "k3code-tui-1.2.3.tar.gz") as t:
        names = set(t.getnames())
        tui_notices = t.extractfile("THIRD_PARTY_NOTICES.txt").read().decode()  # type: ignore[union-attr]
        assert t.extractfile("NOTICE").read() == b"k3code NOTICE text\n"  # type: ignore[union-attr]
    assert {"dist", "LICENSE", "NOTICE", "LICENSES/vendored-MIT.txt", "THIRD_PARTY_NOTICES.txt"} <= names
    assert "dep" in tui_notices and "2.0.0" in tui_notices and "dep license text" in tui_notices
    assert "devtool" not in tui_notices  # a dev dependency is not in the bundle
    notices = (assets / "THIRD_PARTY_NOTICES.txt").read_text()
    for needle in ("k3code NOTICE text", "vendored license text", "dep license text"):
        assert needle in notices, needle
    assert "example.com/godep" in notices and "godep license text" in notices
    assert "Go standard library and runtime" in notices and "Go runtime license text" in notices
    assert "Gaurav-Gosain/tuios" not in notices  # k3 itself is k3code's code, under NOTICE
    assert "THIRD_PARTY_NOTICES.txt" in (assets / "SHA256SUMS").read_text()
    create = next(c for c in _release_calls(env) if c.startswith("release create"))
    assert "THIRD_PARTY_NOTICES.txt" in create


def test_release_refuses_a_wheel_without_license_files(tmp_path: Path) -> None:
    repo, env, origin = _release_setup(tmp_path)
    r = _run(["bash", str(repo / "scripts/release/release.sh"), "1.2.3"], repo, {**env, "FAKE_WHEEL_BARE": "1"})
    assert r.returncode == 2
    assert "k3code/LICENSE is missing" in r.stderr and "does not ship LICENSE, NOTICE and LICENSES/" in r.stderr
    assert not any(c.startswith("release create") for c in _release_calls(env))
    assert _remote_tags(env, origin) == []


def test_release_dry_run_describes_the_draft_flow_and_contacts_no_release(tmp_path: Path) -> None:
    repo, env, _ = _release_setup(tmp_path)
    r = _run(["bash", str(repo / "scripts/release/release.sh"), "--dry-run", "--no-check", "1.2.3"], repo, env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "--draft --target" in r.stdout and "release edit v1.2.3 --draft=false" in r.stdout
    assert "git push" not in r.stdout and "git tag" not in r.stdout
    assert [c for c in _release_calls(env) if c.startswith("release")] == []
