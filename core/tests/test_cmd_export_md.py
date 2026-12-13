"""/export: the conversation as Markdown, to the clipboard, a .md file or stdout; redacted like a bundle."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import yaml

from k3code.commands import export as export_mod
from k3code.commands.builtin import build_registry
from k3code.commands.export import render_markdown
from k3code.gateway.sessions import SessionStore
from k3code.paths import home
from m1cmd_helpers import cmd, make_server, new_session

# fake credentials, built at run time so that no secret-shaped literal is in the tree (.gitleaks.toml has no allowlist)
KEY = "sk-proj-" + "FAKE" + "0123456789abcdef" + "ABCDEF0123456789"
GH = "ghp_" + "FAKE" + "x" * 32
BEARER = "Bearer " + "FAKEtoken" + "0123456789abcdefXYZ"
PLAIN = "fakeplainvalue" + "-0042"  # no credential shape: only the configured-key list can hide it
SECRETS = (KEY, GH, BEARER.split()[1], PLAIN)


def convo() -> list[dict]:
    return [
        {"role": "system", "content": "SYSTEM-PROMPT-TEXT"},
        {"role": "user", "content": f"deploy with {KEY} and {PLAIN}"},
        {
            "role": "assistant",
            "content": [{"type": "thinking", "thinking": "HIDDEN-THOUGHT"}, {"type": "text", "text": f"Running. {GH}"}],
            "tool_calls": [
                {
                    "id": "c1",
                    "name": "bash",
                    "arguments": {"command": f"curl -H 'Authorization: {BEARER}' https://x.invalid " + "y" * 300},
                    "raw_arguments": "{RAW-ARGS}",
                }
            ],
        },
        {"role": "tool", "tool_call_id": "c1", "name": "bash", "content": f"TOOL-OUTPUT {KEY}"},
        {"role": "assistant", "content": "Done."},
    ]


def seed(server, sid: str, messages: list[dict], title: str = "Deploy chat") -> None:
    stored = server.sessions.get(sid).stored
    stored.messages, stored.title, stored.model = messages, title, "test-model"
    server.store.save(stored)


def write_user_config() -> None:
    home().mkdir(parents=True, exist_ok=True)
    cfg = {"providers": [{"name": "p", "kind": "openai", "base_url": "http://x/v1", "api_key": PLAIN}]}
    (home() / "config.yaml").write_text(yaml.safe_dump(cfg))


async def make(tmp_path, monkeypatch, messages=None):
    server, _ = make_server(tmp_path / "a", monkeypatch)
    write_user_config()
    proj = tmp_path / "proj"
    proj.mkdir()
    sid = await new_session(server, proj)
    seed(server, sid, convo() if messages is None else messages)
    return server, sid, proj


def assert_clean(text: str) -> None:
    for secret in SECRETS:
        assert secret not in text, secret[:8]


def test_render_shows_the_turns_and_leaves_out_tool_output_thinking_and_the_system_prompt():
    session = {
        "title": "My  chat",
        "model": "m1",
        "session_id": "abc",
        "created_at": 1_700_000_000.0,
        "messages": convo(),
    }
    text, shown = render_markdown(session)
    assert text.startswith("# My chat\n") and "- Model: m1" in text and "- Session: abc" in text
    assert shown == 3 and text.count("## User") == 1
    assert text.count("## Assistant") == 1  # the answer after the tool result continues the same turn
    assert "deploy with" in text and "Running." in text and "Done." in text
    assert "> tool: bash" in text and "…" in text  # one line, its arguments cut
    for left_out in ("TOOL-OUTPUT", "HIDDEN-THOUGHT", "SYSTEM-PROMPT-TEXT", "RAW-ARGS"):
        assert left_out not in text
    assert [ln for ln in text.splitlines() if ln.startswith("> tool:")][0].count("\n") == 0


def test_the_three_names_resolve_and_help_lists_the_bundle_command_once():
    reg = build_registry()
    assert reg.get("export").name == "export"
    assert reg.get("session-export") is reg.get("database-export")
    assert reg.get("export") is not reg.get("session-export")
    assert reg.names().count("session-export") == 1 and "database-export" not in reg.names()


async def test_the_default_target_is_the_clients_clipboard_and_writes_no_file(tmp_path, monkeypatch):
    server, sid, _ = await make(tmp_path, monkeypatch)
    res = await cmd(server, "/export", sid)
    assert res["clipboard"] == res["output"]  # a client that does not know the field shows the text
    assert res["clipboard"].startswith("# Deploy chat") and "Running." in res["clipboard"]
    assert_clean(res["clipboard"])
    assert not (home() / "artifacts" / "export").exists()
    await server.close()


async def test_without_a_client_the_markdown_is_printed_not_copied(tmp_path, monkeypatch):
    server, sid, _ = await make(tmp_path, monkeypatch)
    res = await server.dispatch_command("export", "--clipboard", sid)  # no `_ctx_client`: `k3code -p`
    assert "clipboard" not in res and res["output"].startswith("# Deploy chat")
    assert_clean(res["output"])
    await server.close()


async def test_file_goes_to_the_artifact_folder_registered_private_and_never_into_the_clipboard(tmp_path, monkeypatch):
    server, sid, _ = await make(tmp_path, monkeypatch)
    res = await cmd(server, "/export --file", sid)
    out = Path(res["path"])
    assert out.parent == home() / "artifacts" / "export" and out.suffix == ".md" and "clipboard" not in res
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    assert out.read_text().startswith("# Deploy chat")
    assert_clean(out.read_text())
    assert [a.path for a in server.artifacts.list(kind="export")] == [str(out.resolve())]
    again = Path((await cmd(server, "/export --file", sid))["path"])
    assert again != out and out.exists()  # a name that is free, nothing replaced
    await server.close()


async def test_a_path_writes_that_file_instead_of_the_clipboard_and_never_replaces_one_without_force(
    tmp_path, monkeypatch
):
    server, sid, proj = await make(tmp_path, monkeypatch)
    res = await cmd(server, "/export notes/chat.md", sid)  # relative to the session's folder
    out = proj / "notes" / "chat.md"
    assert res["path"] == str(out) and "clipboard" not in res
    assert_clean(out.read_text())
    assert stat.S_IMODE(out.stat().st_mode) == 0o600

    out.write_text("KEEP")
    res = await cmd(server, f"/export {out}", sid)
    assert "exists" in res["output"] and "--force" in res["output"] and out.read_text() == "KEEP"
    res = await cmd(server, f"/export {out} --force", sid)
    assert out.read_text().startswith("# Deploy chat") and res["path"] == str(out)
    assert_clean(out.read_text())
    await server.close()


async def test_a_folder_gets_a_new_file_each_time_and_another_kind_of_path_is_refused(tmp_path, monkeypatch):
    server, sid, proj = await make(tmp_path, monkeypatch)
    folder = tmp_path / "out"
    folder.mkdir()
    one = Path((await cmd(server, f"/export {folder}", sid))["path"])
    two = Path((await cmd(server, f"/export {folder}", sid))["path"])
    assert one != two and one.parent == folder and two.parent == folder
    bundle = proj / "x.k3bundle"
    res = await cmd(server, f"/export {bundle}", sid)  # /export no longer builds a bundle
    assert "Not a .md file or a folder" in res["output"] and not bundle.exists()
    await server.close()


async def test_a_conversation_over_the_clipboard_limit_is_written_to_a_file_and_says_so(tmp_path, monkeypatch):
    server, sid, _ = await make(tmp_path, monkeypatch)
    monkeypatch.setattr(export_mod, "CLIPBOARD_MAX_BYTES", 200)
    res = await cmd(server, "/export", sid)
    assert "clipboard" not in res and res["output"].startswith("Too large for the clipboard")
    out = Path(res["path"])
    assert res["path"] in res["output"] and out.read_text().startswith("# Deploy chat")
    assert_clean(out.read_text())
    await server.close()


async def test_secrets_never_reach_the_clipboard_payload_or_the_file(tmp_path, monkeypatch):
    server, sid, proj = await make(tmp_path, monkeypatch)
    seed(server, sid, convo(), title=f"chat {GH}")
    for line in ("/export", "/export --file", f"/export {proj}/s.md"):
        res = await cmd(server, line, sid)
        blob = json.dumps(res) + (Path(res["path"]).read_text() if "path" in res else "")
        assert_clean(blob)
        assert "<redacted>" in blob
    await server.close()


async def test_a_secret_where_the_tool_call_line_is_cut_is_hidden_before_the_cut(tmp_path, monkeypatch):
    """The line keeps 120 characters of a call's arguments: cut first, a token would lose the shape that gives it
    away and its first characters would stay in the text."""
    server, sid, _ = await make(tmp_path, monkeypatch, messages=[{"role": "user", "content": "run it"}])
    args = {"command": "echo " + "a" * 90 + " " + GH}
    seed(server, sid, [{"role": "assistant", "tool_calls": [{"id": "c", "name": "bash", "arguments": args}]}])
    assert GH[:10] in json.dumps(args)[: export_mod.TOOL_SUMMARY_CHARS]  # the cut would have kept this much of it
    for line in ("/export", "/export --file"):
        res = await cmd(server, line, sid)
        blob = res["output"] + (Path(res["path"]).read_text() if "path" in res else "")
        assert "> tool: bash" in blob and GH[:10] not in blob
    await server.close()


async def test_session_exports_another_session_and_unknown_ones_are_named(tmp_path, monkeypatch):
    server, sid, proj = await make(tmp_path, monkeypatch)
    other = await new_session(server, proj)
    seed(server, other, [{"role": "user", "content": "the other conversation"}], title="Other")
    res = await cmd(server, f"/export --session {other}", sid)
    assert res["clipboard"].startswith("# Other") and "the other conversation" in res["clipboard"]
    assert "Deploy chat" not in res["clipboard"]
    assert "Unknown session: nope" in (await cmd(server, "/export --session nope", sid))["output"]
    await server.close()


async def test_usage_errors_and_an_empty_session(tmp_path, monkeypatch):
    server, sid, _ = await make(tmp_path, monkeypatch)
    for bad in ("a.md b.md", "--file --clipboard", "a.md --file"):
        assert (await cmd(server, f"/export {bad}", sid))["output"].startswith("Usage: /export")
    empty = await new_session(server, tmp_path)
    assert "Nothing to export" in (await cmd(server, "/export", empty))["output"]
    await server.close()


def test_k3code_p_export_prints_the_markdown_of_a_stored_session(tmp_path):
    k3home = tmp_path / "k3home"
    k3home.mkdir()
    (k3home / "config.yaml").write_text("permission_mode: yolo\n")
    store = SessionStore(k3home / "sessions.db")
    s = store.create(title="Stored chat", cwd=str(tmp_path))
    s.messages = [{"role": "user", "content": f"hello {KEY}"}, {"role": "assistant", "content": "hi"}]
    store.save(s)
    store.close()
    env = {k: v for k, v in os.environ.items() if not k.startswith(("K3CODE_", "GIT_"))}
    env |= {"K3CODE_HOME": str(k3home), "HOME": str(tmp_path)}
    code = "from k3code.cli import cli; cli()"
    res = subprocess.run(
        [sys.executable, "-c", code, "-p", f"/export --session {s.session_id}"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert res.returncode == 0, res.stderr
    assert res.stdout.startswith("# Stored chat") and "hello" in res.stdout and KEY not in res.stdout
