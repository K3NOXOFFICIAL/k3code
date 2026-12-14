"""``gh auth token`` that hangs must not hang the update check."""

from __future__ import annotations

import subprocess

from k3code import update


def test_github_token_gives_up_when_gh_hangs(monkeypatch):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.setattr(update.shutil, "which", lambda name: "/usr/bin/gh")
    seen: dict[str, object] = {}

    def hang(cmd, **kw):
        seen["timeout"] = kw.get("timeout")
        raise subprocess.TimeoutExpired(cmd, kw.get("timeout") or 0)

    monkeypatch.setattr(update.subprocess, "run", hang)
    assert update.github_token() is None
    assert seen["timeout"] is not None
