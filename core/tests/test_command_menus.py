"""Command menus: a bare command opens choices, all else stays text; every command has a menu or is listed."""

from __future__ import annotations

import asyncio
import json
import shlex
from types import SimpleNamespace

import click
import pytest
from click.testing import CliRunner

from k3code import cli as cli_mod
from k3code.commands import menu as menu_mod
from k3code.commands import task as task_mod
from k3code.commands.builtin import build_registry
from k3code.gateway.server import Client, _ctx_client, _slash_exec
from k3code.reliability.sandbox import child_env
from test_task_command import gateway

#: Commands without a menu yet: give the command one (commands/menu.py) and delete its entry here.
PENDING: frozenset[str] = frozenset(
    [
        "add-dir",
        "advisor",
        "artifacts",
        "autocompact",
        "automations",
        "bg",
        "branch",
        "clear",
        "clip",
        "compact",
        "config",
        "context",
        "daemon",
        "debug",
        "doctor",
        "effort",
        "exit",
        "export",
        "focus",
        "fork",
        "go",
        "goal",
        "help",
        "hist",
        "import",
        "jobs",
        "k3jobs",
        "learn",
        "learned",
        "loop",
        "maxagents",
        "mcp",
        "memory",
        "model",
        "optimizer",
        "output-style",
        "pause",
        "permissions",
        "preview",
        "project",
        "proposals",
        "provider",
        "refine",
        "rename",
        "resume",
        "review",
        "schedule",
        "scope",
        "self-improve",
        "session-export",
        "settings",
        "skills",
        "stats",
        "stop",
        "tune",
        "ultracode",
        "ultraplan",
        "ultraresearch",
        "unpause",
        "update",
        "update-config",
        "vibe",
    ]
)
PENDING_SHELL: frozenset[str] = frozenset(
    line.strip()
    for line in """
acp-run
agents
agents export
attach
config-edit
daemon
database-export
doctor
export
import
jobs create
jobs import
learned forget
learned list
memory
onboard
prompt dump
recipe explain
recipe list
recipe render
recipe run
recipe validate
schedule add
schedule list
schedule pause
schedule resume
schedule rm
schedule run
service install
service restart
service status
service uninstall
session-export
setup
slash
stats
tail
term info
trust
update
""".strip().splitlines()
)
#: Never a menu: machine interfaces, and what a terminal's own startup file runs.
EXCLUDED_SHELL = frozenset({"gateway", "acp", "term run", "term init"})


def shell_commands(group: click.Group, prefix: str = "") -> set[str]:
    """Every shell command that runs something: the leaves, and the groups with a bare form of their own."""
    found: set[str] = set()
    for name, cmd in group.commands.items():
        path = f"{prefix}{name}"
        if isinstance(cmd, click.Group):
            found |= shell_commands(cmd, f"{path} ")
        if not isinstance(cmd, click.Group) or cmd.invoke_without_command:
            found.add(path)
    return found


def test_every_slash_command_has_a_menu_or_is_listed():
    registry = build_registry()
    with_menu = {n for n in registry.names() if registry.get(n).menu is not None}
    assert set(registry.names()) - with_menu == PENDING  # a new command, or one that got its menu


def test_every_shell_command_has_a_menu_or_is_listed():
    commands = shell_commands(cli_mod.cli)
    assert not PENDING_SHELL & EXCLUDED_SHELL
    assert commands >= EXCLUDED_SHELL
    assert commands - menu_mod.SHELL_MENUS - EXCLUDED_SHELL == PENDING_SHELL


def test_every_option_of_a_menu_has_words_or_is_the_default():
    registry = build_registry()
    for name in registry.names():
        if (menu := registry.get(name).menu) is None:
            continue
        for action in menu.actions:
            assert action.args, f"/{name}: {action.label}"
            for step in (s for page in action.pages for s in page):
                if not callable(step.choices):
                    assert all(c.args for c in step.choices[1:]), f"/{name}: {step.header}"


# ── the gateway side ──


def attach(server, sid, send):
    client = Client(send, authenticated=True)
    client.session_id = sid
    server.clients.append(client)
    return client


async def slash_from(client, server, params):
    token = _ctx_client.set(client)
    try:
        return await _slash_exec(server, params)
    finally:
        _ctx_client.reset(token)


async def open_menu(tmp_path, monkeypatch, answers, *, command="task", menu=True, daemon=True):
    """Send ``command`` like the TUI does, answer each question by header: (reply, questions, final request, jobs)."""
    server, manager, _ = await gateway(tmp_path, monkeypatch, daemon=daemon)
    sid = next(iter(server.live))
    asked, ended = [], []

    def receive(line):
        frame = json.loads(line)
        assert frame["method"] == "command.run" and frame["params"].pop("session_id") == sid
        ended.append(frame["params"])

    opener = attach(server, sid, receive)

    async def client(method, params, session_id, **kw):
        assert kw == {"only": opener}  # nobody waits for a menu: no blocker, no paused goal
        asked.append(params["questions"])
        given = {q["qid"]: answers[q["header"]] for q in params["questions"] if q["header"] in answers}
        return {"answers": given} if given else {}

    monkeypatch.setattr(server, "_ask_client", client)
    params = {"command": command, "session_id": sid, **({"menu": True} if menu else {})}
    result = await slash_from(opener, server, params)
    await asyncio.gather(*server.menu_tasks.values())
    return result, asked, ended, manager


