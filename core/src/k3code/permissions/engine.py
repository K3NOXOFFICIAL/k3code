"""Modes plus the central decide() entry point.

Modes: ``default`` (ask edits + non-allowlisted bash), ``accept-edits``
(edits allowed, bash asks), ``plan`` (read-only + ``exit_plan``), ``auto``
(everything not denied allowed, side effects logged), ``yolo`` (everything
except hardline and the edits of protected files, see :func:`protected_path`, which always ask, as do the reads of the
credential stores and dot folders of ``$HOME`` that a root covers, see :func:`_decide_path`).
"""

from __future__ import annotations

import fnmatch
import functools
import itertools
import math
import os
import re
import shlex
import string
import sys
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field, replace
from enum import StrEnum
from fractions import Fraction
from pathlib import Path
from typing import TYPE_CHECKING, Literal, NamedTuple

import httpx

from k3code import paths
from k3code.net_guard import literal_refused

from . import hardline, wildcard
from .rules import Action, Rule, _mcp_readings, _whole_only, evaluate, mcp_as_qualified, merge

if TYPE_CHECKING:
    from k3code.mcpclient import McpToolInfo


class PermissionMode(StrEnum):
    DEFAULT = "default"
    ACCEPT_EDITS = "accept-edits"
    PLAN = "plan"
    AUTO = "auto"
    YOLO = "yolo"
    # Legacy M0 aliases (kept so old configs keep working).
    ASK = "default"
    AUTO_EDIT = "accept-edits"

    @classmethod
    def _missing_(cls, value: object) -> PermissionMode | None:
        if not isinstance(value, str):
            return None
        legacy = {"ask": "default", "auto-edit": "accept-edits", "auto_edit": "accept-edits"}
        normalized = value.strip().lower()
        target = legacy.get(normalized) or normalized.replace("_", "-")
        for member in cls:
            if member.value == target:
                return member
        return None


class InvalidPermissionMode(ValueError):
    """A configured permission mode that is not a known name (a usage error for the CLI, a reply for the gateway)."""


def permission_mode_from_config(key: str, value: str) -> PermissionMode:
    """The PermissionMode for a config string; an unknown value raises InvalidPermissionMode naming the key."""
    try:
        return PermissionMode(value)
    except ValueError:
        raise InvalidPermissionMode(
            f"{key} {value!r} is not one of: default, accept-edits, plan, auto, yolo (or ask, auto-edit) "
            f"(set in config.yaml or K3CODE_{key.upper()})"
        ) from None


#: Builtin read-only bash allowlist: safe to run without asking, in every mode but plan. It covers the project only
#: (see _voids_allow: an argument outside the roots, a redirect or a substitution asks), and the flags of these commands
#: that are not known to be safe ask (_READONLY_OPTS, checked on the argv by _readonly_argv_ok; BUILTIN_BASH_ASK names
#: the best-known ones as patterns).
#: ``env``/``printenv`` are not here: they print the secrets in the environment.
#: ``systemctl``/``journalctl`` are here with their query verbs and options only (see _readonly_argv_ok): they print
#: unit state, unit files and logs, which can hold what a unit or a program wrote there. The Bash tool has no tty, so
#: neither starts its pager (``less``, which can run commands).
BUILTIN_BASH_ALLOW = [
    "ls *",
    "cat *",
    "head *",
    "tail *",
    "wc *",
    "grep *",
    "rg *",
    "find *",
    "tree *",
    "file *",
    "stat *",
    "du *",
    "df *",
    "pwd *",
    "which *",
    "type *",
    "command -v *",
    "command -V *",
    "whoami",
    "id *",
    "uname *",
    "date *",
    "sort *",
    "uniq *",
    "cut *",
    "tr *",
    "jq *",
    "yq *",
    "diff *",
    "cmp *",
    "sha256sum *",
    "sha1sum *",
    "sha512sum *",
    "md5sum *",
    "basename *",
    "dirname *",
    "realpath *",
    "readlink *",
    "findmnt *",
    "lsblk *",
    "ip *",
    "ss *",
    "nvidia-smi *",
    "systemctl *",
    "journalctl *",
    "free *",
    "uptime *",
    "ps *",
    "top *",
    "lscpu *",
    "lsusb *",
    "lspci *",
    "sensors *",
    "hostname *",
    "git status *",
    "git diff *",
    "git log *",
    "git show *",
    "git branch *",
    "git tag *",
    "git remote",
    "git remote -v",
    "git remote --verbose",
    "git remote get-url *",
    "git rev-parse *",
    "git blame *",
    "git ls-files *",
    "git describe *",
    # not `git grep` or `git cat-file`: they print what a tracked dotenv holds without naming it (`git grep -h -e .`,
    # `git cat-file -p SHA`), so no secret-path check sees the read; nor `git cherry` (its patch ids read the blobs a
    # partial clone fetches) or `pip list` (it asks the index for a newer pip and writes the answer to its cache). No
    # pip at all: it starts Python, whose site setup runs every .pth file and sitecustomize the project can plant
    "git stash list *",
    "git stash show *",
    "git reflog *",
    "git shortlog *",
    "git ls-tree *",
    "git for-each-ref *",
    "git merge-base *",
    "git rev-list *",
    "git name-rev *",
    "git count-objects *",
    "git show-ref *",
    "git config --get *",
    "docker ps *",
    "docker images *",
    "docker version *",
    "python --version",
    "python3 --version",
    "node --version",
    "go version",
    "cargo --version",
    # B1b: text and binary viewers. They print to stdout only (``xxd`` with one operand, see _viewer_ok); none takes
    # an option that writes or runs something unless _READONLY_OPTS lists it, and it lists none.
    "xxd *",
    "od *",
    "hexdump *",
    "strings *",
    "nl *",
    "tac *",
    "rev *",
    "column *",
    "paste *",
    "comm *",
    "join *",
    "fold *",
    "fmt *",
    "expand *",
    "unexpand *",
    "base64 *",
    "seq *",
    "nproc *",
    "getconf *",
    "arch *",
    # job B1a: shell builtins that only print, test or wait. Their options are checked like every other builtin's
    # (_READONLY_OPTS; ``printf -v`` assigns a variable and asks), ``test``/``[`` and ``sleep`` by _shell_builtin_ok
    "echo *",
    "printf *",
    "true *",
    "false *",
    ": *",
    "test *",
    "[ *",
    "sleep *",
    # job B2: sed and awk run only a script _sed_scripts / _awk_program read in full: no in-place edit, no script file,
    # no w/e/r command, no system(), pipe, redirect or getline (see _readonly_argv_ok)
    "sed *",
    "awk *",
    "gawk *",
    "mawk *",
    # job B3: `cd` into a directory inside the roots only (_cd_ok); the argument checks of the commands after it
    # judge their paths from where it went (_sub_dirs)
    "cd *",
]

#: The builtin-allowed programs whose behaviour depends on config in the directory they start in (a git repository
#: found from there, a go.mod/rust-toolchain.toml/.python-version/package.json pin a toolchain or version manager runs
#: or downloads): allowed only in the session directory, never after a ``cd`` (_voids_allow).
_DIR_CONFIG_PROGRAMS = frozenset({"git", "go", "cargo", "python", "python3", "node"})

#: ``rg --pre CMD`` runs CMD on every file; ``git diff|log --output=FILE`` writes FILE; ``--ext-diff``/``--textconv``
#: run configured external programs; ``find -exec``/``-delete``/``-fprint``, ``sort -o``, ``tree -o``, ``file -C``
#: run or write; ``date -s`` sets the clock; ``git branch``/``git tag`` with these flags change refs. Longer patterns
#: win, so these ask over the allows above (and over a shorter user allow). _readonly_argv_ok also catches the
#: spellings a pattern cannot see (``sort -uo f``, ``"-exec"``, ``--out=f``, ``git branch new``, ``jq -n env``).
#: ``git grep -O``/``--open-files-in-pager`` runs its value as the pager, ``git cat-file --filters`` the configured
#: filters; ``git stash show``/``git reflog`` take the diff options of ``git show``.
BUILTIN_BASH_ASK = [
    "rg* --pre*",
    "rg* --hostname-bin*",
    "git diff* --output*",
    "git log* --output*",
    "git show* --output*",
    "git diff* --ext-diff*",
    "git diff* --textconv*",
    "git log* --ext-diff*",
    "git log* --textconv*",
    "git show* --ext-diff*",
    "git show* --textconv*",
    "git blame* --textconv*",
    *(f"git {sub}* {o}*" for sub in ("stash", "reflog") for o in ("--output", "--ext-diff", "--textconv")),
    "git grep* -O*",
    "git grep* --op*",
    "git grep* --textconv*",
    "git cat-file* --textconv*",
    "git cat-file* --filters*",
    "find* -exec*",
    "find* -ok*",
    "find* -delete*",
    "find* -fprint*",
    "find* -fls*",
    "sort* -o*",
    "sort* --output*",
    "sort* --compress-program*",
    "tree* -o*",
    "file* -C*",
    "file* --compile*",
    "date* -s*",
    "date* --set*",
    "diff* --output*",
    "jq* -f*",
    "jq* --from-file*",
    "jq* -L*",
    "yq* -i*",
    "yq* --inplace*",
    "yq* --in-place*",
    "yq* -s*",
    "yq* --split-exp*",
    *(f"git branch* {f}*" for f in ("-d", "-D", "-m", "-M", "-c", "-C", "-f", "-u", "-t")),
    *(f"git branch* {f}*" for f in ("--delete", "--move", "--copy", "--force", "--set-upstream", "--unset-upstream")),
    *(f"git branch* {f}*" for f in ("--edit-description", "--track", "--create-reflog")),
    *(f"git tag* {f}*" for f in ("-d", "-a", "-s", "-f", "-m", "-F", "-u", "-e")),
    *(f"git tag* {f}*" for f in ("--delete", "--annotate", "--sign", "--force", "--message", "--file", "--edit")),
    "git tag* --local-user*",
    # job B2: the best-known spellings of a sed in-place edit or script file and of an awk program file, include or
    # extension; _sed_scripts and _awk_program catch every other one (``-ni``, ``--in=x``, ``-i.bak``, ``--fi=x``)
    "sed* -i*",
    "sed* --in-place*",
    "sed* -f*",
    "sed* --file*",
    *(f"{awk}* {f}*" for awk in ("awk", "gawk", "mawk") for f in ("-f", "--file", "-i", "--include", "-l", "--load")),
    *(f"{awk}* {f}*" for awk in ("awk", "gawk", "mawk") for f in ("-e", "--source", "-E", "--exec", "-W")),
]

#: The builtin read-only programs a session started in ``$HOME`` runs without a person (see :func:`home_read_only`):
#: they print only what is named on the command line (a named credential file is refused first). Not the tree walkers
#: ``rg``/``tree``/``du`` (``rg`` prints every match below ``$HOME``), and not ``jq``/``yq`` (a program). ``find`` is
#: here, but only without the primaries that run a program, delete or write a file (see :data:`_HOME_FIND_RISKY`): on
#: its own it lists names, which the sandbox credential masking already covers.
_HOME_READERS = frozenset(
    {"ls", "cat", "head", "tail", "wc", "grep", "file", "stat", "df", "pwd", "which", "type", "command", "whoami"}
    | {"id", "uname", "date", "sort", "uniq", "cut", "tr", "diff", "cmp", "basename", "dirname", "realpath", "find"}
    | {"readlink", "sha256sum", "sha1sum", "sha512sum", "md5sum", "git"}
)
#: Characters that only the shell may act on, forbidden *outside* quotes in a home-reader command: a glob/brace
#: (expands to paths, possibly a hidden ``.env``), ``~`` (home expansion), ``$``/backtick (variable or substitution),
#: ``\`` (escape), a redirect or a comment. Inside quotes these are literal and reach the program unchanged.
_HOME_SHELL_CHARS = frozenset("*?[]{}~$`\\<>#")
#: A path component that starts with a dot (``.config``, ``..x``), not the ``.`` and ``..`` steps.
_DOT_SEGMENT = re.compile(r"(?:^|/)\.(?!\.?(?:/|$))")
#: The options that make a reader walk or dump a directory tree: (short letters, long options; GNU getopt takes any
#: unambiguous prefix of a long one). ``git diff --no-index DIR other`` dumps two trees.
_HOME_RECURSIVE: dict[str, tuple[str, tuple[str, ...]]] = {
    "ls": ("R", ("recursive",)),
    "grep": ("rRd", ("recursive", "dereference-recursive", "directories")),
    "diff": ("r", ("recursive",)),
    "git": ("", ("no-index",)),
}
#: ``find`` primaries that run a program, delete or write a file: with any of these ``find`` is not read-only. (The
#: builtin allowlist already asks for them, as for every primary :data:`_READONLY_OPTS` does not list; this is the
#: second check of the home sandbox.)
_HOME_FIND_RISKY = frozenset(
    {"-exec", "-execdir", "-ok", "-okdir", "-delete", "-fprint", "-fprint0", "-fprintf", "-fls"}
)
#: git subcommands that print file contents (a $HOME repo tracking dotenv or .bashrc would show them unprompted), the
#: ones whose ``-p`` does (``git log``, ``git reflog``, ``git stash list``), and the options that turn them into a
#: patch dump. A long option matches a name it abbreviates (``--pat``) or one it extends (``--patch-with-stat``,
#: ``--unified=3``, ``--diff-merges=on``). The longs are _HOME_GIT_PATCH_LONG, below _GIT_LOG_READS_CONTENT. The
#: shorts: a patch (-p/-u/-c/-U), a search through it (-S/-G), rename scoring (-M/-C/-B), a line range's hunks (-L).
_HOME_GIT_CONTENT = frozenset({"show", "diff", "blame", "cat-file", "grep"})
_HOME_GIT_LOGS = frozenset({"log", "reflog", "stash"})
_HOME_GIT_PATCH_SHORT = "pucUSGMCBL"


def _home_split(sub: str) -> list[str] | None:
    """Split a simple command into its words for :func:`home_read_only`, quote-aware. Single-quoted spans are literal;
    double-quoted spans are literal too, but only when they hold no ``$``, backtick or backslash (those would expand or
    escape). A ``$``, backtick, glob, brace, ``~``, backslash, redirect or comment *outside* quotes is something only
    the shell acts on, so the words we would check are not the words that run: the command is rejected (None). Returns
    the words with their quotes removed (the literal text that reaches the program), so a quoted glob such as
    ``'*.py'`` is a plain argument, never a path expansion."""
    words: list[str] = []
    cur: list[str] = []
    in_word = False
    i, n = 0, len(sub)
    while i < n:
        c = sub[i]
        if c in " \t":
            if in_word:
                words.append("".join(cur))
                cur, in_word = [], False
            i += 1
            continue
        in_word = True
        if c in ";|&":  # a separator should have been split by parse(); treat it as unparseable here
            return None
        if c == "'":
            j = sub.find("'", i + 1)
            if j < 0:
                return None  # unterminated
            cur.append(sub[i + 1 : j])
            i = j + 1
            continue
        if c == '"':
            j = i + 1
            while j < n and sub[j] != '"':
                j += 1
            if j >= n:
                return None  # unterminated
            inner = sub[i + 1 : j]
            if any(ch in inner for ch in "$`\\"):
                return None  # a variable, substitution or escape: the running word is not what is written
            cur.append(inner)
            i = j + 1
            continue
        if c in _HOME_SHELL_CHARS:
            return None  # a glob, ~, $, backtick, escape, redirect or comment outside quotes
        cur.append(c)
        i += 1
    if in_word:
        words.append("".join(cur))
    return words


def home_read_only(command: str) -> bool:
    """``command`` may run without a person in the read-only ``$HOME`` sandbox of a session started in the home
    directory: every part is a plain, non-recursive reader of :data:`_HOME_READERS`. Dotenv files lie anywhere below
    ``$HOME`` and the sandbox cannot hide them all, so nothing that walks a tree (``grep -r``, ``rg``, ``ls -R``,
    ``diff -r``, ``find -exec/-delete/...``) or expands a glob (``cat */.env``) qualifies; an explicitly named
    credential file is refused by :func:`decide` first. Credential stores sit in dot folders no list names in full
    (``~/.config/git/credentials``, ``~/.cache/huggingface/token``), so no argument may have a dot-segment, nor an
    option a dot at all (``--file=.x``, ``-f.x``). Quoted literal arguments are allowed (a single-quoted span never
    expands; a double-quoted span with no ``$``/backtick/backslash is literal too), so ``grep -n 'foo bar' notes`` and
    ``find . -name '*.py'`` run without a prompt -- the quoted glob is passed to the program, not expanded by the
    shell. An unquoted glob or ``$`` still asks. Over-matching only costs a prompt."""
    parsed = hardline.parse(command)
    if not parsed.subs or parsed.nested or parsed.children or parsed.unterminated:
        return False
    for sub in parsed.subs:
        words = _home_split(sub)
        if not words or words[0] not in _HOME_READERS:
            return False
        letters, longs = _HOME_RECURSIVE.get(words[0], ("", ()))
        if words[0] == "find" and any(w in _HOME_FIND_RISKY for w in words[1:]):
            return False
        if words[0] == "git":
            if any(word in _HOME_GIT_CONTENT for word in words[1:]):
                return False
            if not _HOME_GIT_LOGS.isdisjoint(words[1:]) and any(
                (
                    word.startswith("--")
                    and any(
                        full.startswith(given) or given.startswith(full)
                        for given in (word[2:].split("=", 1)[0],)
                        for full in _HOME_GIT_PATCH_LONG
                    )
                )
                or (
                    word.startswith("-")
                    and not word.startswith("--")
                    and any(c in word[1:] for c in _HOME_GIT_PATCH_SHORT)
                )
                for word in words[1:]
            ):
                return False
        for word in words[1:]:
            if ("." in word) if word.startswith("-") else bool(_DOT_SEGMENT.search(word)):
                return False
            if word.startswith("--"):
                name = word[2:].split("=", 1)[0]
                if any(full.startswith(name) for full in longs):
                    return False
            elif word.startswith("-") and any(ch in word[1:] for ch in letters):
                return False
    return True


#: Test, build and lint commands that run without asking in accept-edits and auto mode, and only there: they run the
#: project's code, so the decision carries ``sandbox_only`` and the agent loop runs them in the bwrap sandbox, or asks
#: when the sandbox cannot contain them (no usable bwrap, a root it refuses such as ``$HOME``). Like the read-only
#: allowlist they cover the project only (an argument outside the roots, a redirect or a substitution asks).
BUILTIN_SANDBOXED_ALLOW = [
    "pytest *",
    "python -m pytest *",
    "python3 -m pytest *",
    "uv run pytest *",
    "uv run ruff *",
    "uv run mypy *",
    *(f"{pm} test *" for pm in ("npm", "pnpm", "yarn")),
    *(f"{pm} run {s} *" for pm in ("npm", "pnpm", "yarn") for s in ("test", "lint", "build")),
    *(f"{pm} {s} *" for pm in ("pnpm", "yarn") for s in ("lint", "build")),
    *(f"npx {t} *" for t in ("tsc", "eslint", "vitest", "jest")),
    *(f"go {s} *" for s in ("test", "build", "vet")),
    *(f"cargo {s} *" for s in ("test", "build", "check", "clippy")),
    *(f"make {s} *" for s in ("test", "check", "lint")),
    "ruff *",
    "mypy *",
    "eslint *",
    "tsc *",
]
#: The modes BUILTIN_SANDBOXED_ALLOW applies in.
SANDBOXED_ALLOW_MODES = frozenset({"accept-edits", "auto"})
_SANDBOXED = frozenset(BUILTIN_SANDBOXED_ALLOW)

#: bash_output / bash_kill only reach background jobs of the calling session (the job registry enforces it); starting
#: one is ``bash`` with ``background: true`` and goes through the bash decision like any command.
PURE_TOOLS = frozenset(
    {
        "read",
        "grep",
        "glob",
        "todo",
        "skill",
        "mcp_tool_search",
        "task",
        "task_result",
        "bash_output",
        "bash_kill",
        "advisor",
        # asks the user (ask_user.py) and changes nothing: a prompt to approve asking a question would be a second one
        "ask_user_question",
        # reads the web through SearXNG, DuckDuckGo or a connected MCP search tool and changes nothing: no prompt in
        # any mode, plan included (a user/project/session rule still decides, see _builtin_defaults_cached)
        "web_search",
    }
)
#: Tools that read one URL (research/tools.py). A public host is read without a prompt; see _decide_web.
WEB_URL_TOOLS = frozenset({"web_fetch", "web_browse"})
EDIT_TOOLS = frozenset({"write", "edit"})
READ_TOOLS = frozenset({"read", "grep", "glob"})  # path-taking read-only tools
EXIT_PLAN_TOOL = "exit_plan"
SUDO_TOOL = "sudo_run"  # runs a command as root, outside the sandbox (k3code.sudo_run)
#: A self-paced /loop tick's own tool (automation/server_runner.py): it sets when the loop's prompt runs again.
SCHEDULE_NEXT_TOOL = "schedule_next"
PLAN_MSG = "Plan mode is read-only; present the plan with exit_plan."


@dataclass
class Decision:
    """Outcome of decide(): what to do + what to show the user."""

    action: Action  # allow | ask | deny
    message: str | None = None  # denial reason (deny) or prompt hint (ask)
    patterns: list[str] = field(default_factory=list)  # evaluated patterns
    rule: Rule | None = None  # winning rule (or synthetic default)
    hardline: str | None = None  # hardline rule name, if denied by hardline
    auto_allowed: bool = False  # mode auto-allowed a would-be ask (log me)
    #: an ask that auto mode must not convert: a human answers it, an unattended run treats it as a deny
    needs_human: bool = False
    #: an ask that no mode and no rule converts, yolo included (see protected_path); headless it is a deny
    always_ask: bool = False
    #: an allow that holds only inside the sandbox (BUILTIN_SANDBOXED_ALLOW): the caller runs the command sandboxed,
    #: or asks when the sandbox cannot contain it
    sandbox_only: bool = False
    #: an allow that a user/project/session rule grants for every part of a bash command; ``rule`` names one part only
    user_allowed: bool = False


@functools.lru_cache(maxsize=8)
def _builtin_defaults_cached(mode_value: str | None) -> tuple[Rule, ...]:
    """Builtin ruleset built once per mode: decide() rebuilt ~100 Rule objects on every call."""
    rules: list[Rule] = [Rule(tool=t, pattern="*", action="allow") for t in sorted(PURE_TOOLS - READ_TOOLS)]
    rules += [Rule(tool="bash", pattern=p, action="allow") for p in BUILTIN_BASH_ALLOW]
    if mode_value is not None and mode_value in SANDBOXED_ALLOW_MODES:
        rules += [Rule(tool="bash", pattern=p, action="allow") for p in BUILTIN_SANDBOXED_ALLOW]
    # Flags that make an allowed read-only command execute or write something: longer patterns win, so these ask.
    rules += [Rule(tool="bash", pattern=p, action="ask") for p in BUILTIN_BASH_ASK]
    rules.append(Rule(tool=EXIT_PLAN_TOOL, pattern="*", action="allow"))
    return tuple(rules)


def builtin_defaults(mode: PermissionMode | str | None = None) -> list[Rule]:
    """Builtin ruleset: pure tools + safe bash allow, writes/other bash ask. In accept-edits and auto mode the test,
    build and lint commands of BUILTIN_SANDBOXED_ALLOW are allowed too (sandboxed, see Decision.sandbox_only)."""
    mode_value = None if mode is None else PermissionMode(mode).value
    return list(_builtin_defaults_cached(mode_value))


_RANK: dict[str, int] = {"allow": 1, "ask": 2, "deny": 3}


def _norm(path: str | Path) -> str:
    return os.path.normpath(hardline.expand_user(str(path)))


def _real(path: str) -> str:
    """``os.path.realpath(path)``, but a NUL byte (or other OS-rejected path) in attacker-controlled input must
    reach a decision, not a crash: fall back to the normalized path so callers still get a comparable string.
    Containment checks (:func:`_inside`) must not treat this fallback as a resolved path; use :func:`_real_strict`
    there instead."""
    try:
        return os.path.realpath(path)
    except (OSError, ValueError):
        return os.path.normpath(path)


def _real_strict(path: str) -> str | None:
    """Like :func:`_real`, but a path the OS refuses (a NUL byte, say) resolves to ``None`` instead of a lexical
    guess: a containment check that cannot resolve a path must fail closed (not inside), never fail open by
    comparing an un-resolved string that happens to share a prefix with a root."""
    try:
        return os.path.realpath(path)
    except (OSError, ValueError):
        return None


def _abs(raw: str, cwd: str) -> str:
    p = hardline.expand_user(raw or ".")
    return os.path.normpath(p if os.path.isabs(p) else os.path.join(cwd, p))


def _abs_forms(raw: str, cwd: str) -> list[str]:
    """``raw`` from ``cwd`` as _abs spells it and, for a word with a ``..`` in it, as the kernel opens it: the kernel
    follows a link before the ``..`` after it (``dl/../x`` with ``dl -> /out/d`` is ``/out/x``), normpath drops both
    and gives ``cwd/x``. A check passes only if every form does. One realpath, only for a word that goes up."""
    p = hardline.expand_user(raw or ".")
    forms = [_abs(raw, cwd)]
    if ".." in p.split("/"):
        forms.append(_real(p if os.path.isabs(p) else os.path.join(cwd, p)))
    return forms


def _inside(path: str, roots: list[str]) -> bool:
    """``path`` lies under one of ``roots``, after resolving symlinks on both sides: a lexical check let
    ``proj/docs -> ../outside`` turn a write to ``docs/x`` into a write outside the project. A path that does not
    exist yet resolves through its nearest existing parent (realpath keeps the missing remainder as is). A path (or
    root) the OS refuses to resolve is never "inside": see :func:`_real_strict`."""
    real = _real_strict(path)
    if real is None:
        return False
    real_roots = [r for r in (_real_strict(root) for root in roots) if r is not None]
    return any(real == r or real.startswith(r.rstrip("/") + "/") for r in real_roots)


#: Files the edit tools never change without a person, in any mode and whatever the rules say: git runs them (hooks, a
#: ``filter`` or ``diff`` driver or ``core.fsmonitor`` in a git config, ``.gitattributes`` choosing the driver, the
#: ``.git`` FILE of a linked worktree naming its git directory), direnv runs ``.envrc`` on the next ``cd``, husky its
#: hooks on the next commit, and ``.k3code/config*`` sets permission rules and hooks. ``write`` and ``edit`` run in the
#: daemon, outside the sandbox, and the harness's own git runs there too (scope classification, worktrees).
#: Matched at any depth and case-insensitively; ``.git`` stands for everything under it. The state directory
#: ``$K3CODE_HOME`` is protected whole, under whatever name, see :func:`k3code_state`.
_PROTECTED = re.compile(
    r"(?:^|/)(?:\.git|\.gitattributes|\.gitmodules|\.envrc|\.husky|\.k3code/config[^/]*)(?:/|$)", re.IGNORECASE
)
#: The same in the home directory: shell startup files, user git config, fish config (``$HOME`` secret dirs such as
#: ``~/.ssh`` come from _secret_dirs).
_HOME_PROTECTED = (
    ".bashrc",
    ".bash_profile",
    ".bash_login",
    ".bash_logout",
    ".profile",
    ".zshrc",
    ".zshenv",
    ".zprofile",
    ".zlogin",
    ".zlogout",
    ".kshrc",
    ".cshrc",
    ".tcshrc",
    ".login",
    ".gitconfig",
    ".config/git",
    ".config/fish",
)


def k3code_state(path: str) -> bool:
    """``path`` (absolute) is ``$K3CODE_HOME`` (resolved, whatever its name) or lies inside it: the trust store, the
    memory files, user skills, output styles and overlays that the next session loads as its own instructions.
    Compared on the path as written and on its realpath against the directory as set and as resolved, case-insensitively
    as the other guarded paths are. k3code's own writers do not go through ``decide``."""
    state = paths.home()
    guarded = [os.path.normpath(state), _real(state)]
    guarded = [g.casefold().rstrip(os.sep) for g in dict.fromkeys(guarded)]
    for p in dict.fromkeys((os.path.normpath(path), _real(path))):
        low = p.casefold()
        if any(low == g or low.startswith(g + os.sep) for g in guarded):
            return True
    return False


def _install_roots() -> list[str]:
    """What the next start of k3code runs, as paths: the install root (``K3CODE_DATA``, and the one the running
    process's own virtualenv sits in: ``<data>/current/venv`` or ``<data>/versions/<ver>/venv``, so a process that
    lacks the setting the install was made with still finds it); the ``k3code``, ``k3``, ``uv`` and ``uvx`` links and
    programs in ``<prefix>/bin`` (``<data>`` is ``<prefix>/share/k3code``; also ``~/.local/bin`` and ``K3_BIN_DIR``),
    of which the updater runs ``uv`` without the sandbox; and what shapes the systemd user unit and the environment
    it starts in. systemd applies a drop-in from any of its unit directories and reads ``user.conf``, ``environment.d``
    and the ``*.wants`` links next to the units, so the whole ``systemd`` and ``environment.d`` folders are guarded, in
    the default place and under ``XDG_CONFIG_HOME`` / ``XDG_DATA_HOME`` (the daemon and the user manager may not agree
    on those), and ``$XDG_RUNTIME_DIR/systemd``."""
    datas = [paths.data_dir()]
    for venv in dict.fromkeys((Path(sys.prefix), Path(os.path.realpath(sys.prefix)))):
        if venv.name != "venv":
            continue  # a dev checkout's own environment is a project file, not an install
        if venv.parent.name == "current":
            datas.append(venv.parent.parent)
        elif venv.parent.parent.name == "versions":
            datas.append(venv.parent.parent.parent)
    bins = [Path.home() / ".local" / "bin"]
    bins += [d.parent.parent / "bin" for d in datas if d.parent.name == "share"]
    if explicit := os.environ.get("K3_BIN_DIR"):
        bins.append(Path(explicit).expanduser())
    config = [Path.home() / ".config", *_xdg("XDG_CONFIG_HOME")]
    share = [Path.home() / ".local" / "share", *_xdg("XDG_DATA_HOME")]
    out = [*datas, *(b / n for b in bins for n in ("k3code", "k3", "uv", "uvx"))]
    out += [c / n for c in config for n in ("systemd", "environment.d")]
    out += [d / "systemd" for d in (*share, *_xdg("XDG_RUNTIME_DIR"))]
    return [str(x) for x in out]


def _xdg(name: str) -> list[Path]:
    value = os.environ.get(name)
    return [Path(value).expanduser()] if value else []


def k3code_install(path: str) -> bool:
    """``path`` (absolute) is k3code's own installed code, one of its launcher links or programs, or what shapes the
    systemd user unit (see :func:`_install_roots`): what the next start runs, with no sandbox and no permission
    engine. Other files in ``~/.local/bin`` are not covered. Compared as written and resolved, against the locations as
    set and as resolved, case-insensitively."""
    guarded = [g for root in _install_roots() for g in (os.path.normpath(root), _real(root))]
    guarded = [g.casefold().rstrip(os.sep) for g in dict.fromkeys(guarded)]
    for p in dict.fromkeys((os.path.normpath(path), _real(path))):
        low = p.casefold()
        if any(low == g or low.startswith(g + os.sep) for g in guarded):
            return True
    return False


def protected_path(path: str) -> bool:
    """``path`` (absolute) is a file the edit tools never change without a person (see _PROTECTED and the bare
    repository layout at _BARE_MARKERS), a shell startup
    file or git config in the home directory, under a credential directory (``~/.ssh``, ``~/.config/k3code``),
    under k3code's own state directory (see :func:`k3code_state`) or k3code's own install (see :func:`k3code_install`).
    Checked on the path as written and on its realpath, so a symlink does not hide the target."""
    if k3code_state(path):
        return True
    if k3code_install(path):
        return True
    home = os.path.expanduser("~")
    homes = (os.path.normpath(home), _real(home))
    guarded = [os.path.join(h, rel) for h in homes for rel in _HOME_PROTECTED]
    secrets = _secret_dirs()
    guarded += [*map(os.path.normpath, secrets), *map(_real, secrets)]
    guarded = [g.casefold().rstrip(os.sep) for g in guarded]
    for p in dict.fromkeys((os.path.normpath(path), _real(path))):
        if _PROTECTED.search(p.replace("\\", "/")):
            return True
        if _in_bare_git_dir(p):
            return True
        low = p.casefold()
        if any(low == g or low.startswith(g + os.sep) for g in guarded):
            return True
    return False


#: git reads any directory that holds ``HEAD``, ``refs/`` and ``objects/`` as a bare repository, ``config`` and
#: ``hooks`` included: a planted ``config`` (``remote.origin.url=ext::sh -c ...`` with ``protocol.ext.allow``, a
#: filter, ``core.fsmonitor``) runs on the host when the next git reader opens it. So such a layout under any name is
#: guarded as ``.git`` is. Both ``refs`` and ``objects`` are needed, so whichever comes second asks.
_BARE_MARKERS = ("refs", "objects")
_BARE_PARTS = frozenset({"refs", "objects", "hooks"})


def _bare_git_dir(d: str) -> bool:
    """Directory ``d`` holds an entry named ``refs`` or ``objects`` (any type, a dangling link too), so git may read
    it as a bare repository. Only these two siblings are looked up, nothing is walked (this is on every edit). A
    lookup that fails for any reason but a missing entry counts as a match (fail closed)."""
    for marker in _BARE_MARKERS:
        try:
            os.lstat(os.path.join(d, marker))
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError:
            return True
        return True
    return False


def _in_bare_git_dir(p: str) -> bool:
    """``p`` (absolute) is the ``config`` or ``HEAD`` (any case) of a directory git may read as a bare repository, or
    lies under such a directory's ``refs``, ``objects`` or ``hooks`` (a hook is code)."""
    parts = p.split(os.sep)
    if parts[-1].casefold() in ("config", "head") and _bare_git_dir(os.path.dirname(p)):
        return True
    return any(
        parts[k].casefold() in _BARE_PARTS and _bare_git_dir(os.sep.join(parts[:k]) or os.sep)
        for k in range(1, len(parts) - 1)
    )


def _stricter(a: Decision, b: Decision) -> Decision:
    return max((a, b), key=lambda d: (_RANK[d.action], d.needs_human, d.always_ask))


def _unusable_argument(args: dict[str, object]) -> str | None:
    """Why the OS cannot take one of the arguments that name a command or a path, or None. A NUL byte reaches no
    shell or exec (it lives in the C string terminator, so a name ending there is two names and the rest vanishes);
    an argument that the locale cannot decode is not reproducible by a human at a shell. ``command`` and ``cwd``
    are checked, too."""
    for key in ("command", "cwd", "path", "file", "pattern"):
        val = args.get(key)
        if val is None:
            continue
        if isinstance(val, str):
            try:
                val.encode("utf-8", "surrogateescape")  # rejects lone surrogates outside the escape range
            except UnicodeEncodeError:
                return f"Argument {key} is not text that can be encoded ({val!r})."
        if isinstance(val, str) and "\0" in val:
            return f"A NUL byte cannot be passed to a command or a path ({key})."
    return None


@hardline.lookup_scope()  # one budget of ~name lookups for the whole decision (see hardline._home_of)
def decide(
    *,
    mode: PermissionMode | str,
    tool: str,
    args: dict[str, object] | None = None,
    cwd: str | Path = ".",
    add_dirs: list[str] | None = None,
    user_rules: list[Rule] | None = None,
    project_rules: list[Rule] | None = None,
    session_rules: list[Rule] | None = None,
    hardline_extra: list[str] | None = None,
    headless: bool = False,
    plan_for: PermissionMode | str | None = None,
    mcp_trusted_servers: frozenset[str] = frozenset(),
    mcp_lookup: Callable[[str], McpToolInfo | None] | None = None,
) -> Decision:
    """Decide allow/ask/deny for one tool call.

    ``cwd`` is the session working dir (relative paths resolve against it);
    ``add_dirs`` extend the readable/writable roots. Order: hardline deny,
    then mode (plan/yolo), then rules (builtin < user < project < session),
    then auto-mode conversion of ask, then headless conversion of ask.

    ``plan_for``: in plan mode, the mode of the session the plan is made for (the plan-first planning turn). For an
    auto session, a read outside the roots is decided as that session decides it (see _decide_path).

    ``mcp_trusted_servers`` / ``mcp_lookup``: the user's permissions.mcp_trusted_servers and the connected MCP tool of
    a qualified name (McpManager.find); see :func:`_trusted_read_only_mcp`.
    """
    if not isinstance(tool, str):
        return Decision(action="deny", message=f"Invalid tool name: {type(tool).__name__} (fail-closed).")
    try:
        mode = PermissionMode(mode)
    except ValueError:
        return Decision(action="deny", message=f"Unknown permission mode: {mode}")
    # The planning turn of an auto session reads outside the roots what the session's own turns read there: toolchain
    # and system dirs without a prompt, anything else refused with a hint. Plan mode asked a person for both, in a
    # session whose user chose not to be asked (and the turn after the plan refuses the second kind anyway).
    try:
        plan_for_mode = PermissionMode(plan_for) if plan_for is not None else None
    except ValueError:
        return Decision(action="deny", message=f"Unknown permission mode: {plan_for}")
    outside_reads = (
        PermissionMode.AUTO if mode == PermissionMode.PLAN and plan_for_mode == PermissionMode.AUTO else mode
    )
    args = args or {}
    if (bad := _unusable_argument(args)) is not None:
        return Decision(action="deny", message=bad)
    cwd_s = _norm(cwd)
    roots = [cwd_s, *[_norm(d) for d in (add_dirs or [])]]
    ruleset = merge(builtin_defaults(mode), user_rules or [], project_rules or [], session_rules or [])

    if tool == "bash":
        # The command runs in args["cwd"] (relative to the session cwd): redirects resolve against it. The tool resolves
        # a link before the `..` after it (`link/..` is the parent of the link's target, as for `cd link/..`), _abs
        # drops both: decide from where it really runs as well, and take the stricter answer.
        bash_cwd, *reached = _abs_forms(str(args.get("cwd") or "."), cwd_s)
        command = str(args.get("command", ""))
        dec = _decide_bash(mode, command, ruleset, hardline_extra, roots, bash_cwd)
        for form in reached:
            if form != _real(bash_cwd):
                dec = _stricter(dec, _decide_bash(mode, command, ruleset, hardline_extra, roots, form))
    elif tool in EDIT_TOOLS or tool in READ_TOOLS:
        raw = hardline.expand_user(str(args.get("path") or args.get("file") or "."))
        path = _abs(raw, cwd_s)
        if tool == "glob":
            path = _glob_base(path, str(args.get("pattern") or ""))
        dec = _decide_path(mode, tool, path, roots, ruleset, outside_reads)
        # The tools and the kernel follow a symlink before they apply a `..` (`link/../x` is `<target of link>/../x`),
        # `_abs` applied it first: decide the file that is really reached as well, and take the stricter answer.
        reached = _real(os.path.join(cwd_s, raw))
        if tool != "glob" and reached != _real(path):
            dec = _stricter(dec, _decide_path(mode, tool, reached, roots, ruleset, outside_reads))
        if tool in EDIT_TOOLS and dec.action != "deny" and (protected_path(path) or protected_path(reached)):
            # the edit tools run in the daemon, outside the sandbox: only a deny rule beats this, no allow rule, mode or
            # hook approval does (yolo and auto included; headless, an unattended run and a sub-agent it is a deny)
            dec.action, dec.needs_human, dec.always_ask = "ask", True, True
            dec.message = f"Edits a file that runs as code or holds credentials; confirm it yourself: {path}"
            if k3code_state(path) or k3code_state(reached):
                dec.message = f"Edits k3code's own state (trust store, memory, skills); confirm it yourself: {path}"
            if k3code_install(path) or k3code_install(reached):
                dec.message = f"Edits k3code's own install (code, launcher, service unit); confirm it yourself: {path}"
    elif tool == EXIT_PLAN_TOOL:
        dec = Decision(action="allow", patterns=["*"])
    elif tool in WEB_URL_TOOLS:
        dec = _decide_web(tool, str(args.get("url") or ""), ruleset)
    elif tool == SUDO_TOOL:
        # the command runs as root outside the sandbox: the hardline list still applies to it, a deny rule or plan mode
        # refuses it, and nothing else does without the person (no allow rule, mode, hook approval or "always")
        command = str(args.get("command", ""))
        rule = evaluate(tool, "*", ruleset, default="ask")
        dec = Decision(action=rule.action, patterns=["*"], rule=rule)
        if hit := hardline.check(command, hardline_extra, cwd=cwd_s):
            dec = Decision(action="deny", message=f"Hardline deny ({hit}): {command[:120]}", hardline=hit)
        elif mode == PermissionMode.PLAN:
            dec.action, dec.message = "deny", PLAN_MSG
        elif dec.action != "deny":
            dec.action, dec.needs_human, dec.always_ask = "ask", True, True
            dec.message = "Runs a command as root (sudo); confirm it yourself"
    else:
        base: Action = "deny" if mode == PermissionMode.PLAN else "ask"
        if tool in PURE_TOOLS:
            base = "allow"
        elif (
            mode != PermissionMode.PLAN
            and _trusted_read_only_mcp(tool, mcp_trusted_servers, mcp_lookup, closed_world=mode == PermissionMode.AUTO)
            and not _unmatched_stop_rule(tool, ruleset)
        ):
            base = "allow"  # only the default: any user, project or session rule for the tool still decides
        elif (
            tool == SCHEDULE_NEXT_TOOL
            and mode != PermissionMode.PLAN
            and _schedule_next_ok(args)
            and not _unmatched_stop_rule(tool, ruleset)
        ):
            base = "allow"  # as above: a rule for the tool still decides
        rule = evaluate(tool, "*", _whole_tool_stops(ruleset), default=base)
        dec = Decision(action=rule.action, patterns=["*"], rule=rule)
        if mode == PermissionMode.PLAN and tool not in PURE_TOOLS:
            dec.action, dec.message = "deny", PLAN_MSG
        elif tool not in PURE_TOOLS and dec.action == "ask" and _unmatched_stop_rule(tool, ruleset, ("deny",)):
            dec.needs_human = True
            dec.message = f"A deny rule may mean {tool} but does not match it; confirm it yourself"

    return _finish(dec, mode, headless)


