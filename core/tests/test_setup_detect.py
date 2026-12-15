"""The setup wizard's host probes are bounded and never raise."""

from __future__ import annotations

import subprocess

import pytest

from k3code.setup import detect


@pytest.mark.parametrize("exc", [subprocess.TimeoutExpired("git", 10), OSError("no exec")])
def test_git_probe_returns_empty_on_timeout_or_oserror(monkeypatch, exc):
    monkeypatch.setattr(detect.shutil, "which", lambda name: "/usr/bin/git")

    def run(argv, **k):
        assert k["timeout"] == 10
        raise exc

    monkeypatch.setattr(detect.subprocess, "run", run)
    assert detect._git("user.name") == ""
