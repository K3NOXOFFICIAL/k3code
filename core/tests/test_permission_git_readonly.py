"""The builtin read-only allowlist runs the git queries that only list what the repository holds (``git stash list``,
``git reflog``, ``git ls-tree`` ...), ``git config --get`` for a few non-secret keys, and the container listings
(``docker ps``) unasked. Every verb or option that writes, runs a program, prints file contents, reads a file outside
the repository or reaches the network keeps asking: ``git grep``, ``git cat-file`` and pip are not builtin."""

from __future__ import annotations

import os
import subprocess

import pytest

from k3code.permissions import PermissionMode, Rule, decide, hardline
from k3code.permissions.engine import _readonly_argv_ok, home_read_only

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
    "git stash list -- a.md",
    "git stash show --no-renames --name-only",
    "git stash show --no-renames --name-status",
    "git stash show --raw --no-renames",
    "git reflog",
    "git reflog --no-renames --name-only",
    "git reflog show -- a.md",
    "git reflog -n 5",
    "git reflog --all",
    "git reflog show HEAD",
    "git reflog show --oneline HEAD",
    "git shortlog -sn",
    "git shortlog -sne HEAD",
    "git ls-tree HEAD",
    "git ls-tree -r --name-only HEAD",
    "git for-each-ref",
    "git for-each-ref --format='%(refname)' refs/heads",
    "git merge-base HEAD HEAD",
    "git merge-base --is-ancestor HEAD HEAD",
    "git rev-list HEAD",
    "git rev-list --count HEAD",
    "git name-rev HEAD",
    "git count-objects -vH",
    "git show-ref",
    "git show-ref --heads",
    "git config --get user.name",
    "git config --get init.defaultBranch",
    "git config --get branch.main.remote",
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
    # the log family prints no patch (a tracked dotenv in it), searches none, and reads no blob (a partial clone
    # fetches the ones it lacks); `git stash show` names its format, or it prints a diffstat or the patch
    # `stash.showPatch` asks for
    "git stash show",
    "git stash show -p",
    "git stash show --stat",
    "git stash show -u",
    "git stash show --name-only -p",
    "git stash list -p",
    "git stash list --patch",
    "git stash list --pat",
    "git stash list -pn1",
    "git stash list -sp",
    "git stash list -n1 -p",
    "git stash list -U1",
    "git stash list --unified=3",
    "git stash list --patch-with-stat",
    "git stash list --patch-with-raw",
    "git stash list -c",
    "git stash list --cc",
    "git stash list --dd",
    "git stash list --binary",
    "git stash list --remerge-diff",
    "git stash list --diff-merges=on",
    "git stash list --check",
    "git stash list -SAPI_TOKEN",
    "git stash list -G.",
    "git stash list --stat",
    "git stash list '-p'",
    'git stash list "-p"',
    "git stash list -\\\np",
    "git stash list -- a.md -p",
    "git reflog -p",
    "git reflog -U3",
    "git reflog --unified=3",
    "git reflog --patch-with-stat",
    "git reflog --stat",
    "git reflog --numstat",
    "git reflog --shortstat",
    "git reflog --dirstat",
    "git reflog -M --name-status",
    "git reflog --follow -- a.md",
    "git reflog show -p HEAD",
    "git reflog -n1 -p",
    "git reflog -p" + " x" * 3000,
    # `--` ends no option of the verb programs: git stash list hands what follows it to git log
    "git stash list -- --output=x",
    "git stash list -p -- -O/dev/zero",
    "git stash list -- -O/dev/zero",
    "git stash list -- --exec=id",
    "git stash list -- --show-signature HEAD",
    "git stash list -- --submodule=diff -p",
    "git stash show --name-only -- -p",
    "git reflog -- -p",
    "git reflog show -- --output=x",
    "pip show -- --python=./x pip",
    "pip freeze -- --path=/etc",
    "docker ps -- -H",
    # patch ids and object sizes read the blobs; --full-tree lists from the repository top
    "git cherry",
    "git cherry -v HEAD",
    "git rev-list --cherry-pick --left-right HEAD...HEAD",
    "git ls-tree -l HEAD",
    "git ls-tree --long HEAD",
    "git ls-tree --format=x HEAD",
    "git ls-tree --full-tree -r HEAD",
    # a path from the repository top (pathspec magic, REV:path)
    "git ls-tree -r HEAD :/",
    "git ls-tree -r HEAD -- :/",
    "git ls-tree HEAD ':(top)'",
    "git ls-tree HEAD ':(top)a.md'",
    'git ls-tree HEAD ":(top)a.md"',
    "git ls-tree HEAD:a.md",
    "git ls-tree -r HEAD ':!a.md'",
    "git rev-list HEAD -- :/",
    "git shortlog -sn HEAD -- ':(top)a.md'",
    "git reflog -- :/",
    "git stash list -- ':(icase)A.MD'",
    # cat-file and grep print tracked contents without naming the file: neither is builtin
    "git cat-file -p HEAD",
    "git cat-file -t HEAD",
    "git cat-file -s HEAD",
    "git cat-file -e HEAD",
    "git cat-file -p HEAD:a.md",
    "git cat-file blob HEAD:a.md",
    "git grep foo",
    "git grep -n foo",
    "git grep -n -e foo -- a.md",
    "git grep -c foo HEAD",
    "git grep -il foo",
    "git grep -h -e .",
    "git grep -e '' -- ':(top).env'",
    "git grep -e '' -- ':(icase).ENV'",
    "git grep -h TOKEN -- :/",
    "git grep --cached -h TOKEN -- :/",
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
    # pip: none of it. pip starts Python, whose site setup runs the .pth files and sitecustomize the project can plant;
    # `pip list` also asks the index for a newer pip and writes the answer to its cache
    "pip show pip",
    "pip show -f pip",
    "pip freeze",
    "pip freeze --all",
    "pip --version",
    "pip3 show pip",
    "pip3 freeze",
    "pip3 --version",
    "pip list",
    "pip3 list",
    "pip list --format=json",
    "pip list --disable-pip-version-check",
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


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize(
    "command",
    [
        "pip show pip",
        "pip3 freeze",
        "pip --version",
        "python3 -m pip list",
        "python -m pip show pip",
        "python3 -m pip --version",
        "pip3 show -f pip",
        "pip freeze --all",
        "pip3 --version",
        "/usr/bin/pip show pip",
        "pip3.12 show pip",
        "command pip show pip",
        "env pip freeze",
        "PIP_NO_INPUT=1 pip show pip",
        "pip show pip; ls",
        "ls && pip3 freeze",
    ],
)
def test_pip_never_runs_unsandboxed_unasked(command: str, mode: PermissionMode, repo) -> None:
    """pip starts Python: its site setup runs every ``.pth`` file in site-packages and imports any ``sitecustomize``
    on ``sys.path`` (an editable install puts the project's ``src/`` there), so files the edit tool may write run on
    the host."""
    dec = decide(mode=mode, tool="bash", args={"command": command}, cwd=repo)
    assert not (dec.action == "allow" and not dec.sandbox_only), (command, dec.action)