def _listed_mcp_tool(
    tool: str, servers: frozenset[str], lookup: Callable[[str], McpToolInfo | None] | None
) -> McpToolInfo | None:
    """The connected MCP tool ``tool`` (``mcp__<server>__<tool>``) when its server is named exactly in ``servers``.
    The server comes from the lookup, never from the name: ``_`` survives the name's sanitising, so
    ``mcp__git__hub__x`` may be server ``git__hub``. An unknown tool or a lookup that fails is None."""
    if not servers or lookup is None or not tool.startswith("mcp__"):
        return None
    try:
        info = lookup(tool)
    except Exception:  # noqa: BLE001 - a lookup that fails asks, as before
        return None
    if info is None or not isinstance(info.server, str) or not info.server:
        return None
    if info.qualified != tool:  # the hints of another tool say nothing about this one
        return None
    return info if info.server in servers else None


def parallel_mcp(
    tool: str,
    trusted: frozenset[str],
    parallel: frozenset[str],
    lookup: Callable[[str], McpToolInfo | None] | None,
) -> Literal["read", "write"] | None:
    """Which other calls of one reply ``tool`` may run beside: ``read`` for a read-only tool of a trusted server (any
    read), ``write`` for any other tool of a server in the user's mcp.parallel_servers (it may write: only its own
    kind), None for neither. It only orders calls: whether one may run at all is still :func:`decide`'s."""
    if _trusted_read_only_mcp(tool, trusted, lookup):
        return "read"
    return "write" if _listed_mcp_tool(tool, parallel, lookup) is not None else None


def _trusted_read_only_mcp(
    tool: str,
    trusted: frozenset[str],
    lookup: Callable[[str], McpToolInfo | None] | None,
    *,
    closed_world: bool = False,
) -> bool:
    """``tool`` (``mcp__<server>__<tool>``) is a tool of a server named exactly in the user's
    permissions.mcp_trusted_servers that declares it read-only: ``readOnlyHint`` is True and ``destructiveHint`` is
    absent or False. Anything else (a hint that is not a boolean, an unknown tool, a lookup that fails) is False.
    Without ``closed_world`` ``openWorldHint`` does not count: a
    read-only search or docs tool of a server the user trusts is the case this is for (web_search is allowed, too).
    ``closed_world`` (auto mode): ``openWorldHint`` must be exactly False as well. A search or fetch tool can carry its
    arguments out of the machine, so auto's classifier still judges it (its exfiltration check sees those arguments).
    The hints are the server's own claim, which it can change later; the trust is the user's list."""
    hints = getattr(_listed_mcp_tool(tool, trusted, lookup), "annotations", None)
    if not isinstance(hints, dict):
        return False
    destructive = hints.get("destructiveHint")
    return (
        hints.get("readOnlyHint") is True
        and (destructive is None or destructive is False)  # identity: 0 == False, and 0 is not a boolean
        and (not closed_world or hints.get("openWorldHint") is False)
    )


def _schedule_next_ok(args: dict) -> bool:
    """``args`` of ``schedule_next`` can do nothing but set when the loop's own prompt runs again: ``seconds`` is a
    finite number (the tool clamps it to 60-3600 s) and ``reason`` is absent or text, which the tool only stores.
    Anything else (a string the tool would parse, a bool, NaN, an argument the tool does not take) asks: what it does
    is not known."""
    seconds, reason = args.get("seconds"), args.get("reason", "")
    if not set(args) <= {"seconds", "reason"} or isinstance(seconds, bool) or not isinstance(seconds, (int, float)):
        return False
    try:
        finite = math.isfinite(seconds)
    except OverflowError:  # an int no float holds
        return False
    return finite and isinstance(reason, str)


def _whole_tool_stops(ruleset: list[Rule]) -> list[Rule]:
    """``ruleset`` with each user, project or session ``deny``/``ask`` rule for a tool that is only matched as a whole
    (an MCP tool) read as rules.from_config reads one: for the whole tool, and ``mcp__a__b`` also as the server
    ``a__b``. A rule built without from_config (``/permissions deny mcp__fs__read_file /etc/* --session``) never
    matched the ``*`` such a tool is decided with, and auto allowed what it denied. A ``*`` tool is left alone (it
    names every tool, and the argument tools match its pattern), and so are the read and edit tools: their arguments
    are matched. Each name is also read as mcpclient names the tool (:func:`mcp_as_qualified`): ``mcp__git.hub__x``
    stops ``mcp__git_hub__x`` (an allow is never widened so: it would name ``git_hub``'s tool too)."""
    stops: list[Rule] = []
    for r in ruleset:
        if r.layer > 0 and r.action != "allow" and _whole_only(r.tool) and r.tool not in READ_TOOLS | EDIT_TOOLS:
            names = _mcp_readings(r.tool, r.action, frozenset())
            stops += [replace(r, tool=n, pattern="*") for n in dict.fromkeys([*names, *map(mcp_as_qualified, names)])]
        else:
            stops.append(r)
    return stops


def _unmatched_stop_rule(tool: str, ruleset: list[Rule], actions: tuple[str, ...] = ("deny", "ask")) -> bool:
    """A user, project or session ``deny``/``ask`` rule may mean ``tool`` but is never matched by the ``*`` it is
    decided with: an argument specifier (``mcp__fs__read(secret*)``, ``{"*": {"x*": deny}}``; the args of such a tool
    are no path to match) or a server rule that does not end in ``__*`` (``mcp__git__hub`` for server ``git__hub``,
    the mapping form ``mcp__docs: deny``). Such a rule fell through to the default, which asked; with a default that
    allows it would let through what the user meant to stop, so the default stays ``ask`` (fails closed). For a
    ``deny`` rule that ask is also ``needs_human``, so auto mode does not convert it and headless / a sub-agent / an
    unattended run denies it. ``actions`` limits which rule actions count. The rule's tool is also read as mcpclient
    names it (``mcp__git.hub`` for server ``git.hub``: :func:`mcp_as_qualified`)."""
    return any(
        r.layer > 0
        and r.action != "allow"
        and r.action in actions
        and any(
            (r.pattern != "*" and wildcard.match(tool, name))
            or wildcard.match(tool, name + "__*")  # also a tool that a server name with `__` sits in front of
            for name in (r.tool, mcp_as_qualified(r.tool))
        )
        for r in ruleset
    )


#: A host name as it can be stored in a rule: labels of letters, digits, ``-`` and ``_``; no wildcard characters (``*``
#: survives httpx's parse and would make an "always" answer store ``web_fetch:*``), no percent escapes.
_WEB_HOST = re.compile(r"[a-z0-9_-]+(?:\.[a-z0-9_-]+)*")
#: Names that never leave the machine or the local network: mDNS, the internal zones of clouds and companies, the
#: zones home routers hand out (``.home.arpa``, ``.lan``, ``.localdomain``).
_WEB_LOCAL_SUFFIXES = (".local", ".internal", ".localhost", ".home.arpa", ".lan", ".localdomain")
#: A last label that is a number: ``127.1``, ``0x7f.1`` and ``0177.0.0.1`` are the loopback address to the resolver
#: (inet_aton), but not to ipaddress. No real top-level domain is numeric.
_WEB_NUMERIC_LABEL = re.compile(r"[0-9]+|0x[0-9a-f]*")


def _web_host(url: str) -> tuple[str | None, str | None]:
    """(host, why it needs a person) for a web_fetch/web_browse URL. ``host`` is what an "always" answer stores (None
    when the URL has no usable one); ``why`` is None for a public host. Parsed as httpx parses it, so the host judged
    is the one the client connects to. No lookup: decide() is synchronous and on the hot path, and the transport
    (net_guard: pinned, vetted addresses) refuses a public name that resolves to a private address at fetch time."""
    try:
        u = httpx.URL(url)
        host = u.raw_host.decode("ascii").lower()
        userinfo = u.userinfo
    except (httpx.InvalidURL, UnicodeError, ValueError, TypeError):
        return None, "not a valid URL"
    if u.scheme not in ("http", "https"):
        return None, "not an http(s) URL"
    if not host:
        return None, "the URL names no host"
    if "%" in host and ":" not in host:
        # a percent sign outside an IPv6 literal (``8.8.8.8%25x``): no host name or IPv4 address holds one, and the
        # resolver may read the part before it alone. Nothing is stored.
        return None, "not a valid host name"
    if (refused := literal_refused(host)) is not None:
        # web.allow_private may let the transport reach a private address; decide() has no config: a person answers
        return host, "a private, loopback or link-local address" if refused else None
    name = host.removesuffix(".")
    if not _WEB_HOST.fullmatch(name):
        return None, "not a valid host name"
    if userinfo:
        # a user name or password in the URL: credentials sent along, or a host that only looks like another one
        return name, "the URL carries a user name or password"
    if name == "localhost" or name.endswith(_WEB_LOCAL_SUFFIXES):
        return name, "a local host name"
    if "." not in name:
        return name, "a single-label host name (a machine on the local network)"
    if _WEB_NUMERIC_LABEL.fullmatch(name.rsplit(".", 1)[-1]):
        return name, "a numeric address spelling"
    return name, None


def _decide_web(tool: str, url: str, ruleset: list[Rule]) -> Decision:
    """web_fetch / web_browse read one URL and change nothing: a public host is allowed in every mode, plan included.
    A private, loopback or local host, a URL with credentials, a non-http(s) or unparsable URL needs a person: auto
    does not convert the ask and headless denies it. Rules are matched against the host, so a user/project/session rule
    decides first (``web_fetch: deny``) and an "always" answer stores ``web_fetch:<host>``, which matches next time."""
    host, why = _web_host(url)
    rule = evaluate(tool, host or "", ruleset, default="ask" if why else "allow")
    dec = Decision(action=rule.action, patterns=[host] if host else [], rule=rule)
    if why and (rule.layer == 0 or dec.action == "ask"):
        # an ask rule of the user or project (``web_fetch: {'*': ask}``) is meant to be stricter: it keeps the person
        # too, or auto mode would answer it. An allow rule still decides. The URL is left out of the message: it may
        # hold a password
        dec.action, dec.needs_human = "ask", True
        dec.message = f"{tool} of {host or 'a URL'}: {why}; confirm it yourself"
    return dec


#: Generic headless ask-to-deny message: carries no rule name, so _finish replaces it with rule guidance below.
_HEADLESS_MSG = "Permission denied: approval required but unavailable (headless mode)."
#: Kept inside the rule-named replacement so callers matching on the headless signal still see it.
_HEADLESS_SUFFIX = "approval required but unavailable (headless mode)"


def _finish(dec: Decision, mode: PermissionMode, headless: bool) -> Decision:
    if dec.hardline is None and dec.action != "deny" and not dec.always_ask:
        if mode == PermissionMode.YOLO:
            dec.action = "allow"
        elif mode == PermissionMode.AUTO and dec.action == "ask" and not dec.needs_human:
            dec.action, dec.auto_allowed = "allow", True
    if dec.action == "ask" and headless:
        dec.action = "deny"
        dec.message = dec.message or _HEADLESS_MSG
    if dec.action == "deny" and (not dec.message or dec.message == _HEADLESS_MSG):
        # A weak model gets a bare "Denied." (or the generic headless line with no rule named) and retries the
        # same call: name the rule and what to do instead, keeping the headless signal callers match on.
        if dec.rule:
            dec.message = (
                f"Permission denied by rule {dec.rule.tool}:{dec.rule.pattern} "
                f"({_HEADLESS_SUFFIX}). Do not retry the same call; use a narrower command inside the project, "
                "or ask the user to allow it with /permissions."
            )
        elif not dec.message:
            dec.message = "Denied."
    return dec


#: Redirections that are harmless next to any command (they do not write or read an arbitrary file).
#: A file-descriptor number in front of a redirect operator (``2>f``): only where a word starts. In ``x.p12>f`` the
#: digits end the word ``x.p12``; taking them as the fd read ``x.p`` (no secret name) where ``cat`` reads ``x.p12``.
_FD = r"(?:(?:^|(?<=[\s;&|()]))\d+)"
_HARMLESS_REDIRECT = re.compile(
    rf"(?:{_FD}?[<>]&(?:\d+|-)|&>>?\s*/dev/null|{_FD}?(?:>\||<>|>>?&?)\s*/dev/null)(?![^\s;&|<>()])"
)
#: Where a redirect operator starts: after its fd (see _FD), or not inside another operator (``<<EOF``, ``>&>``).
_OPERATOR_START = rf"(?:{_FD}|(?<![<>&]))"
#: ``>f``, ``>>f``, ``<f``, ``&>f``, ``&>>f``, ``>&f`` (the last three send stdout+stderr to f), ``>|f`` (``>`` past
#: noclobber) and ``<>f`` (opens f read-write and creates it, in bash and dash), each with an fd in front (``2>|f``).
_REDIRECT = re.compile(rf"(?:(?<![<>&])&>>?|{_OPERATOR_START}(?:<>|>\||(?:>>?|<)&?))\s*([^\s;&|<>()]+)")
#: Output redirections only (``>``, ``>>``, ``&>``, ``&>>``, ``>&``, ``>|``, and ``<>``, which writes as well): reading
#: with ``<`` is never restricted by the write roots.
_WRITE_REDIRECT = re.compile(rf"(?:(?<![<>&])&>>?|{_OPERATOR_START}(?:<>|>\||>>?&?))\s*([^\s;&|<>()]+)")
#: ``$(...)``, backticks and process substitution ``<(...)``/``>(...)`` (bash; ``echo >(rm x)`` runs ``rm x``).
_SUBSTITUTION = re.compile(r"\$\(|`|[<>]\(")
#: What stands in for a quoted character in :func:`_quote_mask` (no operator regex here matches it).
_MASK_FILL = "_"


#: Commands that run a quoted argument as shell or awk code (``awk '{print > "/etc/x"}'``, ``ssh h 'rm x'``), besides
#: the interpreters hardline knows: their quotes hide no operator.
_QUOTED_CODE_RUNNERS = frozenset(
    {"awk", "gawk", "mawk", "nawk", "busybox", "ssh", "su", "watch", "script", "flock", "parallel", "tmux", "screen"}
)


def _runs_quoted_code(sub: str) -> bool:
    """A word of ``sub`` names a command that may run a quoted argument as code (``bash -c``, ``eval``, ``sudo sh -c``,
    ``find -exec sh -c``, awk, ``git -c core.pager=...``)."""
    try:
        words = hardline.tokens(sub)
    except ValueError:
        return True
    names = {os.path.basename(w) for w in words}
    if any(hardline._is_interpreter(n) or n in _QUOTED_CODE_RUNNERS for n in names):
        return True
    return "git" in names and any(w in ("-c", "--config-env") or w.startswith("--config-env=") for w in words)


def _quote_mask(sub: str) -> str:
    """``sub`` with every character inside quotes replaced by :data:`_MASK_FILL` (the quotes kept, same length), so
    the operator regexes see ``grep "a<>b"`` as no redirect and ``grep 'a<(b'`` as no substitution. A ``$(...)``,
    backtick or ``${...}`` stays as written, in double quotes too: it runs there. Where the quoting is not plain
    (``$'...'``, ``$"..."``, an unclosed quote or unit, a ``#`` comment) ``sub`` comes back unchanged."""
    if "$'" in sub or '$"' in sub or _runs_quoted_code(sub):
        return sub
    out, i, n = list(sub), 0, len(sub)
    while i < n:
        c = sub[i]
        if c == "\\":
            i += 2
            continue
        if c == "#" and (i == 0 or sub[i - 1] in " \t\n;&|()"):
            return sub
        end = hardline._unit_end(sub, i)
        if end == -2:
            return sub
        if end >= 0:
            i = end + 1
            continue
        if c == "'":
            close = sub.find("'", i + 1)
            if close < 0:
                return sub
            out[i + 1 : close] = _MASK_FILL * (close - i - 1)
            i = close + 1
            continue
        if c == '"':
            i += 1
            while i < n and sub[i] != '"':
                end = hardline._unit_end(sub, i)
                if end == -2:
                    return sub
                if end >= 0:
                    i = end + 1
                    continue
                step = 2 if sub[i] == "\\" else 1
                out[i : i + step] = _MASK_FILL * len(out[i : i + step])
                i += step
            if i >= n:
                return sub
        i += 1
    return "".join(out)


def _operator_view(sub: str) -> tuple[str, str]:
    """``(plain, mask)``: ``sub`` and its :func:`_quote_mask`, both with the harmless redirects blanked out, aligned
    character for character. Find an operator in ``mask``; read what it names (a redirect target) from ``plain`` at the
    same place, so ``> "/etc/passwd"`` still names ``/etc/passwd``."""
    mask = _quote_mask(sub)
    spans = [m.span() for m in _HARMLESS_REDIRECT.finditer(mask)]

    def blank(text: str) -> str:
        chars = list(text)
        for start, stop in spans:
            chars[start:stop] = " " * (stop - start)
        return "".join(chars)

    return blank(sub), blank(mask)


def _operator_targets(regex: re.Pattern[str], plain: str, mask: str) -> list[str]:
    """The first group of each ``regex`` match in ``mask``, read from ``plain`` (see :func:`_operator_view`)."""
    return [plain[m.start(1) : m.end(1)] for m in regex.finditer(mask)]


#: Redirect targets that are code or credentials even inside the project, in addition to what :func:`protected_path`
#: guards (``_redirects_ok`` calls both): names in _PROTECTED or _HOME_PROTECTED need no entry here.
_SENSITIVE_TARGET = re.compile(
    r"(?:^|/)(?:\.ssh|\.gnupg|\.git/(?:hooks|config)|\.k3code|\.aws|\.bash_?(?:rc|_profile)|"
    r"\.zsh(?:rc|env)|\.profile|\.zprofile|authorized_keys|\.netrc|\.npmrc|\.env)(?:/|$)",
    re.IGNORECASE,  # drvfs (/mnt/c) and macOS resolve .SSH and .ENV to the same files
)


#: The one place outside the project roots an auto-mode bash redirect may write: auto-mode bash runs in the bwrap
#: sandbox, whose ``/tmp`` is a fresh tmpfs of its own (``--tmpfs /tmp``, see sandbox.build_argv) that nothing on the
#: host sees and that is gone when the command ends; without a usable bwrap the loop asks a person before it runs a
#: command only auto mode allowed (no rule allow covers a redirect outside the roots: _voids_allow), and an unattended
#: run refuses bash. Refusing ``pytest > /tmp/out.txt 2>&1; tail /tmp/out.txt`` protected nothing.
_SANDBOX_TMP = "/tmp"


def _sandbox_scratch(path: str) -> bool:
    """``path`` (absolute, normalised) is in the sandbox's private ``/tmp``: under ``/tmp`` as written and after the
    host's symlinks (``/tmp/x -> ~/.bashrc`` stays refused, though the sandbox would not even show that link; ``..``
    was resolved, so ``/tmp/../home/u/x`` is not under it), and not under ``$HOME``: a home below ``/tmp`` has its
    ``~/.cache`` bound back writable from the host after the tmpfs."""
    if not (path.startswith(_SANDBOX_TMP + "/") and _inside(path, [_SANDBOX_TMP])):
        return False
    return not _inside(path, [os.path.expanduser("~")])


def _writes_outside_roots(sub: str, roots: list[str], cwd: str) -> bool:
    """A redirect in ``sub`` writes a file outside the project roots (and outside the sandbox's private ``/tmp``, see
    _SANDBOX_TMP). A target that is a variable or a substitution (``> $HOME/.bashrc``, ``<> "$(cmd)"``) or a ``~name``
    nobody can look up may be anywhere: it counts as outside. Globs are left to the sandbox; the ``/dev`` sinks are not
    files."""
    plain = _HARMLESS_REDIRECT.sub("", sub)
    for target in _WRITE_REDIRECT.findall(plain):
        target = target.strip("'\"")
        if any(ch in target for ch in "$`") or hardline.expand_user(target).startswith("~"):
            return True
        if not target or target.startswith("/dev/") or any(ch in target for ch in "*?[{"):
            continue
        if any(not _inside(p, roots) and not _sandbox_scratch(p) for p in _abs_forms(target, cwd)):
            return True
    return False


def _line_writes_outside_roots(subs: list[str], roots: list[str], where: _Where) -> bool:
    """A redirect of ``subs`` writes outside the roots from one of the directories the line may run in (``where``: the
    cwd and each directory a ``cd``/``pushd`` on it can reach, its symlinks resolved too: ``cd link && > ../x`` writes
    next to the link's target). A directory that cannot be worked out (``cd $DIR``) could be ``/``: a relative target
    then counts as outside."""
    return any(_writes_outside_roots(sub, roots, d) for sub in subs for d in _where_dirs(where))


def _where_dirs(where: _Where) -> list[str]:
    """The directories a relative path on the line may be relative to (see _Where), each as written and with its
    symlinks resolved; ``/`` stands in for one that cannot be worked out."""
    dirs = list(dict.fromkeys(d for w in where.dirs for d in (w, _real(w))))
    if where.unknown:
        dirs.append("/")
    return dirs


def _redirects_ok(plain: str, mask: str, roots: list[str], dirs: list[str]) -> bool:
    """Every redirect target is a plain path inside the project roots and not a credential/startup file, from each of
    the directories (``dirs``) the command may run in: ``cd .. && echo x > a`` writes outside the project."""
    for target in _operator_targets(_REDIRECT, plain, mask):
        target = target.strip("'\"")
        if not target or any(ch in target for ch in "$*?[{~") and not target.startswith("~/"):
            return False  # a variable or glob: unknown target
        for cwd in dirs:
            for path in _abs_forms(target, cwd):  # `> hl/../y` writes next to where hl points
                if (
                    not _inside(path, roots)
                    or protected_path(path)
                    or any(_SENSITIVE_TARGET.search(p) for p in (path, _real(path)))
                ):
                    return False
    return True


def _voids_allow(
    sub: str,
    rule: Rule,
    ruleset: list[Rule],
    roots: list[str],
    cwd: str,
    heredocs: list[hardline.Heredoc] | None = None,
    depth: int = 0,
    where: _Where | None = None,
    dirs: list[str] | None = None,
) -> bool:
    """A redirect or a substitution turns an allowed prefix into something else (``ls > ~/.bashrc``, ``git commit -m
    "$(evil)"``, ``ls <(rm -rf x)``). Builtin read-only allows never cover either. A rule the user approved (session /
    project / user layer) still covers redirects into the project and substitutions whose commands are each allowed
    on their own, by this same check (:func:`_nested_allowed`). A ``bash -c '...'`` the user allowed ``bash *`` for
    stays theirs. Before, an "always allow git commit" also
    allowed ``git commit > ~/.bashrc`` and ``git commit -m "$(evil)"``, and an "always allow echo" ``echo >(rm x)``.
    The substitutions in the body of an unquoted heredoc (``cat <<EOF``) run too: they count like those on the command
    line (``sub`` has no body). A glob that can expand to a file named ``-x`` voids every layer (_glob_option_word): the
    program reads that name as an option. ``where``: the directories a ``cd`` on the line can move the command to (a
    redirect is judged from each); without it, ``cwd`` alone. ``dirs``: the directories this command may run in
    (_sub_dirs), from each of which its paths are judged; without it, ``cwd`` alone."""
    # the shell expands `$X`, `${X:-y}`, `$IFS` and `{a,b}` after the rule matched the words as written: `cat a$x` and
    # `cat {x,/etc/passwd}` read what no rule saw, so no allow covers a word the shell expands (in double quotes too)
    if hardline.shell_expands(sub):
        return True
    # a glob word can expand to a file named `-x` or `--opt=value`, which the program reads as an option (`sort *` with
    # a file `--compress-program=sh` runs sh): the rule approved the words as written, so no layer covers such a glob
    option_globs = _GlobBudget()
    if any(_glob_option_word(a, d, option_globs) for d in dirs or [cwd] for a in _path_args(sub)):
        return True
    plain, mask = _operator_view(sub)
    has_redirect = bool(_REDIRECT.search(mask))
    body_payloads = [p for h in heredocs or () for p in h.payloads]
    has_subst = bool(_SUBSTITUTION.search(mask)) or bool(body_payloads)
    if rule.layer == 0:
        # the builtin read-only allowlist covers the project, and outside it only literal paths that hold no secret
        # (`cat /etc/os-release`, `du -sh ~/Downloads`; see _outside_reads_ok): `cat /etc/shadow`, `grep -r k ~`, `ls
        # $DIR` and the test runners (_SANDBOXED) ask. A nested command (depth > 0) covers the project only
        bases = dirs or [cwd]
        if rule.pattern == "cd *":
            # a cd reads nothing, but every later command runs where it went: only a directory inside the roots,
            # never one _outside_reads_ok takes (`cd /usr`)
            return has_redirect or has_subst or not _cd_ok(sub, roots, bases, where)
        # the argv check goes first: it is one pass, the path checks one per argument
        if has_redirect or has_subst or not _readonly_argv_ok(hardline.tokens(sub), sub):
            return True
        argv = _argv(sub)
        session = roots[0]  # decide() puts the session directory first; `cwd` is the bash tool's args.cwd
        if argv and os.path.basename(argv[0]) in _DIR_CONFIG_PROGRAMS and set(bases) - {session, _real(session)}:
            # these read the directory they start in (a repository's config: `core.fsmonitor`, a textconv driver; a
            # go.mod toolchain line; a version manager's pin) and run or fetch what it names: the builtin allow covers
            # them in the session directory only, as `git -C sub status` asks (an args.cwd elsewhere is such a cd too)
            return True
        args = _path_args(sub)
        # the shell matches a glob on disk: `cat l*` reads where an in-project link `l-out -> /etc/x` points, which the
        # word as written does not show (`cat l-out` asks); a glob too large to resolve is no builtin allow either
        globs = option_globs
        hits = [_glob_hits(a, d, globs) for d in bases for a in args if not _arg_outside(a, roots, d)]
        if any(h is None or not all(_inside(p, roots) for p in h) for h in hits):
            return True
        # a relative path is judged from each directory the command may run in: `cd sub && cat ../../x` reads above sub
        outside = any(_arg_outside(a, roots, d) for d in bases for a in args)
        return outside and not (
            depth == 0 and rule.pattern not in _SANDBOXED and all(_outside_reads_ok(sub, roots, d) for d in bases)
        )
    if has_redirect and not _redirects_ok(plain, mask, roots, _where_dirs(where) if where else [cwd]):
        return True
    # the output of `$(...)` or a backtick becomes words of the command: `cat $(echo /etc/passwd)` reads what no rule
    # saw, even when `echo` is allowed. Only `<(...)`, `>(...)` and heredoc bodies stay on the nested check
    if hardline.command_substitution(sub):
        return True
    if not has_subst:
        return False
    # nested is flat (`$(a $(b))` gives both); a substitution the parser did not take apart is vouched for by nobody
    nested = [*hardline.parse(sub).nested, *body_payloads]
    return not nested or not all(_nested_allowed(n, ruleset, roots, cwd, depth + 1, where, dirs) for n in nested)


#: How deep :func:`_nested_allowed` follows commands inside commands (``$(a $(b $(c)))``); deeper asks.
_NESTED_MAX_DEPTH = 4


def _nested_allowed(
    command: str,
    ruleset: list[Rule],
    roots: list[str],
    cwd: str,
    depth: int,
    where: _Where | None = None,
    dirs: list[str] | None = None,
) -> bool:
    """Every simple command of the nested ``command`` (a ``$(...)``/``<(...)``/``>(...)``/``bash -c`` payload) is
    allowed on its own: a rule allows it, nothing voids that allow (:func:`_voids_allow`, its own nested commands
    included), and it is no launcher, no heredoc program and no sandbox-only allow (the outer allow is not
    sandbox-bound). Past _NESTED_MAX_DEPTH, or when the payload does not parse cleanly, it is not."""
    if depth > _NESTED_MAX_DEPTH:
        return False
    inner = hardline.parse(command)
    if not inner.subs or inner.unterminated or inner.comment_quote or inner.too_deep or inner.open_heredoc:
        return False
    for k, sub in enumerate(inner.subs):
        rule = evaluate("bash", sub, ruleset, default="ask")
        if (
            rule.action != "allow"
            or (rule.layer == 0 and rule.pattern in _SANDBOXED)
            or hardline.is_launcher(sub)
            or inner.code_heredoc[k]
            or _voids_allow(sub, rule, ruleset, roots, cwd, inner.heredocs[k], depth, where, dirs)
        ):
            return False
    return True


class _Opts(NamedTuple):
    """The options of one builtin read-only command that are known to be safe, matched exactly."""

    flags: str = ""  # short options without a value; a cluster of them (``-la``) is fine
    valued: str = ""  # short options with a value that is no path: glued (``-n5``) or the next word
    longs: frozenset[str] = frozenset()  # ``--name``, exactly (no abbreviation, no ``=value``)
    longs_val: frozenset[str] = frozenset()  # ``--name``, ``--name=value``, exactly (the value is no path)
    words: frozenset[str] = frozenset()  # whole words as written (``find -name``)
    extra: re.Pattern[str] | None = None  # other whole spellings (``date -Iseconds``)
    glued: str = ""  # short options whose value is optional and only glued (``git diff -U5``), never the next word
    dashdash: bool = True  # ``--`` ends the options (not for find: its expression follows, primaries and all)


_DIGITS = "0123456789"


def _opts(
    flags: str = "",
    valued: str = "",
    longs: str = "",
    longs_val: str = "",
    words: str = "",
    extra: str = "",
    glued: str = "",
    dashdash: bool = True,
):
    return _Opts(
        flags,
        valued,
        frozenset(f"--{w}" for w in longs.split()),
        frozenset(f"--{w}" for w in longs_val.split()),
        frozenset(words.split()),
        re.compile(extra) if extra else None,
        glued,
        dashdash,
    )


_GIT_LOG_LONGS = (
    "stat shortstat numstat summary name-only name-status oneline no-color cached staged graph no-decorate all branches"
    " tags remotes no-merges merges first-parent abbrev-commit no-abbrev-commit patch no-patch patch-with-stat raw"
    " reverse follow full-history date-order topo-order author-date-order left-right cherry-pick boundary"
    " ignore-all-space ignore-space-change ignore-blank-lines minimal patience histogram exit-code quiet check"
    " no-ext-diff no-textconv merge-base pickaxe-regex no-prefix"
)
_GIT_LOG_VAL = (
    "format pretty date since until after before author committer grep max-count skip abbrev diff-filter unified color"
    " decorate relative word-diff word-diff-regex color-words find-renames find-copies diff-algorithm stat dirstat"
)

#: ``git log`` options that print or read what the commits changed: a patch (``--patch-with-stat``; ``--check`` prints
#: the lines it flags), a pickaxe search through it, or the blob contents a partial clone fetches from its remote
#: (``--stat``, ``--follow``, ``--cherry-pick`` patch ids, rename scoring).
_GIT_LOG_READS_CONTENT = frozenset(
    {"patch", "patch-with-stat", "check", "pickaxe-regex", "unified", "stat", "shortstat", "numstat", "dirstat"}
    | {"follow", "cherry-pick", "find-renames", "find-copies"}
)
#: The home sandbox's long patch options (see _HOME_GIT_LOGS): every content reader above, so the two cannot drift, the
#: other patch spellings, and the changed words (``--word-diff``, ``--color-words``).
_HOME_GIT_PATCH_LONG = tuple(
    sorted(_GIT_LOG_READS_CONTENT | {"cc", "dd", "remerge-diff", "diff", "textconv", "ext-diff", "binary"})
    + ["word-diff", "color-words"]
)
#: The ``git log`` options ``git reflog`` and ``git stash list|show`` take unasked: no -p/-u/-U/-c (a patch, a tracked
#: dotenv in it), -S/-G (a search through it), -M/-C/-B (rename scoring reads the blobs), nor the longs above. ``--``
#: does not end them: ``git stash list -- --output=x`` hands both words to ``git log``, which reads them as options.
_GIT_LOG_LISTING = _opts(
    "sqbwaRzim" + _DIGITS,
    "n",
    " ".join(w for w in _GIT_LOG_LONGS.split() if w not in _GIT_LOG_READS_CONTENT) + " no-renames",
    " ".join(w for w in _GIT_LOG_VAL.split() if w not in _GIT_LOG_READS_CONTENT),
    dashdash=False,
)
#: ``git stash show`` prints a diffstat, or a patch where ``stash.showPatch`` is set, unless one of these names the
#: format.
_STASH_SHOW_FORMATS = frozenset({"--name-only", "--name-status", "--raw"})
#: The listing options that diff each commit. ``diff.renames`` is on by default, so the diff scores renames by the
#: blobs' contents, and a partial clone fetches the ones it lacks from its remote: they run only with ``--no-renames``.
_GIT_LISTING_DIFFS = _STASH_SHOW_FORMATS | {"--summary", "--diff-filter", "--exit-code"}
#: A ``%G`` format placeholder (``%G?``, ``%GG``, ``%GS``, ``%GK`` ...) checks the commit's signature: git runs
#: gpg.program on every signed commit it prints. A placeholder may carry one modifier before its letter (``%+GG`` adds
#: a newline, ``%-GS`` removes one, ``% G?`` adds a space), so a plain ``%G`` substring test misses them.
_GIT_SIGNATURE_PLACEHOLDER = re.compile(r"%[+\- ]*G")
#: The ref-filter atoms (``%(...)`` in a git for-each-ref/branch/tag ``--format``, and a ``--sort`` key) that read
#: only a ref and its object's header. ``%(signature...)`` runs gpg.program on every signed commit (``--sort=signature``
#: too), ``%(raw)`` and ``%(contents...)`` print whole objects: any atom not listed asks.
_REF_ATOM = re.compile(
    r"\*?(?:refname|objectname|objecttype|objectsize|authorname|authoremail|authordate|committername|committeremail"
    r"|committerdate|creatordate|taggerdate|subject|upstream|HEAD|symref|worktreepath)"
    r"(?::(?:short|iso|[lr]?strip=-?[0-9]+))?"
)

#: job B1a: the ``test``/``[`` operators that only look at a string, a number or the type and mode of a file: none
#: runs or reads anything. Not ``-v`` (whether a variable is set), ``-o`` (a shell option), ``-a``/``-o`` as and/or,
#: ``-nt``/``-ot``/``-ef``: they ask (see _shell_builtin_ok).
_TEST_UNARY = frozenset({"-e", "-f", "-d", "-r", "-w", "-x", "-s", "-L", "-h", "-p", "-S", "-b", "-c", "-t"})
_TEST_UNARY |= frozenset({"-z", "-n"})
_TEST_NUMERIC = frozenset({"-eq", "-ne", "-lt", "-le", "-gt", "-ge"})
_TEST_BINARY = frozenset({"=", "==", "!=", "<", ">"}) | _TEST_NUMERIC
_TEST_WORDS = " ".join(sorted(_TEST_UNARY | _TEST_BINARY | {"!", "(", ")"}))
_ASCII_INT = re.compile(r"[0-9]{1,18}")  # not str.isdigit: it takes "²" and "١"
#: A ``sleep`` duration: a short plain number with an optional unit; not ``inf``, ``1e9``, ``0x10`` or a negative one.
_SLEEP_ARG = re.compile(r"([0-9]{1,6}(?:\.[0-9]{0,6})?|\.[0-9]{1,6})([smhd]?)")
_SLEEP_UNIT = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}
#: A longer sleep stalls the agent: it asks.
_SLEEP_MAX_SECONDS = 600
#: The B1a builtins print their words, test a name or wait: none reads what a file holds, so the forced secret-read
#: check (_runs_builtin_read) leaves them as it did before they were builtins (``echo $X`` is no read of a secret).
_READS_NO_FILE = frozenset({"echo", "printf", "true", "false", ":", "test", "[", "sleep"})

