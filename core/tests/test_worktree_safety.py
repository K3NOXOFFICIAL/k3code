"""Merges into the user's checkout: serialized per repo, and never destroy a merge someone else started."""

from __future__ import annotations

import asyncio
import contextlib
import subprocess
from pathlib import Path

import pytest

from k3code.reliability import sandbox
from k3code.subagents import worktree as wt
from m1cmd_helpers import git_repo


def sh(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=True).stdout


async def child(repo: Path, cid: str, filename: str, content: str) -> wt.Worktree:
    tree = await wt.create(repo, cid)
    assert tree is not None
    (tree.path / filename).write_text(content)
    assert await wt.commit_all(tree, f"child {cid}")
    return tree


async def test_a_second_merge_does_not_abort_a_merge_in_progress(tmp_path):
    """merge() ran an unconditional `git merge --abort` on failure: with another merge in flight (the user's own
    unfinished merge, a trial another task was testing) it destroyed that merge and reported a bogus conflict."""
    repo = git_repo(tmp_path / "repo")
    a = await child(repo, "a1", "a.txt", "from a\n")
    b = await child(repo, "b1", "b.txt", "from b\n")
    ok, _ = await wt.merge_trial(a)  # a trial merge is open: MERGE_HEAD exists, nothing committed yet
    assert ok and await wt.merge_in_progress(repo)
    ok_b, out_b = await wt.merge(b)
    assert ok_b is False and "already in progress" in out_b
    assert await wt.merge_in_progress(repo), "the open merge was aborted by someone else"
    assert (repo / "a.txt").exists()  # the trial's changes are still in the working tree
    done, _ = await wt.commit_merge(a)
    assert done and not await wt.merge_in_progress(repo)
    ok_b, _ = await wt.merge(b)  # once the first one is finished the second lands
    assert ok_b and (repo / "b.txt").read_text() == "from b\n"


async def test_concurrent_merges_are_serialized_and_both_land(tmp_path):
    repo = git_repo(tmp_path / "repo")
    trees = [await child(repo, f"c{i}", f"f{i}.txt", f"{i}\n") for i in range(4)]
    results = await asyncio.gather(*(wt.merge(t) for t in trees))
    assert all(ok for ok, _ in results), results
    assert sorted(p.name for p in repo.glob("f*.txt")) == [f"f{i}.txt" for i in range(4)]
    assert not await wt.merge_in_progress(repo)
    assert sh(repo, "status", "--porcelain").strip() == ""


async def test_cancelled_merge_leaves_the_checkout_clean(tmp_path):
    repo = git_repo(tmp_path / "repo")
    tree = await child(repo, "x1", "x.txt", "x\n")
    async with wt.repo_lock(repo):  # hold the lock so the merge waits, then cancel it while waiting
        task = asyncio.create_task(wt.merge(tree))
        await asyncio.sleep(0.05)
        task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    assert not await wt.merge_in_progress(repo)
    assert not (repo / "x.txt").exists()


async def test_concurrent_creates_on_one_repo_both_succeed(tmp_path, monkeypatch):
    """Parallel `git worktree add` calls raced on .git/worktrees ("failed to read .../commondir"): a second add read
    a sibling's half-written admin dir. Adds on one repo must run one at a time; the window is widened so the
    overlap is deterministic without the lock."""
    repo = git_repo(tmp_path / "repo")
    real_git = wt.git
    running = peak = 0

    async def tracked(cwd, *args, timeout=60):
        nonlocal running, peak
        if args[:2] != ("worktree", "add"):
            return await real_git(cwd, *args, timeout=timeout)
        running += 1
        peak = max(peak, running)
        try:
            await asyncio.sleep(0.02)
            return await real_git(cwd, *args, timeout=timeout)
        finally:
            running -= 1

    monkeypatch.setattr(wt, "git", tracked)
    made = await asyncio.gather(*(wt.create(repo, f"sa-{i}") for i in range(4)))
    monkeypatch.setattr(wt, "git", real_git)
    assert all(w is not None for w in made) and peak == 1
    listed = sh(repo, "worktree", "list", "--porcelain")
    for w in made:
        assert w.path.is_dir() and f"worktree {w.path.resolve()}" in listed


def linked_worktrees_repo(base: Path) -> tuple[Path, Path]:
    """A repository under ``base`` whose ``.git/worktrees`` links to another folder, with a branch ``side`` to merge.
    Its config makes auto-maintenance prune worktrees every time and in the foreground, so a git command that starts
    it has finished the prune when it returns. Returns the repository and the file in the linked folder."""
    repo, outside = base / "repo", base / "outside"
    repo.mkdir(parents=True)
    env = sandbox.harness_git_env()  # no GIT_* from the environment: git stays in ``repo``

    def run(*args: str) -> str:
        return subprocess.run(["git", *args], cwd=repo, env=env, check=True, capture_output=True, text=True).stdout

    run("init", "-q", "-b", "main")
    assert Path(run("rev-parse", "--absolute-git-dir").strip()) == (repo / ".git").resolve()
    for key, value in {
        "user.name": "T",
        "user.email": "t@example.com",
        "maintenance.auto": "true",
        "maintenance.autoDetach": "false",
        "gc.autoDetach": "false",
        "maintenance.worktree-prune.enabled": "true",
        "maintenance.worktree-prune.auto": "-1",
    }.items():
        run("config", key, value)
    quiet = ("-c", "maintenance.auto=false", "-c", "gc.auto=0")
    run(*quiet, "commit", "-q", "--allow-empty", "-m", "init")
    run("switch", "-q", "-c", "side")
    run(*quiet, "commit", "-q", "--allow-empty", "-m", "side")
    run("switch", "-q", "main")
    victim = outside / "notes" / "keep.txt"
    victim.parent.mkdir(parents=True)
    victim.write_text("keep\n")
    (repo / ".git" / "worktrees").symlink_to(outside, target_is_directory=True)
    return repo, victim


@pytest.mark.parametrize(
    "args",
    [("commit", "-q", "--allow-empty", "-m", "x"), ("merge", "-q", "--no-ff", "-m", "x", "side")],
    ids=["commit", "merge"],
)
async def test_harness_git_starts_no_maintenance_that_prunes_through_a_worktrees_link(tmp_path, args):
    """A commit or merge started ``git maintenance run --auto``, whose worktree prune deleted the contents of the
    folder a planted ``.git/worktrees`` link pointed to."""
    repo, victim = linked_worktrees_repo(tmp_path / "plain")
    subprocess.run(["git", *args], cwd=repo, env=sandbox.harness_git_env(), check=True, capture_output=True)
    if victim.exists():
        pytest.skip("this git's auto-maintenance does not prune worktrees")

    repo, victim = linked_worktrees_repo(tmp_path / "harness")
    rc, out = await wt.git(repo, *args)
    assert rc == 0, out
    assert victim.exists() and victim.read_text() == "keep\n"


def test_harness_git_turns_auto_maintenance_off():
    argv = sandbox.harness_git_argv("commit")
    configs = {argv[i + 1] for i, arg in enumerate(argv) if arg == "-c"}
    assert {"maintenance.auto=false", "gc.auto=0"} <= configs