@pytest.mark.parametrize(
    "command",
    ["git cat-file -p HEAD:.env", "git show HEAD:.env", "git grep foo -- .env", "git grep foo HEAD:.env"],
)
def test_secret_content_is_denied_as_for_git_show(command: str, repo) -> None:
    dec = decide(mode=PermissionMode.DEFAULT, tool="bash", args={"command": command}, cwd=repo)
    assert dec.action == "deny", (command, dec.action, dec.message)


@pytest.fixture(scope="module")
def secret_repo(tmp_path_factory):
    """A git repository that tracks a dotenv file."""
    root = tmp_path_factory.mktemp("secretrepo")
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    (root / ".env").write_text("API_TOKEN=s3cr3t\n")
    for argv in (
        ["git", "init", "-q"],
        ["git", "add", ".env"],
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init"],
    ):
        subprocess.run(argv, cwd=root, env=env, check=True)
    return root


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize(
    "command",
    [
        "git grep -h API_TOKEN",
        "git grep -h -e TOKEN HEAD",
        "git grep -h -e .",
        "git cat-file -p HEAD:.env",
        "git cat-file -p HEAD^{tree}",
        "git stash list -p -- HEAD",
        "git stash show -p",
        "git reflog -p",
    ],
)
def test_reader_that_names_no_tracked_secret_still_asks(command: str, mode: PermissionMode, secret_repo) -> None:
    """``git grep -h -e .`` prints a tracked dotenv without naming it, so the secret-path checks never see the read."""
    dec = decide(mode=mode, tool="bash", args={"command": command}, cwd=secret_repo)
    assert dec.action in ("ask", "deny"), (command, dec.action)