#: The options of the builtin read-only commands (BUILTIN_BASH_ALLOW) that are known to be safe: they print, filter or
#: format and name no file. Every other argument that starts with ``-`` makes the command ask, so an option nobody
#: listed (a list file: ``sort --files0-from=F``, ``sha256sum -c F``; a program or a write: ``jq --run-tests``,
#: ``tree -R``; a path glued to a letter: ``date -f/PATH``; a short abbreviation: ``sort --o=F``, ``tail --f``) never
#: runs unasked. ``--`` ends the options. A command with a path option is left out of the safe set on purpose (``grep
#: -f``, ``date -r``): its path would have to be checked against the roots, and `_path_args` sees only separate words.
_READONLY_OPTS: dict[str, _Opts] = {
    "ls": _opts(
        "aAbBcCdfFgGhHiklLmnNopqQrRsStuUvxX1",
        "I",
        "all almost-all human-readable classify directory reverse recursive dereference group-directories-first inode"
        " size no-group numeric-uid-gid literal hide-control-chars",
        "color sort format time time-style indicator-style ignore width",
    ),
    "cat": _opts(
        "AbeEnstTuv",
        longs="number number-nonblank show-all show-ends show-tabs squeeze-blank show-nonprinting",
    ),
    "head": _opts("qv" + _DIGITS, "nc", "quiet silent verbose", "lines bytes"),
    "tail": _opts("qv" + _DIGITS, "nc", "quiet silent verbose", "lines bytes"),
    "wc": _opts("lwcmL", longs="lines words bytes chars max-line-length"),
    "grep": _opts(
        "EFGPivwxcnhHosqIarRlLTzZ",
        "ABCme",
        "recursive dereference-recursive ignore-case no-ignore-case invert-match word-regexp line-regexp count"
        " line-number no-filename with-filename only-matching quiet silent files-with-matches files-without-matches"
        " fixed-strings extended-regexp basic-regexp perl-regexp text no-messages null null-data initial-tab binary"
        " byte-offset",
        "include exclude exclude-dir max-count after-context before-context context regexp color colour binary-files",
    ),
    "rg": _opts(
        "iIsSnNlcvwxFuaoqUHh",
        "gtTABCmeMj",
        "ignore-case smart-case case-sensitive fixed-strings files-with-matches files-without-matches count"
        " line-number no-line-number hidden no-ignore word-regexp line-regexp invert-match only-matching quiet files"
        " heading no-heading with-filename no-filename column no-column json multiline pretty",
        "glob type type-not max-count after-context before-context context regexp max-depth threads color sort"
        " max-columns",
    ),
    "find": _opts(
        words="-name -iname -type -maxdepth -mindepth -path -ipath -wholename -iwholename -size -mtime -mmin -atime"
        " -amin -ctime -cmin -newer -anewer -cnewer -empty -not -and -or -a -o -prune -print -print0 -printf -depth"
        " -xdev -mount -perm -user -group -uid -gid -executable -readable -writable -regex -iregex -regextype"
        " -lname -ilname -true -false -nouser -nogroup -links -inum -samefile -quit -daystart -ls",
        extra=r"-\d+[A-Za-z]?",
        dashdash=False,  # `find -- -files0-from F`: `--` ends -H/-L/-P only, the expression after it still runs
    ),
    "tree": _opts("adfiCnNqsDFpugxJ", "LIP", "dirsfirst noreport gitignore"),
    "file": _opts("bLhiNs", longs="brief mime mime-type mime-encoding dereference no-dereference"),
    "stat": _opts("LfFt", "c", "dereference terse file-system", "format printf"),
    "du": _opts(
        "ahscbkmxLHPS",
        "dBt",
        "all human-readable summarize total bytes apparent-size dereference one-file-system si",
        "max-depth exclude threshold block-size",
    ),
    "df": _opts(
        "hHTiklaP",
        "tx",
        "human-readable si print-type local all inodes portability total",
    ),
    # not -F/--tab-file (reads a file it names)
    "findmnt": _opts(
        "AabCcDfiJklmnPRrsUuvxy",
        "dMNOoSTtw",
        "all ascii bytes nocanonicalize canonicalize df first-only invert json kernel list mtab noheadings pairs"
        " submounts raw fstab uniq notruncate nofsroot verify verbose shell output-all",
        "direction mountpoint task options output source target types timeout",
    ),
    # not --sysroot (reads a directory it names), -Q/--filter, -T/--tree (optional value)
    "lsblk": _opts(
        "ADJMOPSNvabdfilmnprstyzH",
        "EIewox",
        "noempty discard json merge output-all pairs scsi nvme virtio all bytes nodeps fs ascii list perms noheadings"
        " paths raw inverse topology shell zoned list-columns",
        "dedup include exclude output width sort",
    ),
    # not -s/--seconds or -c/--count (repeat forever or N times)
    "free": _opts(
        "bkmghlLtvw",
        longs="bytes kilo mega giga tera peta kibi mebi gibi tebi pebi human si lohi line total committed wide",
    ),
    "uptime": _opts("cprs", longs="container pretty raw since"),
    # UNIX options only; the BSD ones (no dash) are checked by _ps_ok, which also asks on a glued value
    "ps": _opts(
        "AeadNFfHjlMPyLmTcVwZ",
        "CGgpqstuUDOo",
        "deselect forest context headers no-headers signames cumulative version",
        "Group group pid ppid quick-pid sid tty user User format sort delimiter cols columns width rows lines",
    ),
    # batch mode only (-b -n N, see _sysinspect_ok); not -d (delay), -s, -S, -U, -i, -O
    "top": _opts("bcH1", "nopuEew"),
    # not -s/--sysroot (a directory it reads)
    "lscpu": _opts(
        "abBcJrxy",
        longs="all online bytes offline json raw hex physical output-all",
        longs_val="caches extended parse hierarchic",
        glued="Cep",
    ),
    # not -D (opens the device file it names)
    "lsusb": _opts("vt", "sd", "verbose tree"),
    # display only: not -x (-xxx "dangerous"), -q/-Q (DNS, cache file), -i/-p/-F (files), -M/-H/-A/-O/-G (access)
    "lspci": _opts("mtvkbDPn", "sd"),
    # not -s/--set (writes the chips) or -c/--config-file
    "sensors": _opts("fAujn", longs="fahrenheit no-adapter bus-list allow-no-sensors"),
    # prints only: not -b/--boot or -F/--file (set the name); a name operand sets it (see _sysinspect_ok)
    "hostname": _opts("aAdfiIsy", longs="domain fqdn long ip-address all-ip-addresses short"),
    "pwd": _opts("LP", longs="logical physical"),
    "which": _opts("as"),
    "type": _opts("aftpP"),
    "command": _opts("vV"),
    "id": _opts("ugGnrzZ", longs="user group groups name real zero context"),
    "uname": _opts(
        "asnrvmpio",
        longs="all kernel-name nodename kernel-release kernel-version machine processor hardware-platform"
        " operating-system",
    ),
    "date": _opts(
        "uR",
        "d",
        "utc universal rfc-email",
        "date iso-8601 rfc-3339",
        extra=r"-I(?:date|hours|minutes|seconds|ns)?",
    ),
    "sort": _opts(
        "bdfgiMhnRrsuVzcCm",
        "ktS",
        "ignore-leading-blanks dictionary-order ignore-case general-numeric-sort ignore-nonprinting month-sort"
        " human-numeric-sort numeric-sort random-sort reverse stable unique version-sort zero-terminated check merge",
        "key field-separator sort buffer-size parallel batch-size",
    ),
    "uniq": _opts(
        "cdDiuz",
        "fsw",
        "count repeated unique ignore-case zero-terminated",
        "skip-fields skip-chars check-chars",
    ),
    "cut": _opts(
        "snz",
        "bcfd",
        "only-delimited zero-terminated complement",
        "bytes characters fields delimiter output-delimiter",
    ),
    "tr": _opts("cCdst", longs="complement delete squeeze-repeats truncate-set1"),
    "jq": _opts(
        "rcesSnRCMaj" + _DIGITS,
        longs="raw-output compact-output exit-status slurp sort-keys null-input raw-input color-output"
        " monochrome-output ascii-output join-output tab stream seq",
        longs_val="indent",
    ),
    "yq": _opts(
        "rcenyYSMCaRx",
        longs="raw-output compact-output exit-status sort-keys null-input raw-input color-output monochrome-output"
        " ascii-output join-output yaml-output yaml-roundtrip xml-output tab",
        longs_val="indent width",
    ),
    "diff": _opts(
        "qsuciwbBaEZtTNyrde",
        "UCIxL",
        "brief report-identical-files ignore-case ignore-all-space ignore-space-change ignore-blank-lines text"
        " recursive new-file side-by-side ignore-trailing-space expand-tabs no-dereference strip-trailing-cr minimal",
        "unified context exclude color label",
    ),
    "cmp": _opts("bls", "ni", "verbose silent quiet print-bytes", "bytes ignore-initial"),
    "sha256sum": _opts("btz", longs="binary text zero tag untagged"),
    "sha1sum": _opts("btz", longs="binary text zero tag untagged"),
    "sha512sum": _opts("btz", longs="binary text zero tag untagged"),
    "md5sum": _opts("btz", longs="binary text zero tag untagged"),
    "basename": _opts("asz", "s", "multiple zero", "suffix"),
    "dirname": _opts("z", longs="zero"),
    "realpath": _opts(
        "emsqLPz",
        longs="canonicalize-existing canonicalize-missing no-symlinks quiet logical physical strip zero",
    ),
    "readlink": _opts(
        "fenvqsmz",
        longs="canonicalize canonicalize-existing canonicalize-missing no-newline verbose quiet silent zero",
    ),
    "git status": _opts(
        "sbvz",
        longs="short branch long ignored ahead-behind no-ahead-behind renames no-renames column no-column",
        longs_val="porcelain untracked-files ignore-submodules find-renames",
        glued="u",  # `-uno`; `-u X` is `-u` and then X
    ),
    "git diff": _opts("pusqbwaMCBRzicm" + _DIGITS, "GSn", _GIT_LOG_LONGS, _GIT_LOG_VAL, glued="U"),
    "git log": _opts("pusqbwaMCBRzicm" + _DIGITS, "GSn", _GIT_LOG_LONGS, _GIT_LOG_VAL, glued="U"),
    "git show": _opts("pusqbwaMCBRzicm" + _DIGITS, "GSn", _GIT_LOG_LONGS, _GIT_LOG_VAL, glued="U"),
    "git blame": _opts(
        "wMCefpslntb", "L", "porcelain line-porcelain incremental show-email show-name show-number root"
    ),
    "git ls-files": _opts(
        "cdmoiskuztvf",
        "x",
        "deleted modified others ignored cached stage killed unmerged directory no-empty-directory error-unmatch"
        " full-name recurse-submodules eol deduplicate exclude-standard",
        "exclude",
    ),
    "git describe": _opts(
        longs="tags all long always exact-match first-parent contains debug",
        longs_val="abbrev match exclude candidates",
    ),
    "git rev-parse": _opts(
        "q",
        longs="show-toplevel git-dir show-cdup show-prefix is-inside-work-tree is-bare-repository verify symbolic"
        " git-common-dir absolute-git-dir is-inside-git-dir quiet",
        longs_val="short abbrev-ref symbolic-full-name",
    ),
    "git remote": _opts("v", longs="verbose push all"),
    # the verb programs (_VERB_PROGRAMS): the bare name holds the options allowed without a verb, `git stash list` the
    # options of that verb; any other verb asks (a bare `git stash` pushes, `git reflog expire` deletes). `--` ends
    # none of them: a word after it is checked like the others
    "git stash": _opts(dashdash=False),
    "git stash list": _GIT_LOG_LISTING,
    "git stash show": _GIT_LOG_LISTING,
    "git reflog": _GIT_LOG_LISTING,
    "git reflog show": _GIT_LOG_LISTING,
    "git shortlog": _opts(
        "snec",
        longs="summary numbered email all no-merges merges first-parent reverse",
        longs_val="format group committer since until after before author grep max-count skip",
    ),
    # not -l/--long or --format (object sizes: a partial clone fetches the blobs it lacks), --full-tree (the paths from
    # the top of the repository, which may lie above the project)
    "git ls-tree": _opts("rdtz", longs="name-only name-status object-only full-name", longs_val="abbrev"),
    # not --stdin, nor --shell/--perl/--python/--tcl (the format quoted as code for another program)
    "git for-each-ref": _opts(
        longs="ignore-case omit-empty",
        longs_val="format sort count contains no-contains merged no-merged points-at color exclude",
    ),
    "git merge-base": _opts("a", longs="all octopus independent is-ancestor fork-point"),
    # not --objects/--missing or --cherry-pick (patch ids: a partial clone fetches the objects it lacks), --stdin
    "git rev-list": _opts(
        _DIGITS,
        "n",
        "all branches tags remotes no-merges merges first-parent reverse count date-order topo-order"
        " author-date-order left-right boundary parents children abbrev-commit",
        "max-count skip since until after before author committer grep abbrev",
    ),
    "git name-rev": _opts(longs="tags all always name-only undefined no-undefined", longs_val="refs exclude"),
    "git count-objects": _opts("vH", longs="verbose human-readable"),
    "git show-ref": _opts(
        "dsq", longs="head dereference verify exists branches heads tags quiet", longs_val="hash abbrev"
    ),
    # `--get KEY` only, for a key _GIT_CONFIG_READ_KEY names (see _readonly_argv_ok)
    "git config": _opts(longs="get"),
    # the daemon's listings. Not -H/--host or --context (another daemon), nor inspect/logs/exec/run (other verbs)
    "docker": _opts(dashdash=False),
    "docker ps": _opts("aqsl", "nf", "all quiet size latest no-trunc", "format filter last", dashdash=False),
    "docker images": _opts("aq", "f", "all quiet digests no-trunc", "format filter", dashdash=False),
    "docker version": _opts(valued="f", longs_val="format", dashdash=False),
    # not -H/--host, -M/--machine, --root, --image: they reach another system or tree. The verb is checked on its own.
    "systemctl": _opts(
        "aqlr",
        "notp",
        "user system no-pager no-legend all full plain quiet value recursive",
        "lines output type state property",
    ),
    # -n/-b take an optional value, glued (-n5, --lines=5) or a number word that is checked on its own: never
    # the next option (`-n --rotate`). `-b -1` (the boot before) is the -\d+ word; journalctl has no digit option.
    # Not -f/--follow (never ends), --vacuum-*/--rotate/--flush/--sync/... (write), -D/--file/--root/-M (elsewhere).
    "journalctl": _opts(
        "kexrqa",
        "upSUogt",
        "no-pager user system dmesg reverse catalog pager-end quiet no-hostname utc list-boots disk-usage all",
        "lines boot unit user-unit priority since until output grep identifier case-sensitive namespace",
        extra=r"-\d+",
        glued="nb",
    ),
    # B1b: the text and binary viewers (options as their --help lists them; xxd from its source).
    # xxd matches an option by its first letters (`-ps` is -p, `-revert` and `--r` are -r) and never clusters, so its
    # flags are whole words; not -r (writes), -R, -n, -t, -v.
    "xxd": _opts(valued="cglos", words="-a -b -C -d -E -e -i -p -ps -u"),
    "od": _opts(
        "abcdfilosxv",
        "AjNSt",
        "output-duplicates traditional",
        "address-radix endian skip-bytes read-bytes strings format width",
        glued="w",
    ),
    # not -f/--format-file (reads the file it names) or -e/--format
    "hexdump": _opts(
        "bXcCdoxv",
        "ns",
        "one-byte-octal one-byte-hex one-byte-char canonical two-bytes-decimal two-bytes-octal two-bytes-hex"
        " no-squeezing",
        "length skip color",
        glued="L",
    ),
    # not -T/--target; an `@FILE` operand is checked in _viewer_ok
    "strings": _opts(
        "adfwo" + _DIGITS,
        "ntesU",
        "all data print-file-name include-all-whitespace",
        "bytes radix encoding unicode output-separator",
    ),
    "nl": _opts(
        "p",
        "bdfhilnsvw",
        "no-renumber",
        "body-numbering section-delimiter footer-numbering header-numbering line-increment join-blank-lines"
        " number-format number-separator starting-line-number number-width",
    ),
    "tac": _opts("br", "s", "before regex", "separator"),
    "rev": _opts("0", longs="zero"),
    # not -c/--output-width, nor -S/--use-spaces: each pads to a width it is given (`-S 2000000000` prints gigabytes)
    "column": _opts(
        "tdmeLJx",
        "nOCNlEHRTWripos",
        "table table-noheadings table-maxout table-header-repeat keep-empty-lines json fillrows",
        "table-name table-order table-column table-columns table-columns-limit table-noextreme table-hide table-right"
        " table-truncate table-wrap tree tree-id tree-parent output-separator separator",
    ),
    "paste": _opts("sz", "d", "serial zero-terminated", "delimiters"),
    "comm": _opts("123z", longs="check-order nocheck-order total zero-terminated", longs_val="output-delimiter"),
    "join": _opts("iz", "aejotv12", "ignore-case check-order nocheck-order header zero-terminated"),
    "fold": _opts("bcs", "w", "bytes characters spaces", "width"),
    "fmt": _opts("cstu", "pwg", "crown-margin split-only tagged-paragraph uniform-spacing", "prefix width goal"),
    "expand": _opts("i", "t", "initial", "tabs"),
    "unexpand": _opts("a", "t", "all first-only", "tabs"),
    # it has no output file: it writes to stdout only, decoded (-d) too
    "base64": _opts("di", "w", "decode ignore-garbage", "wrap"),
    "seq": _opts("w", "fs", "equal-width", "format separator"),
    "nproc": _opts(longs="all", longs_val="ignore"),
    # not -v (runs the getconf of another environment)
    "getconf": _opts("a"),
    "arch": _opts(),
    # job B1a: echo only changes how it prints; printf has no option but -v (assigns a variable), so none is listed;
    # true/false/: and sleep take none. test/[ list their operators as words: any other dashed word (-v reads the
    # environment, -o a shell option, -nt/-a/-o) asks; _shell_builtin_ok checks the expression and sleep's duration
    "echo": _opts("neE"),
    "printf": _opts(),
    "true": _opts(),
    "false": _opts(),
    ":": _opts(),
    "test": _opts(words=_TEST_WORDS, dashdash=False),
    "[": _opts(words=_TEST_WORDS, dashdash=False),
    "sleep": _opts(),
    # job B2: exact spellings only (GNU takes any unambiguous prefix: `--in` is `--in-place`). Not -i/--in-place,
    # -f/--file, -l/--line-length, --debug, --follow-symlinks. _sed_scripts / _awk_program then read every word.
    "sed": _opts(
        "nErszu",
        "e",
        "quiet silent regexp-extended separate null-data unbuffered posix sandbox help version",
        "expression",
    ),
    "awk": _opts(valued="Fv", longs="sandbox", longs_val="field-separator assign"),
    "gawk": _opts(valued="Fv", longs="sandbox", longs_val="field-separator assign"),
    "mawk": _opts(valued="Fv", longs="sandbox", longs_val="field-separator assign"),
    # job B3: no option (`-P`, `-L`, `-e`, `-@` ask); _cd_ok checks the one directory
    "cd": _opts(),
}
#: The systemctl verbs that only print. Every other one (start, restart, enable, edit, daemon-reload, kill, ...) asks.
#: Not ``cat``, ``show-environment`` or ``show`` without a property list: they print ``Environment=`` lines, which may
#: hold tokens (the reason ``env`` is no builtin); see _systemctl_show_ok and _unit_env_dump.
_SYSTEMCTL_READ_VERBS = frozenset(
    {"status", "list-units", "list-unit-files", "list-timers", "list-sockets", "list-dependencies"}
    | {"list-jobs", "is-active", "is-enabled", "is-failed", "is-system-running", "get-default"}
)
#: How systemctl reads its options (systemd 259 ``systemctl --help``, plus the hidden ``--no-legend``, ``--fail``,
#: ``--irreversible``, ``--ignore-dependencies`` and ``--ignore-inhibitors``), so the verb is found where it does:
#: ``--job-mode fail cat x`` runs ``cat``. getopt takes any unambiguous prefix of a long option (``--mach``).
_SYSTEMCTL_GETOPT = _opts(
    "ahilqrvfT",
    "CHMPnopst",
    "after all before dry-run failed firmware-setup force full global help marked mkdir no-ask-password no-block"
    " no-pager no-reload now no-wall no-warn plain quiet read-only recursive reverse runtime show-transaction"
    " show-types stdin system user value verbose version wait with-dependencies no-legend fail irreversible"
    " ignore-dependencies ignore-inhibitors",
    "boot-loader-entry boot-loader-menu capsule check-inhibitors drop-in host image image-policy job-mode"
    " kill-subgroup kill-value kill-whom legend lines machine message output preset-mode property reboot-argument"
    " root signal state timestamp type what when",
)
_SYSTEMCTL_LONGS = _SYSTEMCTL_GETOPT.longs | _SYSTEMCTL_GETOPT.longs_val
#: The options that point systemctl at another system, tree, service manager or process set.
_SYSTEMCTL_ELSEWHERE = frozenset({"-C", "-H", "-M", "-s", "--capsule", "--host", "--machine", "--root", "--image"})
_SYSTEMCTL_ELSEWHERE |= frozenset({"--signal", "--kill-whom"})
#: The unit properties ``systemctl show -p`` may print unasked: state, ids and dependencies. Not ``Environment*``,
#: ``PassEnvironment``, ``ExecStart*`` (the command line with its arguments) or any other one.
_SYSTEMCTL_SAFE_PROPS = frozenset(
    {"ActiveState", "SubState", "LoadState", "UnitFileState", "MainPID", "ExecMainStatus", "Result", "Description"}
    | {"FragmentPath", "NRestarts", "ActiveEnterTimestamp", "MemoryCurrent", "CPUUsageNSec", "Id", "Names", "Type"}
    | {"Restart", "WantedBy", "After", "Before", "Requires", "Wants"}
)
#: The builtin process, hardware and journal viewers: a word of theirs the shell expands may become an option
#: (``journalctl *`` with a file ``-f`` follows forever, ``lsblk *`` with ``-H``), so none of them allows one. Every
#: other program is covered by _glob_option_word: a glob asks only where a file named ``-x`` matches it.
_GLOB_GUARDED = frozenset({"free", "uptime", "ps", "top", "lscpu", "lsusb", "lspci", "sensors", "hostname", "ip"})
_GLOB_GUARDED |= frozenset({"ss", "nvidia-smi", "lsblk", "systemctl", "journalctl", "findmnt"})
#: hexdump too: with a file ``-f.env``, ``hexdump *`` reads ``.env`` as its format file and prints it in the error.
_GLOB_GUARDED |= frozenset({"hexdump"})
#: The git readers added with them, docker too: ``git stash list *`` with a file ``--output=x`` writes x. (A quoted
#: pattern such as ``'a.*b'`` asks as well: the words checked here have their quotes removed.)
_GLOB_GUARDED |= frozenset(
    {"git stash", "git reflog", "git shortlog", "git ls-tree", "git for-each-ref", "git merge-base"}
    | {"git rev-list", "git name-rev", "git count-objects", "git show-ref", "git config", "docker"}
)
#: Programs whose builtin allows name a verb (``git stash list``, ``docker ps``): the verb picks the option spec, and
#: a verb without one asks (``git stash drop``, ``docker run``).
_VERB_PROGRAMS = frozenset({"git stash", "git reflog", "docker"})
#: The git readers whose operands may name a path from the top of the repository (``:/x``, ``:(top)x``, ``HEAD:x``),
#: which may lie above the project: the path checks read an operand from the working directory, so one with a ``:``
#: asks.
_GIT_TOP_RELATIVE = frozenset(
    {"git stash list", "git stash show", "git reflog", "git reflog show", "git shortlog", "git ls-tree"}
    | {"git for-each-ref", "git merge-base", "git rev-list", "git name-rev", "git count-objects", "git show-ref"}
)
#: The keys ``git config --get`` reads unasked, spelled exactly: who commits, line endings and file modes, the default
#: branch, the pull and push modes, a branch's upstream. Listed one by one: other ``core.*`` and ``push.*`` keys hold
#: commands and arguments that may carry a secret (``core.sshCommand``, ``core.askpass``, ``core.gitProxy``,
#: ``push.pushOption``), and so do ``remote.*.url``, ``url.*``, ``http.*`` and ``credential.*``. A key that still reads
#: like a secret (``branch.my-token.remote``) asks too. ``--get`` reads the global and system files too, for these keys
#: only; ``--global``/``--file``/``--show-origin``, ``--list`` and ``--get-regexp`` ask.
_GIT_CONFIG_READ_KEY = re.compile(
    r"user\.(?:name|email)|init\.defaultBranch|core\.(?:autocrlf|filemode|ignorecase|bare|eol)|pull\.(?:rebase|ff)"
    r"|push\.(?:default|autoSetupRemote)|branch\.(?!.*\.\.)[A-Za-z0-9_./-]+\.(?:remote|merge|rebase|pushRemote)"
)
_GIT_CONFIG_SECRETISH = re.compile(r"url|credential|token|pass|secret|auth|key|helper|cookie|header", re.IGNORECASE)
# job B1a: `printf *` with files `-v`, `PATH` and `tmp` is `printf -v PATH tmp`, which sets a variable
_GLOB_GUARDED |= frozenset({"printf"})
# `test *` with files `-v` and `z[$(id)]` is `test -v 'z[$(id)]'`: bash evaluates the subscript, which runs `id`
_GLOB_GUARDED |= frozenset({"test", "["})
# job B1b: the viewers too: `od *` with a file `--width=2000000000` asks for 2 GB, `tac *` with `-s` reads a separator
_GLOB_GUARDED |= frozenset({"xxd", "od", "strings", "nl", "tac", "rev", "column", "paste", "comm", "join", "fold"})
_GLOB_GUARDED |= frozenset({"fmt", "expand", "unexpand", "base64", "seq", "nproc", "getconf", "arch"})
#: jq/yq programs that read the environment (``env``, ``$ENV``, ``strenv``), load files or modules (``import``,
#: ``modulemeta``), or run a command.
#: yq's ``eval`` runs a string built at runtime (``eval("lo"+"ad_str(...)")``): no other spelling reaches those.
_QUERY_RISKY = re.compile(r"env|load|system|import|include|eval|modulemeta", re.IGNORECASE)
#: The ``make`` targets of BUILTIN_SANDBOXED_ALLOW: ``make test install`` runs every target named, so only these may.
_MAKE_TARGETS = frozenset({"test", "check", "lint"})
#: make options whose value is the next word (``-j``/``-l`` take an attached value only: ``-j install`` would hide a
#: target). ``-f``/``-C`` values are path arguments: _voids_allow keeps them inside the project.
_MAKE_VALUE_OPTS = (
    "fCIoWE",
    frozenset({"--file", "--makefile", "--directory", "--include-dir", "--old-file", "--assume-old"})
    | frozenset({"--new-file", "--assume-new", "--what-if", "--eval"}),
)
#: git subcommands that take a ``REV:path`` argument (``git show HEAD:.env``, ``git cat-file -p :.env``).
_GIT_REV_PATH = frozenset(
    {"show", "log", "diff", "blame", "cat-file", "grep", "ls-tree", "restore", "checkout", "rev-parse", "archive"}
)
#: ``git branch``/``git tag`` in list mode: (flags allowed, flags whose value is the next word, short letters allowed).
#: Anything else (``-d``, ``-m``, a new name) changes refs and asks; a pattern argument needs ``--list``/``-l``.
_REF_LIST_FLAGS = frozenset(
    {"--list", "--contains", "--no-contains", "--merged", "--no-merged", "--points-at", "--sort", "--format"}
    | {"--color", "--no-color", "--column", "--no-column", "--ignore-case", "--abbrev", "--no-abbrev"}
)
_REF_LIST_VALUE = frozenset(
    {"--contains", "--no-contains", "--merged", "--no-merged", "--points-at", "--sort", "--format"}
)
_REF_LIST: dict[str, tuple[frozenset[str], str]] = {
    "branch": (_REF_LIST_FLAGS | {"--all", "--remotes", "--verbose", "--show-current", "--quiet"}, "arlvqi"),
    "tag": (_REF_LIST_FLAGS, "li"),
}


def _takes_next(spec: _Opts, a: str) -> bool:
    """Option word ``a`` may take the next word as its value under ``spec``: a short cluster that ends in a valued
    letter (``-e``, ``-ie``) or a valued long without ``=`` (``--unit``). That next word may be ``--``, which then
    ends no options (``journalctl --unit -- -f`` follows forever)."""
    if a.startswith("--"):
        return a in spec.longs_val
    if len(a) > 1 and a.startswith("-"):
        for k, ch in enumerate(a[1:], 1):
            if ch in spec.valued:
                return k == len(a) - 1
            if ch in spec.glued:
                return False
    return False


def _opts_ok(spec: _Opts, args: list[str]) -> bool:
    """Every option in ``args`` is one ``spec`` lists, spelled exactly as listed."""
    i = 0
    while i < len(args):
        a = args[i]
        i += 1
        if a == "--":
            if spec.dashdash:
                break
            continue
        if a in spec.words or (spec.extra and spec.extra.fullmatch(a)):
            continue
        if a.startswith("--"):
            name, eq, _ = a.partition("=")
            if _takes_next(spec, a) and args[i : i + 1] == ["--"]:
                # a required value takes the `--` and the options go on, an optional one leaves it as the end: which
                # one is not listed, so this asks (skipping the next word would let `--lines --rotate` through)
                return False
            if name in spec.longs_val or (name in spec.longs and not eq):
                continue
            return False
        if len(a) > 1 and a.startswith("-"):
            for k, ch in enumerate(a[1:], 1):
                if ch in spec.flags:
                    continue
                if ch in spec.valued:
                    if k == len(a) - 1:
                        i += 1  # its value is the next word
                    break
                if ch in spec.glued:
                    break  # its value, if any, is the rest of the word: the next word is checked on its own
                return False
    return True


def _renames_off(spec: _Opts, args: list[str]) -> bool:
    """``--no-renames`` stands in ``args`` as an option: before any ``--`` and not after an option that may take the
    next word as its value (git reads ``--author --no-renames`` as an author pattern, ``-n --no-renames`` a count)."""
    prev = ""
    for a in args:
        if a == "--":
            return False
        bare_valued = prev in spec.longs_val or (prev[:1] == "-" and prev[1:2] != "-" and prev[-1:] in spec.valued)
        if a == "--no-renames" and not bare_valued:
            return True
        prev = a
    return False


def _ref_list_ok(sub: str, args: list[str]) -> bool:
    """``git branch|tag ARGS`` only lists refs."""
    allowed, letters = _REF_LIST[sub]
    listing = False
    positional = 0
    i = 0
    while i < len(args):
        a = args[i]
        i += 1
        name = a.split("=", 1)[0]
        if a.startswith("--"):
            if name not in allowed:
                return False
            listing = listing or name == "--list"
            if "=" not in a and name in _REF_LIST_VALUE and i < len(args) and not args[i].startswith("-"):
                i += 1  # its value
        elif a.startswith("-") and len(a) > 1:
            if sub == "tag" and re.fullmatch(r"-n\d*", a):
                continue
            if any(ch not in letters for ch in a[1:]):
                return False
            listing = listing or "l" in a
        else:
            positional += 1
    return positional == 0 or listing


def _ref_atoms_ok(args: list[str]) -> bool:
    """``git for-each-ref|branch|tag ARGS``: every ``%(...)`` in any word is a closed _REF_ATOM, and so is each
    ``--sort`` key after its ``-`` and ``version:``/``v:`` prefix."""
    for k, a in enumerate(args):
        if a.startswith("--sort=") or (k and args[k - 1] == "--sort"):
            key = a.removeprefix("--sort=").removeprefix("-")
            if not _REF_ATOM.fullmatch(re.sub(r"^(?:version|v):", "", key)):
                return False
        for atom in a.split("%(")[1:]:
            name, close, _ = atom.partition(")")
            if not close or not _REF_ATOM.fullmatch(name):
                return False
    return True


#: A plain word: an interface, a GPU id, a column list. Nothing the shell expands, no leading ``-``.
_PLAIN_WORD = re.compile(r"[A-Za-z0-9_.@:,][A-Za-z0-9_.@:,-]*")
#: ``ip`` matches its options and verbs by prefix (``-b`` is ``-batch``, ``ip a a`` is ``ip addr add``), so only these
#: exact words pass: global display options, the objects, and the listing verbs.
_IP_GLOBAL = frozenset(
    {"-br", "-brief", "-c", "-color", "-4", "-6", "-s", "-stats", "-d", "-details", "-j", "-json", "-p", "-pretty"}
    | {"-o", "-oneline"}
)
_IP_OBJECTS = frozenset(
    {"a", "addr", "address", "l", "link", "r", "ro", "route", "n", "neigh", "neighbor", "neighbour", "rule", "maddr"}
)
_IP_SHOW = frozenset({"show", "list", "ls", "lst"})
#: ``ss`` listing options; not -K/--kill, -D/--diag (writes), -F/--filter (reads), -E/--events (hangs), -N/--net.
_SS_OPTS = _opts(
    "tulnpaxws46emioHOr",
    longs="tcp udp listening numeric processes all summary extended memory info options no-header oneline resolve",
)
#: ``nvidia-smi`` query words (it never clusters options). Not -c (compute mode), -l/-lms (loop), -f (file), nor
#: anything that sets the GPU.
_NVSMI_FLAGS = frozenset({"-L", "--list-gpus", "-q", "--query", "-x", "--xml-format", "-u", "--unit"})
_NVSMI_VALUED = frozenset({"-d", "-i"})
_NVSMI_EQ = frozenset({"--display", "--id", "--query-gpu", "--query-compute-apps", "--format"})
#: ``nvidia-smi dmon|pmon`` display options; ``-c N`` is required, else they loop forever.
_NVSMI_MON_VALUED = frozenset({"-s", "-i", "-d"})


def _ip_ok(args: list[str]) -> bool:
    """``ip [OPTS] OBJECT [show [dev NAME | NAME]]`` with only the exact words above."""
    i = 0
    while i < len(args) and args[i] in _IP_GLOBAL:
        i += 1
    rest = args[i:]
    if not rest or rest[0] not in _IP_OBJECTS:
        return False
    rest = rest[1:]
    if not rest:
        return True
    if rest[0] not in _IP_SHOW:
        return False
    rest = rest[1:]
    if rest[:1] == ["dev"]:
        rest = rest[1:]
        return len(rest) == 1 and bool(_PLAIN_WORD.fullmatch(rest[0]))
    return not rest or (len(rest) == 1 and bool(_PLAIN_WORD.fullmatch(rest[0])))


def _ss_ok(args: list[str]) -> bool:
    """``ss`` with listing options and no filter but ``state NAME``."""
    if "--" in args or not _opts_ok(_SS_OPTS, [a for a in args if a.startswith("-")]):
        return False
    words = [a for a in args if not a.startswith("-")]
    pairs = zip(words[::2], words[1::2], strict=False)
    return len(words) % 2 == 0 and all(k == "state" and re.fullmatch(r"[a-z][a-z-]*", v) for k, v in pairs)


def _nvidia_smi_ok(args: list[str]) -> bool:
    """``nvidia-smi`` queries, ``topo -m``, and ``dmon|pmon -c N``; every value a plain word."""
    if args[:1] == ["topo"]:
        return args[1:] in (["-m"], ["--matrix"])
    mon = args[:1] in (["dmon"], ["pmon"])
    flags, valued = (frozenset(), _NVSMI_MON_VALUED | {"-c"}) if mon else (_NVSMI_FLAGS, _NVSMI_VALUED)
    counted = False
    i = 1 if mon else 0
    while i < len(args):
        a = args[i]
        i += 1
        name, eq, value = a.partition("=")
        if a in flags:
            continue
        if a in valued and i < len(args):
            value, i = args[i], i + 1
            if a == "-c":
                if counted or not re.fullmatch(r"[1-9][0-9]*", value):
                    return False
                counted = True
        elif not (eq and not mon and name in _NVSMI_EQ):
            return False
        if not _PLAIN_WORD.fullmatch(value):
            return False
    return counted or not mon


#: The builtin process and hardware viewers besides ps, and whether they take operands: only the chip names of
#: ``sensors``. ``hostname NAME`` sets the host name; for the others a word left over is a value nobody checked.
_SYSINSPECT_OPERANDS = {
    "free": False,
    "uptime": False,
    "top": False,
    "lscpu": False,
    "lsusb": False,
    "lspci": False,
    "hostname": False,
    "sensors": True,
}
#: An option value or operand of a process or hardware viewer: a list, a field, a bus id (``pid,%cpu``, ``1:2``).
_SYS_WORD = re.compile(r"[\w,.:+%=-]+")
#: BSD-style ps options (no dash) that print only what ps prints anyway: not ``e``, which appends the environment of
#: every process (tokens, keys: the reason ``env`` and ``printenv`` are not builtin). The value ones take the next word.
_PS_BSD_FLAGS = "arTxfjlsuvXHmcnSLVwZ"
_PS_BSD_VALUED = "pqtUOok"


def _expands(args: list[str]) -> bool:
    """An argument holds a glob, brace or substitution the shell may turn into other options (``ps ax ?`` with a file
    ``e``, ``sensors *`` with a file ``-s``)."""
    return any(hardline._EXPANDS & set(a) for a in args)


def _sysinspect_ok(name: str, spec: _Opts, args: list[str]) -> bool:
    """``name ARGS`` (see _SYSINSPECT_OPERANDS, after _opts_ok) leaves no word unchecked: each value is a plain word,
    not the next option _opts_ok skipped (``top -b -n1 -p -i``), and there is no operand but a ``sensors`` chip.
    ``top`` must run in batch mode for at most 9 rounds, or it runs until a person quits it."""
    if _expands(args):
        return False
    opts, positional = _options(args, spec.valued, spec.longs_val)  # glued values (`lscpu -ecpu`) are no words
    if any(v and (v.startswith("-") or not _SYS_WORD.fullmatch(v)) for _, v in opts):
        return False
    if positional and not (
        _SYSINSPECT_OPERANDS[name] and all(_SYS_WORD.fullmatch(p) and not p.startswith("-") for p in positional)
    ):
        return False
    if name == "top":
        given = dict(opts)
        return "-b" in given and re.fullmatch(r"[1-9]", given.get("-n", "")) is not None
    return True


def _ps_ok(spec: _Opts, args: list[str]) -> bool:
    """``ps ARGS`` prints no process environment: every UNIX (``-ef``) and BSD (``aux``) option is a listed one, a
    value option is last in its word and takes the next one (``-uxe`` is ``-u xe``, and with no user ``xe`` ps reads it
    as BSD ``uxe``), a dashed ``e`` comes only with options that cannot fail, no word names the ``environ`` field
    (``-o environ``) and none expands."""
    if _expands(args) or any("environ" in a for a in args):
        return False
    if any(a.startswith("-") and not a.startswith("--") and "e" in a for a in args):
        # a UNIX line that fails (`-ef -o args`, `-eTH`) is read again as BSD, where that e prints the environments:
        # only these options, which never fail together, may keep it
        return all(re.fullmatch(r"-[efFljyw]+", a) for a in args)
    i = 0
    while i < len(args):
        a = args[i]
        i += 1
        takes_value = False
        if a.startswith("--"):
            key, eq, value = a.partition("=")
            if key in spec.longs and not eq:
                continue
            if key not in spec.longs_val or (eq and not _SYS_WORD.fullmatch(value)):
                return False
            takes_value = not eq
        else:
            dashed = a.startswith("-")
            letters = a[1:] if dashed else a
            flags, valued = (spec.flags, spec.valued) if dashed else (_PS_BSD_FLAGS, _PS_BSD_VALUED)
            if not letters:
                return False
            for k, ch in enumerate(letters, 1):
                if ch in valued and k == len(letters):
                    takes_value = True
                elif ch not in flags:
                    return False
        if takes_value:
            if i == len(args) or args[i].startswith("-") or not _SYS_WORD.fullmatch(args[i]):
                return False
            i += 1
    return True


