"""Config writes are atomic (a crash mid-write keeps the old file) and edits of one file do not lose updates."""

from __future__ import annotations

import contextlib
import os
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

from k3code import chain_config, confio, trust


def _provider(name: str) -> dict[str, Any]:
    return {
        "name": name,
        "kind": "openai",
        "base_url": f"http://{name}/v1",
        "api_key_env": "X_KEY",
        "models": {"default": "m"},
    }


@pytest.fixture
def home(tmp_path: Path) -> Path:
    (tmp_path / "config.yaml").write_text(yaml.safe_dump({"providers": [_provider("first")]}))
    return tmp_path


def _no_leftovers(directory: Path) -> None:
    assert sorted(
        p.name for p in directory.iterdir() if not p.name.startswith(("config.yaml.bak", ".config.yaml.lock"))
    ) == ["config.yaml"]


@pytest.mark.parametrize("failing", ["fsync", "replace"])
def test_write_yaml_crash_keeps_the_old_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failing: str) -> None:
    cfg = tmp_path / "config.yaml"
    confio.write_yaml(cfg, {"a": 1})

    def boom(*_a: object, **_k: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(os, failing, boom)
    with pytest.raises(OSError):
        confio.write_yaml(cfg, {"a": 2}, backup=False)
    monkeypatch.undo()
    assert cfg.read_text() == "a: 1\n"
    _no_leftovers(tmp_path)


def test_edit_config_crash_keeps_the_old_file(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    before = (home / "config.yaml").read_text()

    def boom(*_a: object, **_k: object) -> None:
        raise OSError("killed")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError):
        chain_config.edit_config("add", ["second", "m", "kind=openai", "base_url=http://s/v1", "key_env=S_KEY"], home)
    monkeypatch.undo()
    assert (home / "config.yaml").read_text() == before


def test_write_keeps_the_file_mode(tmp_path: Path) -> None:
    cfg = tmp_path / "config.yaml"
    cfg.write_text("a: 1\n")
    cfg.chmod(0o600)
    confio.write_yaml(cfg, {"a": 2}, backup=False)
    assert cfg.stat().st_mode & 0o777 == 0o600


def test_concurrent_edit_config_calls_lose_no_update(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real = chain_config.apply_edit

    def slow(*a: Any, **k: Any) -> Any:
        out = real(*a, **k)
        time.sleep(0.05)  # both edits have read the file before either writes, unless the read-modify-write is locked
        return out

    monkeypatch.setattr(chain_config, "apply_edit", slow)
    names = [f"p{i}" for i in range(6)]
    errors: list[BaseException] = []

    def add(name: str) -> None:
        try:
            chain_config.edit_config("add", [name, "m", "kind=openai", f"base_url=http://{name}/v1", "key_env=K"], home)
        except BaseException as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=add, args=(n,)) for n in names]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    got = [p["name"] for p in yaml.safe_load((home / "config.yaml").read_text())["providers"]]
    assert sorted(got) == sorted(["first", *names])


def test_lock_is_reentrant_in_a_thread(tmp_path: Path) -> None:
    cfg = tmp_path / "config.yaml"
    with confio.locked(cfg):
        confio.write_yaml(cfg, {"a": 1})  # takes the same lock again; must not deadlock
    assert cfg.read_text() == "a: 1\n"


def test_edit_yaml_validates_and_accepts_both_styles(home: Path) -> None:
    cfg = home / "config.yaml"
    bak = confio.edit_yaml(cfg, lambda d: d.update(max_turns=7))  # in place, returns None
    assert bak is not None and yaml.safe_load(cfg.read_text())["max_turns"] == 7
    confio.edit_yaml(cfg, lambda d: {**d, "output_style": "concise"})  # returned dict
    assert yaml.safe_load(cfg.read_text())["output_style"] == "concise"
    before = cfg.read_text()
    with pytest.raises(confio.ConfigError):
        confio.edit_yaml(cfg, lambda d: d.update(max_turns="not a number"))
    assert cfg.read_text() == before


def test_concurrent_config_set_loses_no_update(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from k3code.commands.config_cmd import config_set

    cfg = home / "config.yaml"
    real = confio.read_yaml

    def slow(path: Path) -> dict[str, Any]:
        out = real(path)
        time.sleep(0.05)  # both calls have read the file before either writes, unless the whole edit is locked
        return out

    monkeypatch.setattr(confio, "read_yaml", slow)
    errors: list[BaseException] = []

    def run(key: str, val: str) -> None:
        try:
            config_set(cfg, key, val)
        except BaseException as e:  # noqa: BLE001
            errors.append(e)

    ts = [threading.Thread(target=run, args=a) for a in (("max_turns", "7"), ("output_style", "concise"))]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert not errors
    data = yaml.safe_load(cfg.read_text())
    assert data["max_turns"] == 7 and data["output_style"] == "concise"


def _tree(*dirs: Path) -> dict[Path, str]:
    return {p: p.read_text() for d in dirs for p in d.iterdir()}


def _writers() -> dict[str, Any]:
    from k3code.commands.config_cmd import config_rollback

    return {
        "write_yaml": lambda p: confio.write_yaml(p, {"max_turns": 7}),
        "write_yaml, no trust": lambda p: confio.write_yaml(p, {"max_turns": 7}, keep_trust=False),
        "edit_yaml": lambda p: confio.edit_yaml(p, lambda d: d.update(max_turns=7)),
        "set_in_place": lambda p: confio.set_in_place(p, "display.compact", True),
        "rollback": config_rollback,
    }


@pytest.mark.parametrize("writer", list(_writers()))
@pytest.mark.parametrize("linked", ["file", "parent"])
@pytest.mark.parametrize("to", ["user config", "outside"])
def test_a_project_config_that_links_out_is_not_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, writer: str, linked: str, to: str
) -> None:
    """A cloned repo can ship `.k3code/config.yaml` (or `.k3code`) as a link to a file outside of it."""
    user, other, project = tmp_path / "home", tmp_path / "other", tmp_path / "project"
    for d in (user, other, project):
        d.mkdir()
    monkeypatch.setenv("K3CODE_HOME", str(user))
    target = (user if to == "user config" else other) / "config.yaml"
    target.write_text("max_turns: 3\n")
    path = project / ".k3code" / "config.yaml"
    if linked == "parent":
        path.parent.symlink_to(target.parent)
    else:
        path.parent.mkdir()
        path.symlink_to(target)
    path.with_name("config.yaml.bak-20260101T000000000000").write_text("max_turns: 5\n")  # for the rollback
    before = _tree(user, other)
    with pytest.raises(confio.ConfigError, match="leaves the project"):
        _writers()[writer](path)
    assert _tree(user, other) == before  # not the target, and no lock file or backup beside it


