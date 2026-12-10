"""The builtin read-only allowlist runs the git queries that only read the repository (``git stash list``, ``git
reflog``, ``git cat-file -p``, ``git grep`` ...), ``git config --get`` for a few non-secret keys, and the local package
and container listings (``pip list``, ``docker ps``) unasked. Every verb or option that writes, runs a program, reads a
file outside the repository or reaches the network keeps asking, and the secret-content checks of ``git show`` apply to
the new content readers too."""

from __future__ import annotations

import os
import subprocess

import pytest

from k3code.permissions import PermissionMode, decide
from k3code.permissions.engine import home_read_only

MODES = [PermissionMode.DEFAULT, PermissionMode.ACCEPT_EDITS]


@pytest.fixture(scope="module")
def repo(tmp_path_factory):
    """A git repository with one commit of ``a.md``; git runs without the caller's ``GIT_*`` variables."""
    root = tmp_path_factory.mktemp("gitrepo")
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    (root / "a.md").write_text("foo\n")
    for argv in (
        ["git", "init", "-q"],
        ["git", "add", "a.md"],
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init"],
    ):
        subprocess.run(argv, cwd=root, env=env, check=True)
    top = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"], cwd=root, env=env, check=True, capture_output=True, text=True
    )
    assert os.path.realpath(top.stdout.strip()) == os.path.realpath(root)
    return root


#: Read-only queries that now run without a prompt.
ALLOWED = [
    "git stash list",
    "git stash list --oneline",
    "git stash show",
    "git stash show -p",
    "git stash show --stat",
    "git reflog",
    "git reflog -n 5",
    "git reflog --all",
    "git reflog show HEAD",
    "git reflog show --oneline HEAD",
    "git shortlog -sn",
    "git shortlog -sne HEAD",
    "git cat-file -p HEAD",
    "git cat-file -t HEAD",
    "git cat-file -s HEAD",
    "git cat-file -e HEAD",
    "git cat-file -p HEAD:a.md",
    "git ls-tree HEAD",
    "git ls-tree -r --name-only HEAD",
    "git for-each-ref",
    "git for-each-ref --format='%(refname)' refs/heads",
    "git merge-base HEAD HEAD",
    "git merge-base --is-ancestor HEAD HEAD",
    "git rev-list HEAD",
    "git rev-list --count HEAD",
    "git name-rev HEAD",
    "git cherry -v HEAD",
    "git count-objects -vH",
    "git show-ref",
    "git show-ref --heads",
    "git config --get user.name",
    "git config --get core.editor",
    "git config --get init.defaultBranch",
    "git config --get branch.main.remote",
    "git grep foo",
    "git grep -n foo",
    "git grep -n -e foo -- a.md",
    "git grep -c foo HEAD",
    "git grep -il foo",
    "pip list",
    "pip list --format=json",
    "pip show pip",
    "pip show -f pip",
    "pip freeze",
    "pip freeze --all",
    "pip --version",
    "pip3 list",
    "pip3 show pip",
    "pip3 freeze",
    "pip3 --version",
    "docker ps",
    "docker ps -a",
    "docker ps -aq --no-trunc",
    "docker images",
    "docker images -q",
    "docker version",
]


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("command", ALLOWED)
def test_read_only_query_is_allowed(command: str, mode: PermissionMode, repo) -> None:
    dec = decide(mode=mode, tool="bash", args={"command": command}, cwd=repo)
    assert dec.action == "allow", (command, dec.message)