def _systemctl_show_ok(opts: list[tuple[str, str]]) -> bool:
    """``systemctl show`` with these options prints only properties of _SYSTEMCTL_SAFE_PROPS: at least one ``-p`` /
    ``--property`` is given (without one it prints every property, ``Environment=`` too) and each listed one is safe."""
    props = [p for key, value in opts if key in ("-p", "-P", "--property") for p in value.split(",")]
    return bool(props) and all(p in _SYSTEMCTL_SAFE_PROPS for p in props)


def _systemctl_options(args: list[str]) -> tuple[list[tuple[str, str]], list[str]] | None:
    """systemctl's options and positionals in ``args`` as it reads them (long options by their full name, so a value
    is never taken for the verb), or None when an option reaches elsewhere (_SYSTEMCTL_ELSEWHERE, by any spelling) or
    is unknown or ambiguous: then the verb cannot be told."""
    words: list[str] = []
    for k, a in enumerate(args):
        if a == "--":
            words += args[k:]
            break
        if a.startswith("--"):
            key, eq, value = a.partition("=")
            names = [key] if key in _SYSTEMCTL_LONGS else [o for o in _SYSTEMCTL_LONGS if o.startswith(key)]
            if len(names) != 1 or names[0] in _SYSTEMCTL_ELSEWHERE:
                return None
            a = names[0] + eq + value
        elif a.startswith("-") and len(a) > 1:
            for ch in a[1:]:
                if f"-{ch}" in _SYSTEMCTL_ELSEWHERE or ch not in _SYSTEMCTL_GETOPT.valued + _SYSTEMCTL_GETOPT.flags:
                    return None
                if ch in _SYSTEMCTL_GETOPT.valued:
                    break  # the rest of the word is its value
        words.append(a)
    return _options(words, _SYSTEMCTL_GETOPT.valued, _SYSTEMCTL_GETOPT.longs_val)


def _unit_env_dump(sub: str) -> bool:
    """``sub`` prints the ``Environment=`` of a unit or of the service manager: ``systemctl show-environment``,
    ``systemctl cat UNIT`` or a ``systemctl show`` that may list it. Like ``env``, a person confirms it in any mode."""
    argv = _argv(sub)
    if not argv or os.path.basename(argv[0]) != "systemctl":
        return False
    parsed = _systemctl_options(argv[1:])
    if parsed is None:
        return True
    opts, positional = parsed
    verb = positional[0] if positional else ""
    return verb in ("show-environment", "cat") or (verb == "show" and not _systemctl_show_ok(opts))


#: B1b: the viewers whose operands _viewer_ok checks beyond their options.
_VIEWER_OPERANDS = frozenset({"xxd", "strings", "seq", "getconf", "nproc", "arch"})
#: The xxd options that take the next word as their value (xxd reads ``-cols``/``-len`` so too; _opts_ok reads those
#: as a glued value, so the next word counts as an operand and the command asks).
_XXD_VALUED = frozenset({"-c", "-g", "-l", "-o", "-s"})
#: A ``seq`` operand: a plain decimal number (not ``inf``, ``nan`` or hex, which seq also reads: no end, or no bound) of
#: at most 20 digits on each side of the point, so its exact value is cheap to compute.
_SEQ_NUMBER = re.compile(r"\+?[0-9]{1,20}(?:\.[0-9]{1,20})?")
#: The most lines ``seq`` prints unasked: more only floods the output.
_SEQ_MAX_LINES = 100_000
#: A ``seq -f`` format: one float directive with a width and a precision of at most 2 digits, and a short text around
#: it (``%.999999999f`` prints a gigabyte for one number, and so does a long text on each of 100000 lines).
_SEQ_FORMAT = re.compile(r"[^%]{0,16}%[-+ #0']*[0-9]{0,2}(?:\.[0-9]{0,2})?[aAeEfFgG][^%]{0,16}")
#: A printf directive: what follows its ``%`` (flags, width, precision, length letters) up to the conversion; ``%%``
#: is text. bash's ``%(fmt)T`` ends at the ``%`` of its time format, which is matched on its own.
_FORMAT_DIRECTIVE = re.compile(r"%(%|(?:[^%A-Za-z]|[hlLqjzt])*)")
#: The most digits a printf width or precision may have: each pads its field to that many bytes
#: (``printf '%999999999d' 1`` prints a gigabyte).
_FORMAT_MAX_DIGITS = 3
#: The longest ``seq -s`` separator: it is printed between every two numbers, like the text of a format.
_SEQ_MAX_SEPARATOR = 16
#: The largest number over step a ``seq`` may count: seq adds the step in floating point, and a step below the precision
#: of the number (``seq 100000000000000000 0.0000000001 100000000000000000.000001``) prints that number millions of
#: times. Below a double's 2**52, so it holds in any precision seq uses.
_SEQ_MAX_SCALE = 10**15
#: The width options of nl, expand and unexpand: each pads a line or a tab to that many columns (``nl -w 2147483647``
#: prints gigabytes for a two-line file), so its value is a short number, or a list of them for the tab stops. nl's
#: line increment (``-i``) is held to the same short number.
_VIEWER_WIDTHS = {
    "nl": (frozenset({"-w", "--number-width", "-i", "--line-increment"}), re.compile(r"[0-9]{1,2}")),
    "expand": (frozenset({"-t", "--tabs"}), re.compile(r"[/+]?[0-9]{1,2}(?:,[/+]?[0-9]{1,2})*")),
    "unexpand": (frozenset({"-t", "--tabs"}), re.compile(r"[/+]?[0-9]{1,2}(?:,[/+]?[0-9]{1,2})*")),
}
#: The od and strings options whose value sizes a buffer: od's line width (``-w``, glued only, and ``--width=``) and
#: the shortest string od and strings print (``-S``/``--strings=``, ``-n``/``--bytes=``, strings' ``-NUM``), as
#: (glued, valued, long, bare long) spellings. ``od -w2000000000`` asks for 2 GB; od reads ``-S 2G`` and ``0x...``
#: too. A bare long takes the next word as its value (``strings --bytes 2000000000``); od's take theirs only after
#: ``=`` (``od --width 4`` reads a file ``4``).
_BUFFER_SIZES = {
    "od": ("w", "S", ("--width=", "--strings="), ()),
    "strings": ("", "n", ("--bytes=",), ("--bytes",)),
}
#: A ``getconf`` variable name (``PAGESIZE``, ``_NPROCESSORS_ONLN``): no ``=``, no path (``getconf PATH_MAX /etc``).
_GETCONF_VAR = re.compile(r"_?[A-Z][A-Z0-9_]*")


def _xxd_ok(args: list[str]) -> bool:
    """``xxd [OPTS] [INFILE]`` (after _opts_ok): a second operand is the file xxd writes (``xxd a.md out``), and xxd
    reads no option after its first operand, so any word after it is that file (``xxd a.md -p`` writes ``-p``). A glob
    may expand to either."""
    if _expands(args):
        return False
    i = 0
    while i < len(args):
        a = args[i]
        i += 1
        if a == "--":
            return len(args) - i <= 1
        if a in _XXD_VALUED:
            i += 1  # its value, as _opts_ok skipped it
        elif a == "-" or not a.startswith("-"):
            return i == len(args)  # the input, and nothing after it
    return True


def _wide_format(text: str) -> bool:
    """``text`` holds a printf directive whose width or precision is a ``*`` (the next argument gives it) or has more
    than _FORMAT_MAX_DIGITS digits."""
    wide = re.compile(rf"\*|[0-9]{{{_FORMAT_MAX_DIGITS + 1}}}")
    return any(m[1] != "%" and wide.search(m[1]) for m in _FORMAT_DIRECTIVE.finditer(text))


def _seq_ok(args: list[str]) -> bool:
    """``seq [OPTS] [FIRST [INCREMENT]] LAST`` with plain numbers that print at most _SEQ_MAX_LINES lines, counted
    exactly (a float takes ``1e30`` and ``1e30+7e13`` for one number; seq counts them apart), a step that moves every
    number (_SEQ_MAX_SCALE), and a bounded format and separator. No word expands: ``seq -s {x,-f%.9999999f} 1 100000``
    becomes a short separator and a format that floods."""
    if _expands(args):
        return False
    opts, positional = _options(args, "fs", frozenset({"--format", "--separator"}))
    if any(k in ("-f", "--format") and not _SEQ_FORMAT.fullmatch(v) for k, v in opts):
        return False
    if any(k in ("-s", "--separator") and len(v) > _SEQ_MAX_SEPARATOR for k, v in opts):
        return False
    if not 1 <= len(positional) <= 3 or not all(_SEQ_NUMBER.fullmatch(p) for p in positional):
        return False
    nums = [Fraction(p) for p in positional]
    one = Fraction(1)
    first, step, last = [one, one, *nums] if len(nums) == 1 else [nums[0], one, nums[1]] if len(nums) == 2 else nums
    return step > 0 and (last - first) / step < _SEQ_MAX_LINES and max(first, last) / step < _SEQ_MAX_SCALE


def _widths_ok(name: str, args: list[str]) -> bool:
    """``nl``/``expand``/``unexpand ARGS`` (after _opts_ok): each width option of _VIEWER_WIDTHS has a short value, and
    no word expands (a file ``-w2147483647`` would make ``nl *`` one)."""
    keys, value = _VIEWER_WIDTHS[name]
    opts, _ = _options(args, _READONLY_OPTS[name].valued, _READONLY_OPTS[name].longs_val)
    return not _expands(args) and all(value.fullmatch(v) for k, v in opts if k in keys)


def _buffer_sizes_ok(name: str, args: list[str]) -> bool:
    """``od``/``strings ARGS`` (after _opts_ok): each _BUFFER_SIZES value is a plain number of at most
    _FORMAT_MAX_DIGITS digits, and so is strings' ``-NUM``: one word of digits alone, at most once (strings reads the
    digits of a cluster and of several words as one number, ``-5n3`` and ``-12 -34`` ask)."""
    glued, valued, longs, bare = _BUFFER_SIZES[name]
    short = re.compile(rf"[0-9]{{1,{_FORMAT_MAX_DIGITS}}}")
    numeric = re.compile(rf"-[0-9]{{1,{_FORMAT_MAX_DIGITS}}}")
    numbers = 0
    i = 0
    while i < len(args):
        a, i = args[i], i + 1
        if a == "--":
            break
        if a in bare:
            a, i = a + "=" + (args[i] if i < len(args) else ""), i + 1  # its value is the next word
        if a.startswith(longs) and not short.fullmatch(a.partition("=")[2]):
            return False
        if a.startswith("--") or not a.startswith("-"):
            continue
        if numeric.fullmatch(a):
            numbers += 1
            continue
        for k, ch in enumerate(a[1:], 1):
            if ch in glued or ch in _READONLY_OPTS[name].valued:
                value = a[k + 1 :]
                if not value and ch not in glued:
                    value, i = (args[i] if i < len(args) else ""), i + 1  # the next word, as _opts_ok skipped it
                if ch in glued + valued and (not short.fullmatch(value) if value else ch in valued):
                    return False  # a bare `-w` is od's default width
                break
            if ch.isdigit():
                return False  # a digit beside another letter
    return numbers <= 1


def _viewer_ok(name: str, args: list[str]) -> bool:
    """The operands of the B1b viewers (see _VIEWER_OPERANDS) after _opts_ok: one input for ``xxd``, no ``@FILE`` for
    ``strings`` (binutils reads more options and file names from it, outside the roots too; a glob may become one),
    bounded numbers for ``seq``, one variable name (or ``-a`` alone) for ``getconf`` and none for ``nproc``/``arch``."""
    if name == "xxd":
        return _xxd_ok(args)
    if name == "strings":
        return not _expands(args) and not any(a.startswith("@") for a in args)
    if name == "seq":
        return _seq_ok(args)
    if name == "getconf":
        return args == ["-a"] or (len(args) == 1 and _GETCONF_VAR.fullmatch(args[0]) is not None)
    _, positional = _options(args, "", _READONLY_OPTS[name].longs_val)
    return not positional


def _sleep_seconds(args: list[str]) -> float | None:
    """The seconds ``sleep ARGS`` waits: one duration of _SLEEP_ARG, else None (not known)."""
    m = _SLEEP_ARG.fullmatch(args[0]) if len(args) == 1 else None
    return float(m[1]) * _SLEEP_UNIT[m[2]] if m is not None else None


def _shell_builtin_ok(name: str, args: list[str]) -> bool:
    """job B1a: ``test``/``[`` hold one expression: ``!``/``(`` in front, a plain string, a unary test or a binary
    comparison, and as many ``)`` behind as ``(`` in front; ``[`` ends with ``]``. A numeric comparison takes plain
    integers only (``[[`` would evaluate ``a[$(id)]`` as arithmetic; nothing that is no number passes). ``sleep``
    waits one duration of at most _SLEEP_MAX_SECONDS."""
    if name == "sleep":
        seconds = _sleep_seconds(args)
        return seconds is not None and seconds <= _SLEEP_MAX_SECONDS
    if name == "[":
        if args[-1:] != ["]"]:
            return False
        args = args[:-1]
    i = opened = 0
    while i < len(args) and args[i] in ("!", "("):
        opened += args[i] == "("
        i += 1
    end = len(args) - opened
    if end <= i or any(a != ")" for a in args[end:]):
        return False
    expr = args[i:end]
    if len(expr) == 1:
        return not expr[0].startswith("-")
    if len(expr) == 2:
        return expr[0] in _TEST_UNARY
    if len(expr) != 3 or expr[1] not in _TEST_BINARY:
        return False
    return expr[1] not in _TEST_NUMERIC or all(_ASCII_INT.fullmatch(a) for a in expr[::2])


# ── job B2: sed and awk read only when their whole script is read here; any doubt asks ──

#: sed's short options that only change how it reads or prints (see _READONLY_OPTS); ``e`` takes the script.
_SED_FLAGS = "nErszu"
_SED_LONGS = frozenset(
    {"--quiet", "--silent", "--regexp-extended", "--separate", "--null-data", "--unbuffered", "--posix", "--sandbox"}
    | {"--help", "--version"}
)
#: sed commands that print or edit only the pattern and hold space: not a i c (text), r R w W (files), e (runs the
#: pattern space), F z v L, nor ``l N`` (no argument is read after these). Not ``D``: it restarts the cycle without
#: reading a line, so ``G;D`` never ends.
_SED_PLAIN = frozenset("pPdnNgGhHx=l")
#: The delimiters of an ``s``/``y`` command or a ``\cREc`` address read here: punctuation that is no bracket, escape,
#: anchor or quote (``s|a|b|``, ``\,x,``). Any other asks.
_SED_DELIMS = frozenset("/|,:#!@%+=~;._-")
_SED_LABEL = re.compile(r"[A-Za-z0-9_.-]+")
#: The most copies of a cycle's input (its lines and the hold space it starts with) a sed script may hold in its
#: pattern or hold space (_sed_grow): ``s/.*/&&&&&&&&&&/`` ten times makes 10**10. The hold space must hold its old
#: self at most once: it carries over to the next line, so ``G;H`` doubles it on every line (2**lines).
_SED_MAX_GROWTH = 16
#: A regex that may match the empty string at every place (``x*``, ``a\?``, ``\(\)``, ``\b``) or, empty, repeats the
#: last one: a ``g`` replacement then goes in between every two characters.
_SED_MAY_MATCH_EMPTY = re.compile(r"[*?{|(^$]|\\[?{|(bB<>`'+]")
_SED_COUNT = re.compile(r"[ \t]*[0-9]*")
_AWKS = frozenset({"awk", "gawk", "mawk"})
#: awk words that run a program, read a file or the environment, or reach every variable by its name: with any of
#: these outside a string the program asks (``getline < F``, ``system()``, ``ARGV[1] = F``, ``SYMTAB["ENVIRON"]``).
#: ``bindtextdomain`` and ``dcgettext`` read message catalogs from a directory they name.
#: ``while``, ``for``, ``do`` and a function (recursion) may never end (``BEGIN{while(1);}``).
_AWK_RISKY = frozenset(
    {"system", "getline", "close", "fflush", "ENVIRON", "PROCINFO", "SYMTAB", "FUNCTAB", "ARGV"}
    | {"bindtextdomain", "dcgettext", "dcngettext"}
    | {"while", "for", "do", "function", "func"}
    # the format of every number print or a concatenation turns into text (`OFMT="%.999999999f"` pads a gigabyte)
    | {"OFMT", "CONVFMT"}
)
_AWK_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_AWK_ASSIGN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=.*", re.DOTALL)
#: The awk variables no ``-v`` or operand assignment may set: ``NF=2000000000`` makes that many fields.
_AWK_SIZED = frozenset({"NF", "OFMT", "CONVFMT"})
#: The format of a printf/sprintf: one string literal with no escape awk decodes to a ``%`` (``\045``, ``\x25``), right
#: before its first argument or the end of the call (``printf "%" n "d"`` builds one at runtime); see _awk_format.
#: The blanks after the ``(`` belong to it: two blank runs next to each other made a failed match quadratic.
_AWK_FORMAT = re.compile(r'[ \t]*(?:(\()[ \t]*)?"((?:[^"\\\n]|\\[ntrfvab\\"/])*)"[ \t]*')
#: What may follow the ``)`` of ``printf (...)``: anything else joins the list to more format (``printf ("%5d") $1``).
_AWK_PRINTF_END = re.compile(r"[ \t]*(?:[;}\n]|$)")
#: A field with a literal index of at most _FORMAT_MAX_DIGITS digits (``$2``, ``$ 10``): any other one is checked.
_AWK_SMALL_FIELD = re.compile(rf"\$[ \t]*[0-9]{{1,{_FORMAT_MAX_DIGITS}}}(?![0-9A-Za-z_.])")
#: What makes the variable or field before it an assignment target: ``=`` (not ``==``), ``op=``, ``++``, ``--``.
_AWK_ASSIGNED = re.compile(r"[ \t]*(?:=(?!=)|[-+*/%^]=|\*\*=|\+\+|--)")


def _sed_scripts(args: list[str]) -> list[int] | None:
    """The indexes in ``args`` (sed's arguments) of the words that hold its script (each ``-e``/``--expression`` value,
    or the first operand when there is none), or None when sed may do more than print: an option not in _SED_FLAGS /
    _SED_LONGS by its exact spelling, anywhere (GNU reads options after operands too: ``sed p f -i``), or a script
    _sed_script_ok does not read in full. The ``-e`` parts are joined with newlines, as sed joins them."""
    scripts: list[int] = []
    parts: list[str] = []
    operands: list[int] = []
    info = False
    i = 0
    while i < len(args):
        a = args[i]
        i += 1
        if a == "--":
            operands += range(i, len(args))
            break
        if a.startswith("--"):
            key, eq, value = a.partition("=")
            if key == "--expression":
                if not eq:
                    if i == len(args):
                        return None
                    value, i = args[i], i + 1
                scripts.append(i - 1)
                parts.append(value)
            elif eq or key not in _SED_LONGS:
                return None
            info = info or key in ("--help", "--version")
            continue
        if len(a) > 1 and a.startswith("-"):
            for k, ch in enumerate(a[1:], 1):
                if ch == "e":
                    value, at = a[k + 1 :], i - 1
                    if not value:
                        if i == len(args):
                            return None
                        value, at, i = args[i], i, i + 1
                    scripts.append(at)
                    parts.append(value)
                    break
                if ch not in _SED_FLAGS:
                    return None
            continue
        operands.append(i - 1)
    if not parts:
        if not operands:
            return [] if info else None
        scripts.append(operands[0])
        parts.append(args[operands[0]])
    return scripts if _sed_script_ok("\n".join(parts)) else None


def _sed_script_ok(s: str) -> bool:
    """``s`` is a sed script of only addresses, _SED_PLAIN commands, ``q``/``Q`` with an exit code, ``y``, ``s`` with
    the flags g p I i M m and a count, ``b``/``t``/``T``/``:`` labels and balanced ``{}`` blocks, read in full. Not a
    comment, not a command this does not list, not an ``s`` flag ``w`` or ``e``, not a branch back to a label before
    it (``:a;ba`` never ends), and not one that may grow without bound (_sed_grow, _SED_MAX_GROWTH). ASCII only:
    in a GBK-like locale sed reads a byte pair that ends in a backslash as one character, so an ``s`` command would
    end elsewhere than read here, and its flags could be ``e``."""
    if "\0" in s or not s.isascii():
        return False
    labels: set[str] = set()
    sizes = ((1, 0), (0, 1))  # the pattern and hold space, as copies of (the lines read, the hold space before)
    depth, i, n = 0, 0, len(s)
    while True:
        while i < n and s[i] in " \t\n;":
            i += 1
        if i >= n:
            (pat_l, pat_h), (hold_l, hold_h) = sizes
            return depth == 0 and hold_h <= 1 and max(pat_l, pat_h, hold_l) <= _SED_MAX_GROWTH
        c = s[i]
        if c == "}":
            depth -= 1
            i += 1
            if depth < 0:
                return False
        elif c == ":":
            m = _SED_LABEL.match(s, i + 1)
            if not m or s[m.end() : m.end() + 1] not in ("", " ", "\t", "\n", ";"):
                return False  # sed reads a label up to a blank or `;`: `:a}` is the label `a}`
            labels.add(m[0])
            i = m.end()
        else:
            i = _sed_address(s, i)
            if 0 <= i < n and s[i] == "!":
                i += 1
            while 0 <= i < n and s[i] in " \t":
                i += 1
            if i < 0 or i >= n:
                return False
            c = s[i]
            i += 1
            if c == "{":
                depth += 1
                continue
            if c in "qQ":
                m = _SED_COUNT.match(s, i)
                i = m.end() if m else -1
            elif c in "btT":
                while i < n and s[i] in " \t":
                    i += 1
                m = _SED_LABEL.match(s, i)
                if m:
                    if m[0] in labels:
                        return False  # a branch back may loop forever
                    i = m.end()
                if s[i : i + 1] not in ("", " ", "\t", "\n", ";"):
                    return False  # `b}`: sed reads `}` as the label
            elif c == "s":
                start = i + 1
                mid = _sed_part(s, start, s[i : i + 1], True)
                end = i = _sed_part(s, mid, s[i : i + 1], False)
                while 0 <= i < n and s[i] in "gpIiMm0123456789":
                    i += 1
                if end >= 0:
                    sizes = _sed_grow(sizes, c, _sed_s_growth(s[start : mid - 1], s[mid : end - 1], s[end:i]))
            elif c == "y":
                i = _sed_y(s, i)
            elif c not in _SED_PLAIN:
                return False
            else:
                sizes = _sed_grow(sizes, c)
            if i < 0:
                return False
        while i < n and s[i] in " \t":
            i += 1
        if i < n and s[i] not in ";\n}":
            return False


_SedSizes = tuple[tuple[int, int], tuple[int, int]]


def _sed_grow(sizes: _SedSizes, c: str, factor: int = 1) -> _SedSizes:
    """``sizes`` (the pattern and hold space, see _sed_script_ok) after command ``c`` may run: an address or a branch
    may skip it, so each takes the larger of both outcomes (``h`` keeps the larger of the old and the new hold space).
    An ``s`` multiplies the pattern space by ``factor``; ``N`` and ``n`` read a line."""
    pat, hold = sizes
    most = (max(pat[0], hold[0]), max(pat[1], hold[1]))
    grown = {
        "s": ((pat[0] * factor, pat[1] * factor), hold),
        "G": ((pat[0] + hold[0], pat[1] + hold[1]), hold),
        "H": (pat, (hold[0] + pat[0], hold[1] + pat[1])),
        "g": (most, hold),
        "h": (pat, most),
        "x": (most, most),
        "N": ((pat[0] + 1, pat[1]), hold),
        "n": ((max(pat[0], 1), pat[1]), hold),
    }
    pat, hold = grown.get(c, sizes)
    cap = _SED_MAX_GROWTH + 1  # past the limit the script asks anyway: no number of thousands of digits to multiply
    return (min(pat[0], cap), min(pat[1], cap)), (min(hold[0], cap), min(hold[1], cap))


def _sed_s_growth(regex: str, replacement: str, flags: str) -> int:
    """How many times ``s/regex/replacement/flags`` may multiply the pattern space: each ``&`` or ``\\N`` copies the
    match; with ``g`` every match is replaced, and the other text of the replacement goes in at each one, at every
    character when the regex may match empty (_SED_MAY_MATCH_EMPTY)."""
    parts = re.findall(r"\\.|.", replacement, re.DOTALL)
    copies = sum(p == "&" or re.fullmatch(r"\\[0-9]", p) is not None for p in parts)
    text = len(parts) - copies
    if "g" not in flags:
        return max(1, copies)
    if not regex or _SED_MAY_MATCH_EMPTY.search(regex):
        return max(1, copies) + text
    return max(1, copies + text)


def _sed_address(s: str, i: int) -> int:
    """The index after the address at ``s[i]`` (none, ``N``, ``first~step``, ``$``, ``/re/`` or ``\\cREc`` with I/M
    flags, and ``,`` with ``N``, ``$``, a regex, ``+N`` or ``~N``), or -1 when it does not parse."""
    i = _sed_one_address(s, i, True)
    if i < 0 or s[i : i + 1] != ",":
        return i
    if s[i + 1 : i + 2] in ("+", "~"):
        j = i + 2
        while j < len(s) and s[j].isdigit():
            j += 1
        return j if j > i + 2 else -1
    j = _sed_one_address(s, i + 1, False)
    return j if j > i + 1 else -1


def _sed_one_address(s: str, i: int, first: bool) -> int:
    n = len(s)
    if i < n and s[i].isdigit():
        while i < n and s[i].isdigit():
            i += 1
        if first and s[i : i + 1] == "~":
            j = i + 1
            while j < n and s[j].isdigit():
                j += 1
            return j if j > i + 1 else -1
        return i
    if s[i : i + 1] == "$":
        return i + 1
    if s[i : i + 1] in ("/", "\\"):
        delim, start = ("/", i + 1) if s[i] == "/" else (s[i + 1 : i + 2], i + 2)
        i = _sed_part(s, start, delim, True)
        while 0 <= i < n and s[i] in "IM":
            i += 1
    return i


def _sed_part(s: str, i: int, delim: str, regex: bool) -> int:
    """The index after the ``delim`` that ends the regex (``regex``) or replacement that starts at ``s[i]``, as GNU sed
    splits it (a backslash escapes the next character), or -1: no end, a newline in it, a delimiter not in
    _SED_DELIMS, or a delimiter inside a regex's ``[...]`` (GNU ends the regex there, POSIX does not: none guessed)."""
    if i < 0 or delim not in _SED_DELIMS:
        return -1
    bracket = -1  # where the open bracket expression starts
    n = len(s)
    while i < n:
        c = s[i]
        if c == "\n":
            return -1
        if c == "\\":
            if i + 1 >= n or s[i + 1] == "\n":
                return -1
            i += 2
            continue
        if c == delim:
            return -1 if bracket >= 0 else i + 1
        if regex and bracket < 0 and c == "[":
            bracket = i
            i += 1
            if s[i : i + 1] == "^":
                i += 1
            if s[i : i + 1] == "]":
                i += 1  # a leading `]` is a member, not the end
            continue
        if bracket >= 0 and c == "[" and s[i + 1 : i + 2] in (":", ".", "="):
            end = s.find(s[i + 1] + "]", i + 2)
            if end < 0:
                return -1
            i = end + 2
            continue
        if bracket >= 0 and c == "]":
            bracket = -1
        i += 1
    return -1


def _sed_y(s: str, i: int) -> int:
    """The index after ``y/src/dst/`` whose ``y`` is at ``s[i - 1]``, or -1: the two parts must be as long as each
    other once ``\\\\``, ``\\n`` and an escaped delimiter count one character (any other escape asks)."""
    delim = s[i : i + 1]
    lengths = []
    j = i + 1
    for _ in range(2):
        end = _sed_part(s, j, delim, False)
        if end < 0:
            return -1
        part = s[j : end - 1]
        if re.search(rf"\\[^\\n{re.escape(delim)}]", part.replace("\\\\", "")):
            return -1
        lengths.append(len(part) - part.count("\\") + part.count("\\\\"))
        j = end
    return j if lengths[0] == lengths[1] else -1


def _awk_program(args: list[str]) -> int | None:
    """The index in ``args`` (awk's arguments) of its program, or None when awk may do more than read: an option but
    ``-F``/``-v`` (glued or not), ``--field-separator=``, ``--assign=``, ``--sandbox`` and ``--`` (a program file,
    an include, an extension, ``-W``...), a ``-v`` that is no ``NAME=value``, a word after the program that starts
    with ``-`` (gawk reads it as a file, another awk may read it as an option), or a program _awk_code_ok refuses."""
    i = 0
    while i < len(args):
        a = args[i]
        i += 1
        if a == "--":
            break
        if a in ("-F", "-v"):
            if i == len(args):
                return None
            value, i = args[i], i + 1
        elif a.startswith(("-F", "-v")):
            value = a[2:]
        elif a.startswith(("--field-separator=", "--assign=")):
            value = a.partition("=")[2]
        elif a == "--sandbox":
            continue
        elif a.startswith("-"):
            return None
        else:
            i -= 1
            break
        if a.startswith(("-v", "--assign")) and (
            not _AWK_ASSIGN.fullmatch(value) or value.partition("=")[0] in _AWK_SIZED
        ):
            return None
    if i >= len(args) or args[i].startswith("-") or any(a.startswith("-") and a != "-" for a in args[i + 1 :]):
        return None
    if any(_AWK_ASSIGN.fullmatch(a) and a.partition("=")[0] in _AWK_SIZED for a in args[i + 1 :]):
        return None  # an operand `NAME=value` is an assignment, made when awk reaches it
    return i if _awk_code_ok(args[i]) else None


def _awk_code_ok(prog: str) -> bool:
    """``prog`` (one awk program) holds outside its string literals no ``|`` (a pipe, ``|&``, ``||``), ``>`` (a
    redirect; a comparison too), ``@`` (``@load``, ``@include``, an indirect call), ``#`` (a comment, whose text may
    hold a quote), backslash, NUL, non-ASCII character or _AWK_RISKY word. A ``/`` may open a regex, inside which a
    ``"`` opens no string, and only awk's parser tells a regex from a division: after the first ``/`` no ``"`` is read
    as a string, so it asks instead (``/re/ {print "x"}`` asks; ``{print $1 "/" $2}`` does not), and a backslash
    may follow, but never before a line break (a continuation hides an ``=`` or ``++``: ``NF \\<newline>= 1e9``). Its
    brackets balance (``{print`` asks). Nothing pads or adds fields without bound: a printf/sprintf format is one
    literal with no wide directive (_awk_format), and neither ``NF`` nor a field with no small literal index
    (_awk_field_ok) is assigned, nor named in a program that calls ``sub``/``gsub`` (their third argument is one)."""
    slash = sized = subs = False
    opened: list[str] = []
    i, n = 0, len(prog)
    while i < n:
        c = prog[i]
        if c == '"' and not slash:
            j = i + 1
            while j < n and prog[j] != '"':
                if prog[j] in "\n\0":
                    return False
                j += 2 if prog[j] == "\\" else 1
            if j >= n:
                return False
            i = j + 1
            continue
        if c in '"|>@#\0' or (c == "\\" and (not slash or prog[i + 1 : i + 2] in ("\n", "\r"))) or not c.isascii():
            return False
        if c == "/":
            slash = True
        if c == "$" and not _AWK_SMALL_FIELD.match(prog, i):
            ok, field = _awk_field_ok(prog, i)
            if not ok:
                return False
            sized = sized or field
        if c in "{([":
            opened.append(c)
        elif c in "})]":
            top = opened.pop() if opened else ""
            if top + c not in ("{}", "()", "[]", "p)") or (top == "p" and not _AWK_PRINTF_END.match(prog, i + 1)):
                return False
        m = _AWK_WORD.match(prog, i)
        if m:
            if m[0] in _AWK_RISKY:
                return False
            if m[0] in ("printf", "sprintf"):
                f = _awk_format(prog, m.end())
                if f is None:
                    return False
                if m[0] == "printf" and f[1]:
                    opened.append("p")  # printf's own `(`, checked at its `)`
                    i = f.end(1)
                    continue
            if m[0] == "NF" and _awk_assigned(prog, i, m.end()):
                return False
            sized = sized or m[0] == "NF"
            subs = subs or m[0] in ("sub", "gsub")
            i = m.end()
            continue
        i += 1
    return not opened and not (sized and subs)


def _awk_format(prog: str, i: int) -> re.Match[str] | None:
    """The format of the printf/sprintf that ends at ``prog[i]``: one string literal (_AWK_FORMAT) with no directive
    _wide_format refuses, that is the whole first argument. Only ``,`` or ``)`` may follow it, and without a ``(``
    also ``;``, ``}``, a line break or the end; anything else joins it to more format (``printf "%5d" "%2000000000d"``).
    A string after the argument list of ``printf (...)`` is checked at its ``)`` (_AWK_PRINTF_END); one after
    ``sprintf(...)`` joins its result, which is text."""
    m = _AWK_FORMAT.match(prog, i)
    if m is None or _wide_format(m[2]):
        return None
    after = prog[m.end() : m.end() + 1]
    return m if after in ((",", ")") if m[1] else (",", ")", ";", "}", "\n", "")) else None


def _awk_assigned(prog: str, start: int, end: int) -> bool:
    """The variable or field at ``prog[start:end]`` is assigned: ``=``, ``op=``, ``++``/``--`` after it or before."""
    k = start
    while k > 0 and prog[k - 1] in " \t":  # by index, not a slice: one per word would make the check quadratic
        k -= 1
    return _AWK_ASSIGNED.match(prog, end) is not None or prog[k - 2 : k] in ("++", "--")


def _awk_field_ok(prog: str, i: int) -> tuple[bool, bool]:
    """The ``$`` at ``prog[i]`` (no _AWK_SMALL_FIELD) as (allowed, a field it names): a variable, array element or
    parenthesised index is, unless it is assigned (``$i = 1``, ``$(NF+1e9)++``); no ``/``, quote, backslash or ``$``
    may be inside (a regex or string there could hide a bracket, and a nested field would be scanned again). A ``$``
    before ``/``, ``)`` or ``]`` is a regex anchor (``/a$/``), no field. Any other index is not allowed: a literal of
    more digits (``$1e9``, ``$.1e10``, ``$0x3B9ACA00``), a string awk reads as a number (``$"1e9"``) or one computed
    with ``+``, ``-``, ``!`` or ``$`` in front."""
    j = i + 1
    while j < len(prog) and prog[j] in " \t":
        j += 1
    rest = prog[j : j + 1]
    if rest and rest in "/)]":
        return True, False
    m = _AWK_WORD.match(prog, j)
    if m:
        j = m.end()
    elif rest != "(":
        return False, True
    while True:  # `$a[1][2]`: each subscript, after blanks too (`$a [1]`, `$int (1e9)` is a call)
        k = j
        while prog[k : k + 1] in (" ", "\t"):
            k += 1
        if prog[k : k + 1] not in ("(", "["):
            break
        j, depth = k, 0
        while j < len(prog):
            depth += prog[j] in "(["
            depth -= prog[j] in ")]"
            if prog[j] in '/"\\$' or depth < 0:
                return False, True
            j += 1
            if depth == 0:
                break
    return not _awk_assigned(prog, i, j), True


def _script_words(argv: list[str]) -> frozenset[int]:
    """The indexes in ``argv`` of the sed script or awk program it runs, when _readonly_argv_ok reads it in full: such
    code reads, writes and runs no file, so its words are no paths (like grep's pattern: ``sed -n '/a|b/p'``,
    ``awk -F'|' '{print $2}'``). Empty for any other command, or for one that does not parse."""
    name = os.path.basename(argv[0]) if argv else ""
    if name == "sed":
        found = _sed_scripts(argv[1:])
    elif name in _AWKS:
        at = _awk_program(argv[1:])
        found = None if at is None else [at]
    else:
        return frozenset()
    return frozenset(k + 1 for k in found or ())


def _shell_rewrites(sub: str) -> bool:
    """``sub`` as written holds an unquoted glob character or a ``$'...'``/``$"..."`` word: the shell turns either into
    other words after the script was read here. A glob gives file names, which sed reads as options (GNU sed takes
    them after operands too: a file ``-i`` or ``--expression=1e id``) and awk as its program (a file
    ``BEGIN{system("id")}``); ``$'...'`` decodes ``\\x2f`` to a ``/`` that splits an ``s`` command. So does an unquoted
    ``~`` that starts a word, or follows a ``=`` or ``:`` (bash expands it in a word that looks like an assignment): it
    becomes a path (``awk ~+`` runs the program the working directory's path spells). So does an unquoted brace word
    with a ``,`` or ``..`` after its ``{``: ``{~+,x}`` gives ``~+`` and ``x``, ``{a,b}.md`` two words."""
    i, n = 0, len(sub)
    brace = False  # an unquoted `{` earlier in this word
    while i < n:
        c = sub[i]
        if c in "*?[" or (c == "$" and sub[i + 1 : i + 2] in ("'", '"')):
            return True
        if c == "~" and (i == 0 or sub[i - 1] in " \t\n;&|()<>=:{,"):
            return True
        if c == "{":
            brace = True
        elif c in " \t\n;&|()<>":
            brace = False
        elif brace and (c == "," or sub.startswith("..", i)):
            return True
        i = hardline._span_end(sub, i) + 1  # a quoted string or an escape is one unit: its glob is text
    return False