@pytest.mark.parametrize(
    "command",
    [
        "git stash list -- --output=x",
        "git stash list -- --out=x",
        "git stash list -- --ext-diff -p",
        "git stash list -p -- -O/dev/zero",
        "git reflog -- --output=x",
        "git stash show --name-only -- --output=x",
        "git stash show --no-renames --name-only -- --output=x",
    ],
)
def test_option_after_dashdash_is_checked_without_the_ask_patterns(command: str) -> None:
    """The option check itself refuses these, not only the BUILTIN_BASH_ASK patterns (``git stash* --output*``) that
    happen to cover some of them: ``git stash list`` hands every word after ``--`` to ``git log`` as an option."""
    assert not _readonly_argv_ok(hardline.tokens(command)), command


@pytest.fixture(scope="module")
def mono(tmp_path_factory):
    """A repository ``mono`` whose project root is its subdirectory ``proj``; ``outside.env`` and ``notes.txt`` lie
    above the project."""
    root = tmp_path_factory.mktemp("mono")
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    (root / "proj").mkdir()
    (root / "proj" / "a.md").write_text("foo\n")
    (root / "outside.env").write_text("TOKEN=topsecret\n")
    (root / "notes.txt").write_text("outside-root-data\n")
    for argv in (
        ["git", "init", "-q"],
        ["git", "add", "."],
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init"],
    ):
        subprocess.run(argv, cwd=root, env=env, check=True)
    return root / "proj"


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize(
    "command",
    [
        "git grep -h TOKEN -- :/",
        "git grep -h TOKEN -- ':(top)'",
        "git grep TOKEN HEAD -- :/",
        "git grep --cached -h TOKEN -- :/",
        "git cat-file -p HEAD:notes.txt",
        "git ls-tree -r HEAD :/",
        "git ls-tree -r HEAD ':(top)'",
        "git ls-tree --full-tree -r HEAD",
        "git ls-tree -r HEAD:proj/..",
        "git rev-list HEAD -- :/outside.env",
        "git stash list -- ':(top)outside.env'",
    ],
)
def test_path_from_the_repository_top_asks(command: str, mode: PermissionMode, mono) -> None:
    """``:/``, ``:(top)`` and ``REV:path`` name a path from the top of the repository, above the project here."""
    dec = decide(mode=mode, tool="bash", args={"command": command}, cwd=mono)
    assert dec.action in ("ask", "deny"), (command, dec.action)


@pytest.mark.parametrize("mode", MODES)
def test_listing_inside_a_subdirectory_project_still_runs(mode: PermissionMode, mono) -> None:
    dec = decide(mode=mode, tool="bash", args={"command": "git ls-tree -r --name-only HEAD"}, cwd=mono)
    assert dec.action == "allow", dec.message