@pytest.mark.parametrize(("length", "flag"), [("No", "--once"), ("Until done", "--until-done")])
async def test_the_new_menu_builds_the_command_line_the_text_handler_runs(tmp_path, monkeypatch, length, flag):
    answers = {"Action": "New", "Provider": "default", "Effort": "high", "Continuous": length}
    answers |= {"Task": "fix it's bug", "Run": "Run"}
    result, asked, ended, _ = await open_menu(tmp_path, monkeypatch, answers)
    assert result == {"type": "menu", "output": ""}
    line = "/" + shlex.join(["task", "create", "--effort=high", flag, "--", "fix it's bug"])
    assert ended == [{"command": line, "notice": ""}]
    assert [[q["header"] for q in page] for page in asked] == [
        *(["Action"], ["Provider"], ["Model", "Effort", "Mode", "Continuous"], ["Task"], ["Run"]),
    ]
    assert line in asked[-1][0]["question"]  # shown before it runs
    values, switches, words = task_mod._scan(shlex.split(line)[2:])
    assert (values, switches, words) == ({"--effort": ["high"]}, {flag}, ["fix it's bug"])


@pytest.mark.parametrize("answers", [{}, {"Action": "List", "Run": "Cancel"}, {"Action": "New"}])
async def test_a_cancelled_menu_runs_nothing(tmp_path, monkeypatch, answers):
    _, _, ended, _ = await open_menu(tmp_path, monkeypatch, answers)
    assert ended == [{"command": "", "notice": ""}]


async def test_pause_without_a_running_task_says_so(tmp_path, monkeypatch):
    _, _, ended, _ = await open_menu(tmp_path, monkeypatch, {"Action": "Pause"})
    assert ended == [{"command": "", "notice": "No task is active."}]


async def test_stop_offers_the_running_tasks_and_pause_uses_jobs(tmp_path, monkeypatch):
    server, manager, _ = await gateway(tmp_path, monkeypatch)
    row = manager.create(session_id="s", task="fix it", prompt="p", name="fix")
    state = menu_mod.MenuState(server, "s", ("stop",))
    assert [c.args for c in await task_mod._stoppable(state)] == [(), (row["id"],)]
    label = (await task_mod._active(state))[0].label

    async def ask(questions):
        return {"q1": {"Action": "Pause", "Task": label, "Run": "Run"}[questions[0]["header"]]}

    line = await menu_mod.build(task_mod.MENU, "task", server, "s", ask)
    assert line == f"/jobs pause {row['id']}"
    from k3code.commands.jobs import JobsCommand

    await JobsCommand().handle(server, None, line.split(None, 1)[1])
    assert manager.get(row["id"])["state"] == "paused"


@pytest.mark.parametrize(
    ("command", "menu"),
    [("task list", True), ("task --no-ui", True), ("task", False), ("task create --once", True), ("jobs", True)],
)
async def test_arguments_no_ui_and_other_clients_send_no_ui_request(tmp_path, monkeypatch, command, menu):
    result, asked, ended, _ = await open_menu(tmp_path, monkeypatch, {}, command=command, menu=menu)
    assert result["type"] == "message" and result["output"] and asked == [] and ended == []


async def test_no_ui_is_the_text_form(tmp_path, monkeypatch):
    result, *_ = await open_menu(tmp_path, monkeypatch, {}, command="task --no-ui")
    assert result["output"] == "No tasks."


async def two_clients(tmp_path, monkeypatch, on_question):
    """Client A opens /task on the real _ask_client; ``on_question(server, a, frame)`` reacts: (server, A's, B's)."""
    server, _, _ = await gateway(tmp_path, monkeypatch)
    sid = next(iter(server.live))
    got_a, got_b = [], []

    def receive(line):
        frame = json.loads(line)
        got_a.append(frame)
        if frame["method"] == "clarify":
            on_question(server, a, frame)

    a = attach(server, sid, receive)
    b = attach(server, sid, lambda line: got_b.append(json.loads(line)))
    await slash_from(a, server, {"command": "task", "session_id": sid, "menu": True})
    await asyncio.gather(*server.menu_tasks.values())
    server.attach(b, server.live[sid])  # replays what is still open
    requests = [[f for f in got if f["method"] != "event"] for got in (got_a, got_b)]
    return server, *requests


def pick(server, frame):
    header = frame["params"]["questions"][0]["header"]
    result = {"answers": {"q1": {"Action": "List", "Run": "Run"}[header]}}
    server._resolve_server_request(frame["id"], {"result": result})


async def test_only_the_client_that_opened_the_menu_is_asked_and_runs_the_command(tmp_path, monkeypatch):
    server, a, b = await two_clients(tmp_path, monkeypatch, lambda server, _, frame: pick(server, frame))
    assert [f["method"] for f in a] == ["clarify", "clarify", "command.run"]
    assert a[-1]["params"]["command"] == "/task list" and b == []