def _readonly_argv_ok(tokens: list[str], spelled: str = "") -> bool:
    """``tokens`` (one simple command, as written) uses only the options of a builtin read-only command that are known
    to be safe (see _READONLY_OPTS), and no query or argument that writes or runs something. Other commands pass.
    ``spelled``: the command as written, for what the shell rewrites after ``tokens`` were read (_shell_rewrites)."""
    if not tokens:
        return True
    name = os.path.basename(tokens[0])
    args = tokens[1:]
    if name == "git":
        if not args:
            return True
        sub, args = args[0], args[1:]
        if sub in _REF_LIST:
            return _ref_list_ok(sub, args) and _ref_atoms_ok(args)
        name = f"git {sub}"
    if name in _GLOB_GUARDED and _expands(args):
        return False
    if name in _VERB_PROGRAMS:
        if args and not args[0].startswith("-"):
            name, args = f"{name} {args[0]}", args[1:]
            if name not in _READONLY_OPTS:
                return False
        elif _options(args, _READONLY_OPTS[name].valued, _READONLY_OPTS[name].longs_val)[1]:
            return False  # options only: a word after them may be read as the verb
    if name == "ip":
        return _ip_ok(args)
    if name == "ss":
        return _ss_ok(args)
    if name == "nvidia-smi":
        return _nvidia_smi_ok(args)
    spec = _READONLY_OPTS.get(name)
    if spec and not _opts_ok(spec, args):
        return False
    if _follows_links(name, args):
        return False
    # Not _options: git takes the value of --abbrev, --color, --decorate and others only glued, so the word after the
    # bare long is an operand. Only a glued --opt=value before `--` is surely no operand.
    end = args.index("--") if "--" in args else len(args)
    if name in _GIT_TOP_RELATIVE and any(
        ":" in a and not (i < end and a.startswith("--") and "=" in a) for i, a in enumerate(args)
    ):
        return False
    if name == "git stash show" and _STASH_SHOW_FORMATS.isdisjoint(args):
        return False
    if (
        spec is _GIT_LOG_LISTING
        and any(a.split("=", 1)[0] in _GIT_LISTING_DIFFS for a in args)
        and not _renames_off(spec, args)
    ):
        return False
    # a %G placeholder in a --format, --pretty or --group value checks the commit's signature: git runs gpg.program (or
    # gpg.ssh.program) on every signed commit it prints (see _GIT_SIGNATURE_PLACEHOLDER for the spellings). git log and
    # git show take the same --format and --pretty values, so they ask too
    if (spec is _GIT_LOG_LISTING or name in ("git shortlog", "git log", "git show")) and any(
        _GIT_SIGNATURE_PLACEHOLDER.search(a) for a in args
    ):
        return False
    if name == "git for-each-ref" and not _ref_atoms_ok(args):
        return False  # its %(signature) atoms run gpg.program as %G does (_REF_ATOM)
    if name == "git config":
        key = args[1] if len(args) == 2 and args[0] == "--get" else ""
        return bool(_GIT_CONFIG_READ_KEY.fullmatch(key)) and not _GIT_CONFIG_SECRETISH.search(key)
    if name in ("test", "[", "sleep"):
        return _shell_builtin_ok(name, args)
    if name == "printf" and any(_wide_format(a) for a in args):
        return False  # printf reuses its format for the arguments: any word may be one
    if (name == "sed" or name in _AWKS) and _shell_rewrites(spelled):
        return False
    if name == "sed":
        return _sed_scripts(args) is not None
    if name in _AWKS:
        return _awk_program(args) is not None
    if name == "make":
        _, positional = _options(args, *_MAKE_VALUE_OPTS)
        return all("=" in p or p in _MAKE_TARGETS for p in positional)  # `VAR=value` is an assignment
    if name == "systemctl":
        # the verb is the first positional, as systemctl parses it (`-t status restart x` restarts x); none lists units
        parsed = _systemctl_options(args)
        if parsed is None:
            return False
        opts, positional = parsed
        if positional and positional[0] == "show":
            return _systemctl_show_ok(opts)
        return not positional or positional[0] in _SYSTEMCTL_READ_VERBS
    if name == "uniq":
        # `uniq IN OUT` writes OUT
        _, positional = _options(args, "fsw", frozenset({"--skip-fields", "--skip-chars", "--check-chars"}))
        return len(positional) <= 1
    if name == "ps":
        return _ps_ok(_READONLY_OPTS["ps"], args)
    if name in _SYSINSPECT_OPERANDS:
        return _sysinspect_ok(name, _READONLY_OPTS[name], args)
    if name in _BUFFER_SIZES and not _buffer_sizes_ok(name, args):
        return False
    if name in _VIEWER_OPERANDS:
        return _viewer_ok(name, args)
    if name in _VIEWER_WIDTHS:
        return _widths_ok(name, args)
    return not (name in ("jq", "yq") and any(_QUERY_RISKY.search(a) for a in args))


def _follows_links(name: str, args: list[str]) -> bool:
    """``name args`` walks a tree and follows the symlinks it meets below the directory it is given: ``grep -R``,
    ``ls -R`` with ``-L``, ``du -L`` and ``diff -r`` (diff follows them unless ``--no-dereference``). An in-project link
    (``docs -> ../../.ssh``, which a clone can ship) takes such a walk outside the roots and onto secrets, where no
    argument check looks: the arguments name the project only (``grep -R x .`` printed ``~/.ssh/id_rsa``). The walk is
    not checked link by link, so these ask. A letter in an option's value counts too (stricter, never looser). A
    ``--`` that is an option's value ends nothing (``grep -e -- -R KEY .`` walks); without a spec none does."""
    spec = _READONLY_OPTS.get(name)
    shorts, longs = "", set()
    for k, a in enumerate(args):
        if a == "--" and spec is not None and (k == 0 or not _takes_next(spec, args[k - 1])):
            break
        if a.startswith("--"):
            longs.add(a.partition("=")[0])
        elif a.startswith("-"):
            shorts += a[1:]
    if name in ("grep", "egrep", "fgrep"):
        return "R" in shorts or "--dereference-recursive" in longs
    if name == "ls":
        return ("R" in shorts or "--recursive" in longs) and ("L" in shorts or "--dereference" in longs)
    if name == "du":
        return "L" in shorts or "--dereference" in longs
    if name == "diff":
        return ("r" in shorts or "--recursive" in longs) and "--no-dereference" not in longs
    return False


def _argv(
    sub: str, reads: list[str] | None = None, chdirs: list[str] | None = None, replaces: list[str] | None = None
) -> list[str]:
    """The normalised argv of ``sub`` (wrappers, assignments and redirections dropped; see hardline.normalize_argv).
    ``reads`` collects the files a dropped wrapper option reads (``xargs -a FILE``), ``chdirs`` the directories one
    runs the command in (``env -C DIR``, ``git -C DIR``), ``replaces`` the strings ``xargs -I`` fills with its input."""
    return hardline.normalize_argv(hardline.tokens(_cut_redirects(sub)), reads, chdirs, replaces)


#: ``<<WORD``, ``<<-WORD``, ``<<<WORD``: a heredoc delimiter or a here-string, never an argument (see _OPERATOR_START)
_HEREDOC_OPERATOR = re.compile(rf"{_OPERATOR_START}<<[-<]?\s*[^\s;&|<>()]*")


def _cut_redirects(sub: str) -> str:
    """``sub`` with its redirections and heredoc operators cut out, each with its word."""
    plain, mask = _operator_view(sub)
    # redirect targets are checked separately; a cut starts at the operator or its fd, never inside the word in front
    # (``cat /etc/shadow>out`` reads ``/etc/shadow``, ``cat x.p12>out`` and ``cat x.p12<<<y`` read ``x.p12``: see _FD)
    cuts: list[tuple[int, int]] = []
    for a, b in sorted(m.span() for rx in (_REDIRECT, _HEREDOC_OPERATOR) for m in rx.finditer(mask)):
        if not cuts or a >= cuts[-1][1]:
            cuts.append((a, b))
    return " ".join(
        plain[a:b] for a, b in zip([0] + [e for _, e in cuts], [s for s, _ in cuts] + [len(plain)], strict=True)
    )


def _arg_values(args: list[str]) -> list[str]:
    """The non-flag arguments in ``args``, plus the values of ``--flag=value``. After ``--`` every word is an operand:
    ``cat -- -x/../../etc/f`` reads ``-x/../../etc/f``, so the path checks see it."""
    out: list[str] = []
    for k, t in enumerate(args):
        if t == "--":
            out += args[k + 1 :]
            break
        if t.startswith("-"):
            if "=" in t:
                out.append(t.split("=", 1)[1])
            continue
        out.append(t)
    return out


def _path_args(sub: str, argv: list[str] | None = None, code: frozenset[int] | None = None) -> list[str]:
    """The non-flag arguments of ``sub`` (after sudo/env/... wrappers), plus the values of ``--flag=value``. Not a sed
    script or awk program read in full (_script_words): it names no file, its operands still count. ``argv`` and
    ``code``: ``_argv(sub)`` and its _script_words, when the caller has them (each is a pass over the whole line)."""
    argv = _argv(sub) if argv is None else argv
    if code is None:
        code = _script_words(argv)
        # a word the shell rewrites is no script read here (`awk /etc/sha* f` reads what the glob matches): every word
        # is a path then
        code = frozenset() if code and _shell_rewrites(sub) else code
    return _arg_values([a for k, a in enumerate(argv[1:], 1) if k not in code])


def _arg_outside(arg: str, roots: list[str], cwd: str) -> bool:
    if not arg:
        return False
    if arg.startswith("$"):
        return True  # a variable: an unknown path
    if _unknown_tilde(arg):
        return True
    return not all(_inside(p, roots) for p in _abs_forms(arg, cwd))


#: ``~+`` ($PWD), ``~-`` ($OLDPWD), ``~N``/``~+N``/``~-N`` (the directory stack): no user name, the shell's own
_SHELL_TILDE = re.compile(r"~(?:[+-][0-9]*|[0-9]+)(?:/|$)")


def _unknown_tilde(arg: str) -> bool:
    """``arg`` starts with a tilde the shell expands to a directory k3code cannot know (_SHELL_TILDE). Read as a
    relative path (``~+/../../x``) it looked inside the project, so it is an unknown path, as an unknown variable is.
    (A ``~user`` is looked up: hardline.expand_user.)"""
    return bool(_SHELL_TILDE.match(arg))


def _glob_option_word(arg: str, cwd: str, budget: _GlobBudget) -> bool:
    """The glob ``arg`` may expand to a word that starts with ``-`` (the shell hands a file named ``--pre=sh`` to the
    program as an option): ``arg`` is relative, its first component holds a glob character, and an entry of ``cwd``
    named ``-...`` matches that component. Judged by the name as the shell passes it, never by the resolved path (a link
    ``-S1k -> data`` is still ``-S1k``). True too when ``budget`` runs out: the matches are unknown."""
    if not _GLOB_CHARS & set(arg) or arg.startswith(("/", "~")) or "$" in arg or "`" in arg:
        return False
    first = _fnmatch_glob(arg).split("/")[0]
    if not _GLOB_CHARS & set(first):
        return False
    try:
        with os.scandir(cwd) as it:
            for entry in it:
                if not budget.charge():
                    return True
                if entry.name.startswith("-") and fnmatch.fnmatchcase(entry.name, first):
                    return True
    except OSError:
        return False
    return False


def _glob_hits(arg: str, cwd: str, budget: _GlobBudget) -> list[str] | None:
    """The real paths the glob ``arg`` matches on disk now, each link resolved: the word as written may lie in the
    project while a match is a link out of it (``cat l*`` with ``l-out -> /etc/x`` reads /etc/x). [] for a word with
    no glob; None when the walk ran out of ``budget`` or has too many wildcards: the matches are unknown."""
    if not _GLOB_CHARS & set(arg) or "$" in arg or "`" in arg or _unknown_tilde(arg):
        return []
    base, rest = cwd, arg
    if arg.startswith("/"):
        base, rest = "/", arg[1:]
    elif arg.startswith("~"):
        user, _, tail = arg.partition("/")
        if (home := hardline.expand_user(user)) != user:
            base, rest = home, tail
    # the base is joined as it is, never matched (a `[1]` in the project's path is no wildcard); the rest is joined,
    # not normalised: `ld*/../x` goes up from where the link points, as the kernel resolves it
    parts = _fnmatch_glob(rest).split("/")
    if sum(1 for p in parts if _GLOB_CHARS & set(p)) > _GLOB_MAX_WILD:
        return None
    hits = [_real(m) for m in _glob_walk(base, parts, budget) if budget.charge()]  # a realpath per hit: charged
    return None if budget.spent else hits


#: Characters that make a word other than the path it spells once the shell is done with it (quotes are already gone
#: from the tokens): a glob, a brace list, a variable or a substitution.
_NOT_LITERAL = frozenset("*?[]{}$`\\\n")
#: Readers that walk a directory and print what the files hold (`rg` always; the others with -r, see _content_walker).
_CONTENT_WALKERS = frozenset({"grep", "egrep", "fgrep", "diff"})


def _literal_word(arg: str) -> bool:
    """``arg`` (one token, quotes removed) is the path it names: no glob, brace, variable or substitution, and no
    ``~user`` (only ``~`` and ``~/...``)."""
    return bool(arg) and not (_NOT_LITERAL & set(arg)) and (not arg.startswith("~") or arg == "~" or arg[1] == "/")


def _content_walker(argv: list[str]) -> bool:
    """``argv`` reads the files below a directory it is given: ``rg``, or ``grep``/``diff`` with ``-r``/``-R``/
    ``--recursive``/``-d recurse``. Any short option cluster with an r counts (an option value may hold one: then the
    command is treated as the stricter walker)."""
    name = os.path.basename(argv[0]) if argv else ""
    if name == "rg":
        return True
    if name not in _CONTENT_WALKERS:
        return False
    for t in argv[1:]:
        if t == "--":
            break
        if (
            "recursive" in t
            or "recurse" in t
            or (t.startswith("-") and not t.startswith("--") and ("r" in t or "R" in t))
        ):
            return True
    return False


def _outside_reads_ok(sub: str, roots: list[str], cwd: str) -> bool:
    """Every argument of ``sub`` (a builtin read-only command) that lies outside the roots is a literal path the
    command may read without a person: no secret is there (_shell_read_ok) and, for a walker that prints file contents
    (_content_walker), the tree holds none either (_shell_walk_ok). Not for git (it stays project-only), a short
    option with a path attached (``grep -f/etc/x``: no argument check sees it) or ``--files0-from`` (it reads the names
    to open from a file)."""
    argv = _argv(sub)
    if not argv or os.path.basename(argv[0]) == "git":
        return False
    if any(("/" in t or "~" in t) and t.startswith("-") and not t.startswith("--") for t in argv[1:]):
        return False
    if any("files0-from" in t for t in argv[1:]):
        return False
    walker = _content_walker(argv)
    check = _shell_walk_ok if walker else _shell_read_ok
    metadata = os.path.basename(argv[0]) in _METADATA_READERS
    return all(
        _literal_word(a)
        and all(
            check(p) and _outside_root_ok(p) and (metadata or _outside_content_ok(p, walker))
            for p in _abs_forms(a, cwd)
            if not _inside(p, roots)
        )
        for a in _path_args(sub)
        if _arg_outside(a, roots, cwd)
    )


#: Programs that run the command in their arguments, which _argv keeps as the command (a rule or the allowlist decides
#: ``watch -n1 df`` and ``strace -o /dev/null ls`` as written): the forced secret-read check looks at what they run, so
#: ``watch cat /etc/shadow`` asks a person like ``watch 'cat /etc/shadow'``. Option arity as in hardline's wrapper
#: specs: (short options taking a value, long options taking a value, positional arguments before the command).
_SECRET_CHECK_WRAPPERS: dict[str, tuple[str, frozenset[str], int]] = {
    "watch": ("nqs", frozenset({"--interval", "--equexit", "--shotsdir"}), 0),
    "strace": (
        "abeEIoOpPsSuUX",
        frozenset(
            {"--output", "--env", "--attach", "--string-limit", "--summary-sort-by", "--user", "--columns", "--trace"}
            | {"--trace-path", "--signal", "--status", "--abbrev", "--verbose", "--raw", "--read", "--write"}
            | {"--fault", "--inject", "--trace-fds"}
        ),
        0,
    ),
    "busybox": ("", frozenset(), 0),  # the applet is the next word
    "unbuffer": ("", frozenset(), 0),
    "chronic": ("", frozenset(), 0),
    "flock": ("wEc", frozenset({"--wait", "--timeout", "--conflict-exit-code", "--command"}), 1),  # past the lock file
}


def _wrapped_commands(sub: str) -> list[str]:
    """The commands ``sub`` runs through the programs in _SECRET_CHECK_WRAPPERS, outermost first: ``watch -n1 strace
    cat x`` gives ``strace cat x`` and ``cat x``. Their words are joined with spaces, the way watch hands them to
    ``sh -c``."""
    out: list[str] = []
    argv = _argv(sub)
    while argv and (spec := _SECRET_CHECK_WRAPPERS.get(os.path.basename(argv[0]))):
        if os.path.basename(argv[0]) == "flock" and (code := _flock_code(argv)) is not None:
            inner = hardline.parse(code)  # `flock -c CODE LOCK` runs CODE with `sh -c`, as `bash -c` would
            return [*out, code, *inner.subs, *_rule_forms(inner)]
        words, rest = hardline._skip_wrapper_options(os.path.basename(argv[0]), argv, 1, spec)
        if rest >= len(words):
            break
        out.append(" ".join(words[rest:]))
        argv = hardline.normalize_argv(words[rest:])
    return out


def _flock_code(argv: list[str]) -> str | None:
    """The shell code of ``flock -c CODE`` (``--command CODE``, ``--command=CODE``, a short cluster ending in c, and
    the options in either order around the lock file), or None."""
    for i, t in enumerate(argv[1:], 1):
        if t == "--":
            return None
        if t.startswith("--command="):
            return t.split("=", 1)[1]
        if t == "--command" or (t[:1] == "-" and t[1:2] != "-" and t.endswith("c")):
            return argv[i + 1] if i + 1 < len(argv) else None
    return None


def _runs_builtin_read(sub: str, ruleset: list[Rule]) -> bool:
    """The program ``sub`` really runs (wrappers, a path or a backslash in front of it dropped: ``/bin/cat``,
    ``env cat``, ``sudo cat``, ``\\cat``, see _argv) is a builtin read-only command, whatever the spelling matched."""
    argv = _argv(sub)
    if not argv:
        return False
    if os.path.basename(argv[0]) in _READS_NO_FILE:
        return False  # job B1a: no file content to read; their allow still passes _voids_allow's path checks
    rule = evaluate("bash", " ".join(argv), [r for r in ruleset if r.layer == 0], default="ask")
    # a cd reads nothing: the reads after it are judged from where it went (_where)
    return rule.action == "allow" and rule.pattern not in _SANDBOXED and rule.pattern != "cd *"


def _glob_reaches_secret(arg: str, cwd: str, budget: _GlobBudget | None = None) -> bool:
    """``arg`` is a glob whose literal prefix lies in a tree where a secret may match (``/etc/sha*``, ``~/.ss*/id_rsa``,
    ``/etc/pki/tls/pri*``: a guarded tree, a path _shell_read_ok refuses) or above one (``/*/shadow``). Not
    ``/usr/lib/*.so``. ``budget`` bounds the walk on disk (_glob_names_secret)."""
    cut = min((arg.index(c) for c in _GLOB_CHARS if c in arg), default=-1)
    if cut < 0 or "$" in arg[:cut] or "`" in arg[:cut]:
        return False
    # the literal folder in front of the glob in each form (_abs_forms): `el/../shad*` with `el -> /etc/ssl` is /etc
    slash = arg.rfind("/", 0, cut) + 1
    budget = budget or _GlobBudget()
    for top in _abs_forms(arg[:slash] or ".", cwd):
        head = os.path.join(top, arg[slash:cut] + "x")  # the x keeps a partial name: `~/.ss*` is below a dot folder
        if _guarded_tree(head) or not _shell_read_ok(head):
            return True
        base = os.path.dirname(head)
        if any(_under(t, base) for t in (*_GUARDED_TREES, *_HOMES_DIRS)) or _glob_names_secret(
            os.path.normpath(os.path.join(top, arg[slash:])), budget
        ):
            return True
    return False


#: what a ``?`` or ``[...]`` in a glob is tried as when k3code asks whether the glob may name a secret
_GLOB_ALPHABET = string.ascii_letters + string.digits + "._-"
#: more spellings than this to try, or more paths than this on disk that the glob matches: it may match a secret
_GLOB_SPELLINGS_MAX = 4096
_GLOB_MATCHES_MAX = 200


#: the POSIX character classes a bracket expression may hold (``[[:digit:]]``), as fnmatch ranges
_POSIX_CLASSES = {
    "alnum": "0-9A-Za-z",
    "alpha": "A-Za-z",
    "digit": "0-9",
    "lower": "a-z",
    "upper": "A-Z",
    "xdigit": "0-9A-Fa-f",
}
_BRACKET_EXPR = re.compile(r"\[([!^]?)(\]?(?:\[:\w*:\]|[^\]])*)\]")


def _fnmatch_glob(pattern: str) -> str:
    """``pattern`` as fnmatch reads a shell glob: each POSIX class as its range (``[[:digit:]]`` is ``[0-9]``) and
    ``[^...]`` as ``[!...]``. A bracket with a class not in _POSIX_CLASSES (``[[:punct:]]``) is ``?``, any one
    character: it may match more, never less."""

    def one(m: re.Match[str]) -> str:
        neg, body = m[1], m[2]
        if any(c not in _POSIX_CLASSES for c in re.findall(r"\[:(\w*):\]", body)):
            return "?"
        body = re.sub(r"\[:(\w+):\]", lambda c: _POSIX_CLASSES[c[1]], body)
        return f"[{'!' if neg else ''}{body}]"

    return _BRACKET_EXPR.sub(one, pattern)


def _glob_names_secret(pattern: str, budget: _GlobBudget) -> bool:
    """``pattern`` (absolute) may name a secret: some spelling of it with each ``?`` and ``[...]`` as one character
    (_GLOB_ALPHABET) and each ``*`` empty (``x`` where it starts a name) is a path _shell_read_ok refuses
    (``~/x/server.p1?``, ``/srv/id_rs[a]``, ``/srv/*.pem``), or a path on disk it matches now is
    (``/srv/a/server.*``), or there are too many of either to check, or ``budget`` ran out before the walk on disk
    ended (one for the decision; each pattern is answered once)."""
    pattern = _fnmatch_glob(pattern)
    if pattern not in budget.names:
        budget.names[pattern] = _glob_spelling_secret(pattern) or _glob_matches_secret(pattern, budget)
    return budget.names[pattern]


def _glob_spelling_secret(pattern: str) -> bool:
    parts = re.findall(r"\[!?\]?[^\]]*\]|[*?]|[^*?\[]+|\[", pattern)
    choices: list[list[str]] = []
    for part in parts:
        # a wildcard that starts a name never matches a leading dot (no dotglob): `*.pdf` is no `.pdf`, but `x.pdf`
        start = not choices or choices[-1][0].endswith("/")
        alphabet = _GLOB_ALPHABET.replace(".", "") if start else _GLOB_ALPHABET
        if part == "*":
            choices.append(["x" if start else ""])
        elif part == "?":
            choices.append(list(alphabet))
        elif part.startswith("[") and len(part) > 1:
            choices.append([c for c in alphabet if fnmatch.fnmatchcase(c, part)] or ["x"])
        else:
            choices.append([part])
    if math.prod(map(len, choices)) > _GLOB_SPELLINGS_MAX:
        return True
    return any(not _shell_read_ok("".join(p)) for p in itertools.product(*choices))


def _glob_matches_secret(pattern: str, budget: _GlobBudget) -> bool:
    parts = pattern.split("/")[1:]
    if sum(1 for p in parts if _GLOB_CHARS & set(p)) > _GLOB_MAX_WILD:
        return True
    matches = list(itertools.islice(_glob_walk("/", parts, budget), _GLOB_MATCHES_MAX + 1))
    return budget.spent or len(matches) > _GLOB_MATCHES_MAX or any(not _shell_read_ok(m) for m in matches)


#: variables a path word may name that k3code resolves as the shell would (``$HOME/.netrc``), unless the line may
#: rebind them; any other variable is an unknown path
_PLAIN_VARS = frozenset({"HOME", "USER", "LOGNAME", "PWD"})
_VAR_REF = re.compile(r"\$(?:\{(\w+)\}|(\w+))")
#: a parameter expansion: ``$NAME``, ``${...}``, ``$1``, ``$@`` (``$(...)`` and a lone ``$`` are not)
_PARAM = re.compile(r"\$[\w{@*#?!$-]")
#: what may rebind a variable before the word is read: ``source``/``.``/``eval`` (anything), ``cd`` and co. (``$PWD``)
_REBINDS_ANY = re.compile(r"(?:^|[\s;&|(){}])(?:eval|source|\.)(?=\s|$)")
_MOVES_PWD = re.compile(r"(?:^|[\s;&|(){}])(?:cd|pushd|popd)(?=[\s;&|()]|$)")


def _var_value(name: str, line: str, cwd: str) -> str | None:
    """What ``$name`` is when ``line`` runs, or None when k3code cannot tell: not a plain variable (_PLAIN_VARS), unset,
    or the line may rebind it (it names it bare, as in ``HOME=/etc``, ``export HOME``, ``read HOME``, ``for HOME in``;
    ``eval``/``source``/``.``; a ``cd`` for ``$PWD``)."""
    if name not in _PLAIN_VARS or _REBINDS_ANY.search(line) or re.search(rf"(?<![$\w{{]){name}(?!\w)", line):
        return None
    if name == "PWD":
        return None if _MOVES_PWD.search(line) else cwd
    return os.path.expanduser("~") if name == "HOME" else os.environ.get(name)


def _var_resolved(word: str, line: str, cwd: str) -> str | None:
    """``word`` with each ``$NAME``/``${NAME}`` replaced by its value (_var_value), or None when one has no known value
    or another parameter expansion is left (``${X:-y}``, ``$1``)."""
    values = [_var_value(m[1] or m[2], line, cwd) for m in _VAR_REF.finditer(word)]
    if None in values:
        return None
    it = iter(values)
    out = _VAR_REF.sub(lambda _m: str(next(it)), word)
    return None if _PARAM.search(out) else out


def _word_forms(word: str) -> list[str] | None:
    """Every word the shell makes of ``word`` by brace expansion (``/etc/{a,{b,shadow}}`` is three), or None when the
    expansion is too large to check word by word (the parser denies it)."""
    if "{" not in word:
        return [word]
    try:
        return hardline._brace_words(word, [hardline._BRACE_MAX_WORDS])
    except (hardline._BraceOverCap, RecursionError):
        return None


def _reads_secret_outside(
    sub: str, roots: list[str], cwd: str, line: str = "", spelled: str = "", budget: _GlobBudget | None = None
) -> bool:
    """``sub`` (a builtin read-only command, not git; one part of ``line``) reads a path outside the roots that holds a
    secret (see _shell_read_ok), as an argument or an input redirect: ``cat /etc/shadow``, ``ls ~/.ssh``,
    ``cat < /etc/shadow``; a walker (_content_walker) a tree that holds one (``grep -r x /etc/pki``); or a glob that may
    match one (_glob_reaches_secret). Every brace expansion of a word is checked (``/etc/{a,shadow}``), and a word with
    a variable as the line sets it (_var_resolved, ``$HOME/.netrc``); a variable k3code cannot resolve (``$X/y``) is an
    unknown path (_unknown_path), so it counts as a secret; a single-quoted ``$`` is no variable (``spelled``: the sub
    as written, when ``sub`` is its normalised argv). A person answers that, in auto mode too."""
    argv = _argv(sub)
    if argv and os.path.basename(argv[0]) == "git":
        return False
    line = line or sub
    walker = bool(argv) and _content_walker(argv)
    # a sed script or awk program is no path (_path_args), but the joined argv splits it into words that are not
    # (`awk {print $1} f`): those operands are read from the sub as written, tokenised once and for sed/awk only
    scripted = bool(argv) and os.path.basename(argv[0]) in _AWKS | {"sed"}
    spelled_argv = _argv(spelled) if spelled and scripted else []
    code = _script_words(spelled_argv)
    args: list[str] = []
    if argv and code and _shell_rewrites(spelled):
        args = _path_args(sub, argv, frozenset())  # as written, the script is a glob or `$'...'`: every word is a path
    elif argv:
        args = _path_args(spelled, spelled_argv, code) if code else _path_args(sub, argv)
    sources = _INPUT_REDIRECT.findall(_HARMLESS_REDIRECT.sub("", sub))
    literal = _dollar_literal_words(spelled or sub)
    pattern = 0 if _pattern_first(argv) else -1  # grep's pattern is no path: an unknown one in it forces no one
    for i, arg in enumerate((*args, *sources)):
        forms = _word_forms(arg)
        if forms is None:
            return True
        for w in forms:
            a = _var_resolved(w, line, cwd) if _PARAM.search(w) and arg not in literal else w
            if a is None:
                if i != pattern and _unknown_path(w, roots, cwd):
                    return True  # an unknown path
                a = w  # a variable after a folder in the project: read as before (`cat src/$X`)
            if _secret_word(a, walker and arg in args, roots, cwd, budget):
                return True
    return False


#: where a path starts inside a word: after ``=``, ``@``, ``<``, ``,``, ``;`` or a quote (``key@X``, ``name=<X``,
#: ``a,X``), or after ``:`` unless ``//`` follows (``a:X``; ``https://x/y`` names no local path)
#: a ``file://`` URL's prefix up to its path: no host, or one that names this machine (``file://localhost/X``)
_FILE_URL = re.compile(r"(?i)file://(?:localhost|127\.0\.0\.1|\[::1\])?(?=/|\$)")
_VALUE_START = re.compile(r"(?<=[=@<,;\"'])(?=[/~])|(?<=:)(?=/(?!/)|~)")


def _word_values(word: str) -> list[str]:
    """The values ``word`` may hand its program as a path: the word itself, the tail of a glued short option (``-fX``,
    ``-d@X``) or option cluster (``-vfX``, ``-sKX``), what follows its first ``=`` (``--opt=X``, ``NAME=X``, curl's
    ``-F name=@X``), each also without a leading ``@`` (curl's ``-d @X``); every ``/`` or ``~`` path that starts
    after a delimiter (_VALUE_START: ``key@X``, ``name=<X``, ``--opt=a,X``) or ``file://``; and each piece of a list
    split at ``,``, ``:`` and ``;`` (``KUBECONFIG=a:X``), not one that starts with ``//`` (a URL's host)."""
    values = [word]
    if len(word) > 2 and re.match(r"-[^-=]", word):
        values.append(word[2:])
    cluster = re.match(r"-[A-Za-z0-9]+(?=[/~])", word)
    if cluster:
        values.append(word[cluster.end() :])
    values += [v.split("=", 1)[1] for v in values if "=" in v]
    values += [v[1:] for v in values if v.startswith("@")]
    drive = 2 if re.match(r"[A-Za-z]:/", word) else 0  # `C:/Users/x` is a Windows path, not `/Users/x`
    values += [word[m.start() :] for m in _VALUE_START.finditer(word) if m.start() != drive]
    values += [word[m.end() :] for m in _FILE_URL.finditer(word)]
    pieces = [re.split(r"[,:;]", v[drive:] if v is word else v)[1:] for v in values]
    values += [p for ps in pieces for p in ps if not p.startswith("//")]
    return list(dict.fromkeys(values))


#: the container runtimes whose ``run``/``create`` bind host paths (``-v SRC:DST``, ``--mount src=SRC``)
_CONTAINER_RUNTIMES = frozenset({"docker", "podman", "nerdctl", "docker-compose", "buildah", "ctr"})
#: the options before the subcommand (docker, podman, nerdctl, compose) that take the next word as their value
#: (``docker --context x run``): that value is no subcommand. ``-v``/``-D``/``--tls``/``--remote`` take none.
_CONTAINER_GLOBAL_VALUE_OPTIONS = frozenset(
    {
        *("--context", "-c", "--host", "-H", "--log-level", "-l", "--config", "--tlscacert", "--tlscert"),
        *("--tlskey", "--url", "--connection", "--identity", "--namespace", "-n", "--address", "-a"),
        *("--cgroup-manager", "--storage-driver", "--root", "--runroot", "--runtime", "--conmon"),
        *("--events-backend", "--hooks-dir", "--network-cmd-path", "--tmpdir", "--cni-config-dir"),
        *("-f", "--file", "-p", "--project-name", "--project-directory", "--profile", "--env-file"),
    }
)
#: host mounts that hand a container a whole tree of secrets (or the runtime's socket): a person confirms them
_FORCED_MOUNTS = frozenset(
    {
        *("/", "/etc", "/root", "/home", "/var/run/docker.sock", "/run/docker.sock", "/proc", "/sys", "/dev"),
        *("/var/lib/docker", "/var/lib/containers", "/run", "/boot"),
    }
)
#: the ``--cap-add`` capabilities that let a container take the host over (``CAP_`` prefix optional)
_TAKEOVER_CAPS = frozenset({"ALL", "SYS_ADMIN", "SYS_MODULE", "SYS_PTRACE", "SYS_RAWIO", "DAC_READ_SEARCH"})
#: ``--privileged`` spelled with a true value (``--privileged=1``); ``=false`` stays
_PRIVILEGED_ON = frozenset(f"--privileged={v}" for v in ("true", "1", "yes"))


def _container_run_args(argv: list[str], subs: tuple[str, ...] = ("run", "create")) -> list[str] | None:
    """The words after ``run``/``create`` of a container ``argv`` (docker, podman, nerdctl, buildah ``run``/``create``,
    ``container run``, ``compose run``, ``docker-compose run``); None for any other command. A global option's value
    (``docker --context x run``, ``-H unix:///x``: _CONTAINER_GLOBAL_VALUE_OPTIONS) is no subcommand."""
    if not argv or os.path.basename(argv[0]) not in _CONTAINER_RUNTIMES:
        return None
    words = argv[1:]
    k = 0
    while k < len(words) and (words[k].startswith("-") or words[k] in ("container", "compose")):
        k += 2 if words[k] in _CONTAINER_GLOBAL_VALUE_OPTIONS else 1
    return words[k + 1 :] if k < len(words) and words[k] in subs else None


def _bind_mount_sources(argv: list[str]) -> list[str]:
    """The host paths a container ``argv`` (_container_run_args) binds into the container: the text before the first
    ``:`` of a ``-v``/``--volume`` value (``-v X:/d``, ``-vX:/d``, ``--volume=X:/d``) and the ``src=``/``source=``
    or ``volume-opt=device=`` of a ``--mount`` value. Only path-like ones (a leading ``/``, ``~``, ``.`` or ``$``):
    ``-v data:/d`` names a volume, not a host path."""
    rest = _container_run_args(argv)
    if rest is None:
        return _volume_devices(argv)
    values: list[tuple[str, str]] = []
    for k, w in enumerate(rest):
        nxt = rest[k + 1] if k + 1 < len(rest) else ""
        if w in ("-v", "--volume", "--mount") or re.fullmatch(r"-[A-Za-z]+v", w):
            values.append(("mount" if w == "--mount" else "volume", nxt))
        elif w.startswith(("--volume=", "--mount=")):
            values.append(("mount" if w.startswith("--mount=") else "volume", w.split("=", 1)[1]))
        elif w.startswith("-v") and len(w) > 2:
            values.append(("volume", w[2:].removeprefix("=")))
    sources = []
    for kind, value in values:
        if kind == "volume":
            sources.append(value.split(":", 1)[0] if ":" in value else "")
        else:
            parts = value.split(",")
            sources += [p.split("=", 1)[1] for p in parts if p.startswith(("src=", "source="))]
            sources += [p.removeprefix("volume-opt=device=") for p in parts if p.startswith("volume-opt=device=")]
    return [s for s in sources if s.startswith(("/", "~", ".", "$"))]


def _volume_devices(argv: list[str]) -> list[str]:
    """The host paths a ``volume create`` of a container ``argv`` binds through a ``device=`` driver option
    (``docker volume create --opt device=/etc --opt o=bind v``, ``-o device=X``, ``--opt=device=X``, ``-odevice=X``):
    a later ``-v v:/d`` mounts that host path. Only path-like ones, as in _bind_mount_sources."""
    if not argv or os.path.basename(argv[0]) not in _CONTAINER_RUNTIMES:
        return []
    words = argv[1:]
    k = 0
    while k < len(words) and words[k].startswith("-"):
        k += 2 if words[k] in _CONTAINER_GLOBAL_VALUE_OPTIONS else 1
    if words[k : k + 2] != ["volume", "create"]:
        return []
    rest = words[k + 2 :]
    opts = [rest[j + 1] for j, w in enumerate(rest[:-1]) if w in ("-o", "--opt")]
    opts += [w.removeprefix("--opt=") for w in rest if w.startswith("--opt=")]
    opts += [w[2:] for w in rest if w.startswith("-o") and len(w) > 2]
    devices = [o.removeprefix("device=") for o in opts if o.startswith("device=")]
    return [d for d in devices if d.startswith(("/", "~", ".", "$"))]


def _container_takeover(argv: list[str]) -> bool:
    """A container ``argv`` (_container_run_args) that hands the container the host without a mount: ``--privileged``,
    the host's pid/ipc/uts/user namespace (``--pid=host``), a host device (``--device /dev/sda``), a takeover
    capability (``--cap-add SYS_ADMIN``: _TAKEOVER_CAPS) or no confinement (``--security-opt seccomp=unconfined``).
    ``--net=host`` shares only the network and stays. ``--privileged[=true|1|yes]`` counts for ``exec`` too, and
    ``--device-cgroup-rule`` (access to any host device node) for ``run``/``create``."""
    rest = _container_run_args(argv)
    privileged = _container_run_args(argv, ("run", "create", "exec")) or []
    if any(w == "--privileged" or w.lower() in _PRIVILEGED_ON for w in privileged):
        return True
    if rest is None:
        return False
    for k, w in enumerate(rest):
        if w.startswith("--device-cgroup-rule"):
            return True
        name, eq, value = w.partition("=")
        if not eq:
            value = rest[k + 1] if k + 1 < len(rest) else ""
        if name in ("--pid", "--ipc", "--uts", "--userns") and value == "host":
            return True
        if name == "--device" and value.startswith("/"):
            return True
        caps = {c.upper().removeprefix("CAP_") for c in value.split(",")}
        if name == "--cap-add" and not caps.isdisjoint(_TAKEOVER_CAPS):
            return True
        if name == "--security-opt" and re.search(r"unconfined|label[=:]disable", value):
            return True
    return False


def _mounts_forced(argv: list[str], cwd: str, line: str) -> bool:
    """``argv`` binds one of _FORCED_MOUNTS or a bare home directory (``-v ~:/h``) into a container, as written or
    with its links resolved (``-v ./el/..:/h`` with ``el -> /etc/ssl`` binds /etc)."""
    for source in _bind_mount_sources(argv):
        path = _var_resolved(source, line, cwd) if _PARAM.search(source) else source
        if path is None:
            continue
        for p in (_abs(path, cwd), _real(os.path.join(cwd, hardline.expand_user(path)))):
            if p in _FORCED_MOUNTS or p + "/" in _home_prefixes():
                return True
    return False