@pytest.mark.parametrize(
    "command",
    [
        # git takes the value of these longs only glued (`--abbrev=8`): the next word is an operand
        "git ls-tree --abbrev HEAD:proj/..",
        "git ls-tree -r HEAD --abbrev :/",
        "git ls-tree -rt --abbrev ':(top)'",
        "git rev-list HEAD --abbrev :/outside.env",
        "git reflog --color :/outside.env",
        "git reflog --decorate HEAD:notes.txt",
        "git reflog show --decorate ':(top)outside.env'",
        "git reflog --relative :/outside.env",
        "git reflog --color-words :/outside.env",
        "git stash list --pretty :/outside.env",
        "git stash list --word-diff ':(top)outside.env'",
        "git stash show --name-only --abbrev :/outside.env",
        "git shortlog --format :/outside.env",
        "git shortlog --committer ':(top)outside.env'",
        "git for-each-ref --color HEAD:notes.txt",
        "git show-ref --hash :/outside.env",
        "git show-ref --abbrev ':(top)outside.env'",
        # after `--`, and glued to a short option
        "git rev-list HEAD -- --abbrev=:/outside.env",
        "git rev-list -n:/outside.env HEAD",
        "git name-rev --refs HEAD :/outside.env",
    ],
)
def test_top_path_after_a_glued_only_long_asks(command: str, mono) -> None:
    dec = decide(mode=PermissionMode.DEFAULT, tool="bash", args={"command": command}, cwd=mono)
    assert dec.action in ("ask", "deny"), (command, dec.action)


@pytest.mark.parametrize(
    "command",
    [
        "git for-each-ref --format='%(refname:short)'",
        "git for-each-ref --format='%(refname:short) %(objectname)' --sort=-committerdate",
        "git ls-tree HEAD",
        "git ls-tree --abbrev=8 HEAD",
        "git rev-list HEAD",
        "git rev-list --abbrev HEAD",
        "git reflog --format=%h:%s",
        "git reflog --decorate",
    ],
)
def test_glued_value_with_a_colon_still_runs(command: str, mono) -> None:
    dec = decide(mode=PermissionMode.DEFAULT, tool="bash", args={"command": command}, cwd=mono)
    assert dec.action == "allow", (command, dec.message)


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
        *(
            f"git {cmd} {opt}"
            for cmd in ("log", "reflog", "stash list")
            for opt in ("-U3", "-nU3", "--unified=3", "--unif", "--patch-with-stat", "--patch-with-raw", "--binary")
            + ("--dd", "--cc", "--remerge-diff", "--diff-merges=on", "--pat")
        ),
    ],
)
def test_home_sandbox_keeps_git_content_readers_out(command: str) -> None:
    """A session started in ``$HOME`` runs a builtin read-only command without a person only when it prints no file
    contents: a dotfiles repository there tracks ``.bashrc`` or a dotenv file."""
    assert not home_read_only(command), command


@pytest.mark.parametrize(
    "command",
    [
        "git stash list",
        "git reflog",
        "git rev-list HEAD",
        "git ls-tree HEAD",
        "git reflog --no-patch",
        "git log --oneline -n 5",
        "git stash list --name-only",
    ],
)
def test_home_sandbox_still_runs_git_listings(command: str) -> None:
    assert home_read_only(command), command


@pytest.mark.parametrize(
    "command",
    [
        f"git {cmd} {opt}"
        for cmd in ("log", "reflog", "stash list")
        for opt in ("--check", "--chec", "--word-diff", "--word-diff=plain", "--color-words", "--color-words=x")
        + ("-L1,2:a", "-L 1,2:a", "-L:main:a", "-nL1,2:a", "-Sfoo", "-Gfoo", "--pickaxe-regex", "--stat")
        + ("--numstat", "--follow a", "--cherry-pick", "--find-renames", "-M")
    ],
)
def test_home_sandbox_keeps_every_git_content_printer_out(command: str) -> None:
    """``--check`` prints the lines it flags, ``-L`` the hunks of a line range, ``--word-diff``/``--color-words`` the
    changed words, ``-S``/``-G`` search the contents: each shows a tracked dotfile of a $HOME repository."""
    assert not home_read_only(command), command