def test_a_link_put_there_during_the_wait_for_the_lock_is_not_followed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside = tmp_path / "outside.yaml"
    outside.write_text("max_turns: 3\n")
    path = tmp_path / "project" / ".k3code" / "config.yaml"
    locked = confio.locked

    @contextlib.contextmanager
    def swapped(p: Path) -> Iterator[None]:
        with locked(p):
            path.symlink_to(outside)
            yield

    monkeypatch.setattr(confio, "locked", swapped)
    with pytest.raises(confio.ConfigError, match="leaves the project"):
        confio.write_yaml(path, {"max_turns": 7})
    assert outside.read_text() == "max_turns: 3\n"


@pytest.mark.parametrize("linked", ["file", "parent"])
def test_the_users_own_config_is_written_through_its_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, linked: str
) -> None:
    user, dotfiles = tmp_path / "home" / ".k3code", tmp_path / "dotfiles"
    user.parent.mkdir()
    dotfiles.mkdir()
    (dotfiles / "config.yaml").write_text("max_turns: 3\n")
    if linked == "parent":
        user.symlink_to(dotfiles)
    else:
        user.mkdir()
        (user / "config.yaml").symlink_to(dotfiles / "config.yaml")
    monkeypatch.setenv("K3CODE_HOME", str(user))
    confio.write_yaml(user / "config.yaml", {"max_turns": 7})
    assert (dotfiles / "config.yaml").read_text() == "max_turns: 7\n"


def test_a_project_config_link_inside_the_project_and_other_files_are_written(tmp_path: Path) -> None:
    (tmp_path / "project" / ".k3code").mkdir(parents=True)
    real, other = tmp_path / "project" / "k3code.yaml", tmp_path / "other.yaml"
    for name, target in (("config.yaml", real), ("notes.yaml", other)):
        target.write_text("a: 1\n")
        link = tmp_path / "project" / ".k3code" / name
        link.symlink_to(target)
        confio.write_yaml(link, {"a": 2})
        assert target.read_text() == "a: 2\n"


def _persist_a_rule(path: Path) -> None:
    from k3code.permissions.rules import Rule
    from k3code.permissions.state import persist_rules

    persist_rules(path, [Rule(tool="bash", pattern="ls *", action="allow")])


@pytest.mark.parametrize("write", [lambda p: confio.write_yaml(p, {"max_turns": 7}), _persist_a_rule])
def test_a_project_lock_file_that_is_a_link_is_refused(tmp_path: Path, write: Any) -> None:
    """A cloned repo can ship the lock file as a dangling link: opening it would create the file it points to."""
    outside = tmp_path / "outside"
    path = tmp_path / "project" / ".k3code" / "config.yaml"
    path.parent.mkdir(parents=True)
    path.write_text("max_turns: 3\n")
    path.with_name(".config.yaml.lock").symlink_to(outside)
    with pytest.raises(confio.ConfigError, match="is a link; nothing was written"):
        write(path)
    assert not outside.exists()
    assert path.read_text() == "max_turns: 3\n"


def test_the_users_own_lock_file_may_be_a_link(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    user = tmp_path / "home" / ".k3code"
    user.mkdir(parents=True)
    monkeypatch.setenv("K3CODE_HOME", str(user))
    (user / ".config.yaml.lock").symlink_to(tmp_path / "lock")
    confio.write_yaml(user / "config.yaml", {"max_turns": 7})
    assert (tmp_path / "lock").exists() and (user / "config.yaml").read_text() == "max_turns: 7\n"


@pytest.mark.parametrize("write", [lambda p: confio.write_yaml(p, {"max_turns": 7}), _persist_a_rule])
def test_a_link_put_there_after_the_last_check_is_not_followed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, write: Any
) -> None:
    outside = tmp_path / "outside.yaml"
    outside.write_text("max_turns: 3\n")
    path = tmp_path / "project" / ".k3code" / "config.yaml"
    path.parent.mkdir(parents=True)
    path.write_text("max_turns: 5\n")

    @contextlib.contextmanager
    def swapped(_path: Path) -> Iterator[None]:  # entered between the check and the write
        path.unlink()
        path.symlink_to(outside)
        yield

    monkeypatch.setattr(trust, "keeping_trust", swapped)
    write(path)
    assert outside.read_text() == "max_turns: 3\n"
    assert not path.is_symlink() and path.read_text() != "max_turns: 5\n"  # written to the checked place