def _names_secret_outside(
    sub: str, roots: list[str], cwd: str, line: str, depth: int = 0, budget: _GlobBudget | None = None
) -> bool:
    """Any word of ``sub``, whatever the program (``firejail cat X``, ``uv run cat X``, ``xargs -a X echo``), is a
    path outside the roots that holds a secret (_shell_read_ok, not strict; a glob: _glob_reaches_secret), or a value
    in it is (_word_values: ``--opt=X``, ``-fX``, ``NAME=X``, ``@X``); an argument with spaces in it is one path and,
    each of its words too (code a wrapper runs: ``script -qc 'cat X'``); ``<X`` sources and the files a dropped wrapper
    option reads. Only path-like values count (a ``/`` in them, a leading ``~`` or ``.``, or a file in ``cwd``):
    ``grep token src`` names no path. An argument the program only prints, tests or authenticates with
    (_credential_roles names neither it nor a value in it: ``echo X``, ``ssh -i X``) is exempt; a variable k3code
    cannot resolve is skipped (the readers' check counts it for them), a ``~+``/``~-``/``~N`` is not (_unknown_tilde),
    and each match of an in-project glob counts as the word naming it (_glob_hits)."""
    budget = budget or _GlobBudget()
    reads: list[str] = []
    argv = _argv(sub, reads)
    cut = _cut_redirects(sub)
    try:
        words = hardline.tokens(cut)
    except ValueError:
        words = cut.split()
    if argv:
        # an argument the program only prints, tests or authenticates with is no read (`ssh -i KEY`, `echo X`:
        # _credential_roles); `xargs -a X echo` reads X all the same
        named = {w for role in _credential_roles(os.path.basename(argv[0]), argv[1:], False) for w in role}
        unread = {w for w in argv[1:] if named.isdisjoint(_word_values(w))}
        words = [w for w in words if w not in unread]
        # the program it runs is no argument (`~/.venv/bin/python x.py`; argv holds it as `python`)
        prog = next((w for w in words if os.path.basename(w) == os.path.basename(argv[0])), None)
        if prog is not None:
            words.remove(prog)
        # a sed script or awk program read in full names no file (_script_words); one word per script is dropped, so
        # an operand spelled the same (`awk /etc/shadow /etc/shadow`) is still checked, and none when the shell rewrites
        # a word as written (`awk /etc/sha* f`: the glob gives file names)
        code = _script_words(argv)
        for k in sorted(code if code and not _shell_rewrites(sub) else ()):
            if argv[k] in words:
                words.remove(argv[k])
    if _mounts_forced(argv, cwd, line) or _container_takeover(argv):
        return True
    sources = _INPUT_REDIRECT.findall(_HARMLESS_REDIRECT.sub("", sub))
    for t in (*words, *reads, *sources, *_bind_mount_sources(argv)):
        if re.search(r"\s", t) and depth < 2 and _names_secret_outside(t, roots, cwd, line, depth + 1, budget):
            return True
        for k, c in enumerate(_word_values(t)):
            if not c or (c.startswith("-") and k == 0):
                continue
            # a brace word may expand to one that starts with `~` (`{~-,y}`): its forms are checked one by one
            if not (
                c.startswith(("/", "~", "."))
                or "/" in c
                or "{" in c
                or _GLOB_CHARS & set(c)
                or os.path.lexists(os.path.join(cwd, c))
            ):
                continue
            forms = _word_forms(c)
            if forms is None:
                return True  # too many forms to check: any path
            for w in forms:
                a = _var_resolved(w, line, cwd) if _PARAM.search(w) else w
                if a is None:
                    continue
                if not _arg_outside(a, roots, cwd):
                    # an in-project glob may match a link out of the project (`uv run cat l*`, `l-npm -> ~/x/.npmrc`)
                    hits = _glob_hits(a, cwd, budget)
                    if hits is None or any(not _inside(h, roots) and not _shell_read_ok(h, strict=False) for h in hits):
                        return True
                    continue
                if _unknown_tilde(a):
                    return True  # `uv run cat ~+/../x/.npmrc`: any path (see _secret_word)
                literal = _literal_word(a)
                forms = [p for p in _abs_forms(a, cwd) if not _inside(p, roots)] if literal else []
                if (literal and not all(_shell_read_ok(p, strict=False) for p in forms)) or (
                    not literal and _glob_reaches_secret(a, cwd, budget)
                ):
                    return True
    return False


def _unknown_path(word: str, roots: list[str], cwd: str) -> bool:
    """``word`` (a variable k3code cannot resolve in it) may be any path: the text before its first ``$`` is empty
    (``$X``, ``"$1"``), absolute or ``~`` (``/etc/$X``, ``~/$X``), or lies outside the roots (``../$X``)."""
    prefix = re.sub(r"[\'\"\\]", "", word[: word.index("$")])
    return not prefix or prefix.startswith(("/", "~")) or _arg_outside(prefix, roots, cwd)


#: readers whose first non-option word is a pattern, not a path, unless an option gives the pattern (``-e``, ``-f``)
_PATTERN_READERS = frozenset({"grep", "egrep", "fgrep", "rg"})


def _pattern_first(argv: list[str]) -> bool:
    """``argv`` is a grep/rg whose first non-option word is its pattern: no ``-e``/``-f``/``--regexp``/``--file``
    (a short cluster with an e or f counts, so a misread one leaves the stricter reading)."""
    if not argv or os.path.basename(argv[0]) not in _PATTERN_READERS:
        return False
    for t in argv[1:]:
        if t == "--":
            break
        if t.startswith(("--regexp", "--file")) or (t[:1] == "-" and t[1:2] != "-" and set(t[1:]) & set("ef")):
            return False
    return True


def _dollar_literal_words(sub: str) -> frozenset[str]:
    """The words of ``sub`` (quotes removed, as shlex removes them) in which every ``$`` is literal: single-quoted or
    backslash-escaped (``grep 'a$b'``). A word spelled once literal and once not, or that this scan splits other than
    shlex does, is not in it: it is read as an expansion."""
    lit: set[str] = set()
    exp: set[str] = set()
    word: list[str] | None = None
    expands, quote, i, n = False, "", 0, len(sub)
    while i < n:
        c = sub[i]
        if not quote and c in " \t\n":
            if word is not None:
                (exp if expands else lit).add("".join(word))
            word, expands, i = None, False, i + 1
            continue
        word = [] if word is None else word
        if c == "\\" and quote != "'" and i + 1 < n:
            nxt = sub[i + 1]
            keep = quote == '"' and nxt not in '"\\'  # shlex keeps a backslash in double quotes before others
            word.append(c + nxt if keep else nxt)
            i += 2
        elif c in "'\"" and quote in ("", c):
            quote, i = ("" if quote else c), i + 1
        else:
            expands = expands or (c == "$" and quote != "'")
            word.append(c)
            i += 1
    if word is not None and not quote:
        (exp if expands else lit).add("".join(word))
    return frozenset(lit - exp)


def _secret_word(a: str, walks: bool, roots: list[str], cwd: str, budget: _GlobBudget | None = None) -> bool:
    """``a`` (one word, expansions done) lies outside the roots and holds a secret, or (``walks``) a tree with one; or
    is a glob that may match one (_glob_reaches_secret)."""
    if not _arg_outside(a, roots, cwd):
        # an in-project glob may match a link out of the project (`cat l*`, `l-npm -> ~/x/.npmrc`; a walker's
        # `grep -r x ld*`, `ldir -> a tree with one`): each match counts as the literal word below does
        hits = _glob_hits(a, cwd, budget or _GlobBudget())
        return hits is None or any(
            not _inside(h, roots) and (not _shell_read_ok(h) or (walks and _walk_holds_secret(h))) for h in hits
        )
    if _unknown_tilde(a):
        return True  # `cat ~+/../x/.npmrc`: any path, so it counts as a secret (see _unknown_path)
    if not _literal_word(a):
        return _glob_reaches_secret(a, cwd, budget)
    return any(
        not _shell_read_ok(p) or (walks and _walk_holds_secret(p)) for p in _abs_forms(a, cwd) if not _inside(p, roots)
    )


def _home_dot_path(sub: str, roots: list[str], cwd: str) -> bool:
    """``sub`` names a path below a dot folder of ``$HOME`` (``~/.config/git/credentials``,
    ``~/.cache/huggingface/token``) that a root at or above ``$HOME`` covers, i.e. not one inside a project root below
    it (``.gitignore`` there is ordinary). Credential stores live in such folders and no denylist names them all, so
    the builtin read-only allowlist does not cover these reads. Checked on the path as written and on its realpath (a
    symlink in ``$HOME`` into a dot folder); ``$HOME``/``${HOME}`` spellings count like ``~/``; a short option with a
    dot (``-f.config/x``) may attach such a path."""
    home = os.path.normpath(os.path.expanduser("~"))
    homes = list(dict.fromkeys((home, _real(home))))
    if not _inside(home, roots):
        return False  # no root covers $HOME: a path there is outside the roots, which voids a builtin allow already
    projects = [r for r in roots if not _inside(home, [r])]
    globs = _GlobBudget()
    # past `--` every word is a path as written, a leading dash too (`cat -- --/../.config/x` reads that file)
    after = False
    for t in _argv(sub)[1:]:
        if t.startswith("-") and not t.startswith("--") and "." in t:
            return True  # after `--` too: that `--` may be an option's value (`grep -e -- -f.config/x`)
        if t.startswith("-") and not after:
            after = t == "--"
            if "=" not in t:
                continue
            t = t.split("=", 1)[1]
        if t and "$" in t:
            t = _var_resolved(t, sub, cwd) or ""  # `$HOME/.config/x` counts like `~/.config/x`; unknown: skipped
        if not t or t.startswith("$"):
            continue
        lexical = _abs(t, cwd)
        # and each match of a glob (`cat l*` with `lx -> ~/.config/x`), as `cat lx` is checked on its realpath
        hits = _glob_hits(t, cwd, globs)
        if hits is None:
            return True  # too large to resolve: a match may be in a dot folder
        for p in dict.fromkeys((lexical, _real(os.path.join(cwd, hardline.expand_user(t))), *hits)):
            if projects and _inside(p, projects):
                continue
            for h in homes:
                if p.startswith(h.rstrip("/") + "/") and any(c.startswith(".") for c in p[len(h) :].split("/")):
                    return True
    return False


# ── credential files named on a command line ──

#: ``<file`` and ``<>file`` (opens it read-write; not ``<<``, ``<<<``, ``<&``, ``<(``): a file the command reads.
_INPUT_REDIRECT = re.compile(rf"{_OPERATOR_START}(?:<>|<(?![<&(>]))\s*([^\s;&|<>()]+)")
_ANY_VAR = re.compile(r"\$(?:\{[^}]*\}|[A-Za-z_][A-Za-z0-9_]*|[0-9@*#?$!-])")
_GLOB_CHARS = frozenset("*?[")
#: Print, test or change the metadata of the paths they are given, never a file's content: ``echo .env``,
#: ``test -f .env``, ``chmod 600 ~/.ssh/id_rsa``, ``ssh-add ~/.ssh/id_ed25519``. Exempt unless their output goes on to a
#: pipe or a substitution, where a printed name feeds a reader (``realpath .env | xargs cat``, ``tac $(echo .env)``).
_NAME_ONLY = frozenset(
    {
        "echo",
        "printf",
        "ls",
        "realpath",
        "readlink",
        "stat",
        "file",
        "chmod",
        "chown",
        "chgrp",
        "touch",
        "test",
        "[",
        "[[",
        "ssh-add",
    }
)
#: ``file`` options whose value it reads: ``-f`` lists files to check (each line comes back as a name), ``-m`` names a
#: magic file (bad lines come back in the warnings).
_FILE_VALUE_OPTS = ("eFfmP", frozenset({"--exclude", "--separator", "--files-from", "--magic-file", "--parameter"}))
_FILE_READ_OPTS = frozenset({"-f", "-m", "--files-from", "--magic-file"})
#: ssh client short options taking a value. ``-i KEY``, ``-o IdentityFile=KEY`` and ``-F CONFIG`` name a file the
#: client authenticates with or reads its settings from (see _ssh_key_value). (rsync is not here: its ``-i`` is
#: ``--itemize-changes``, so the next word is a source it copies; an rsync key goes in ``-e 'ssh -i KEY'``, a command
#: line (hardline.ssh_option_commands returns it) that _secret_access checks as an ssh command of its own.)
_SSH_VALUE_OPTS = hardline.SSH_VALUE_OPTS
_IDENTITY_OPTION = re.compile(r"identityfile=", re.IGNORECASE)
_SSH_CONFIG_NAME = re.compile(r"(?:^|/)(?:config|[^/]*(?:\.conf|_config))$")
#: ``ssh-keygen -l`` (fingerprint) and ``-y`` (the public half) read the key named by ``-f`` and print no secret; any
#: other mode letter (``-p``, ``-e``, ``-i``, ``-t`` ...) leaves the key file classified as a read.
_KEYGEN_VALUE_OPTS = "abCDEFfGIJjKMmNnOPRrSstVwYZz"
_KEYGEN_PRINT_ONLY = frozenset("lyvqfE")
#: curl options that send a file: ``-d @FILE`` (and ``--data-urlencode NAME@FILE``), ``-F NAME=@FILE``/``NAME=<FILE``,
#: ``-T FILE``. ``--data-raw @x`` sends the text ``@x``.
_CURL_VALUE_OPTS = "AbcCdDeEFHKmoPQrtTuUwxXyYz"
_CURL_DATA = frozenset({"-d", "--data", "--data-ascii", "--data-binary", "--data-urlencode", "--json"})
_CURL_FORM = frozenset({"-F", "--form"})
_CURL_LONG_VALUE = _CURL_DATA | _CURL_FORM | {"--upload-file", "--config"}
_CURL_FORM_FILE = re.compile(r"=[@<]([^;]*)")
#: Delete a credential file: a person confirms.
_REMOVERS = frozenset({"rm", "unlink", "shred"})
#: ``SOURCE... DEST``: a credential file as the source is copied somewhere readable (deny); as the destination it is
#: only overwritten (ask).
_COPIERS = frozenset({"cp", "mv", "ln", "install"})
_KEY_NAMES = frozenset({"id_rsa", "id_dsa", "id_ecdsa", "id_ed25519"})
#: ``human``: a variable may point at a credential file; ``confirm``: the command deletes, sources, stages or hands a
#: container one. Both are an ask that a person answers. ``unchecked``: a glob was too large to check for credential
#: files; a person is asked, and yolo (where nobody can be) refuses. ``unchecked_w``: the same for a glob a command
#: deletes or overwrites, which yolo has always let through.
_SEVERITY = {"ask": 1, "human": 2, "confirm": 2, "unchecked_w": 2, "unchecked": 3, "deny": 4}


def _worse(a: str | None, b: str | None) -> str | None:
    return b if b and (a is None or _SEVERITY[b] > _SEVERITY[a]) else a


def _dotenv_name(name: str) -> bool:
    """A dotenv file (not a committed template). Compared case-insensitively: ``.ENV`` is the same file on drvfs
    (``/mnt/c``) and macOS."""
    name = name.lower()
    return name == ".env" or (name.startswith(".env.") and not name.endswith(_DOTENV_TEMPLATES))


def _sensitive_name(text: str) -> bool:
    """``text`` (a path with its unknown parts removed) names a credential: a dotenv file, an ssh key, a secrets dir,
    a process environment."""
    lowered = text.lower()  # case-insensitive file systems (drvfs, macOS): .SSH/ID_RSA is ~/.ssh/id_rsa
    parts = [p for p in lowered.split("/") if p]
    if not parts:
        return False
    if any(p in (".ssh", ".gnupg", ".aws") for p in parts) or "/.config/k3code/" in f"/{lowered}/":
        return True
    base = parts[-1]
    return _dotenv_name(base) or base in _KEY_NAMES or base == "environ" or base.endswith((".pem", ".key"))


def _glob_match(pattern: str, path: str) -> bool:
    """Shell-style match of an absolute glob against an absolute path: component by component (``*`` never crosses a
    ``/``) and a wildcard never matches a leading dot (``cat *`` does not read ``.env``). Case-insensitive, as on drvfs
    and macOS (``cat .EN?`` reads ``.env`` there)."""
    pat, parts = pattern.split("/"), path.split("/")
    if len(pat) != len(parts):
        return False
    return all(
        fnmatch.fnmatchcase(name.lower(), comp.lower()) and (comp.startswith(".") or not name.startswith("."))
        for comp, name in zip(pat, parts, strict=True)
    )


def _canonical_secrets(pattern: str, home: str) -> list[str]:
    """Representative credential paths a glob is matched against (it need not exist on this machine)."""
    keys = [*_KEY_NAMES, "x.pem", "x.key", "config", "authorized_keys"]
    out = [os.path.join(home, ".ssh", k) for k in keys]
    out += [os.path.join(home, ".gnupg", "x"), os.path.join(home, ".aws", "credentials")]
    out += [os.path.join(d, "env") for d in _secret_dirs()]
    out += ["/proc/self/environ", "/proc/1/environ", "/proc/self/task/1/environ"]
    folder = os.path.dirname(pattern)  # dotenv files live anywhere: try them next to the pattern
    out += [os.path.join(folder, n) for n in (".env", ".env.local", ".env.production")]
    return out


#: Bounds of the on-disk walk of a glob, shared by every glob word of one bash decision: directory entries read and
#: seconds spent. A pattern that matches nothing never yields a hit, so a cap on hits would not stop it; the walk runs
#: on the daemon's event loop. ``_GLOB_MAX_WILD`` caps the wildcard components of one pattern (the walk recurses once
#: for each); a pattern with more is not walked.
_GLOB_MAX_ENTRIES = 20_000
_GLOB_BUDGET_S = 0.5
_GLOB_MAX_WILD = 32


class _GlobBudget:
    def __init__(self) -> None:
        self.entries = 0
        self.deadline = time.monotonic() + _GLOB_BUDGET_S
        self.spent = False
        self._dirs: list[str] | None = None
        self.names: dict[str, bool] = {}  # _glob_names_secret's answer for each pattern
        self.words: dict[tuple[str, str, str], str | None] = {}  # _classify_word's answer for each word and directory

    @property
    def secret_dirs(self) -> list[str]:
        """The secret dirs, resolved once for the decision instead of once for every hit."""
        if self._dirs is None:
            self._dirs = _folded_secret_dirs()
        return self._dirs

    def charge(self) -> bool:
        """Count one directory entry; False once the entry cap or the time budget is used up."""
        self.entries += 1
        if self.entries > _GLOB_MAX_ENTRIES or (self.entries % 64 == 0 and time.monotonic() > self.deadline):
            self.spent = True
        return not self.spent


def _glob_walk(base: str, parts: list[str], budget: _GlobBudget) -> Iterator[str]:
    """The paths ``glob.glob`` would find for ``base`` + ``parts`` (no ``**``, a wildcard skips dot names), stopping
    when ``budget`` runs out. Literal components are joined in a loop; only a wildcard component recurses."""
    if budget.spent:
        return
    k = 0
    while k < len(parts) and not _GLOB_CHARS & set(parts[k]):
        base = os.path.join(base, parts[k])
        k += 1
    if k == len(parts):
        if os.path.lexists(base):
            yield base
        return
    comp, rest = parts[k], parts[k + 1 :]
    try:
        with os.scandir(base) as it:
            for entry in it:
                if not budget.charge():
                    return
                name = entry.name
                if (name.startswith(".") and not comp.startswith(".")) or not fnmatch.fnmatchcase(name, comp):
                    continue
                try:
                    if rest and not entry.is_dir():
                        continue
                except OSError:  # a symlink that cannot be followed: glob skips it too
                    continue
                yield from _glob_walk(os.path.join(base, name), rest, budget)
    except OSError:
        return


def _glob_reads_secret(pattern: str, home: str, budget: _GlobBudget) -> bool | None:
    """An absolute glob that matches a credential file: on disk, by its literal leading directory, or by its shape
    against the canonical secret names. None when none of these says so and the on-disk walk did not finish within
    ``budget`` (or was not tried: the budget was spent already, or the pattern is too deep): the answer is unknown."""
    pattern = _fnmatch_glob(pattern)
    parts = pattern.split("/")[1:]
    if sum(1 for p in parts if _GLOB_CHARS & set(p)) > _GLOB_MAX_WILD:
        budget.spent = True
    for hit in _glob_walk("/", parts, budget):
        if sensitive_path(hit, budget.secret_dirs):
            return True
    literal: list[str] = []
    for seg in pattern.split("/"):
        if _GLOB_CHARS & set(seg):
            break
        literal.append(seg)
    base = "/".join(literal) or "/"
    if base != "/" and sensitive_path(base, budget.secret_dirs):
        return True
    if any(_glob_match(pattern, c) for c in _canonical_secrets(pattern, home)):
        return True
    return None if budget.spent else False


_BRACE = re.compile(r"\{([^{}]*,[^{}]*)\}")


def _brace_expand(word: str, limit: int = 64) -> list[str]:
    """The words the shell makes of ``a{b,c}d`` (``abd``, ``acd``); capped so a pathological word cannot explode."""
    out = [word]
    for _ in range(8):
        nxt: list[str] = []
        changed = False
        for w in out:
            m = _BRACE.search(w)
            if not m:
                nxt.append(w)
                continue
            changed = True
            nxt.extend(w[: m.start()] + alt + w[m.end() :] for alt in m.group(1).split(","))
        out = nxt[:limit]
        if not changed:
            break
    return out


@dataclass(frozen=True)
class _Where:
    """The directories a relative path on a command line may be relative to: the session directory and every directory
    a ``cd``/``pushd`` on the line can have moved to (see _where). ``unknown``: one of them could not be worked out
    (``cd $DIR``, ``cd -``, a glob), so a relative path could be read from anywhere."""

    dirs: tuple[str, ...]
    unknown: bool = False
    home_moved: bool = False  # ``HOME`` is assigned on the line: ``~`` and ``$HOME`` may not mean the daemon's home
    replaces: tuple[str, ...] = ()  # strings a program on the line fills with its input (see _CdScan.replaces)
    links: tuple[str, ...] = ()  # names of symbolic links the line makes (see _CdScan.link_names)


#: ``~``, ``$HOME`` and ``${HOME...}`` at the start of a word: the home directory as the shell will spell it.
_HOME_WORD = re.compile(r"~(?=/|$)|\$HOME(?![A-Za-z0-9_])|\$\{HOME\b")


def _placeholder_credential(word: str, where: _Where, home: str) -> bool:
    """``word`` holds a string the line fills with its input (``~/{}`` under ``xargs -I{}``, ``{}/id_rsa`` under ``find
    -exec``) in a place that could make it a credential: below the home directory, a credential folder or one that holds
    one (the same folders ``_may_be_credential`` tries), or in front of a credential name. A bare placeholder
    (``cat {}``) is left alone, as is one below a folder that holds no credential (``sub/{}``)."""
    word = word.strip("'\"")
    secret = _secret_dirs()
    parents = {home, "/", "/proc/self", *(os.path.dirname(d) for d in secret)}
    for r in where.replaces:
        before, found, after = word.partition(r)
        if not found:
            continue
        if after.startswith("/") and _may_be_credential(after.lstrip("/"), home):
            return True
        if not before:
            continue
        for cwd in where.dirs:
            expanded = hardline.expand_vars(before, cwd, home)
            if "$" in expanded or "`" in expanded:
                continue
            folder = _abs(expanded if expanded.endswith("/") else os.path.dirname(expanded) or ".", cwd)
            if folder in parents or any(folder == d or folder.startswith(d + "/") for d in secret):
                return True
    return False


def _crosses_link(word: str, cwd: str, home: str, links: tuple[str, ...]) -> bool:
    """``word`` goes through a symbolic link the line makes and goes on to a name that may be a credential."""
    word = hardline.expand_vars(word.strip("'\""), cwd, home)
    if not word or "$" in word or "`" in word:
        return False
    path = _abs(word, cwd)
    for link in links:
        base = _abs(hardline.expand_vars(link, cwd, home), cwd)
        if path.startswith(base.rstrip("/") + "/") and _may_be_credential(path[len(base) :].lstrip("/"), home):
            return True
    return False


def _classify_arg(arg: str, where: _Where, home: str, budget: _GlobBudget | None = None) -> str | None:
    """``deny`` when ``arg`` names (or globs onto) a credential file, ``human`` when an unknown variable stands in
    front of a credential name (``$DIR/.env``) or an unknown directory may hold it, ``unchecked`` when a glob could
    not be checked within ``budget``, else None. ``{a,b}`` alternatives are classified one by one, each against every
    directory in ``where``."""
    budget = budget or _GlobBudget()
    worst: str | None = None
    for word in _brace_expand(arg):
        for cwd in where.dirs:
            worst = _worse(worst, _classify_word(word, cwd, home, budget))
            if where.links and _crosses_link(word, cwd, home, where.links):
                worst = _worse(worst, "human")  # ``ln -s ~ h && head h/.ssh/id_rsa``: the link is not on disk yet
        if where.unknown and _relative_word(word) and _may_be_credential(word, home):
            worst = _worse(worst, "human")
        if where.home_moved and _HOME_WORD.match(word.strip("'\"")):
            worst = _worse(worst, "human")  # ``HOME=~/.ssh; cat ~/key``: any name in a home that is not the daemon's
        if where.replaces and _placeholder_credential(word, where, home):
            worst = _worse(worst, "human")
    return worst


def _relative_word(word: str) -> bool:
    word = word.strip("'\"")
    return bool(word) and "://" not in word and not word.startswith(("/", "~", "$"))


#: What a file in a credential folder is called: reading a bare one of these after a ``cd`` to somewhere unknown may be
#: reading the credential (the other names in those folders are not worth a question: every ``cat README.md`` after a
#: ``cd "$(mktemp -d)"`` would ask).
_CREDENTIAL_LEAVES = frozenset(
    {
        "credentials",
        "config",
        "env",
        "authorized_keys",
        "known_hosts",
        "private-keys-v1.d",
        "pubring.kbx",
        "trustdb.gpg",
    }
)


def _may_be_credential(word: str, home: str, budget: _GlobBudget | None = None) -> bool:
    """A relative ``word`` that names a credential from some directory a ``cd`` to somewhere unknown can reach: a
    credential leaf name, or a path that is one from the home directory, the root, a process directory or the parent
    of a credential folder (``.ssh/id_rsa``, ``k3code/env``, ``proc/self/environ``)."""
    if _sensitive_name(word) or os.path.basename(word.strip("'\"")).lower() in _CREDENTIAL_LEAVES:
        return True
    parents = (os.path.dirname(d) for d in _secret_dirs())
    return any(
        _classify_word(word, probe, home, budget) for probe in dict.fromkeys([home, "/", "/proc/self", *parents])
    )


def _classify_word(arg: str, cwd: str, home: str, budget: _GlobBudget | None = None) -> str | None:
    if budget is None:
        return _classify_word_in(arg, cwd, home, _GlobBudget())
    # one answer for each word and directory of the decision: a line checks the same pairs many times over
    key = (arg, cwd, home)
    if key not in budget.words:
        budget.words[key] = _classify_word_in(arg, cwd, home, budget)
    return budget.words[key]


def _classify_word_in(arg: str, cwd: str, home: str, budget: _GlobBudget) -> str | None:
    arg = arg.strip("'\"")
    if not arg or "://" in arg:
        return None
    word = hardline.expand_vars(arg, cwd, home)
    if "$" in word or "`" in word:
        return "human" if _sensitive_name(_ANY_VAR.sub("", word)) else None
    if hardline.past_budget(word):
        # another user's home past the lookup budget (see hardline._home_of) may be any folder (``~nobody`` is ``/``):
        # a credential name after it is refused, as it was when the home was looked up and the path was a credential
        return "deny" if _sensitive_name(word.partition("/")[2]) else None
    path = _abs(word, cwd)
    if _GLOB_CHARS & set(word):
        reads = _glob_reads_secret(path, home, budget)
        return "unchecked" if reads is None else "deny" if reads else None
    return "deny" if sensitive_path(path, budget.secret_dirs) else None


def _target_dir_flag(args: list[str]) -> bool:
    """``cp -t DIR SRC...`` / ``--target-directory``: the destination is the flag value; the rest are sources."""
    for a in args:
        if a == "--":
            return False
        if a.startswith("--target-directory") or (a.startswith("-") and not a.startswith("--") and "t" in a[1:]):
            return True
    return False


def _options(args: list[str], short_val: str, long_val: frozenset[str]) -> tuple[list[tuple[str, str]], list[str]]:
    """GNU-style scan of ``args``: every option with its value (``""`` for a flag; short clusters split, ``-xVALUE``
    and ``--opt=value`` included) and the positional arguments. Options may follow positionals; ``--`` ends them."""
    opts: list[tuple[str, str]] = []
    positional: list[str] = []
    i = 0
    while i < len(args):
        a = args[i]
        i += 1
        if a == "--":
            positional += args[i:]
            break
        if a.startswith("--"):
            key, eq, value = a.partition("=")
            if not eq and key in long_val and i < len(args):
                value, i = args[i], i + 1
            opts.append((key, value))
        elif a.startswith("-") and len(a) > 1:
            for k, ch in enumerate(a[1:], 1):
                if ch in short_val:
                    value = a[k + 1 :]
                    if not value and i < len(args):
                        value, i = args[i], i + 1
                    opts.append(("-" + ch, value))
                    break
                opts.append(("-" + ch, ""))
        else:
            positional.append(a)
    return opts, positional


_MAX_GLUED = (
    16  # most suffixes of one short-option cluster that are checked as a glued value (bounds a long ``sed -e`` script)
)


def _glued_values(a: str) -> list[str]:
    """Every suffix of a short-option cluster that can be the value glued to it: option letters are letters or
    digits, so the value starts at the latest at the first other character (``-vf.env`` -> ``f.env``, ``.env``)."""
    if not a.startswith("-") or a.startswith("--") or len(a) <= 2 or "=" in a:
        return []
    out: list[str] = []
    for k in range(2, len(a)):
        out.append(a[k:])
        if not a[k].isalnum() or len(out) >= _MAX_GLUED:
            break
    return out


def _words(args: list[str]) -> list[str]:
    """Every argument that may name a file: the non-flag ones, ``--flag=value`` values and a value glued to any
    letter of a short cluster (``-T.env``, ``-f~/.ssh/id_rsa``, ``-vf.env``)."""
    glued = [v for a in args for v in _glued_values(a)]
    return _arg_values(args) + glued


def _curl_reads(args: list[str]) -> list[str]:
    """curl's arguments with the files its data, form and upload options send spelled as plain paths."""
    opts, positional = _options(args, _CURL_VALUE_OPTS, _CURL_LONG_VALUE)
    reads = list(positional)
    for opt, value in opts:
        if opt in _CURL_DATA and "@" in value:
            value = value.split("@", 1)[1]
        elif opt in _CURL_FORM and (m := _CURL_FORM_FILE.search(value)):
            value = m.group(1)
        reads.append(value)
    return reads


def _copier_roles(args: list[str]) -> tuple[list[str], list[str]]:
    """(sources, destination) of ``cp``/``mv``/``ln``/``install``."""
    reads = _arg_values(args)
    writes: list[str] = []
    positional = [a for a in args if not a.startswith("-")]
    if _target_dir_flag(args):
        for k, a in enumerate(args[:-1]):
            if a in ("-t", "--target-directory") and args[k + 1] in reads:
                writes = [args[k + 1]]
                reads.remove(args[k + 1])
                break
    elif len(positional) >= 2:
        writes = [positional[-1]]
        del reads[len(reads) - 1 - reads[::-1].index(positional[-1])]
    return reads, writes


def _ssh_key_value(opt: str, value: str) -> bool:
    """``-i KEY`` / ``-o IdentityFile=KEY`` (a key that fails to load prints nothing of itself), or ``-F`` naming a
    config file: ssh echoes the first word of every line it cannot parse, so ``-F ~/.ssh/id_rsa`` prints the key."""
    if opt == "-i" or (opt == "-o" and _IDENTITY_OPTION.match(value)):
        return True
    return opt == "-F" and bool(_SSH_CONFIG_NAME.search(value))


def _credential_roles(name: str, args: list[str], piped: bool) -> tuple[list[str], list[str], list[str]]:
    """The arguments of ``name args`` that may name a credential file, by what the command does with it: (reads or
    sends it: deny, overwrites it: ask, deletes/sources/stages it or hands it to a container: confirm). An argument the
    command only prints, tests, changes the metadata of or authenticates with is in none of the lists; any command not
    named here reads every argument."""
    if name in _NAME_ONLY or (name == "git" and args[:1] == ["check-ignore"]):
        if piped:
            return _words(args), [], []
        if name == "file":
            opts, _ = _options(args, *_FILE_VALUE_OPTS)
            return [v for o, v in opts if o in _FILE_READ_OPTS], [], []
        return [], [], []
    if name in _SSH_VALUE_OPTS:
        opts, positional = _options(args, _SSH_VALUE_OPTS[name], frozenset())
        # an -o XxxCommand value is a command line, not a path: _sub_secret_access checks it
        paths = [
            v
            for o, v in opts
            if v and not _ssh_key_value(o, v) and not (o == "-o" and hardline.ssh_command_value(v) is not None)
        ]
        return paths + positional, [], []
    if name == "ssh-keygen":
        opts, positional = _options(args, _KEYGEN_VALUE_OPTS, frozenset())
        letters = {o[1] for o, _ in opts}
        if letters & {"l", "y"} and letters <= _KEYGEN_PRINT_ONLY:
            return positional, [], []
        return _words(args), [], []
    if name == "curl":
        return _curl_reads(args), [], []
    if name in _REMOVERS:
        return [], [], _words(args)
    if name in ("source", "."):
        words = _words(args)
        return words[1:], [], words[:1]
    if name == "git" and args[:1] in (["add"], ["rm"], ["mv"]):
        opts, positional = _options(args[1:], "", frozenset({"--pathspec-from-file", "--chmod"}))
        return [v for o, v in opts if v], [], positional
    if name in ("docker", "podman"):
        env_files: list[str] = []
        rest: list[str] = []
        i = 0
        while i < len(args):
            if args[i] == "--env-file" and i + 1 < len(args):
                env_files.append(args[i + 1])
                i += 2
                continue
            if args[i].startswith("--env-file="):
                env_files.append(args[i].split("=", 1)[1])
            else:
                rest.append(args[i])
            i += 1
        return _words(rest), [], env_files
    if name in _COPIERS:
        reads, writes = _copier_roles(args)
        return reads, writes, []
    words = _words(args)
    if name == "git" and args[:1] and args[0] in _GIT_REV_PATH:
        # `git show HEAD:.env.production`, `git cat-file -p :.env`: the path half of a REV:path is read too
        words += [w.split(":", 1)[1] for w in words if ":" in w and "://" not in w and w.split(":", 1)[1]]
    return words, [], []


#: ``cd`` and ``pushd`` change the directory the rest of the line reads from; ``popd`` and ``pushd`` with no
#: directory only go back to one the line was already in.
_CD_BUILTINS = frozenset({"cd", "pushd"})
#: the most directories one command line is followed into; past it the directory counts as unknown
_CD_MAX_DIRS = 32
#: how many times the ``cd``s of a line with a loop or a function are replayed on the directories found so far (a loop
#: starts its second turn in the directory its first one ended in); one still moving after that has an unknown directory
_CD_PASSES = 3
_LOOP = re.compile(r"(?:^|[\s;&|(])(?:for|while|until|select|function)\b|\(\)\s*\{")


def _loops(parsed: hardline.Parsed) -> bool:
    return bool(_LOOP.search(parsed.clean)) or any(_loops(child) for child in parsed.children)


#: Words that open a compound command in front of the command it runs: ``if cd ~; then ...``, ``{ cd ~; }``,
#: ``! cd ~``, ``do cd ~``.
_SHELL_KEYWORDS = frozenset({"!", "{", "(", "if", "then", "elif", "else", "do", "while", "until"})
#: Commands that run text this check never reads: a sourced file, an alias, a trap.
_RUNS_UNREAD_TEXT = frozenset({"source", ".", "alias", "trap"})
#: Shell settings that move the directory in ways the check does not follow: a rewritten ``DIRSTACK`` that ``popd``
#: returns to, ``cdable_vars`` (``cd x`` goes to the directory ``$x`` names).
_CD_SETTINGS = ("DIRSTACK", "cdable_vars")
_HOME_NAME = re.compile(r"HOME(?:\[[^\]]*\])?")
_HOME_ASSIGNMENT = re.compile(_HOME_NAME.pattern + r"\+?=")
_HOME_NAMEREF = re.compile(r"[A-Za-z_]\w*=" + _HOME_NAME.pattern)
#: Commands that set the variables named among their arguments (``read HOME``), apart from ``printf -v NAME``.
_SETS_NAMED = frozenset({"read", "mapfile", "readarray", "getopts"})
#: Commands whose ``-C DIR``/``--directory DIR`` runs them in DIR: the short options of each that take a value, the
#: short option that names the directory, and the long options that do. getopt takes any unambiguous prefix of a long
#: option (``make --di DIR``), so a prefix of four characters or more counts, and so does an ambiguous one: it only
#: makes the check look at a directory the program refuses. bsdtar has its own table (``-H`` and ``-L`` are flags,
#: ``-s`` and ``-W`` take a value, ``--cd`` names the directory); in make ``-L`` is a flag.
_DIR_OPTION_COMMANDS = {
    "tar": ("fCTXbHIgFVLNK", "C", ("--directory",)),
    "gtar": ("fCTXbHIgFVLNK", "C", ("--directory",)),
    "bsdtar": ("bCfIsTWX", "C", ("--directory", "--cd")),
    "make": ("CfIoWE", "C", ("--directory",)),
    "gmake": ("CfIoWE", "C", ("--directory",)),
    "cpio": ("CDEFHIMOR", "D", ("--directory",)),
    "uv": ("", "", ("--directory",)),
    "cmake": ("", "", ()),  # ``-E chdir DIR CMD...``
}
_TAR_COMMANDS = frozenset({"tar", "gtar", "bsdtar"})
#: Programs that put their input after the arguments they are given, which can hand a directory option its value.
_FEEDERS = frozenset({"xargs", "parallel"})
#: ``find -exec`` and friends fill ``{}`` with a file name; GNU ``parallel`` fills these.
_FIND_EXEC = frozenset({"-exec", "-execdir", "-ok", "-okdir"})
_PARALLEL_REPLACES = (
    "{}",
    "{.}",
    "{/}",
    "{//}",
    "{/.}",
    "{#}",
    "{%}",
    "{=",
    *(f"{{{n}}}" for n in range(1, 10)),
)
#: ``git`` subcommands that write files into the work tree, links included.
_GIT_WRITES_TREE = frozenset(
    {"checkout", "switch", "restore", "reset", "merge", "pull", "clone", "rebase", "apply", "am", "cherry-pick"}
)


@dataclass
class _CdScan:
    """The directory changes on a command line: each ``cd``/``pushd`` as (name, arguments), and what makes the
    directories reachable unclear: ``CDPATH`` set (a relative ``cd`` may go elsewhere), or ``unknown`` (a command the
    check cannot read as a command word, ``HOME`` rewritten, a setting from _CD_SETTINGS). ``home``: ``HOME`` is
    assigned. ``links``: the line makes a symbolic link or unpacks files (an archive, a checkout), which a later
    ``cd`` can pass through; ``link_names`` are the names of the links it makes by ``ln -s``/``cp -s``. ``replaces``:
    the strings a program on the line fills with its input (``xargs -I``, ``find -exec``'s ``{}``, ``parallel``'s
    ``{}``), which a ``cd`` operand must not hold. ``tar_options``, ``tar``: ``TAR_OPTIONS`` is mentioned, tar runs."""

    found: list[tuple[str, list[str]]] = field(default_factory=list)
    cdpath: bool = False
    unknown: bool = False
    home: bool = False
    links: bool = False
    link_names: list[str] = field(default_factory=list)
    replaces: list[str] = field(default_factory=list)
    tar_options: bool = False
    tar: bool = False


def _dir_option_values(name: str, args: list[str]) -> list[str]:
    """The directories ``tar -C DIR``, ``--directory DIR``, ``make -C DIR``, ``cpio -D DIR``, ``uv --directory DIR`` and
    ``cmake -E chdir DIR`` run in (an old-style ``tar cfC x DIR`` bundle and an abbreviated ``--dir`` included)."""
    short_val, short_dir, long_dirs = _DIR_OPTION_COMMANDS[name]
    if name == "cmake":
        return [args[2]] if len(args) > 2 and args[0] == "-E" and args[1] == "chdir" else []
    values: list[str] = []
    if name in _TAR_COMMANDS and args and not args[0].startswith("-"):
        rest = args[1:]  # an old-style bundle: each letter that takes a value takes the next word, in order
        for ch in args[0]:
            if ch in short_val and rest:
                if ch == short_dir:
                    values.append(rest[0])
                rest = rest[1:]
        args = rest
    spelled: list[str] = []
    for a in args:
        key, eq, value = a.partition("=")
        full = next((o for o in long_dirs if a.startswith("--") and len(key) >= 4 and o.startswith(key)), None)
        spelled.append(full + eq + value if full else a)
    opts, _ = _options(spelled, short_val, frozenset(long_dirs))
    return values + [value for opt, value in opts if value and (opt == "-" + short_dir or opt in long_dirs)]