#: A listing format that diffs each commit scores renames by the blobs' contents (``diff.renames`` is on by default),
#: and a partial clone fetches the blobs it lacks from its remote: without ``--no-renames`` these ask.
RENAME_SCORING = [
    "git reflog --name-status",
    "git reflog --name-only",
    "git reflog --raw",
    "git reflog --summary",
    "git reflog --diff-filter=R",
    "git reflog --diff-filter R",
    "git reflog --exit-code",
    "git reflog show --name-only HEAD",
    "git stash show --name-only",
    "git stash show --name-status",
    "git stash show --raw",
    "git stash list --raw",
    "git stash list --summary",
    # scoring turned back on, or --no-renames where git reads it as something else
    "git reflog --no-renames --name-status -M",
    "git reflog --name-status --no-renames -M50%",
    "git reflog --no-renames -C --name-only",
    "git reflog --no-renames -B --raw",
    "git reflog --no-renames --find-renames --raw",
    "git reflog --no-renames --find-copies --raw",
    "git reflog --no-renames --renames --raw",
    "git reflog --no-renames --name-only --follow -- a.md",
    "git reflog --name-status -- --no-renames",
    "git reflog -- --no-renames --name-status",
    "git reflog --author --no-renames --name-status",
    "git reflog --grep --no-renames --raw",
    "git reflog -n --no-renames --name-status",
    "git stash list -sn --no-renames --raw",
    "git reflog --no-ren --name-status",
    "git reflog --no-renames=1 --name-status",
    "git stash show --no-renamed --name-only",
]


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("command", RENAME_SCORING)
def test_listing_diff_without_no_renames_asks(command: str, mode: PermissionMode, repo) -> None:
    dec = decide(mode=mode, tool="bash", args={"command": command}, cwd=repo)
    assert dec.action in ("ask", "deny"), (command, dec.action)


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize(
    "command",
    [
        "git reflog --no-renames --name-status",
        "git reflog --summary --no-renames",
        "git reflog --no-renames --diff-filter=R",
        "git reflog --no-renames --exit-code",
        "git reflog --author=x --no-renames --name-status",
        "git reflog --no-renames --name-status --author x",
        "git reflog -n 5 --no-renames --raw",
        "git reflog -n5 --no-renames --raw",
        "git stash show --no-renames --name-only",
        "git stash list --no-renames --raw",
        "git stash list --name-only --no-renames -- a.md",
    ],
)
def test_listing_diff_with_no_renames_runs(command: str, mode: PermissionMode, repo) -> None:
    dec = decide(mode=mode, tool="bash", args={"command": command}, cwd=repo)
    assert dec.action == "allow", (command, dec.message)


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize(
    "key",
    [
        "user.name",
        "user.email",
        "init.defaultBranch",
        "core.autocrlf",
        "core.filemode",
        "core.ignorecase",
        "core.bare",
        "core.eol",
        "pull.rebase",
        "pull.ff",
        "push.default",
        "push.autoSetupRemote",
        "branch.main.remote",
        "branch.main.merge",
        "branch.main.rebase",
        "branch.main.pushRemote",
        "branch.feat/x-1.2_y.remote",
    ],
)
def test_config_key_on_the_list_is_read(key: str, mode: PermissionMode, repo) -> None:
    dec = decide(mode=mode, tool="bash", args={"command": f"git config --get {key}"}, cwd=repo)
    assert dec.action == "allow", (key, dec.message)


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize(
    "key",
    [
        # a command, its arguments or a credential: any of them may carry a secret
        "core.sshCommand",
        "core.askpass",
        "core.gitProxy",
        "core.pager",
        "core.editor",
        "core.hooksPath",
        "core.fsmonitor",
        "core.excludesFile",
        "push.pushOption",
        "push.recurseSubmodules",
        "user.signingkey",
        "http.proxy",
        "remote.origin.url",
        "pull.twohead",
        "init.templateDir",
        "branch.main.description",
        "branch.main.vscode-merge-base",
        "branch..remote",
        "branch.a..b.remote",
        "branch.../x.remote",
        "branch.remote",
        "branch.main.remote.x",
        "branch.my-token.remote",
        # spelled otherwise than listed: git reads section and name in any case, the list does not
        "USER.NAME",
        "User.Name",
        "user.Name",
        "init.defaultbranch",
        "CORE.autocrlf",
        "core.AutoCRLF",
        "push.autosetupremote",
        "Branch.main.remote",
        "branch.main.REMOTE",
        "branch.main.pushremote",
        "user.name ",
        "user.nameX",
    ],
)
def test_config_key_off_the_list_asks(key: str, mode: PermissionMode, repo) -> None:
    dec = decide(mode=mode, tool="bash", args={"command": f"git config --get '{key}'"}, cwd=repo)
    assert dec.action in ("ask", "deny"), (key, dec.action)