@pytest.mark.parametrize("how", ["picked", "cancelled", "timeout"])
async def test_a_menu_whose_client_left_ends_in_nothing(tmp_path, monkeypatch, how):
    def leave(server, a, frame):
        if how == "timeout":
            server.approval_timeout_s = 0.01
        elif how == "cancelled":
            server._resolve_server_request(frame["id"], {"result": {}})
        else:
            pick(server, frame)
            if frame["params"]["questions"][0]["header"] != "Run":
                return
        server.clients.remove(a)

    server, a, b = await two_clients(tmp_path, monkeypatch, leave)
    assert "command.run" not in [f["method"] for f in a] and b == []
    assert server.blockers.pending() == [] and server._open_requests == {}


async def test_a_call_without_a_session_gets_no_menu(tmp_path, monkeypatch):
    server, _, _ = await gateway(tmp_path, monkeypatch)
    client = attach(server, None, lambda line: None)
    cmd = server.commands.get("task")
    assert not menu_mod.opens(server, cmd, "", None, client) and not menu_mod.opens(server, cmd, "", "", client)
    client.session_id = "s"
    assert menu_mod.opens(server, cmd, "", "s", client)


# ── the shell side ──


@pytest.fixture
def shell(tmp_path, monkeypatch):
    """Run a shell command on a terminal (or not) and get (result, TUI launches, slash commands sent)."""
    root = tmp_path / "root" / "tui" / "dist"
    root.mkdir(parents=True)
    (root / "entry.js").write_text("")
    monkeypatch.setattr("k3code.paths.find_node", lambda: "node")
    monkeypatch.setattr(cli_mod, "_find_repo_root", lambda: tmp_path / "root")
    monkeypatch.delenv("K3CODE_NO_UI", raising=False)
    monkeypatch.setenv("K3CODE_HOME", str(tmp_path))
    launched, sent = [], []

    def exec_tui(argv, env):
        launched.append(env)
        raise SystemExit(0)

    async def slash(command, **kw):
        sent.append(command)
        return "ok"

    monkeypatch.setattr(cli_mod, "_exec_tui", exec_tui)
    monkeypatch.setattr("k3code.daemon.slash_via_daemon", slash)

    def run(*args, stdin=True, stdout=True):
        fake = SimpleNamespace(
            stdin=SimpleNamespace(isatty=lambda: stdin), stdout=SimpleNamespace(isatty=lambda: stdout)
        )
        monkeypatch.setattr(menu_mod, "sys", fake)
        return CliRunner().invoke(cli_mod.cli, list(args)), launched, sent

    return run


@pytest.mark.parametrize("name", sorted(menu_mod.SHELL_MENUS))
def test_a_bare_shell_command_opens_the_tui_in_its_menu(shell, name):
    assert build_registry().get(name).menu is not None
    result, launched, sent = shell(name)
    assert result.exit_code == 0 and sent == []
    assert launched[0]["K3CODE_TUI_VIEW"] == f"menu:{name}" and launched[0]["K3CODE_TUI_RESUME"] == ""
    assert launched[0]["K3CODE_GATEWAY_CMD"].endswith("gateway --attach")


@pytest.mark.parametrize("name", sorted(menu_mod.SHELL_MENUS))
@pytest.mark.parametrize("how", ["stdin", "stdout", "flag", "env"])
def test_a_bare_shell_command_without_a_ui_prints_usage(shell, monkeypatch, name, how):
    if how == "env":
        monkeypatch.setenv("K3CODE_NO_UI", "1")
    result, launched, sent = shell(
        name, *(["--no-ui"] if how == "flag" else []), stdin=how != "stdin", stdout=how != "stdout"
    )
    assert result.exit_code == 2 and "Usage:" in result.output and launched == [] and sent == []


def test_arguments_run_at_once_and_flags_without_a_text_name_what_is_missing(shell):
    result, launched, sent = shell("task", "list")
    assert result.exit_code == 0 and launched == [] and sent == ["task list"]
    result, launched, sent = shell("task", "--once")
    assert result.exit_code == 2 and launched == [] and len(sent) == 1
    assert "the task text is missing" in result.output and "k3code task --once" in result.output


def test_without_a_tui_the_shell_asks_with_the_arrow_key_prompt(shell, monkeypatch):
    monkeypatch.setattr("k3code.paths.find_node", lambda: None)
    monkeypatch.setattr(task_mod, "guided", lambda *a: ({}, set(), "from the prompt"))
    result, launched, sent = shell("task")
    assert result.exit_code == 0 and launched == [] and sent[0].endswith("-- 'from the prompt'")


def test_a_tool_never_gets_a_menu(monkeypatch):
    monkeypatch.delenv("K3CODE_NO_UI", raising=False)
    assert child_env()["K3CODE_NO_UI"] == "1"
    assert child_env({"K3CODE_NO_UI": ""})["K3CODE_NO_UI"] == "1"