def _dangling_dir_option(argv: list[str], last: str) -> bool:
    """A directory option ends the command (``xargs tar -cf - -C``): the program that feeds it hands it its value."""
    if argv[0] not in _DIR_OPTION_COMMANDS and argv[0] not in ("git", "env"):
        return False
    if last.startswith("--"):
        return "=" not in last and len(last) >= 4 and ("--directory".startswith(last) or "--chdir".startswith(last))
    return last.startswith("-") and last[-1] in "CD"


def _parallel_replaces(raw: list[str]) -> list[str]:
    """The strings GNU parallel swaps for its input in the command it runs: ``{}`` and its relatives, and what
    ``-I``/``--replace`` name."""
    if "parallel" not in {os.path.basename(t) for t in raw}:
        return []
    out = list(_PARALLEL_REPLACES)
    for k, t in enumerate(raw):
        if t in ("-I", "--replace") and k + 1 < len(raw):
            out.append(raw[k + 1])
        elif t.startswith("--replace="):
            out.append(t.partition("=")[2])
        elif t.startswith("-I") and len(t) > 2:
            out.append(t[2:])
    return out


def _makes_symlink(name: str, args: list[str]) -> bool:
    """``ln -s``, ``cp -s`` (also ``--symbolic``/``--symbolic-link``, clustered or abbreviated)."""
    if name not in ("ln", "cp"):
        return False
    for a in args:
        if a == "--":
            break
        if a.startswith("--"):
            if len(a) >= 4 and "--symbolic-link".startswith(a.partition("=")[0]):
                return True
        elif a.startswith("-") and "s" in a[1:]:
            return True
    return False


def _link_names(args: list[str]) -> list[str]:
    """Where an ``ln -s``/``cp -s`` may put its links: the last operand (and below it, when that is a folder), or the
    ``-t`` folder."""
    opts, positional = _options(args, "St", frozenset({"--suffix", "--target-directory"}))
    positional = [hardline.expand_user(p.replace("${HOME}", "~").replace("$HOME", "~")) for p in positional]
    folder = next((v for o, v in opts if o in ("-t", "--target-directory") and v), None)
    if folder is not None:
        return [os.path.join(folder, os.path.basename(p)) for p in positional]
    if len(positional) == 1:
        return [os.path.basename(positional[0].rstrip("/")) or "."]
    names = positional[-1:]
    return names + [os.path.join(positional[-1], os.path.basename(p.rstrip("/"))) for p in positional[:-1]]


def _unpacks(name: str, args: list[str]) -> bool:
    """The command may write symbolic links into the tree: unpacking an archive (``tar x``, ``unzip``) or a git command
    that writes the work tree."""
    if name in _TAR_COMMANDS:
        if args and not args[0].startswith("-"):
            return "x" in args[0]
        for a in args:
            if a.startswith("--"):
                if len(a) >= 4 and any(o.startswith(a.partition("=")[0]) for o in ("--extract", "--get")):
                    return True
            elif a.startswith("-") and "x" in a[1:]:
                return True
        return False
    if name == "git":
        return bool(args) and args[0] in _GIT_WRITES_TREE
    return name == "unzip"


def _assigns_home(raw: list[str]) -> bool:
    """``HOME`` is set by this simple command: ``HOME=x`` (``HOME[0]=x``, ``HOME+=x``, behind ``export``/``declare``),
    ``printf -v HOME``, ``read HOME`` and its kin, ``for``/``select HOME in``, or a name reference to it
    (``declare -n h=HOME``, after which ``h=x`` sets it)."""
    if any(_HOME_ASSIGNMENT.match(t) for t in raw):
        return True
    named = [t for t in raw if _HOME_NAME.fullmatch(t)]
    if "printf" in raw and any(t == "-v" and i + 1 < len(raw) and raw[i + 1] in named for i, t in enumerate(raw)):
        return True
    if "printf" in raw and any(t.startswith("-v") and _HOME_NAME.fullmatch(t[2:]) for t in raw):
        return True
    if named and any(t in _SETS_NAMED for t in raw):
        return True
    if named and any(a in ("for", "select") and b in named for a, b in zip(raw, raw[1:], strict=False)):
        return True
    ref = any(t in ("declare", "typeset", "local") for t in raw) and any(re.fullmatch(r"-\w*n\w*", t) for t in raw)
    return ref and any(_HOME_NAMEREF.fullmatch(t) for t in raw)


def _cd_commands(parsed: hardline.Parsed, scan: _CdScan | None = None) -> _CdScan:
    """Every directory change on the line, nested commands (``bash -c``, ``$(...)``, a subshell, a function body)
    included: ``cd``, ``pushd`` (``pushd -n DIR`` too: ``popd`` comes back to it) and the directory an ``env -C``,
    ``sudo -D`` or ``git -C`` runs its command in, and the one ``tar -C`` and ``make -C`` work in. A ``trap``
    action runs later (at exit, on a signal), not now, so its ``cd`` does not move the rest of the line: its
    payload is still checked for secrets in _secret_access, but skipped here."""
    scan = scan or _CdScan()
    trap_payloads: set[str] = set()
    for sub in parsed.subs:
        argv0 = _argv(sub)
        if argv0 and argv0[0] == "trap":
            trap_payloads.update(hardline._trap_actions(argv0[1:]))
    for sub in parsed.subs:
        scan.cdpath = scan.cdpath or "CDPATH" in sub
        scan.unknown = scan.unknown or any(name in sub for name in _CD_SETTINGS)
        scan.tar_options = scan.tar_options or "TAR_OPTIONS" in sub
        raw = hardline.tokens(sub)
        homed = _assigns_home(raw)
        scan.home = scan.home or homed
        scan.unknown = scan.unknown or homed
        chdirs: list[str] = []
        argv = _argv(sub, None, chdirs, scan.replaces)
        scan.found += [("cd", [d]) for d in chdirs]
        while argv and (argv[0] in _SHELL_KEYWORDS or argv[0] == "function" or argv[0] in ("builtin", "command")):
            argv = argv[2:] if argv[0] == "function" else argv[1:]  # ``function NAME {``: the name is no command
        while len(argv) > 1 and argv[0] == "busybox":
            argv = argv[1:]  # ``busybox tar -C DIR``: the applet is the command
        if not argv:
            continue
        if "$" in argv[0] or "`" in argv[0] or argv[0] in _RUNS_UNREAD_TEXT:
            scan.unknown = True  # ``$c ~``, ``$(echo cd) ~``, ``. ./x.sh``, ``alias c='cd ~'``
        if argv[0] in _CD_BUILTINS:
            scan.found.append((argv[0], argv[1:]))
        if argv[0] in _DIR_OPTION_COMMANDS:
            scan.found += [("cd", [d]) for d in _dir_option_values(argv[0], argv[1:])]
        if raw and _dangling_dir_option(argv, raw[-1]) and any(os.path.basename(t) in _FEEDERS for t in raw):
            scan.unknown = True  # ``xargs tar -cf - -C``: the input is the directory
        scan.tar = scan.tar or argv[0] in _TAR_COMMANDS
        if argv[0] == "find" and _FIND_EXEC.intersection(argv):
            scan.replaces.append("{}")
        scan.replaces += _parallel_replaces(raw)
        if _makes_symlink(argv[0], argv[1:]):
            scan.links = True
            scan.link_names += _link_names(argv[1:])
        scan.links = scan.links or _unpacks(argv[0], argv[1:])
    for child in parsed.children:
        if child.clean in trap_payloads or any(s in trap_payloads for s in child.subs):
            continue  # a trap action runs later: its cd does not move the current line
        _cd_commands(child, scan)
    return scan


def _cd_operand(name: str, args: list[str]) -> str | None:
    """The directory ``cd``/``pushd`` is given: ``~`` for a bare ``cd``; None when the command stays in the
    directories it has (``pushd`` alone swaps, ``pushd +1`` rotates). ``pushd -n DIR`` does not change directory
    itself, but ``popd`` or a bare ``pushd`` comes back to DIR, so it counts as reached."""
    operands: list[str] = []
    options_over = False
    for a in args:
        if not options_over and a == "--":
            options_over = True
        elif not options_over and a.startswith(("-", "+")) and a != "-":
            if name == "pushd" and a[1:].isdigit():
                return None
        else:
            operands.append(a)
    if operands:
        return operands[0]
    return "~" if name == "cd" else None


def _cd_targets(operand: str, bases: tuple[str, ...], home: str, cdpath: bool) -> list[str] | None:
    """The directories ``cd OPERAND`` can land in from any of ``bases``, or None when that cannot be worked out: ``cd
    -`` (the directory before), an unresolved ``$VAR``/substitution, an unknown ``~user``, a glob, or a relative name
    while ``CDPATH`` may redirect it."""
    operand = operand.strip("'\"")
    if not operand:
        return list(bases)  # ``cd ""`` stays where it is
    if operand == "-":
        return None
    out: list[str] = []
    for word in _brace_expand(operand):
        if _GLOB_CHARS & set(word):
            return None
        if word.startswith("~") and word != "~" and not word.startswith("~/"):
            expanded = hardline.expand_user(word)
            if expanded == word:
                return None  # a user this machine does not know or not looked up (see hardline), ``~+``, ``~-``
            word = expanded
        if cdpath and word not in (".", "..") and not word.startswith(("/", "~", "./", "../", "$")):
            return None
        for base in bases:
            path = hardline.expand_vars(word, base, home)
            if "$" in path or "`" in path:
                return None
            out.append(os.path.normpath(path if os.path.isabs(path) else os.path.join(base, path)))
    return out


def _where(parsed: hardline.Parsed, base: str | _Where, home: str) -> _Where:
    """The directories the relative paths on ``parsed`` may be relative to. A ``cd`` anywhere on the line counts for
    every command on it, whatever their order or nesting (``(cd ~; cat .ssh/id_rsa)``, ``bash -c 'cd ~ && ...'``, a
    loop that comes back round): the line is judged against its starting directory and each directory its ``cd``s can
    reach, each ``cd`` applied to every directory found before it (``cd ~ && cd .ssh``). One that cannot be resolved
    makes the directory unknown (``unknown``), which the credential check treats like an unknown variable."""
    start = base if isinstance(base, _Where) else _Where((base,))
    scan = _cd_commands(parsed)
    replaces = tuple(dict.fromkeys([*start.replaces, *scan.replaces]))
    links = tuple(dict.fromkeys([*start.links, *scan.link_names]))
    cds, cdpath = scan.found, scan.cdpath
    dirs = list(start.dirs)
    home_moved = start.home_moved or scan.home
    unknown = start.unknown or scan.unknown or (scan.tar_options and scan.tar)  # ``TAR_OPTIONS`` may hold a ``-C``
    # a link made on the line is not on disk yet when the line is judged, so a ``cd`` may go through it anywhere
    unknown = unknown or (scan.links and any(_cd_operand(name, args) is not None for name, args in cds))
    passes_allowed = _CD_PASSES if _loops(parsed) else 1
    for passes in range(passes_allowed):
        grew = False
        for name, args in cds:
            operand = _cd_operand(name, args)
            if operand is None:
                continue
            if any(r in operand for r in scan.replaces):
                unknown = True  # ``xargs -I{} sh -c 'cd {}'``: the directory is whatever the input names
                continue
            targets = _cd_targets(operand, tuple(dirs), home, cdpath)
            if targets is None:
                unknown = True
                continue
            for d in targets:
                if d not in dirs:
                    dirs.append(d)
                    grew = True
            if len(dirs) > _CD_MAX_DIRS:
                return _Where(tuple(dirs[:_CD_MAX_DIRS]), True, home_moved, replaces, links)
        if not grew:
            break
        if passes_allowed > 1 and passes == passes_allowed - 1:
            unknown = True  # still reaching new directories after the last replay
    return _Where(tuple(dirs), unknown, home_moved, replaces, links)


def _plain_cd(sub: str) -> str | None:
    """The directory of ``sub`` when it is ``cd DIR`` or ``cd -- DIR`` spelled with no quote, escape or prefix (the
    words as the shell sees them), else None."""
    tokens = hardline.tokens(sub)
    if tokens[:1] != ["cd"] or " ".join(tokens) != sub:
        return None
    operands = tokens[2:] if tokens[1:2] == ["--"] else tokens[1:]
    return operands[0] if len(operands) == 1 else None


def _cd_ok(sub: str, roots: list[str], bases: list[str], where: _Where | None) -> bool:
    """``sub`` is a ``cd`` the builtin allowlist covers: a plain ``cd DIR`` (_plain_cd) with a literal DIR (no variable,
    substitution, glob, brace or ``~user``; not ``-``, which is ``$OLDPWD`` even after ``--``) that is a directory
    inside the roots from each directory the command may run in (``bases``), both as the shell spells it and resolved
    through its symlinks, and the two agree: bash falls back to the resolved ``link/..`` (the parent of the link's
    target) when the spelled one fails. A bare ``cd`` (the home directory), an option, a line whose directories are
    unclear (``CDPATH=x``, ``HOME=x``) and a relative DIR the environment's ``CDPATH`` may take elsewhere ask."""
    op = _plain_cd(sub)
    if op is None or op.startswith("-") or not _literal_word(op):
        return False
    if where is not None and (where.unknown or where.home_moved):
        return False
    if os.environ.get("CDPATH") and op not in (".", "..") and not op.startswith(("/", "~", "./", "../")):
        return False
    target = hardline.expand_user(op)
    for base in bases:
        spelled = os.path.join(base, target)
        if not os.path.isdir(spelled) or _real(os.path.normpath(spelled)) != _real(spelled):
            return False
        if not _inside(spelled, roots):
            return False
    return True


#: Operators that start a new list: a command after one runs whether the ``cd`` before it worked or not.
_LIST_SEPS = frozenset(";\n")


def _sub_dirs(parsed: hardline.Parsed, where: _Where, home: str) -> list[list[str]]:
    """Per sub of ``parsed``: the directories it may run in, each as written and with its symlinks resolved. Exact
    where the line's only directory changes are its own plain ``cd DIR`` commands (_plain_cd), each a command of the
    current shell (not a pipeline stage), on a line with no ``||``, ``&``, parentheses, loop or function: after ``cd
    sub &&`` a command runs in sub, after ``cd sub;`` in sub or (the cd failed) where it was. A line with no directory
    change: the session directory. Any other line: every directory the line can reach (_where_dirs: ``/`` for one
    that cannot be worked out), for every sub."""
    found = _cd_commands(parsed).found
    if not found:
        return [[where.dirs[0]]] * len(parsed.subs)
    every = [_where_dirs(where)] * len(parsed.subs)
    seps = parsed.seps
    if where.unknown or where.home_moved or where.links or where.replaces or _loops(parsed):
        return every
    if len(seps) != len(parsed.subs) + 1 or any(s not in ("", "&&", "|", "|&") and set(s) - _LIST_SEPS for s in seps):
        return every
    plain = [_plain_cd(sub) for sub in parsed.subs]
    if sum(op is not None for op in plain) != len(found):
        return every  # a cd in a nested command, a wrapper's directory, `pushd`: not followed here
    here, seen = [where.dirs[0]], [where.dirs[0]]
    out: list[list[str]] = []
    for k, op in enumerate(plain):
        if seps[k] and seps[k] not in ("&&", "|", "|&"):
            here = seen
        out.append(list(dict.fromkeys(d for w in here for d in (w, _real(w)))))
        if op is None:
            continue
        if {seps[k], seps[k + 1]} & {"|", "|&"}:
            return every  # a pipeline stage runs in a subshell: its cd moves nothing after it
        targets = _cd_targets(op, tuple(here), home, False)
        if targets is None:
            return every
        here = list(dict.fromkeys(targets))
        seen = list(dict.fromkeys([*seen, *here]))
    return out


def _sub_secret_access(
    sub: str, piped: bool, where: _Where, home: str, budget: _GlobBudget | None = None
) -> str | None:
    plain = _HARMLESS_REDIRECT.sub("", sub)
    worst: str | None = None
    for source in _INPUT_REDIRECT.findall(plain):
        worst = _worse(worst, _classify_arg(source, where, home, budget))
    wrapper_reads: list[str] = []  # ``xargs -a .env echo`` prints the file whatever it wraps
    argv = _argv(sub, wrapper_reads)
    for arg in wrapper_reads:
        worst = _worse(worst, _classify_arg(arg, where, home, budget))
    if not argv:
        return worst
    for command in hardline.ssh_option_commands(argv[0], argv[1:]):
        # ``ssh -oProxyCommand='head .env' x``: ssh runs it, and its output goes on to ssh
        inner = hardline.parse(command)
        worst = _worse(worst, _secret_access(inner, _where(inner, where, home), home, consumed=True, budget=budget))
    reads, writes, confirm = _credential_roles(argv[0], argv[1:], piped)
    for arg in reads:
        worst = _worse(worst, _classify_arg(arg, where, home, budget))
    for args, verdict in ((writes, "ask"), (confirm, "confirm")):
        found = [_classify_arg(arg, where, home, budget) for arg in args]
        if "unchecked" in found:
            worst = _worse(worst, "unchecked_w")
        elif any(found):
            worst = _worse(worst, verdict)
    return worst


def _secret_access(
    parsed: hardline.Parsed, where: _Where, home: str, consumed: bool = False, budget: _GlobBudget | None = None
) -> str | None:
    """How a command line touches credential files: ``deny`` (reads, copies or sends one), ``human`` (a variable may
    point at one), ``unchecked`` (a glob was too large to check), ``confirm`` (deletes, sources, stages one or hands
    it to a container), ``ask`` (overwrites one), None. Every argument of every simple command and of everything
    nested in it counts unless the command only prints, tests or authenticates with it (see _credential_roles), and
    so do ``<`` sources; ``$HOME``, ``$PWD`` and ``~`` are expanded, globs are matched."""
    budget = budget or _GlobBudget()  # one for the whole command line, nested commands included
    worst: str | None = None
    # once per line, not per sub: a line of thousands of simple commands made this subs x pipelines (K3NOX-691)
    in_pipes = {sub for p in parsed.pipelines if len(p) > 1 for sub in p}
    for sub in parsed.subs:
        piped = consumed or sub in in_pipes
        worst = _worse(worst, _sub_secret_access(sub, piped, where, home, budget))
    # the first children are ``$(...)``/backtick/``<(...)`` payloads: their output becomes the outer arguments
    n_subst = sum(len(ps) for ps in parsed.sub_payloads)
    for k, child in enumerate(parsed.children):
        worst = _worse(worst, _secret_access(child, where, home, consumed or k < n_subst, budget))
    # `cat x${IFS}.env` and `cat {x,.env}` read `.env`: the brace-expanded, `$IFS`-split forms (see hardline)
    for alt in parsed.expanded:
        worst = _worse(worst, _secret_access(alt, where, home, consumed, budget))
    return worst


def _rule_forms(parsed: hardline.Parsed) -> list[str]:
    """What else the subs of ``parsed`` run as, for deny/ask rules: their normalised argv (``/bin/rm x`` is ``rm x``,
    ``git -C . push`` is ``git push``) and every nested command (``bash -c '...'``, ``$(...)``) in both spellings."""
    forms: list[str] = []
    for sub in parsed.subs:
        norm = " ".join(_argv(sub))
        if norm and norm != sub:
            forms.append(norm)
    for nested in parsed.nested:
        forms.append(nested)
        norm = " ".join(_argv(nested))
        if norm and norm != nested:
            forms.append(norm)
    return list(dict.fromkeys(forms))


_UNCHECKED_MSG = "The glob is too large to check for credential files; narrow it"


def _command_word_expands(sub: str) -> bool:
    """The command word of ``sub`` holds a ``$``, or the shell's brace/``$IFS`` expansion gives another one: what
    runs is not on the command line, so no rule and no mode vouches for it."""
    argv = _argv(sub)
    if argv and "$" in argv[0]:
        return True
    try:
        alt = hardline._expanded_text(sub)
    except hardline._BraceOverCap:
        return False  # the parser flags it (expansion_over_cap): a human answers
    return alt is not None and _argv(alt)[:1] != argv[:1]


#: Past these a bash call is not checked: the checks cost time in its size (and a call that size is no one's command).
#: The raw limits apply before the parse (a heredoc's lines count), the others after it.
_MAX_RAW_CHARS = 1_000_000
_MAX_RAW_OPERATORS = 4_000
_RAW_OPERATOR = re.compile(r"&&|\|\||[;&|\n]")
_MAX_COMMAND_CHARS = 100_000
_MAX_COMMAND_SUBS = 2_000
_MAX_COMMAND_WORDS = 10_000
#: words x the directories a ``cd`` on the line can reach besides the cwd: each word is checked from each of them
_MAX_DIR_WORK = 10_000


def _word_count(subs: list[str]) -> int:
    return sum(len(s.split()) for s in subs)


def _oversize(command: str, subs: list[str], words: int) -> bool:
    """Past the limits that apply after the parse (_MAX_COMMAND_CHARS, _MAX_COMMAND_SUBS, _MAX_COMMAND_WORDS)."""
    return len(command) > _MAX_COMMAND_CHARS or len(subs) > _MAX_COMMAND_SUBS or words > _MAX_COMMAND_WORDS


#: The hardline answers for a line not read to its end: on an oversize line they are reported as too large.
_UNREAD = frozenset({"scan-budget", "too-large"})


def _too_large(mode: PermissionMode, command: str, *size: str, hit: str | None = None) -> Decision:
    """A call too large to check: a person decides it; auto and yolo ask no one, so it is refused there. One that
    even the raw-text scan of an oversize line could not read to its end (``hit``: scan-budget, too-large) is refused
    in every mode, as the full check would refuse it."""
    message = f"Command too large to check ({', '.join(size)}); split it or run a script file: {command[:120]}"
    if hit:
        return Decision(action="deny", message=message, hardline=hit)
    if mode in (PermissionMode.DEFAULT, PermissionMode.ACCEPT_EDITS):
        return Decision(action="ask", needs_human=True, message=message)
    return Decision(action="deny", message=message)


def _decide_bash(
    mode: PermissionMode, command: str, ruleset: list[Rule], extra: list[str] | None, roots: list[str], cwd: str
) -> Decision:
    home = os.path.expanduser("~")
    ops = len(_RAW_OPERATOR.findall(command)) if len(command) <= _MAX_RAW_CHARS else 0
    if len(command) > _MAX_RAW_CHARS or ops > _MAX_RAW_OPERATORS:
        # before the parse: its cost grows with these (20,000 ``&&`` took seconds); only the linear raw-text scan
        # reads it, so a catastrophic run in it is still a hardline deny
        hit = hardline.oversize_check(command, cwd, home)
        if hit and hit not in _UNREAD:
            return Decision(action="deny", message=f"Hardline deny ({hit}): {command[:120]}", hardline=hit)
        return _too_large(mode, command, f"{len(command):,} characters", f"{ops:,} operators", hit=hit)
    # the size limits apply before the checks too (``oversize``): their cost grows with the size (40 ``awk 'rm rm
    # ...'`` segments took seconds); the parser's own scan-budget and scan-depth denies come first, and an oversize
    # line is read by the linear raw-text scan only (hardline.oversize_check)
    hit, parsed = hardline.check_parse(
        command, extra, cwd=cwd, home=home, oversize=lambda p: _oversize(command, p.subs, _word_count(p.subs))
    )
    subs = parsed.subs
    words = _word_count(subs)
    if hit in _UNREAD and _oversize(command, subs, words):
        sizes = f"{len(command):,} characters", f"{len(subs):,} commands", f"{words:,} words"
        return _too_large(mode, command, *sizes, hit=hit)
    if hit:
        return Decision(action="deny", message=f"Hardline deny ({hit}): {command[:120]}", hardline=hit)
    if _oversize(command, subs, words):
        return _too_large(mode, command, f"{len(command):,} characters", f"{len(subs):,} commands", f"{words:,} words")
    # an open quote or a quote inside a comment: the shell may not run what was parsed, so no rule vouches for it
    unsafe = parsed.unterminated or parsed.comment_quote
    where = _where(parsed, cwd, home)
    if words * (len(where.dirs) - 1) > _MAX_DIR_WORK:
        # every word is checked from every directory the line can be in (see below): the cost is their product
        return _too_large(mode, command, f"{words:,} words", f"{len(where.dirs):,} directories")
    # a relative path is read from every directory the line can be in: `cd /etc && cat shadow` reads /etc/shadow
    dirs = list(dict.fromkeys((cwd, *_where_dirs(where))))
    # and the argument checks of each command judge its paths from the directories it may run in: after `cd sub &&`, sub
    sub_dirs = _sub_dirs(parsed, where, home)
    budget = _GlobBudget()  # one for every glob walk of the decision: ten deep globs cost what one does
    secret = _secret_access(parsed, where, home, budget=budget)
    if secret == "deny":
        hit = "sensitive-path"
        return Decision(action="deny", message=f"Hardline deny ({hit}): {command[:120]}", hardline=hit)
    prefixes = [_rule_pattern_base(s) for s in subs]
    if mode == PermissionMode.PLAN:
        return Decision(action="deny", patterns=prefixes, message=PLAN_MSG)
    if mode == PermissionMode.YOLO:
        if secret == "unchecked":
            return Decision(action="deny", patterns=prefixes, message=f"{_UNCHECKED_MSG}: {command[:120]}")
        return Decision(action="allow", patterns=prefixes)
    if mode == PermissionMode.AUTO and _line_writes_outside_roots(subs, roots, where):
        # auto mode writes only inside the project roots; no allow rule overrides this
        return Decision(
            action="deny", patterns=prefixes, message=f"Auto mode writes only inside the project roots: {command[:120]}"
        )
    worst: Rule | None = None
    home_dot = False
    outside_secret = False
    sandbox_only = False
    slept = 0.0  # the seconds the builtin-allowed sleeps of the line wait in all
    user_parts: list[bool] = []  # per part: allowed by a user/project/session rule
    cwd_parts: list[bool] = []  # per part: a builtin read-only allow that may run in a cwd outside the roots
    for k, sub in enumerate(subs):
        if _command_word_expands(sub):
            unsafe = True  # the shell picks the program after it expands the word (`$X /etc/passwd`, `{cat,/etc/x}`)
        rule = evaluate("bash", sub, ruleset, default="ask")
        if rule.layer == 0 and rule.pattern in _SANDBOXED:
            # a user/project/session rule that names it (`make *: allow|ask`) decides: an allow is the user's own (not
            # sandbox-bound), an ask is kept; only a bare `*` catch-all is less specific than this allowlist
            mine = evaluate("bash", sub, [r for r in ruleset if r.layer > 0], default="ask")
            rule = mine if mine.layer > 0 and mine.pattern != "*" else rule
        if rule.action == "allow" and rule.layer == 0 and any(_home_dot_path(sub, roots, d) for d in sub_dirs[k]):
            home_dot = True  # a person answers it, in auto mode too (see below)
            rule = Rule(tool="bash", pattern="*", action="ask")
        # the forced check goes by the program that runs, not the allow pattern the spelling matched (`/bin/cat`,
        # `env cat`, `sudo cat`, `\cat` ask, and auto mode's classifier would answer); no allow rule lifts it, a
        # user/project one included (`sudo *`, `cat *`)
        if (
            rule.action != "deny"
            and _runs_builtin_read(sub, ruleset)
            and any(_reads_secret_outside(sub, roots, d, command, budget=budget) for d in dirs)
        ):
            outside_secret = True  # a person answers it, in auto mode too (see below)
            rule = Rule(tool="bash", pattern="*", action="ask")
        sandbox_only = sandbox_only or (rule.layer == 0 and rule.action == "allow" and rule.pattern in _SANDBOXED)
        # no rule vouches for a program fed to an interpreter through a heredoc (`bash <<EOF`, `cat <<EOF | sh`): the
        # command line does not say what runs
        if rule.action == "allow" and (
            parsed.code_heredoc[k]
            or _voids_allow(sub, rule, ruleset, roots, cwd, parsed.heredocs[k], where=where, dirs=sub_dirs[k])
        ):
            rule = Rule(tool="bash", pattern="*", action="ask")
        if rule.action == "allow" and rule.layer == 0 and "\n" in sub:
            unsafe = True  # the builtin read-only allowlist covers one-line commands only
        argv = _argv(sub)
        if rule.action == "allow" and rule.layer == 0 and argv and os.path.basename(argv[0]) == "sleep":
            # the line waits for every sleep in it (`sleep 600; sleep 600`, a chain of them): the sum is bounded too
            seconds = _sleep_seconds(argv[1:])
            slept += math.inf if seconds is None else seconds
            if slept > _SLEEP_MAX_SECONDS:
                rule = Rule(tool="bash", pattern="*", action="ask")
        user_parts.append(rule.action == "allow" and rule.layer > 0)
        cwd_parts.append(
            rule.action == "allow"
            and rule.layer == 0
            and rule.pattern not in _SANDBOXED
            and bool(argv)
            and os.path.basename(argv[0]) != "git"
            and (not _content_walker(argv) or (_shell_walk_ok(cwd) and _outside_content_ok(cwd, walk=True)))
        )
        if worst is None or _RANK[rule.action] > _RANK[worst.action]:
            worst = rule
    # deny/ask rules also see through wrappers, absolute paths and nested commands (`/bin/rm x`, `bash -c 'rm x'`);
    # an allow is only ever granted from the command as written, and a bare "*" catch-all would make every form ask
    strict = [r for r in ruleset if r.pattern != "*"]
    for form in _rule_forms(parsed):
        rule = evaluate("bash", form, strict, default="allow")
        if rule.action != "allow" and (worst is None or _RANK[rule.action] > _RANK[worst.action]):
            worst = rule
    worst = worst or Rule(tool="bash", pattern="*", action="ask")
    # a nested command reads it the same: `bash -c 'cat /etc/shadow'` under `bash *`
    # a normalised sub (`sudo cat '$X'` is `cat $X`) keeps the quoting of the sub it came from; a nested one its own
    nested = {f for n in parsed.nested for f in (n, " ".join(_argv(n)))}
    spelled = {" ".join(_argv(s)): s for s in parsed.subs}
    forms = _rule_forms(parsed)
    # and through watch, strace, busybox ...: `watch cat /etc/shadow` under `watch *`
    wrapped = [w for form in (*parsed.subs, *forms) for w in _wrapped_commands(form)]
    outside_secret = outside_secret or any(
        _runs_builtin_read(form, ruleset)
        and any(
            _reads_secret_outside(form, roots, d, command, "" if form in nested else spelled.get(form, ""), budget)
            for d in dirs
        )
        for form in dict.fromkeys((*forms, *wrapped))
    )
    # and whatever the program: `firejail cat X`, `uv run cat X` under their rules (see _names_secret_outside)
    outside_secret = outside_secret or any(
        _names_secret_outside(form, roots, d, command, budget=budget)
        for form in dict.fromkeys((*parsed.subs, *parsed.nested, *wrapped))
        for d in dirs  # as written: a joined argv loses quotes
    )
    if unsafe and worst.action != "deny":
        return Decision(
            action="ask",
            patterns=prefixes,
            needs_human=True,
            message=f"Command could not be parsed safely; confirm it yourself: {command[:120]}",
        )
    if secret in ("human", "confirm", "unchecked", "unchecked_w") and worst.action != "deny":
        why = {
            "human": "A variable may point at a credential file",
            "confirm": "Deletes, sources, stages or hands a container a credential file",
            "unchecked": _UNCHECKED_MSG,
            "unchecked_w": _UNCHECKED_MSG,
        }[secret]
        return Decision(
            action="ask", patterns=prefixes, needs_human=True, message=f"{why}; confirm it yourself: {command[:120]}"
        )
    if worst.action != "deny" and (why := hardline.human_check(parsed)):
        # force pushes, `git reset --hard`, an `rm -r` of a path only a variable names, a printed credential, an
        # environment dump: legitimate work, so not a hardline, but no rule or auto mode answers for the person (yolo
        # returned above and asks nobody)
        return Decision(
            action="ask", patterns=prefixes, needs_human=True, message=f"{why}; confirm it yourself: {command[:120]}"
        )
    if worst.action != "deny" and any(_unit_env_dump(form) for form in [*subs, *_rule_forms(parsed)]):
        return Decision(
            action="ask",
            patterns=prefixes,
            needs_human=True,
            message=f"Prints the environment of a unit or the service manager; confirm it yourself: {command[:120]}",
        )
    if home_dot and worst.action != "deny":
        return Decision(
            action="ask",
            patterns=prefixes,
            needs_human=True,
            message=f"Reads a dot folder of the home directory, where credentials live; confirm it yourself: "
            f"{command[:120]}",
        )
    if outside_secret and worst.action != "deny":
        return Decision(
            action="ask",
            patterns=prefixes,
            needs_human=True,
            message=f"Reads a secret path outside the project; confirm it yourself: {command[:120]}",
        )
    if secret == "ask" and worst.action == "allow":
        return Decision(action="ask", patterns=prefixes, message=f"Overwrites a credential file: {command[:120]}")
    # a cwd outside the roots asks, unless every part is a builtin read-only command that may read there (not git, and
    # a content walker only in a tree _shell_walk_ok takes: `grep -r x` reads the cwd)
    outside_cwd_ok = (
        bool(cwd_parts) and all(cwd_parts) and _shell_read_ok(_abs(".", cwd)) and _outside_root_ok(_abs(".", cwd))
    )
    if worst.action == "allow" and not _inside(cwd, roots) and not outside_cwd_ok:
        return Decision(
            action="ask",
            patterns=prefixes,
            message=f"Working directory outside project roots: {cwd} (/add-dir {cwd} adds it to this session)",
        )
    return Decision(
        action=worst.action,
        patterns=prefixes,
        rule=worst,
        sandbox_only=sandbox_only and worst.action == "allow",
        # the winning rule is the first allow when several parts tie: it vouches for its part, not for the others
        user_allowed=worst.action == "allow" and bool(user_parts) and all(user_parts),
    )


def _decide_path(
    mode: PermissionMode,
    tool: str,
    path: str,
    roots: list[str],
    ruleset: list[Rule],
    outside_reads: PermissionMode | None = None,
) -> Decision:
    """``outside_reads``: the mode whose policy decides a read outside the roots that no user/project/session rule
    decides (default ``mode``; auto for the planning turn of an auto session, see decide)."""
    is_edit = tool in EDIT_TOOLS
    outside_reads = outside_reads or mode
    if is_edit and mode == PermissionMode.PLAN:
        return Decision(action="deny", patterns=[path], message=PLAN_MSG)
    if not is_edit and sensitive_path(path):
        # read/grep/glob run in the daemon process, outside the sandbox: they would hand the keys to the model
        return Decision(
            action="deny", patterns=[path], hardline="sensitive-path", message=f"Hardline deny (sensitive-path): {path}"
        )
    inside = _inside(path, roots)
    if not inside:
        fallback: Action = "ask"
    elif is_edit:
        fallback = "allow" if mode in (PermissionMode.ACCEPT_EDITS, PermissionMode.AUTO, PermissionMode.YOLO) else "ask"
    else:
        fallback = "allow"
    rule = evaluate("edit" if is_edit else "read", path, ruleset, default=fallback)
    dec = Decision(action=rule.action, patterns=[path], rule=rule)
    if not inside:
        uv_credentials = _inside(path, [os.path.join(os.path.expanduser("~"), _UV_CREDENTIALS)])
        if rule.layer == 0:
            dec.message = f"Outside project roots: {path} (/add-dir {path} adds it to this session)"
        if is_edit and mode == PermissionMode.AUTO and rule.action == "ask":
            # auto mode writes only inside the project roots; an explicit user allow rule still applies
            dec.action, dec.message = "deny", f"Auto mode writes only inside the project roots: {path}"
        elif not is_edit and rule.action == "ask" and rule.layer == 0 and uv_credentials:
            # uv's credential store: a person approves the read in every mode, auto included (see _UV_CREDENTIALS)
            dec.needs_human = True
        elif not is_edit and rule.action == "ask" and rule.layer == 0 and _toolchain_read(path):
            # a read of the toolchain dirs (/usr, site-packages, node_modules ...) is never worth a prompt: every
            # mode allows it (auto logs it as an auto allow, see _finish, and alone takes /etc too). A
            # user/project/session rule still wins; credential paths were refused above.
            if outside_reads != PermissionMode.AUTO and not _inside(path, ["/etc"]):
                dec.action = "allow"
            elif outside_reads != PermissionMode.AUTO:
                dec.needs_human = True  # /etc outside auto: a person approves it, as before
            elif mode != PermissionMode.AUTO:
                dec.action, dec.auto_allowed = "allow", True  # what _finish does for auto itself
        elif not is_edit and rule.action == "ask" and outside_reads == PermissionMode.AUTO and rule.layer == 0:
            # auto mode does not stop for a wandering read: anything outside the toolchain is refused with a hint
            dec.action = "deny"
            dec.message = f"{path} is outside the project: stay inside the project, or ask the user to /add-dir it"
        elif (
            not is_edit
            and rule.action == "ask"
            and outside_reads == PermissionMode.ACCEPT_EDITS
            and rule.layer == 0
            and not _home_secret_spelled(_spellings(path))
            and _outside_read_ok(path)
        ):
            # accept-edits: the user chose not to be asked about file changes, so a read-only look outside the roots
            # is not worth a prompt either. Credential paths were refused above; the stores and dot folders of $HOME
            # keep the person below, as the bash sandbox hides them (_home_store_read and _home_dot_read guard them
            # only when a root covers them), and so do dot folders, credential-like names and the system and other
            # users' trees anywhere (_outside_read_ok). A grep or glob of such a directory withholds the same files
            # below it (search_withheld with the roots). A user/project/session rule still wins.
            dec.action = "allow"
        elif not is_edit and rule.action == "ask":
            # an in-process read outside the roots is never auto-allowed: a person approves it (or adds a read rule)
            dec.needs_human = True
    if not is_edit and rule.layer == 0 and dec.action != "deny":
        # a root that covers a credential store of $HOME, or $HOME itself, makes these in-roots reads: they run in the
        # daemon, where the sandbox that hides them from bash does not apply. A person answers, in every mode (yolo
        # and auto included); a user/project/session rule still decides.
        why = None
        if _home_store_read(path, roots):
            why = "Reads a credential store of the home directory"
        elif _home_dot_read(path, roots) and not _toolchain_read(path):
            why = "Reads a dot folder of the home directory, where credentials live"
        if why:
            dec.action, dec.needs_human, dec.always_ask = "ask", True, True
            dec.message = f"{why}; confirm it yourself: {path}"
    if is_edit and dec.action != "deny" and secret_store(path):
        # write/edit run in the daemon, outside the sandbox: ~/.ssh/authorized_keys or a file in a Windows profile's
        # AppData (its Startup folder) is changed only when a person says so; yolo still allows it (issue #134)
        dec.action, dec.needs_human = "ask", True
        dec.message = f"Writes into a key or credential store; confirm it yourself: {path}"
    return dec