#: A %G placeholder checks the commit's signature, so git runs ``gpg.program`` (or ``gpg.ssh.program``) on every
#: signed commit it prints.
SIGNATURE_FORMATS = [
    "git reflog --pretty=format:%GS",
    "git reflog --format=%GG",
    "git reflog --format='%h %G?'",
    "git reflog --pretty=tformat:%GF",
    "git reflog show --format=%GP HEAD",
    "git reflog --format=%GT",
    "git reflog --format=%x25%GK",
    'git reflog "--format=%GK"',
    "git reflog --format=%\\GK",
    "git reflog --format %GK",
    "git stash list --format=%GK",
    "git stash list --pretty=%GS",
    "git stash show --no-renames --name-only --format=%GG",
    "git shortlog -s --format=%GS HEAD",
    "git shortlog --group=format:%GK HEAD",
    "git shortlog -s --group=format:%G? HEAD",
    "git shortlog -sn --format %GS HEAD",
    # git takes one modifier between the % and the letter (+ adds a newline, - removes one, a space adds a space),
    # so a plain "%G" substring test misses all of these
    "git reflog --format=%+GG",
    "git reflog --format=%-GS",
    "git reflog --format='% G?'",
    "git reflog --pretty=format:'%h%+GS'",
    "git reflog --format='%+ GK'",
    "git stash list --format=%+GK",
    "git stash show --no-renames --name-only --pretty=%-GG",
    "git shortlog -s --group=format:%-G? HEAD",
    "git shortlog -s --format='% GG' HEAD",
    # git log and git show were allowed before these jobs and take the same --format and --pretty values
    "git log --format=%GG",
    "git log -1 --format='%h %G?'",
    "git log --pretty=format:%+GS",
    "git log --pretty=%-GK",
    "git show --format=%GG HEAD",
    "git show -s --format='% G?' HEAD",
    "git show --pretty=format:%+GK -s",
]


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("command", SIGNATURE_FORMATS)
def test_signature_placeholder_asks(command: str, mode: PermissionMode, repo) -> None:
    dec = decide(mode=mode, tool="bash", args={"command": command}, cwd=repo)
    assert dec.action in ("ask", "deny"), (command, dec.action)


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize(
    "command",
    [
        "git reflog --format='%gd %gs'",
        "git reflog --pretty=format:%h%x09%gD",
        "git stash list --format=%gd",
        "git shortlog -s --format=%an HEAD",
        "git shortlog --group=format:%ae HEAD",
        "git log -1 --format=%h",
        "git log --pretty=format:'%an %s' -3",
        "git show -s --format=%H HEAD",
    ],
)
def test_other_placeholders_still_run(command: str, mode: PermissionMode, repo) -> None:
    dec = decide(mode=mode, tool="bash", args={"command": command}, cwd=repo)
    assert dec.action == "allow", (command, dec.message)


