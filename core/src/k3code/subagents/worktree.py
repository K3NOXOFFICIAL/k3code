# Vendored from hermes-agent@4127d78da84b1eee105f298979cc57cc7457f98d:tools/subagent_worktree.py (MIT)
# Design port, rewritten (async, k3/<id> branches); no code copied verbatim. See VENDOR.toml.
"""Git worktree isolation for sub-agents: one worktree + branch per child, diff back, merge or leave the branch."""

from __future__ import annotations

import asyncio
import logging
import os
import time
from dataclasses import dataclass, field
from pathlib import Path

from k3code.reliability.sandbox import HARNESS_GIT_DIFF_FLAGS, harness_git_argv, harness_git_env

logger = logging.getLogger("k3code.worktree")

_GIT_ENV = {"GIT_TERMINAL_PROMPT": "0", "GIT_EDITOR": "true"}


async def git(cwd: str | Path, *args: str, timeout: float = 60) -> tuple[int, str]:
    """Run git non-interactively; returns (returncode, text). On success the text is stdout alone, so a value a caller
    parses (a path, a SHA, a directory) is never polluted by a warning git prints on stderr; on a non-zero exit the
    text is stdout then stderr, so an error message keeps its detail (``git merge`` names a CONFLICT on stdout). Never
    raises on a non-zero exit."""
    from k3code.permissions.job_exec import clone_refusal

    if why := clone_refusal(cwd, f"git {args[0] if args else ''}".strip()):
        return 1, why  # a guarded job's clone: the repository there is the job's own writing (permissions.job_exec)
    # harness git: hooks and fsmonitor disabled, scrubbed env (no provider keys reach git)
    proc = await asyncio.create_subprocess_exec(
        *harness_git_argv(*args),
        cwd=str(cwd),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=harness_git_env(_GIT_ENV),
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        return 124, f"git {' '.join(args)} timed out"
    except asyncio.CancelledError:
        proc.kill()  # /stop mid-git: the process must not outlive the turn (a half-done merge, a held index lock)
        await asyncio.shield(proc.wait())
        raise
    rc = proc.returncode or 0
    stdout = out.decode("utf-8", "replace")
    stderr = err.decode("utf-8", "replace")
    return rc, stdout if rc == 0 else stdout + stderr


#: One lock per repository checkout: every merge touches the one shared working tree and index, so two merges (two
#: finishing children, a fan-out merge and a child's own) must never overlap.
_REPO_LOCKS: dict[str, asyncio.Lock] = {}


def repo_lock(repo: str | Path) -> asyncio.Lock:
    return _REPO_LOCKS.setdefault(str(Path(repo).resolve()), asyncio.Lock())


#: One lock per repository for ``git worktree add`` / ``remove``. Concurrent adds raced on the shared
#: ``.git/worktrees`` admin dirs: one add read a sibling's half-written ``commondir``
#: ("fatal: failed to read .git/worktrees/<id>/commondir"). Kept apart from ``_REPO_LOCKS`` so a worktree op never
#: waits on a merge. Keyed per loop too: an asyncio lock binds to the loop it first waits on.
_WORKTREE_LOCKS: dict[str, tuple[asyncio.AbstractEventLoop, asyncio.Lock]] = {}


def worktree_lock(repo: str | Path) -> asyncio.Lock:
    key = str(Path(repo).resolve())
    loop = asyncio.get_running_loop()
    held = _WORKTREE_LOCKS.get(key)
    if held is None or held[0] is not loop:
        held = _WORKTREE_LOCKS[key] = (loop, asyncio.Lock())
    return held[1]


async def merge_in_progress(repo: str | Path) -> bool:
    rc, _ = await git(repo, "rev-parse", "-q", "--verify", "MERGE_HEAD")
    return rc == 0


_BUSY = "a merge is already in progress in this checkout; it was left untouched"

#: How :func:`merge_trial` reports a merge git refused to start (no MERGE_HEAD), e.g. "Your local changes to the
#: following files would be overwritten by merge". Not a conflict between branches: no rework of the child fixes it.
BLOCKED = "the merge did not start: uncommitted changes in the checkout are in the way (not a conflict)"


async def uncommitted(repo: str | Path) -> list[str]:
    """Tracked paths with staged or unstaged changes in the checkout; untracked files do not count."""
    rc, out = await git(repo, "status", "--porcelain", "--untracked-files=no")
    if rc != 0:
        return [out.strip() or "git status failed"]  # cannot tell it is clean: treat it as dirty
    return [line[3:] for line in out.splitlines() if line.strip()]


async def repo_root(path: str | Path) -> Path | None:
    rc, out = await git(path, "rev-parse", "--show-toplevel")
    return Path(out.strip()) if rc == 0 and out.strip() else None


async def worktrees_dir_problem(path: str | Path) -> str | None:
    """Why git must not add or prune worktrees in the repository ``path`` is in, or None when it may: its common dir's
    ``worktrees`` folder is a symlink (or resolves outside the common dir), or an entry in it is a symlink. A sandboxed
    command with ``sandbox.git_writable`` can plant such a link (a killed turn can leave one behind, before the scrub
    ran); ``git worktree prune`` deletes what it finds in the folder that is not a worktree admin dir, ``git worktree
    add`` writes into it, and both would do so in the link's target. Git itself only makes real folders there, so a
    link entry is refused rather than removed: rewriting the repository is not this check's job."""
    rc, out = await git(path, "rev-parse", "--git-common-dir")
    if rc != 0 or not out.strip():
        return None  # not a repository: the git call that follows reports it
    common = Path(path) / out.strip()  # absolute for a linked worktree, relative to ``path`` otherwise
    folder = common / "worktrees"
    try:
        if folder.is_symlink() or (folder.exists() and not folder.resolve().is_relative_to(common.resolve())):
            return f"{folder} is a symlink or leads outside {common}"
        if folder.is_dir():
            for entry in folder.iterdir():
                if entry.is_symlink():
                    return f"{entry} is a symlink"
    except (OSError, RuntimeError):
        return f"{folder} cannot be resolved"
    return None


@dataclass
class Worktree:
    id: str
    repo: Path
    path: Path
    branch: str
    base: str  # commit the branch started from


#: A k3/* branch whose work never merged is kept this long (days since its last commit), then the reaper drops it.
BRANCH_EXPIRY_DAYS = 30
OWNER_SUFFIX = ".owner"


def owner_file(path: Path) -> Path:
    """``<id>.owner`` next to a worktree directory: ``<pid> <start time>`` of the process whose worker uses it."""
    return path.with_name(path.name + OWNER_SUFFIX)


def _proc_start(pid: int) -> str:
    """Field 22 (start time) of /proc/<pid>/stat, "" where there is none. The command name (field 2) may hold spaces
    and ")", so the fields are counted from the last ")"."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_bytes()
    except OSError:
        return ""
    fields = stat.rpartition(b")")[2].split()
    return fields[19].decode() if len(fields) > 19 else ""


def _owner_alive(path: Path) -> bool:
    """The process that created this worktree is still running (a later process with the same pid does not count).
    No owner file (a worktree from before they existed) or an unreadable one means nobody owns it."""
    try:
        pid_text, _, start = owner_file(path).read_text(encoding="utf-8").strip().partition(" ")
        pid = int(pid_text)
    except (OSError, ValueError):
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass  # another user's process: it exists
    return _proc_start(pid) == start


async def create(parent_cwd: str | Path, child_id: str) -> Worktree | None:
    """``git worktree add .k3code/worktrees/<id> -b k3/<id>``; None outside a git repo (the child shares cwd)."""
    root = await repo_root(parent_cwd)
    if root is None:
        return None
    rc, base = await git(root, "rev-parse", "HEAD")
    if rc != 0:  # no commits yet
        return None
    base = base.strip()
    path = root / ".k3code" / "worktrees" / child_id
    branch = f"k3/{child_id}"
    async with worktree_lock(root):  # parallel adds on one repo race on .git/worktrees (see worktree_lock)
        if problem := await worktrees_dir_problem(root):
            raise RuntimeError(f"refusing git worktree add: {problem}")
        k3 = root / ".k3code"
        k3.mkdir(exist_ok=True)
        gi = k3 / ".gitignore"
        if not gi.exists():
            gi.write_text("*\n", encoding="utf-8")  # worktrees/plans/research never show up as untracked
        path.parent.mkdir(exist_ok=True)
        # before the add: a reaper that lists the new worktree must find its owner (see reap)
        owner_file(path).write_text(f"{os.getpid()} {_proc_start(os.getpid())}\n", encoding="utf-8")
        rc, out = await git(root, "worktree", "add", str(path), "-b", branch, base)
    if rc != 0:
        owner_file(path).unlink(missing_ok=True)
        raise RuntimeError(f"git worktree add failed: {out.strip()}")
    return Worktree(child_id, root, path, branch, base)


async def commit_all(wt: Worktree, message: str) -> bool:
    """Commit whatever the child left in its worktree (so the branch carries it). True if a commit was made."""
    await git(wt.path, "add", "-A")
    rc, _ = await git(wt.path, "diff", *HARNESS_GIT_DIFF_FLAGS, "--cached", "--quiet")
    if rc == 0:
        return False
    rc, out = await git(
        wt.path, "-c", "user.name=k3code", "-c", "user.email=k3code@localhost", "commit", "-q", "-m", message
    )
    if rc != 0:
        raise RuntimeError(f"commit in worktree failed: {out.strip()}")
    return True


async def diff(wt: Worktree, limit: int = 200_000) -> str:
    _, out = await git(wt.repo, "diff", *HARNESS_GIT_DIFF_FLAGS, f"{wt.base}...{wt.branch}")
    return out if len(out) <= limit else out[:limit] + "\n[diff truncated]"


async def changed_files(wt: Worktree) -> list[str]:
    """The paths the child's branch changed against its base: what merging it brings into the parent checkout."""
    _, out = await git(wt.repo, "diff", *HARNESS_GIT_DIFF_FLAGS, "--name-only", f"{wt.base}...{wt.branch}")
    return [line for line in out.splitlines() if line.strip()]


async def diff_stat(wt: Worktree) -> str:
    _, out = await git(wt.repo, "diff", *HARNESS_GIT_DIFF_FLAGS, "--stat", f"{wt.base}...{wt.branch}")
    return out.strip()


async def merge(wt: Worktree) -> tuple[bool, str]:
    """Merge the child's branch into the parent checkout. On conflict: abort and leave the branch.

    Serialized per repo, and refuses to start while another merge is in progress: the unconditional ``merge --abort``
    below used to destroy the *other* merge (the user's own, or a trial another task was testing) and the failure
    was reported as a conflict of this child's branch.
    """
    async with repo_lock(wt.repo):
        if await merge_in_progress(wt.repo):
            return False, _BUSY
        try:
            rc, out = await git(
                wt.repo,
                "-c",
                "user.name=k3code",
                "-c",
                "user.email=k3code@localhost",
                "merge",
                "--no-ff",
                "-m",
                f"Merge {wt.branch}",
                wt.branch,
            )
        except asyncio.CancelledError:
            await asyncio.shield(git(wt.repo, "merge", "--abort"))  # ours: leave the checkout as we found it
            raise
        if rc == 0:
            return True, out.strip()
        await git(wt.repo, "merge", "--abort")
        return False, out.strip()


async def remove(wt: Worktree, *, keep_branch: bool) -> None:
    """Drop the worktree directory; delete the branch unless it must survive (conflict)."""
    async with worktree_lock(wt.repo):  # a remove rewrites .git/worktrees while a sibling add may be reading it
        await git(wt.repo, "worktree", "remove", "--force", str(wt.path))
        if not keep_branch:
            await git(wt.repo, "branch", "-D", wt.branch)
        owner_file(wt.path).unlink(missing_ok=True)


async def head_sha(repo: str | Path) -> str:
    """The commit HEAD names, or "" when the repository has no commit yet: an empty answer lets a caller's truthiness
    check ("not head_sha") skip it, instead of the git error text standing in for a SHA."""
    rc, out = await git(repo, "rev-parse", "HEAD")
    return out.strip() if rc == 0 else ""


async def merge_trial(wt: Worktree) -> tuple[bool, str]:
    """Merge the branch into the parent checkout WITHOUT committing, so tests can run on the result.

    On conflict the merge is aborted. Follow with :func:`commit_merge` or :func:`abort_merge`. While a trial is
    open (MERGE_HEAD exists) no other merge starts; it is not aborted by anyone but its owner. A merge git refused
    to start returns :data:`BLOCKED` followed by git's output.
    """
    async with repo_lock(wt.repo):
        if await merge_in_progress(wt.repo):
            return False, _BUSY
        try:
            rc, out = await git(wt.repo, "merge", "--no-ff", "--no-commit", wt.branch)
        except asyncio.CancelledError:
            await asyncio.shield(git(wt.repo, "merge", "--abort"))
            raise
        if rc == 0:
            return True, out.strip()
        if not await merge_in_progress(wt.repo):  # refused before it started: nothing to abort
            return False, f"{BLOCKED}\n{out.strip()}"
        await git(wt.repo, "merge", "--abort")
        return False, out.strip()


async def commit_merge(wt: Worktree, message: str | None = None) -> tuple[bool, str]:
    rc, out = await git(
        wt.repo,
        "-c",
        "user.name=k3code",
        "-c",
        "user.email=k3code@localhost",
        "commit",
        "-q",
        "--no-edit",
        "-m",
        message or f"Merge {wt.branch}",
    )
    if rc != 0 and "nothing to commit" in out:
        return True, out.strip()  # fast-forward-like no-op merge
    return rc == 0, out.strip()


async def abort_merge(wt: Worktree) -> None:
    await git(wt.repo, "merge", "--abort")


async def bring_parent_into(wt: Worktree, parent_sha: str) -> tuple[bool, str]:
    """Merge the parent's current HEAD into the child's worktree. On conflict the markers stay in the tree
    (the child resolves them); returns (clean, output)."""
    rc, out = await git(
        wt.path, "-c", "user.name=k3code", "-c", "user.email=k3code@localhost", "merge", "--no-edit", parent_sha
    )
    return rc == 0, out.strip()


async def conflicted_files(path: str | Path) -> list[str]:
    _, out = await git(path, "diff", *HARNESS_GIT_DIFF_FLAGS, "--name-only", "--diff-filter=U")
    return [x for x in out.splitlines() if x.strip()]


@dataclass
class Leftovers:
    """What fan-out and sub-agent workers left in a repository that no running process owns (:func:`scan` lists it,
    :func:`reap` removes it and returns what it removed)."""

    repo: Path
    worktrees: list[Worktree] = field(default_factory=list)  # k3 worktrees whose process is gone
    merged: list[str] = field(default_factory=list)  # k3/* branches without a worktree whose work is already in HEAD
    expired: list[tuple[str, str]] = field(default_factory=list)  # (branch, tip sha): unmerged, older than the limit
    unmerged: list[str] = field(default_factory=list)  # k3/* branches kept: work not merged yet, not old enough


async def _worktree_list(path: str | Path) -> list[tuple[Path, str]] | None:
    """``(directory, branch ref)`` of every worktree of the repository ``path`` is in, main checkout first."""
    rc, out = await git(path, "worktree", "list", "--porcelain")
    if rc != 0:
        return None
    entries: list[tuple[Path, str]] = []
    for block in out.strip().split("\n\n"):
        fields = dict(line.partition(" ")[::2] for line in block.splitlines())
        if "bare" in fields:
            return None
        if "worktree" in fields:
            entries.append((Path(fields["worktree"]), fields.get("branch", "")))
    return entries or None


def _is_workers_checkout(path: Path, ref: str) -> bool:
    """``.k3code/worktrees/<id>`` on ``k3/<id>``: what :func:`create` makes. A checkout that /branch --worktree made
    sits in the same directory, but on the user's branch, so it never matches."""
    branch = ref.removeprefix("refs/heads/")
    return (
        branch.startswith("k3/")
        and path.name == branch.removeprefix("k3/")
        and path.parent.name == "worktrees"
        and path.parent.parent.name == ".k3code"
    )


async def scan(path: str | Path, *, expire_days: float = BRANCH_EXPIRY_DAYS) -> Leftovers | None:
    """List the orphans in the repository ``path`` is in (None outside one); changes nothing."""
    entries = await _worktree_list(path)
    if entries is None:
        return None
    found = Leftovers(repo=entries[0][0])
    held = {ref.removeprefix("refs/heads/") for _, ref in entries}  # a checked-out branch is in use, whoever owns it
    for tree, ref in entries[1:]:
        # inside the repo: the worktree list is data from .git, and nothing outside this repo is removed on its say-so
        inside = tree.is_dir() and not tree.is_symlink() and tree.resolve().is_relative_to(found.repo.resolve())
        if inside and _is_workers_checkout(tree, ref) and not _owner_alive(tree):
            branch = ref.removeprefix("refs/heads/")
            found.worktrees.append(Worktree(tree.name, found.repo, tree, branch, ""))
    _, merged_out = await git(
        found.repo, "for-each-ref", "--merged=HEAD", "--format=%(refname:short)", "refs/heads/k3/"
    )
    merged = set(merged_out.split())
    _, refs_out = await git(
        found.repo, "for-each-ref", "--format=%(refname:short) %(objectname) %(committerdate:unix)", "refs/heads/k3/"
    )
    now = time.time()
    for line in refs_out.splitlines():
        name, sha, stamp = line.split()
        if name in held:
            continue
        if name in merged:
            found.merged.append(name)
        elif now - int(stamp) > expire_days * 86400:
            found.expired.append((name, sha))
        else:
            found.unmerged.append(name)
    return found


async def reap(path: str | Path, *, expire_days: float = BRANCH_EXPIRY_DAYS) -> Leftovers | None:
    """Remove what :func:`scan` finds in the repository ``path`` is in; returns what was removed (None outside a repo,
    and when its ``worktrees`` folder is a link: see :func:`worktrees_dir_problem`).

    A worker's process dying (a crash, a kill, a reboot) skips the cleanup that follows its turn, so its checkout
    and branch stayed forever. The checkout goes, but what it held is committed to its branch first, and a branch
    with work on it is kept until it is ``expire_days`` old; the tip of an expired one is returned (and logged) so
    ``git branch <name> <sha>`` brings it back. A branch already merged into HEAD has nothing to lose.
    """
    if problem := await worktrees_dir_problem(path):
        logger.warning("not reaping in %s: %s", path, problem)
        return None
    found = await scan(path, expire_days=expire_days)
    if found is None:
        return None
    done: list[Worktree] = []
    for tree in found.worktrees:
        try:
            await commit_all(tree, f"k3code: what {tree.id} left when its process died")
            await remove(tree, keep_branch=True)
        except Exception:  # noqa: BLE001 - one stuck checkout must not keep the rest from being reaped
            logger.warning("could not reap the worktree %s", tree.path, exc_info=True)
            continue
        logger.info("reaped the worktree of %s (its work is on %s)", tree.id, tree.branch)
        done.append(tree)
    # under the lock a session in this process cannot be between `git worktree add`'s branch and its checkout
    async with worktree_lock(found.repo):
        await git(found.repo, "worktree", "prune")  # entries whose directory is gone
        rest = await scan(path, expire_days=expire_days)  # the reaped workers' branches are plain branches now
        if rest is None:
            return found
        for name in rest.merged:
            await git(found.repo, "branch", "-d", name)  # -d: git itself refuses a branch that is not merged
        for name, sha in rest.expired:
            logger.info("expired the branch %s (tip %s)", name, sha)
            await git(found.repo, "branch", "-D", name)
    rest.worktrees = done
    return rest