#: Read-only system and toolchain locations an auto-mode read outside the roots may look at without a person:
#: ``/usr`` and ``/etc`` (the sandbox shows bash those anyway), the system package trees ``/opt`` and ``/nix/store``
#: (the sandbox does not bind them: only these in-process reads see them), and the language package caches under
#: ``$HOME``. Credential paths are refused before this is consulted (sensitive_path). uv counts only with its
#: interpreters and tools: ``~/.local/share/uv/credentials`` (``uv auth dir``) holds index tokens.
_TOOLCHAIN_SYSTEM = ("/usr", "/opt", "/etc", "/nix/store")
_TOOLCHAIN_HOME = (
    ".cargo/registry",
    ".cargo/git",
    ".rustup",
    "go/pkg/mod",
    ".npm",
    ".local/share/uv/python",
    ".local/share/uv/tools",
    ".m2/repository",
)
#: uv's credential store (``uv auth dir``): an auto-mode read there asks a person, as every out-of-roots read does
#: in the other modes, instead of being refused like any other path outside the toolchain dirs.
_UV_CREDENTIALS = ".local/share/uv/credentials"
#: Path segments of installed packages of a known toolchain (Python, Node).
_TOOLCHAIN_SEGMENTS = ("site-packages", "dist-packages", "node_modules")


def _toolchain_read(path: str) -> bool:
    """``path`` (absolute) lies in a read-only system or toolchain location (see _TOOLCHAIN_SYSTEM), after resolving
    symlinks: a link from there into ``$HOME`` does not count."""
    home = os.path.expanduser("~")
    if _inside(path, [*_TOOLCHAIN_SYSTEM, *(os.path.join(home, rel) for rel in _TOOLCHAIN_HOME)]):
        return True
    return any(seg in _TOOLCHAIN_SEGMENTS for seg in _real(path).split(os.sep))


@functools.lru_cache(maxsize=32)
def _home_stores_cached(home: str, home_real: str, hidden: tuple[str, ...]) -> tuple[str, ...]:
    """The materialized credential-store list for one $HOME (see _home_stores); cached, 32 most recent homes."""
    stores = [
        os.path.join(h, rel)
        for h in dict.fromkeys((os.path.normpath(home), home_real))
        for rel in (*hidden, _UV_CREDENTIALS)
    ]
    return tuple(dict.fromkeys([*stores, *map(_real, stores)]))


def _home_stores() -> list[str]:
    """The credential stores of ``$HOME`` that the read-only home sandbox hides from bash (sandbox.HOME_RO_HIDDEN:
    ``~/.netrc``, ``~/.npmrc``, ``~/.config/gh``, ``~/.docker`` ...) plus uv's (_UV_CREDENTIALS): each below ``$HOME``
    as written and below its realpath, and each one's own realpath (a dotfile manager's symlink). Cached on
    ($HOME, its realpath, the hidden list): $HOME only changes at process start or in tests, so a hot-path read
    decide pays one realpath instead of ~65."""
    from k3code.reliability.sandbox import HOME_RO_HIDDEN  # that module imports this one

    home = os.path.expanduser("~")
    return list(_home_stores_cached(home, _real(home), tuple(HOME_RO_HIDDEN)))


def _flat(path: str) -> str:
    """``path`` (absolute) normalised, with a leading ``//`` made ``/``: normpath keeps two slashes (POSIX leaves them
    implementation-defined) and the kernel does not: ``//home/u/.npmrc`` is ``/home/u/.npmrc`` and must compare so."""
    return "/" + os.path.normpath(path).lstrip("/")


def _spellings(path: str) -> list[str]:
    """``path`` (absolute) as written, normalised, and its realpath."""
    return list(dict.fromkeys((_flat(path), _real(path))))


def _stores_holding(spellings: list[str], stores: list[str]) -> list[str]:
    """The entries of ``stores`` that a path lies in, by any of its ``spellings``. Compared case-insensitively, as
    secret_store does: on drvfs and macOS ``~/.NPMRC`` is ``~/.npmrc``."""
    folded = [p.casefold() for p in spellings]
    out: list[str] = []
    for store in stores:
        low = store.casefold().rstrip("/")
        if any(p == low or p.startswith(low + "/") for p in folded):
            out.append(store)
    return out


def _home_store_read(path: str, roots: list[str]) -> bool:
    """``path`` lies in a credential store of ``$HOME`` (see _home_stores) that a root covers whole: a root at
    ``$HOME`` or above it, or one such as ``~/.config`` or ``~/.local``. A root inside the store makes its own files
    ordinary (a session started in ``~/.claude/skills/x`` reads that skill)."""
    for store in _stores_holding(_spellings(path), _home_stores()):
        if _inside(store, roots) and not any(_inside(path, [r]) and _inside(r, [store]) for r in roots):
            return True
    return False


@functools.lru_cache(maxsize=32)
def _home_prefixes_cached(home: str, home_real: str) -> tuple[str, ...]:
    """``$HOME/`` spellings for one home (see _home_prefixes); cached like _home_stores_cached."""
    return tuple(h.rstrip("/") + "/" for h in dict.fromkeys((home, home_real)))


def _home_prefixes() -> list[str]:
    """``$HOME/`` as written and by its realpath."""
    home = os.path.normpath(os.path.expanduser("~"))
    return list(_home_prefixes_cached(home, _real(home)))


def _below_home_dot(path: str, homes: list[str]) -> bool:
    """``path`` (absolute, normalised) has a component below one of ``homes`` (see _home_prefixes) that starts with a
    dot: ``~/.netrc``, ``~/.config/gh/hosts.yml``, ``~/src/x/.github/ci.yml``."""
    return any(path.startswith(h) and any(c.startswith(".") for c in path[len(h) :].split("/")) for h in homes)


def _home_dot_read(path: str, roots: list[str]) -> bool:
    """What _home_dot_path finds on a bash command line, for the in-process readers: ``path`` lies below a dot folder
    of ``$HOME`` (or is a dotfile there), a root at or above ``$HOME`` covers it and no project root below ``$HOME``
    does (``.github`` there is ordinary). Credential stores sit in dot folders no list names in full
    (``~/.config/git/credentials``, ``~/.cache/huggingface/token``). Checked on the path as written and its realpath."""
    return _home_dot_spelled(_spellings(path), roots)


def _home_secret_spelled(spellings: list[str]) -> bool:
    """A path, given as its spellings, lies in a credential store of ``$HOME`` (see _home_stores) or below a dot folder
    of ``$HOME``, wherever the roots are."""
    return bool(_stores_holding(spellings, _home_stores())) or any(
        _below_home_dot(p, _home_prefixes()) for p in spellings
    )


#: Dot names a look outside the roots in accept-edits sees without a person: repository and editor settings, which hold
#: no credentials (lower case; ``.prettierrc*``, ``.eslintrc*`` and the dotenv templates are matched by prefix and
#: suffix, see _benign_dot). ``.git`` is not one: ``.git/config`` can hold a token in a remote URL.
_BENIGN_DOT_NAMES = frozenset(
    {
        ".github",
        ".gitignore",
        ".gitattributes",
        ".editorconfig",
        ".vscode",
        ".nvmrc",
        ".python-version",
        ".tool-versions",
        ".dockerignore",
    }
)
_BENIGN_DOT_PREFIXES = (".prettierrc", ".eslintrc")
#: File names that look like a key or a credential wherever they lie: certificates, keystores and keys, ssh keys, any
#: name containing ``credentials`` (cloud CLIs, ``gcloud-credentials.json``), Kerberos ticket caches
#: (``/tmp/krb5cc_1000``), kubeconfigs, Terraform state, a file that is just ``token``/``tokens`` or a service-account
#: key, and ``secret(s).<data extension>``. Deliberately not ``*token*`` or ``*secret*``: ``tokenizer.py`` and
#: ``secrets_manager.py`` are ordinary source. Matched case-insensitively on one component.
_CREDENTIAL_NAME = re.compile(
    r".*\.(?:pem|key|p12|pfx|jks|keystore|ppk|kdbx)"
    r"|id_(?:rsa|dsa|ecdsa|ed25519).*"
    r"|.*credentials.*|krb5cc.*|kubeconfig.*|.*\.tfstate.*"
    r"|tokens?(?:\.[a-z]+)?|.*secrets?\.(?:ya?ml|json|toml|ini|env|txt)|service[-_]account.*\.json",
    re.IGNORECASE,
)
#: Trees a look outside the roots does not see without a person: process and device state (``/proc/self/cmdline``,
#: ``/proc/1/cwd``), runtime secrets (``/run/secrets``, ``/var/run/secrets/kubernetes.io``, ``/run/user/<uid>``),
#: root's home, the boot files and ``/etc`` (a read of it asks a person outside auto mode, see _toolchain_read).
_GUARDED_TREES = ("/proc", "/sys", "/dev", "/run", "/var/run", "/root", "/boot", "/etc")
#: Folders that hold the users' homes: any home there but the current user's own is guarded like _GUARDED_TREES.
_HOMES_DIRS = ("/home", "/var/home", "/Users")


def _benign_dot(name: str) -> bool:
    low = name.casefold()
    return (
        low in _BENIGN_DOT_NAMES
        or low.startswith(_BENIGN_DOT_PREFIXES)
        or (low.startswith(".env.") and low.endswith(_DOTENV_TEMPLATES))
    )


def _risky_component(name: str) -> bool:
    """A path component that keeps a look outside the roots in front of a person: a dot name not on the benign list
    (``.npmrc``, ``.git``, ``.aws``, ``..``) or a name that looks like a credential (see _CREDENTIAL_NAME)."""
    return (name.startswith(".") and not _benign_dot(name)) or bool(_CREDENTIAL_NAME.fullmatch(name))


def _guarded_tree(path: str, own: list[str] | None = None) -> str | None:
    """The guarded tree ``path`` (absolute, normalised) lies in: one of _GUARDED_TREES, or another user's home
    (``/home/ada``; the current user's own home, by its realpath too, is not one). None elsewhere. ``own`` is
    _home_prefixes(), for a caller that checks many paths."""
    for tree in _GUARDED_TREES:
        if _under(path, tree):
            return tree
    for homes in _HOMES_DIRS:
        if path.startswith(homes + "/"):
            home = homes + "/" + path[len(homes) + 1 :].split("/", 1)[0]
            if own is None:
                own = _home_prefixes()  # $HOME/ as written and by realpath
            if home + "/" not in own and _real(home) + "/" not in own:
                return home
    return None


def _outside_read_ok(path: str) -> bool:
    """A read, grep or glob of ``path`` outside the roots that accept-edits allows without a person: no component is
    risky (a non-benign dot name or a credential-like name, see _risky_component) and the path is in no guarded tree
    (``/proc``, ``/run``, ``/root``, another user's home, see _guarded_tree). Checked on the path as written and on its
    realpath. A walk of an allowed directory still withholds what lies in such places (see search_withheld)."""
    return not any(_guarded_tree(p) or any(_risky_component(c) for c in p.split("/") if c) for p in _spellings(path))


#: Files below /etc that hold password hashes, sudo rules, private keys or network secrets (matched as prefixes:
#: ``/etc/shadow-``, ``/etc/sudoers.d`` too). The keys in /etc/ssh are matched by name (see _shell_read_ok).
_ETC_SECRETS = (
    "/etc/shadow",
    "/etc/gshadow",
    "/etc/sudoers",
    "/etc/ssl/private",
    "/etc/letsencrypt",
    "/etc/wireguard",
    "/etc/NetworkManager",
    "/etc/security/opasswd",
    "/etc/rancher",
    "/etc/openvpn",
    "/etc/libvirt",
    "/etc/ppp",
    "/etc/ipsec",
    "/etc/krb5",
    "/etc/systemd",
    "/etc/sysconfig",
    "/etc/default",
    "/etc/cups",
)
#: Names a builtin read outside the roots never takes without a person, on any component below any root, ``$HOME`` too
#: (a secret folder or file nobody listed: ``~/app/secrets/x``, ``~/vpn/client.ovpn``, ``/mnt/x/etc/shadow``). Wider
#: than _CREDENTIAL_NAME, which other checks share: ``tokenize.py`` or ``secrets.py`` below /usr asks too. Not
#: ``/etc/passwd`` itself (``passwd.bak`` is a name here). Matched case-insensitively on one component.
_SECRET_NAME = re.compile(
    r"(?:secret|password|credential|token|private|htpasswd|id_).*|passwd.+|\.htpasswd|\.env.*"
    r"|.*\.(?:key|pem|p12|pfx|p8|gpg|age|asc|kdbx|keytab|ovpn|tfvars|tfstate|env|secrets)"
    r"|.*(?:_rsa|_ed25519|-secrets)|.*shadow.*|(?:wp-)?config\.php|kubeconfig|\.netrc|\.npmrc|\.pypirc",
    re.IGNORECASE,
)
#: The /proc files that hold no secret, matched on the path as written (the realpath of /proc/mounts is
#: /proc/<pid>/mounts); not cmdline (a password on a command line) or any per-process file.
_PROC_READABLE = frozenset(
    "/proc/" + n
    for n in (
        "cpuinfo", "meminfo", "version", "loadavg", "uptime", "mounts", "partitions", "filesystems", "swaps", "stat",
        "vmstat", "diskstats", "interrupts", "devices", "modules",
    )
)  # fmt: skip
#: The trees outside the roots a builtin read-only command may read without a person (see _outside_root_ok).
_OUTSIDE_READ_ROOTS = ("/usr", "/opt", "/etc", "/sys", "/var/log", "/tmp")
#: Builtin readers that print names and sizes only, never what a file holds: outside the roots they read where
#: _outside_root_ok allows. Every other builtin reader prints contents and must also pass _outside_content_ok.
_METADATA_READERS = frozenset(
    {"ls", "du", "stat", "find", "tree", "df", "realpath", "readlink", "basename", "dirname", "pwd", "which", "type"}
)
#: The files below /etc a content reader may read outside the roots: system identity and public tables.
_ETC_READABLE = frozenset(
    "/etc/" + n
    for n in (
        "os-release", "lsb-release", "redhat-release", "fedora-release", "issue", "issue.net", "hostname", "hosts",
        "host.conf", "resolv.conf", "nsswitch.conf", "passwd", "group", "shells", "locale.conf", "vconsole.conf",
        "localtime", "timezone", "services", "protocols", "ethertypes", "networks", "machine-info", "sysctl.conf",
        "ld.so.conf", "motd",
    )
)  # fmt: skip
#: The trees below /etc a content reader may read: kernel, device and loader settings. Not the package repositories
#: (/etc/yum.repos.d, /etc/dnf): a repo file may hold ``password=`` or ``proxy_password=``.
_ETC_READABLE_TREES = tuple(
    "/etc/" + n for n in ("sysctl.d", "modprobe.d", "modules-load.d", "udev/rules.d", "ld.so.conf.d")
)
#: Where /etc/resolv.conf links to under systemd-resolved (its realpath must pass too).
_RESOLV_TARGETS = frozenset({"/run/systemd/resolve/stub-resolv.conf", "/run/systemd/resolve/resolv.conf"})
#: The logs below /var/log a content reader may read: package manager, boot and X logs. Not secure, auth.log,
#: audit/, journal/, messages, syslog, kern.log or the login records.
_VAR_LOG_READABLE = re.compile(r"/var/log/(?:dnf(?:\.librepo|\.rpm)?|hawkey|boot|Xorg\.\d+)\.log(?:\.old)?")
#: The private-key folders below /etc/pki (Fedora/RHEL: ``/etc/pki/tls/private``, ``/etc/pki/libvirt/private``).
_PKI_PRIVATE = re.compile(r"/etc/pki/(?:[^/]+/)*private(?:/|$)")
#: Trees a content walk of which reaches a secret below /etc (see _shell_walk_ok): /etc/pki holds _PKI_PRIVATE.
_WALK_SECRETS = (*_ETC_SECRETS, "/etc/ssh", "/etc/pki")


def _shell_read_ok(path: str, strict: bool = True) -> bool:
    """A builtin read-only bash command (``cat``, ``ls``, ``du`` ...) may read ``path`` (absolute) outside the roots
    without a person. Unlike _outside_read_ok, ``/etc`` is readable (the sandbox shows bash it anyway) except
    _ETC_SECRETS and the keys in /etc/ssh; the other guarded trees (``/proc``, ``/dev`` but ``/dev/null``, ``/root``,
    other users' homes, see _guarded_tree) are not. Nor is any dot name below ``$HOME`` (``~/.bashrc``,
    ``~/.config/...``: conservative, credential stores live there and no list names them all), any other risky
    component (_risky_component: ``.git``, ``*.pem``, ``id_*``, ``*credentials*``), a dotenv file (``.env*``), a
    credential store of ``$HOME`` (_home_stores) or a sensitive path. Dot names are fine in a toolchain location
    (_toolchain_read: ``~/.cargo/registry``, ``node_modules/.bin``), as for the read tool; credential names, the stores
    and the secret folders of ``$HOME`` (_secret_dirs) never are. Checked on the path as written and on its
    realpath. Not ``strict`` (any program naming the path, see _names_secret_outside): a device in ``/dev`` and the
    other dot names below ``$HOME`` (``~/.bashrc``, ``~/.venv/bin/python``) are fine."""
    if _flat(path) in _PROC_READABLE:
        return True
    homes = _home_prefixes()
    stores = _home_stores()
    spellings = _spellings(path)
    dots_ok = _toolchain_read(path)
    secret_dirs = [*_secret_dirs(), *map(_real, _secret_dirs())]
    if any(_under(p, d) for p in spellings for d in secret_dirs):
        return False
    for p in spellings:
        if p == "/dev/null":
            continue
        tree = _guarded_tree(p)
        if tree and tree != "/etc" and (strict or tree != "/dev"):
            return False
        if p.startswith(_ETC_SECRETS) or (_under(p, "/etc/ssh") and "key" in p[len("/etc/ssh") :].casefold()):
            return False
        if _PKI_PRIVATE.match(p):
            return False
        names = [c for c in p.split("/") if c]
        if any(_CREDENTIAL_NAME.fullmatch(c) or c.casefold().startswith(".env") for c in names):
            return False
        home = next((h for h in homes if p.startswith(h)), "")  # a home folder named like a secret is no secret
        if any(_SECRET_NAME.fullmatch(c) for c in p[len(home) :].split("/") if c):
            return False
        if _under(p, "/var/lib") and any(c.casefold().endswith(".state") for c in names):
            return False
        risky = names if strict else [c for c in names if not c.startswith(".")]
        if not dots_ok and (any(map(_risky_component, risky)) or (strict and _below_home_dot(p, homes))):
            return False
        if _stores_holding([p], stores) or sensitive_path(p):
            return False
    return True


def _outside_root_ok(path: str) -> bool:
    """``path`` (absolute) outside the roots lies where a builtin read-only command may read without a person: a tree of
    _OUTSIDE_READ_ROOTS, ``/dev/null``, a file of _PROC_READABLE, ``$HOME`` itself or below a folder of it whose name
    has no dot in front, or a toolchain location (_toolchain_read). Elsewhere (``/srv``, ``/mnt``, ``/media``,
    ``/var/lib``, ``/``, another user's home) a person is asked, as before outside reads were allowed: data folders hold
    what no name reveals. Every spelling must pass (a symlink ``/tmp/x -> /srv/y`` asks)."""
    if _flat(path) in _PROC_READABLE or _toolchain_read(path):
        return True
    homes = [h.rstrip("/") for h in _home_prefixes()]

    def ok(p: str) -> bool:
        if p == "/dev/null" or any(_under(p, r) for r in _OUTSIDE_READ_ROOTS):
            return True
        return any(p == h or (p.startswith(h + "/") and not p[len(h) + 1 :].startswith(".")) for h in homes)

    return all(ok(p) for p in _spellings(path))


def _outside_content_ok(path: str, walk: bool = False) -> bool:
    """``path`` (absolute) outside the roots lies where a builtin reader that prints file contents (``cat``, ``grep``,
    ``sort``, ``wc`` ...: all but _METADATA_READERS) may read without a person: ``/usr`` but ``/usr/local/etc``,
    ``/sys``, ``/dev/null``, a file of _PROC_READABLE, _ETC_READABLE, _RESOLV_TARGETS or _VAR_LOG_READABLE, a tree of
    _ETC_READABLE_TREES, or a toolchain cache outside the system trees (_toolchain_read: ``~/.cargo/registry``). An
    allowlist, not a denylist: ``$HOME``, ``/opt``, ``/tmp`` and the rest of ``/etc`` and ``/var/log`` hold what no
    name reveals (``~/wallet.dat``, ``/etc/fstab``, ``/var/log/secure``), so a person is asked. A walk (``walk``) of a
    tree that holds ``/usr/local/etc`` asks too. Every spelling must pass."""
    if _flat(path) in _PROC_READABLE:
        return True
    spellings = _spellings(path)

    def ok(p: str) -> bool:
        if p == "/dev/null" or p in _ETC_READABLE or p in _RESOLV_TARGETS or _VAR_LOG_READABLE.fullmatch(p):
            return True
        if _under(p, "/usr/local/etc") or (walk and _under("/usr/local/etc", p)):
            return False
        return any(_under(p, r) for r in ("/usr", "/sys", *_ETC_READABLE_TREES))

    if all(ok(p) for p in spellings):
        return True
    return _toolchain_read(path) and not any(_under(p, r) for p in spellings for r in ("/usr", "/opt", "/etc", "/tmp"))


def _shell_walk_ok(path: str) -> bool:
    """A builtin walker that prints file contents (``grep -r``, ``rg``, ``diff -r``, see _content_walker) may read the
    tree at ``path`` (absolute) outside the roots without a person: only a read-only system or toolchain tree
    (_toolchain_read: ``/usr``, ``/etc``, ``/opt``, package caches) that holds no /etc secret, so not ``/``, ``$HOME``,
    ``/etc`` itself or ``/etc/ssh``. Conservative: what a home or data folder holds is not known from its name."""
    if not _shell_read_ok(path) or not _toolchain_read(path):
        return False
    return not _walk_holds_secret(path)


def _walk_holds_secret(path: str) -> bool:
    """A content walk of ``path`` (absolute) reaches a secret below /etc: ``grep -r x /etc``, ``grep -r x /etc/pki``."""
    return any(_under(s, p) for p in _spellings(path) for s in _WALK_SECRETS)


def _home_dot_spelled(spellings: list[str], roots: list[str]) -> bool:
    """_home_dot_read for a path given as its spellings."""
    home = os.path.normpath(os.path.expanduser("~"))
    if not _inside(home, roots):
        return False
    projects = [r for r in roots if not _inside(home, [r])]
    homes = _home_prefixes()
    return any(_below_home_dot(p, homes) and not (projects and _inside(p, projects)) for p in spellings)


def _link_hops(path: str) -> list[str]:
    """``path`` (absolute) as written and, for each symlink met on the way to its realpath, what the path becomes
    after following it: ``~/.config/gh/hosts.yml -> ~/dotfiles/gh/hosts.yml`` is both. A reader that opens the final
    target would otherwise never see that the path it was given names a credential store."""
    hops: list[str] = []
    cur = path
    try:
        for _ in range(_MAX_LINK_HOPS):
            hops.append(_flat(cur))
            done: list[str] = []
            rest = cur.split("/")
            for i, comp in enumerate(rest):
                if comp in ("", "."):
                    continue
                if comp == "..":
                    if done:
                        done.pop()
                    continue
                probe = "/" + "/".join([*done, comp])
                if os.path.islink(probe):
                    cur = os.path.join(os.path.join("/" + "/".join(done), os.readlink(probe)), *rest[i + 1 :])
                    break
                done.append(comp)
            else:
                break
    except (OSError, ValueError):
        pass
    return list(dict.fromkeys([*hops, _real(path)]))


_MAX_LINK_HOPS = 40  # as the kernel's symlink limit


def _under(path: str, base: str, fold: bool = False) -> bool:
    """``path`` is ``base`` or lies below it, by name (not resolved again). ``fold`` compares case-insensitively, as
    secret_store does: only the test that a path lies in a credential store wants that (on drvfs and macOS
    ``~/.NPMRC`` is ``~/.npmrc``). A root that covers a path, or lies in a store, does so by its exact spelling."""
    low, root = (path.casefold(), base.casefold().rstrip("/")) if fold else (path, base.rstrip("/"))
    return low == root or low.startswith(root + "/")


def _mirrored(path: str, homes: list[str], projects: list[str]) -> bool:
    """``path`` lies in a copy of a project root that keeps the root's place below ``$HOME``, in a folder of its own
    without a dot: a GNU stow package (``~/dotfiles/k3code/.k3code/memory/USER.md`` for the root ``~/.k3code/memory``).
    Only a root whose own place has a dot component needs this: the copy is the same files, so its dot folders are as
    ordinary as the root's; any other dot folder of the package (``.config/gh``) is not."""
    for home in homes:
        if not path.startswith(home):
            continue
        parts = path[len(home) :].split("/")
        for root in projects:
            rel = next((root[len(h) :].split("/") for h in homes if root.startswith(h)), [])
            if not any(c.startswith(".") for c in rel):
                continue
            for i in range(1, len(parts) - len(rel) + 1):
                if any(c.startswith(".") for c in parts[:i]):
                    break
                if parts[i : i + len(rel)] == rel:
                    return True
    return False


def memory_import_withheld(path: str, roots: Sequence[str], extra_stores: Sequence[str] = ()) -> bool:
    """``path`` (absolute, as written: not resolved) must not be pulled into the prompt by the memory loader, which
    has no ``decide()`` of its own: a key or dotenv file (sensitive_path); a file in a credential store of ``$HOME``
    (see _home_stores) or in one of ``extra_stores``; or, with a root at or above ``$HOME``, anything below a dot
    folder of ``$HOME``. Every spelling is checked: the path as written, each hop of a symlink chain and the realpath
    (see _link_hops), so a store file that links out and a plain file that links in are both caught.

    The roots decide what is ordinary, as for the in-process readers (_home_store_read, _home_dot_read): a root inside
    a store, with the whole path inside that root, makes its own files ordinary (a session started in
    ``~/.claude/skills/x`` reads that skill's ``CLAUDE.md``), and a root below ``$HOME`` that does not contain it
    makes its dot folders ordinary (``.github`` of a repository). A root counts as written and by its realpath, and a
    spelling lies in it by name: a spelling is never resolved a second time, or a memory folder kept in a dotfiles
    repository (``~/.k3code/memory -> ~/dotfiles/k3code/memory``) would stop being its own. Callers have already
    checked the target lies in the roots, so a store outside every root needs no test here."""
    spellings = _link_hops(path)
    if any(sensitive_path(p) for p in spellings):
        return True
    forms = {r: _spellings(r) for r in map(str, roots)}  # each root as written and by realpath

    def covers(root: str, paths: list[str]) -> bool:
        return all(any(_under(p, f) for f in forms[root]) for p in paths)

    for store in [*_home_stores(), *extra_stores]:
        held = [p for p in spellings if _under(p, store, fold=True)]
        if held and not any(any(_under(f, store) for f in forms[r]) and covers(r, held) for r in forms):
            return True
    home = os.path.normpath(os.path.expanduser("~"))
    if not _inside(home, list(forms)):
        return False
    projects = [f for r in forms if not _inside(home, [r]) for f in forms[r]]
    homes = _home_prefixes()
    return any(
        _below_home_dot(p, homes) and not (any(_under(p, f) for f in projects) or _mirrored(p, homes, projects))
        for p in spellings
    )


def search_withheld(searched: str, roots: list[str] | None = None) -> Callable[..., bool]:
    """Which files a search below ``searched`` (grep or glob over a directory) returns nothing of: a credential file
    (sensitive_path); a file in a credential store of ``$HOME`` (see _home_stores) that ``searched`` is not itself
    inside (a search of the store was decided on that path); and, in a search of ``$HOME`` or a directory above it,
    every file below a dot folder of ``$HOME``, whose read asks a person there (see _decide_path). A walk of ``$HOME``
    thus leaves a project's ``.github`` out too: search the project.

    With ``roots`` (the session's project roots) and ``searched`` outside all of them, also every file or directory
    whose path below ``searched`` has a risky component (a dot name not on the benign list, a credential-like name, see
    _risky_component), and one in a guarded tree (``/proc``, ``/run``, ``/etc``, another user's home, see
    _guarded_tree) that ``searched`` is not itself in: what a read of that file outside the roots would ask a person
    for. accept-edits allows such a search without a person (see _outside_read_ok), and the walk must not hand over
    what the read guards (a fallback walk, an include glob or a ``.ignore`` reopens hidden files)."""
    inside = _spellings(searched)
    strict = roots is not None and not _inside(searched, roots)
    tops = [p.rstrip("/") + "/" for p in inside]
    # _stores_holding per file, precomputed: a walk of $HOME checks every file it finds
    stores = [s.casefold().rstrip("/") for s in _home_stores() if not _stores_holding(inside, [s])]
    exact, below = frozenset(stores), tuple(s + "/" for s in stores)
    homes = _home_prefixes() if _inside(os.path.expanduser("~"), [searched]) else []
    # resolved once per search, not once per file: each costs a realpath (an lstat per component) of $HOME's entries
    dirs, own = _folded_secret_dirs(), _home_prefixes()

    def withheld(path: str, real: str | None = None) -> bool:
        """``real``: the realpath of ``path`` when the caller knows it, so it is not resolved again. The grep
        fallback's walk passes the file's name below the resolved directories it entered: its worker opens no link
        on the way (see grep_worker.Beneath), so the file it reads is that one or none."""
        if sensitive_path(path, dirs, real=real):
            return True
        spellings = _spellings(path) if real is None else list(dict.fromkeys((_flat(path), real)))
        for p in spellings:
            low = p.casefold()
            if low in exact or low.startswith(below) or _below_home_dot(p, homes):
                return True
        return strict and _outside_withheld(_flat(path), spellings, inside, tops, own)

    return withheld


def outside_search_withheld(searched: str, roots: list[str]) -> Callable[[str], bool] | None:
    """For glob, which lists names: None when ``searched`` lies in one of ``roots`` (every name there is listed, as
    before); else search_withheld with the roots, so a glob outside the roots lists no name its grep would withhold."""
    return None if _inside(searched, roots) else search_withheld(searched, roots)


def _outside_withheld(flat: str, spellings: list[str], inside: list[str], tops: list[str], own: list[str]) -> bool:
    """search_withheld's check for a search outside the roots: ``flat`` (the file as the walk names it, normalised)
    is withheld unless it lies below a spelling of the searched directory (``inside``, ``tops`` with a trailing slash)
    with no risky component there, and no spelling of it is in a guarded tree the search did not start in. ``own``:
    _home_prefixes()."""
    rel = next((flat[len(t) :] for t in tops if flat.startswith(t)), None)
    if rel is None or any(_risky_component(c) for c in rel.split("/") if c):
        return True
    for p in spellings:
        tree = _guarded_tree(p, own)
        if tree and not any(_under(s, tree) for s in inside):
            return True
    return False


#: ``$HOME`` entries that hold keys or credentials (the sandbox masks the first two, see sandbox.HOME_SECRETS).
_HOME_SECRETS = (".config/k3code", ".ssh", ".gnupg", ".aws")
_PROC_ENVIRON = re.compile(r"^/proc/[^/]+/(?:task/[^/]+/)?environ$")
_DOTENV_TEMPLATES = (".example", ".sample", ".template", ".dist")


def _secret_dirs() -> list[str]:
    home = os.path.expanduser("~")
    dirs = [os.path.join(home, s) for s in _HOME_SECRETS]
    xdg = os.environ.get("XDG_CONFIG_HOME")
    if xdg:
        dirs.append(os.path.join(xdg, "k3code"))
    return dirs


#: Entries of a Windows profile (``<drive>/Users/<name>``) that hold keys or credentials: the ssh/cloud/gpg folders,
#: AppData (browser credential stores, the Startup folder) and the registry hive files ``NTUSER.DAT*``. Lower case.
_WINDOWS_PROFILE_SECRETS = (".ssh", ".aws", ".gnupg", "appdata")


def windows_drives(mounts: str | None = None) -> list[str]:
    """Mount points (lower case) of the Windows drives WSL mounts (drvfs; ``9p`` with ``aname=drvfs`` on WSL 2), read
    from ``/proc/mounts`` or ``mounts``. Empty elsewhere."""
    if mounts is None:
        return list(_mounted_windows_drives())
    out: list[str] = []
    for line in mounts.splitlines():
        fields = line.split()
        if len(fields) >= 4 and (fields[2] == "drvfs" or (fields[2] == "9p" and "aname=drvfs" in fields[3])):
            out.append(fields[1].replace("\\040", " ").rstrip("/").lower() or "/")
    return out


@functools.cache
def _mounted_windows_drives() -> tuple[str, ...]:
    try:
        with open("/proc/mounts", encoding="utf-8", errors="replace") as f:
            return tuple(windows_drives(f.read()))
    except OSError:
        return ()


def windows_profile_secret(path: str, drives: list[str] | None = None) -> bool:
    """``path`` (absolute) is a credential location in a Windows profile that WSL mounts: ``/mnt/c/Users/<name>/.ssh``,
    ``.aws``, ``.gnupg``, ``AppData`` or ``NTUSER.DAT*`` (case-insensitive, as drvfs is). A session started in
    ``C:\\Users\\<name>`` has all of them inside its project root (issue #134)."""
    folded = path.lower()
    for drive in windows_drives() if drives is None else drives:
        prefix = drive.rstrip("/") + "/users/"
        if folded.startswith(prefix):
            parts = folded[len(prefix) :].split("/")
            if len(parts) >= 2 and (parts[1] in _WINDOWS_PROFILE_SECRETS or parts[1].startswith("ntuser.dat")):
                return True
    return False


def sensitive_path(path: str, dirs: list[str] | None = None, *, real: str | None = None) -> bool:
    """``path`` (absolute) is a key/credential location: ``~/.ssh``, ``~/.gnupg``, ``~/.aws``, the k3code secrets dir
    (``~/.config/k3code``, ``$XDG_CONFIG_HOME/k3code``: the daemon's ``env`` file), a process environment
    (``/proc/*/environ``), a dotenv file, or the keys and credential stores of a Windows profile WSL mounts (see
    :func:`windows_profile_secret`). Checked on the path as written and on its realpath (symlinks), and
    case-insensitively: on drvfs (``/mnt/c``) and macOS ``.ENV`` and ``~/.SSH/id_rsa`` open the same files. ``dirs``
    is :func:`_folded_secret_dirs`, for a caller that checks many paths; ``real`` is the realpath of ``path`` when the
    caller already knows it (see search_withheld)."""
    if secret_store(path, dirs, real=real):
        return True
    real = _real(path) if real is None else real
    return any(_dotenv_name(os.path.basename(p)) for p in dict.fromkeys((os.path.normpath(path), real)))


def secret_store(path: str, dirs: list[str] | None = None, *, real: str | None = None) -> bool:
    """``path`` (absolute) is in a key or credential store (``sensitive_path`` without the dotenv files): the secret
    dirs of ``$HOME``, a process environment, a Windows profile's keys and AppData. Path as written and realpath,
    compared case-insensitively: on drvfs (``/mnt/c``) and macOS ``~/.SSH`` is ``~/.ssh`` (issue #133). ``real``: the
    realpath of ``path`` when the caller already knows it (see search_withheld)."""
    folded_dirs = dirs if dirs is not None else _folded_secret_dirs()
    for p in dict.fromkeys((os.path.normpath(path), _real(path) if real is None else real)):
        folded = p.lower()
        if _PROC_ENVIRON.match(p) or any(folded == d or folded.startswith(d.rstrip("/") + "/") for d in folded_dirs):
            return True
        if windows_profile_secret(p):
            return True
    return False


def _folded_secret_dirs() -> list[str]:
    """The secret dirs as written and as realpaths, lower case."""
    dirs = [os.path.normpath(d) for d in _secret_dirs()]
    return [d.lower() for d in dict.fromkeys(dirs + [_real(d) for d in dirs])]


def _glob_base(path: str, pattern: str) -> str:
    """The directory a glob of ``pattern`` under ``path`` starts from: its literal leading segments count, so a
    pattern such as ``../../.ssh/*`` is decided as ``~/.ssh``."""
    if os.path.isabs(pattern):
        return os.path.normpath(pattern)  # pathlib refuses it; decide the absolute prefix anyway
    literal: list[str] = []
    for seg in pattern.split("/"):
        if any(ch in seg for ch in "*?["):
            break
        literal.append(seg)
    return os.path.normpath(os.path.join(path, *literal)) if literal else path


def _drop_assignments(prefix: str) -> str:
    """``prefix`` without its leading ``NAME=value`` words (environment assignments, often secrets)."""
    words = prefix.split(" ")
    while words and "=" in words[0] and words[0].split("=", 1)[0].isidentifier():
        words.pop(0)
    return " ".join(words)


#: An exact command proposed as a rule must not carry wildcards, variables, substitutions or redirections.
_INEXACT = re.compile(r"[*?$`;&|<>\n]")


def _rule_pattern_base(sub: str) -> str:
    """What a bash decision records for ``sub``: its arity prefix, or the exact command for the commands whose
    arguments name what runs (hardline.WILDCARD_UNSAFE: ``uv run pytest``, ``docker run --rm alpine``).

    The prefix drops flags but keeps their values (``git -C sub commit`` -> ``git sub``, ``git --no-pager log`` ->
    ``git log``), so it is used only when the command starts with it as written; otherwise ``<prefix> *`` would never
    match the approved command (it asked again every time) or would name another one, and the exact command is
    recorded instead (#170)."""
    if hardline.wildcard_unsafe(sub):
        return sub
    prefix = hardline.command_prefix(sub)
    return prefix if prefix and _starts_with(sub, prefix) else sub


def _starts_with(sub: str, prefix: str) -> bool:
    """True when the words of ``sub`` (leading ``NAME=value`` assignments dropped) begin with exactly ``prefix``."""
    try:
        words = shlex.split(sub, posix=True)
    except ValueError:
        words = sub.split()
    while words and "=" in words[0] and words[0].split("=", 1)[0].isidentifier():
        words.pop(0)
    return any(" ".join(words[:n]) == prefix for n in range(1, len(words) + 1))


def exact_rule_pattern(command: str) -> str | None:
    """``command`` as an exact rule pattern (leading assignments dropped), or None when it cannot be one."""
    command = _drop_assignments(command.strip())
    return command if command and not _INEXACT.search(command) else None


def suggest_rules(tool: str, dec: Decision) -> list[Rule]:
    """Narrowest rules to persist for an ``always``/``session`` approval."""
    if tool == SUDO_TOOL:  # a root command is confirmed one at a time, never remembered
        return []
    if tool == "bash":
        # "<prefix> *" matches "git commit" and "git commit -m x" but not "git commit-tree"/"shutdown".
        # Never for launchers (shells, ssh, interpreters, xargs, find, sudo ...): "always allow `python3 *`" would
        # allow every command the user will ever be asked about.
        # For the commands whose arguments name what runs (uv, npx, make, docker run ...) only the exact command.
        # A leading VAR=value is dropped: "always" on `API_KEY=sk-... curl x` wrote the key into config.yaml.
        out: list[Rule] = []
        for p in dict.fromkeys(_drop_assignments(p) for p in dec.patterns):
            if not p or hardline.is_launcher(p):
                continue
            # a recorded pattern that is not its own arity prefix is an exact command (see _rule_pattern_base)
            exact = hardline.wildcard_unsafe(p) or hardline.command_prefix(p) != p
            pattern = exact_rule_pattern(p) if exact else f"{p} *"
            if pattern:
                out.append(Rule(tool="bash", pattern=pattern, action="allow"))
        return out
    name = "edit" if tool in EDIT_TOOLS else "read" if tool in READ_TOOLS else tool
    return [Rule(tool=name, pattern=p, action="allow") for p in dec.patterns]