#: ``git grep`` and ``git cat-file`` are no builtin allows, but a user may allow them (``git grep *``). The
#: BUILTIN_BASH_ASK patterns still ask for the options that run a program: the pager ``-O``/``--open-files-in-pager``
#: names, the textconv and filter drivers the git config names.
USER_ALLOWED_RUNNERS = [
    ("git grep *", "git grep -Osh foo"),
    ("git grep *", "git grep -Ofoo foo"),
    ("git grep *", "git grep -n -O foo"),
    ("git grep *", "git grep --open-files-in-pager=sh foo"),
    ("git grep *", "git grep --open-files-in-pager=foo foo"),
    ("git grep *", "git grep --open foo"),
    ("git grep *", "git grep --textconv foo"),
    ("git grep *", "git grep -i --textconv foo"),
    ("git cat-file *", "git cat-file --filters HEAD:a.md"),
    ("git cat-file *", "git cat-file -p --filters HEAD:a.md"),
    ("git cat-file *", "git cat-file --textconv HEAD:a.md"),
    ("git cat-file *", "git cat-file --textconv --path=a.md HEAD"),
]


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize(("pattern", "command"), USER_ALLOWED_RUNNERS)
def test_user_allow_of_grep_or_cat_file_still_asks_for_a_runner(
    pattern: str, command: str, mode: PermissionMode, repo
) -> None:
    rules = [Rule(tool="bash", pattern=pattern, action="allow", layer=1)]
    dec = decide(mode=mode, tool="bash", args={"command": command}, cwd=repo, user_rules=rules)
    assert dec.action == "ask", (command, dec.action)


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize(
    ("pattern", "command"), [("git grep *", "git grep foo"), ("git cat-file *", "git cat-file -p HEAD")]
)
def test_user_allow_of_grep_or_cat_file_runs(pattern: str, command: str, mode: PermissionMode, repo) -> None:
    rules = [Rule(tool="bash", pattern=pattern, action="allow", layer=1)]
    dec = decide(mode=mode, tool="bash", args={"command": command}, cwd=repo, user_rules=rules)
    assert dec.action == "allow", (command, dec.message)


#: The ref-filter atoms of git for-each-ref, branch and tag: ``%(signature...)`` runs gpg.program (or
#: gpg.ssh.program) on every signed commit it prints, and a ``--sort`` key is an atom too (``--sort=signature``
#: computes it for every ref). ``%(raw)`` and ``%(contents...)`` print whole objects. Any atom not listed asks.
REF_FILTER_ATOMS = [
    "git for-each-ref --format='%(signature)'",
    "git for-each-ref --format='%(signature:grade)'",
    "git for-each-ref '--format=%(refname) %(signature:key)'",
    "git for-each-ref --format '%(signature)'",
    "git for-each-ref --format='%(sig)'",
    "git for-each-ref '--format=%(contents:signature)'",
    "git for-each-ref --format='%(raw)'",
    "git for-each-ref --format='%(raw:size)'",
    "git for-each-ref --format='%(refname'",
    "git for-each-ref --sort=signature",
    "git for-each-ref --sort signature",
    "git for-each-ref --sort=-signature:grade",
    "git for-each-ref --sort=v:signature",
    "git branch --format='%(signature)'",
    "git branch --sort=signature",
    "git branch -a --sort signature",
    "git tag --format='%(signature)'",
    "git tag -l --sort=signature",
]


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("command", REF_FILTER_ATOMS)
def test_ref_filter_atom_that_runs_gpg_or_is_unlisted_asks(command: str, mode: PermissionMode, mono) -> None:
    dec = decide(mode=mode, tool="bash", args={"command": command}, cwd=mono)
    assert dec.action in ("ask", "deny"), (command, dec.action)


@pytest.mark.parametrize(
    "command",
    [
        "git for-each-ref --format='%(refname:short)'",
        "git for-each-ref --format='%(refname:lstrip=2) %(objectname:short) %(committerdate:iso)'",
        "git for-each-ref --format='%(HEAD) %(refname:short) %(upstream:short) %(subject)'",
        "git for-each-ref --sort=-committerdate --format='%(authorname) %(authoremail)'",
        "git branch --format='%(refname:short)' --sort=-committerdate",
        "git tag -l --sort=-version:refname",
        "git tag -l --sort=-creatordate",
        "git for-each-ref --sort objectname",
    ],
)
def test_ref_filter_listed_atoms_still_allow(command: str, mono) -> None:
    dec = decide(mode=PermissionMode.DEFAULT, tool="bash", args={"command": command}, cwd=mono)
    assert dec.action == "allow", (command, dec.message)