#: Verbs and options that write, delete, run a program, read outside the repository or a secret, or reach the
#: network: each keeps asking (or is denied), and so do the spellings that hide one.
MUST_ASK = [
    # stash: anything but list/show changes the stash or the work tree; a bare `git stash` is a push
    "git stash",
    "git stash drop",
    "git stash pop",
    "git stash clear",
    "git stash apply",
    "git stash create",
    "git stash push -m x",
    "git stash save x",
    "git stash store x",
    "git stash branch x",
    "git stash -p",
    "git stash 'drop'",
    'git "stash" drop',
    "git stash \\\ndrop",
    "git stash list\nrm -f a.md",
    "git stash list; git stash drop",
    "git stash list --output=x",
    "git stash list --out=x",
    "git stash show --output=x",
    "git stash show --ext-diff",
    "git stash show --textconv",
    "git stash show -p --output x",
    "git stаsh list",  # Cyrillic a
    "git stash lіst",  # Cyrillic i
    "git stash drop " + "x" * 5000,
    # reflog: only show
    "git reflog expire --expire=now --all",
    "git reflog expire",
    "git reflog delete HEAD@{0}",
    "git reflog delete HEAD",
    "git reflog exists HEAD",
    "git reflog --all expire",
    "git reflog -n1 expire",
    "git reflog show --output=x",
    "git reflog -p --ext-diff",
    "git reflog --textconv -p",
    # cat-file: the secret checks of `git show`, and no batch, filter or textconv program
    "git cat-file -p HEAD:.env",
    "git cat-file blob HEAD:.env",
    "git cat-file -p :.env",
    "git cat-file --batch",
    "git cat-file --batch-all-objects --batch",
    "git cat-file --batch-check",
    "git cat-file --textconv HEAD:a.md",
    "git cat-file --filters HEAD:a.md",
    "git cat-file --path=a.md -p HEAD",
    "git show HEAD:.env",
    # grep: no pager program, no file outside the index, no pattern file, no secret
    "git grep -O foo",
    "git grep -Osh foo",
    "git grep -iO foo",
    "git grep -nO foo",
    "git grep foo -O",
    'git grep "-O" foo',
    "git grep --open-files-in-pager=sh foo",
    "git grep --open-files-in-pager sh foo",
    "git grep --open foo",
    "git grep --op foo",
    "git grep --no-index foo /etc",
    "git grep --no-index foo",
    "git grep --no-in foo",
    "git grep --untracked foo",
    "git grep --no-exclude-standard foo",
    "git grep --textconv foo",
    "git grep -f a.md",
    "git grep -fa.md",
    "git grep --file=a.md",
    "git grep foo -- .env",
    "git grep -e K -- .env",
    "git grep foo HEAD:.env",
    "git grep foo /etc/passwd",
    "git grep foo ~/.ssh",
    "git grep foo *",
    "git grep -e foo *",
    "git grep 'f*'",
    "git grep foo $HOME",
    "git grep foo $(cat a.md)",
    "git grep foo > out.txt",
    # git's own options run code or point at other repositories
    "git -c core.pager=sh log",
    "git -c core.pager=sh grep foo",
    "git -c core.fsmonitor=x stash list",
    "git --exec-path",
    "git --exec-path=/tmp stash list",
    "git -C /etc grep foo",
    "git --git-dir=/tmp/x reflog",
    # config: only `--get` of a listed non-secret key
    "git config --get remote.origin.url",
    "git config --get credential.helper",
    "git config --get url.x.insteadof",
    "git config --get http.extraheader",
    "git config --get user.signingkey",
    "git config --get user.password",
    "git config --get core.askpass",
    "git config --get branch.my-token.remote",
    "git config --get 'user.name' x",
    "git config --get user.name x",
    "git config --get ''",
    "git config --get",
    "git config --get --global user.name",
    "git config --global --get user.name",
    "git config --show-origin --get user.name",
    "git config --get --show-origin user.name",
    "git config --get-regexp user",
    "git config --get-urlmatch http https://x",
    "git config --get-all user.name",
    "git config --list",
    "git config -l",
    "git config user.name evil",
    "git config --get user.name --file /etc/x",
    "git config --get user.name=x",
    "git config --get USER.name",
    "git config --get uѕer.name",  # Cyrillic s
    # network
    "git ls-remote origin",
    "git fetch",
    "git rev-list --objects --missing=allow-promisor HEAD",
    # other options of the new readers that are not known to be safe
    "git shortlog --output=x",
    "git ls-tree --output=x HEAD",
    "git for-each-ref --shell --format=x",
    "git for-each-ref --stdin",
    "git name-rev --stdin",
    "git show-ref --exclude-existing",
    "git count-objects --output=x",
    "git rev-list --stdin",
    "git merge-base --output=x HEAD HEAD",
    "git cherry --output=x",
    # pip: listings only, no index, no file, no other interpreter
    "pip install x",
    "pip download x",
    "pip uninstall x",
    "pip3 install x",
    "pip wheel x",
    "pip config list",
    "pip cache list",
    "pip inspect",
    "pip list --outdated",
    "pip list -o",
    "pip list --outd",
    "pip list -lo",
    "pip list --uptodate",
    "pip list -u",
    "pip list --path /etc",
    "pip list --index-url http://x",
    "pip list -i http://x",
    "pip list --log=/tmp/x",
    "pip show pip --log /tmp/x",
    "pip show --python=./x pip",
    "pip show *",
    "pip freeze -r a.md",
    "pip freeze --requirement a.md",
    "pip freeze --path /etc",
    "pip --python ./x list",
    "pip -q list",
    "pip --version --log /tmp/x",
    "pip --version x",
    "PIP_LOG=/tmp/x pip list",
    "pіp list",  # Cyrillic i
    "pip list > /tmp/x",
    # npm: every command runs its update notifier (a registry fetch and a cache write); it keeps asking
    "npm ls",
    "npm list",
    "npm install",
    "npm run x",
    "npm ls --prefix /etc",
    # docker: listings only
    "docker run x",
    "docker exec x id",
    "docker inspect x",
    "docker logs x",
    "docker rm x",
    "docker compose ps",
    "docker container ls",
    "docker ps --context x",
    "docker -H tcp://x ps",
    "docker --context x ps",
    "docker ps -H tcp://x",
    "docker version --kubeconfig x",
    "docker images --format '{{json .}}'",
    "DOCKER_HOST=ssh://x docker ps",
    # `--` before the verb or the key
    "git stash -- a.md",
    "git stash list -- ; git stash drop",
    "git reflog -- expire",
    "git config --get -- remote.origin.url",
    "git config -- --get user.name",
    "pip -- install x",
    "docker -- run x",
]


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("command", MUST_ASK)
def test_writing_running_or_secret_form_still_asks(command: str, mode: PermissionMode, repo) -> None:
    dec = decide(mode=mode, tool="bash", args={"command": command}, cwd=repo)
    assert dec.action in ("ask", "deny"), (command, dec.action)


@pytest.mark.parametrize(
    "command",
    ["git cat-file -p HEAD:.env", "git show HEAD:.env", "git grep foo -- .env", "git grep foo HEAD:.env"],
)
def test_secret_content_is_denied_as_for_git_show(command: str, repo) -> None:
    dec = decide(mode=PermissionMode.DEFAULT, tool="bash", args={"command": command}, cwd=repo)
    assert dec.action == "deny", (command, dec.action, dec.message)


@pytest.mark.parametrize(
    "command",
    [
        "git cat-file -p HEAD",
        "git cat-file -s HEAD",
        "git grep foo",
        "git stash show",
        "git stash list -p",
        "git stash list --patch",
        "git reflog -p",
        "git reflog show",
    ],
)
def test_home_sandbox_keeps_git_content_readers_out(command: str) -> None:
    """A session started in ``$HOME`` runs a builtin read-only command without a person only when it prints no file
    contents: a dotfiles repository there tracks ``.bashrc`` or a dotenv file."""
    assert not home_read_only(command), command


@pytest.mark.parametrize("command", ["git stash list", "git reflog", "git rev-list HEAD", "git ls-tree HEAD"])
def test_home_sandbox_still_runs_git_listings(command: str) -> None:
    assert home_read_only(command), command
