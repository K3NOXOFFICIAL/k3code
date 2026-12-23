def test_api_key_check_accepts_a_key_loaded_from_the_env_file(monkeypatch):
    """The wizard stores keys in ~/.config/k3code/env; load_config fills p.api_key from it. check_keys only looked at
    os.environ, so `k3code doctor` and the update smoke test failed in every shell that did not export the key."""
    from k3code.config import ProviderEntry, Settings
    from k3code.doctor import FAIL, OK, check_keys

    monkeypatch.delenv("SOME_PROVIDER_KEY", raising=False)
    monkeypatch.delenv("K3CODE_FAKE_PROVIDER", raising=False)
    entry = {"name": "p", "kind": "openai", "base_url": "http://p", "api_key_env": "SOME_PROVIDER_KEY"}
    have = Settings(providers=[ProviderEntry(**entry, api_key="from-env-file")])
    assert check_keys(have).status == OK
    lack = Settings(providers=[ProviderEntry(**entry)])
    assert check_keys(lack).status == FAIL


def test_sandbox_warns_when_bwrap_is_installed_but_unusable(monkeypatch):
    """bwrap present with user namespaces blocked used to report OK, while every sandboxed command failed."""
    from k3code import doctor
    from k3code.reliability import sandbox

    monkeypatch.setattr(sandbox, "bwrap_path", lambda: "/usr/bin/bwrap")
    monkeypatch.setattr(sandbox, "usable", lambda: False)
    chk = doctor.check_sandbox()
    assert chk.status == doctor.WARN
    assert chk.detail.startswith("bubblewrap is installed but unusable (user namespaces blocked?)")
    assert "unattended bash is refused" in chk.detail


def test_sandbox_is_ok_when_bwrap_is_usable(monkeypatch):
    from k3code import doctor
    from k3code.reliability import sandbox

    monkeypatch.setattr(sandbox, "bwrap_path", lambda: "/usr/bin/bwrap")
    monkeypatch.setattr(sandbox, "usable", lambda: True)
    monkeypatch.setattr(sandbox, "hidden_name_lookup_files", lambda: [])
    chk = doctor.check_sandbox()
    assert chk.status == doctor.OK and "/usr/bin/bwrap" in chk.detail


def test_ripgrep_warns_when_rg_is_missing_and_names_the_fix(monkeypatch):
    from k3code import doctor

    monkeypatch.setattr(doctor.shutil, "which", lambda name, *a, **kw: None)
    chk = doctor.check_ripgrep()
    assert chk.status == doctor.WARN and chk.name == "ripgrep"
    assert "~10x slower" in chk.detail and "cut off after 10 s" in chk.detail
    assert "install ripgrep" in chk.fix and "dnf/apt" in chk.fix and "brew" in chk.fix


def test_ripgrep_is_ok_when_rg_is_on_path(monkeypatch):
    from k3code import doctor

    monkeypatch.setattr(doctor.shutil, "which", lambda name, *a, **kw: "/usr/bin/rg" if name == "rg" else None)
    chk = doctor.check_ripgrep()
    assert chk.status == doctor.OK and "/usr/bin/rg" in chk.detail


async def test_sandbox_no_probe_still_reports_an_unusable_bwrap(monkeypatch, tmp_path):
    """--no-probe skips network probes, not the local bwrap self-test: it printed "bubblewrap at ..." as OK on a host
    where every sandboxed command fails (and so did the summary step of `setup --no-probe`)."""
    from k3code import doctor
    from k3code.config import Settings
    from k3code.reliability import sandbox

    monkeypatch.setattr(sandbox, "bwrap_path", lambda: "/usr/bin/bwrap")
    monkeypatch.setattr(sandbox, "usable", lambda: False)
    checks = {c.name: c for c in await doctor.run_checks(Settings(), probe=False, home=tmp_path)}
    assert checks["sandbox"].status == doctor.WARN
    assert checks["sandbox"].detail.startswith("bubblewrap is installed but unusable")


def test_sandbox_hint_names_the_ubuntu_apparmor_fix(monkeypatch, tmp_path):
    """Ubuntu 23.10+/24.04 blocks user namespaces for bwrap through AppArmor; the old hint ("try: bwrap --ro-bind / /
    true") was a test, not a fix."""
    from k3code import doctor
    from k3code.reliability import sandbox

    restrict = tmp_path / "apparmor_restrict_unprivileged_userns"
    monkeypatch.setattr(doctor, "_APPARMOR_USERNS", restrict)
    monkeypatch.setattr(sandbox, "bwrap_path", lambda: "/usr/bin/bwrap")
    monkeypatch.setattr(sandbox, "usable", lambda: False)
    restrict.write_text("1\n")
    chk = doctor.check_sandbox()
    assert chk.status == doctor.WARN
    assert "AppArmor" in chk.fix and "kernel.apparmor_restrict_unprivileged_userns=0" in chk.fix
    assert "/etc/apparmor.d/bwrap" in chk.fix and "userns" in chk.fix and "/usr/bin/bwrap" in chk.fix
    restrict.write_text("0\n")  # not the Ubuntu restriction: no AppArmor advice
    assert "AppArmor" not in doctor.check_sandbox().fix
    restrict.unlink()
    assert "AppArmor" not in doctor.check_sandbox().fix


async def test_doctor_warns_while_the_daemon_is_halted(tmp_path):
    """`/daemon pause` persists halt.json; doctor (also --no-probe, also while the daemon is down) said nothing."""
    from k3code import doctor
    from k3code.config import Settings
    from k3code.halt import set_halt

    before = {c.name: c for c in await doctor.run_checks(Settings(), probe=False, home=tmp_path)}
    assert before["daemon-paused"].status == doctor.OK
    set_halt(tmp_path, "/daemon pause")
    after = {c.name: c for c in await doctor.run_checks(Settings(), probe=False, home=tmp_path)}
    assert after["daemon-paused"].status == doctor.WARN
    assert "/daemon pause" in after["daemon-paused"].detail and "/daemon resume" in after["daemon-paused"].fix


async def test_check_daemon_warns_in_restart_storm_safe_mode(tmp_path):
    import asyncio

    from k3code import __version__, doctor

    sock = tmp_path / "d.sock"

    async def handle(reader, writer):
        await reader.readline()
        result = b'{"ready":true,"background_paused":true,"version":"' + __version__.encode() + b'"}'
        writer.write(b'{"jsonrpc":"2.0","id":"doctor","result":' + result + b"}\n")
        await writer.drain()
        writer.close()

    server = await asyncio.start_unix_server(handle, path=str(sock))
    try:
        chk = await doctor.check_daemon(sock)
    finally:
        server.close()
    assert chk.status == doctor.WARN and "paused" in chk.detail and "/daemon resume" in chk.fix
    assert chk.data["version"] == __version__  # the stale-daemon check still reads it


def test_sandbox_warns_when_names_cannot_resolve_inside_it(monkeypatch):
    """#137: on WSL 2 bwrap started fine, so /doctor said OK, while /etc/resolv.conf was missing in the sandbox."""
    from k3code import doctor
    from k3code.reliability import sandbox

    monkeypatch.setattr(sandbox, "bwrap_path", lambda: "/usr/bin/bwrap")
    monkeypatch.setattr(sandbox, "usable", lambda: True)
    monkeypatch.setattr(sandbox, "hidden_name_lookup_files", lambda: ["/etc/resolv.conf"])
    chk = doctor.check_sandbox()
    assert chk.status == doctor.WARN
    assert "cannot read /etc/resolv.conf" in chk.detail and "ls -l /etc/resolv.conf" in chk.fix


def test_sandbox_no_probe_runs_the_self_test_but_not_the_name_lookup_probe(monkeypatch):
    from k3code import doctor
    from k3code.reliability import sandbox

    def must_not_probe():
        raise AssertionError("--no-probe must not spawn bwrap to look up host names")

    monkeypatch.setattr(sandbox, "bwrap_path", lambda: "/usr/bin/bwrap")
    monkeypatch.setattr(sandbox, "usable", lambda: True)  # the local self-test runs with --no-probe too
    monkeypatch.setattr(sandbox, "hidden_name_lookup_files", must_not_probe)
    assert doctor.check_sandbox(probe=False).status == doctor.OK


def test_install_subset_never_fails_and_covers_browser_and_searxng(monkeypatch):
    """Warnings only: a fresh install (no providers, no daemon, no node) must still report every check as ok or warn."""
    from k3code import doctor

    monkeypatch.setattr(doctor, "check_tui", lambda: doctor.Check("tui", doctor.FAIL, "node not found", "install node"))
    checks = doctor.install_subset()
    names = {c.name for c in checks}
    assert {"browser", "searxng", "k3code-home", "disk", "tui"} <= names
    assert "providers" not in names and "daemon" not in names
    assert all(c.status in (doctor.OK, doctor.WARN) for c in checks)
    assert next(c for c in checks if c.name == "tui").status == doctor.WARN


def test_browser_check_reports_playwright_and_chromium(monkeypatch, tmp_path):
    import importlib.util

    from k3code import doctor

    monkeypatch.setenv("K3CODE_DATA", str(tmp_path / "data"))
    monkeypatch.delenv("PLAYWRIGHT_BROWSERS_PATH", raising=False)
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: None)
    assert doctor.check_browser().status == doctor.WARN
    shell_dir = tmp_path / "data" / "browsers" / "chromium_headless_shell-1" / "chrome-linux"
    shell_dir.mkdir(parents=True)
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: object() if name == "playwright" else None)
    chk = doctor.check_browser()  # the directory exists but holds no browser
    assert chk.status == doctor.WARN and "no executable browser" in chk.detail
    binary = shell_dir / "headless_shell"
    binary.write_text("#!/bin/sh\n")
    binary.chmod(0o644)  # present but not executable
    assert doctor.check_browser().status == doctor.WARN
    binary.chmod(0o755)
    chk = doctor.check_browser()
    assert chk.status == doctor.OK and "Playwright and Chromium" in chk.detail


def test_browser_check_counts_only_directories_as_chromium(monkeypatch, tmp_path):
    """A file named ``chromium*`` in the browsers dir is not a Chromium install: the check reports Chromium missing
    instead of treating the stray file as a Chromium directory."""
    import importlib.util

    from k3code import doctor

    monkeypatch.setenv("K3CODE_DATA", str(tmp_path / "data"))
    monkeypatch.delenv("PLAYWRIGHT_BROWSERS_PATH", raising=False)
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: object() if name == "playwright" else None)
    browsers = tmp_path / "data" / "browsers"
    browsers.mkdir(parents=True)
    (browsers / "chromium_stray").write_text("")  # a file, not a directory
    chk = doctor.check_browser()
    assert chk.status == doctor.WARN
    assert "Chromium is missing" in chk.detail


def test_browser_check_finds_the_headless_shell_playwright_installs(monkeypatch, tmp_path):
    """#104: Playwright 1.63 names the binary chrome-headless-shell; the check only knew chrome and headless_shell, so
    every fresh install warned 'no executable browser' and told the user to re-run an installer that skips Chromium."""
    import importlib.util

    from k3code import doctor

    monkeypatch.setenv("K3CODE_DATA", str(tmp_path / "data"))
    monkeypatch.delenv("PLAYWRIGHT_BROWSERS_PATH", raising=False)
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: object() if name == "playwright" else None)
    shell_dir = tmp_path / "data" / "browsers" / "chromium_headless_shell-1243" / "chrome-headless-shell-linux64"
    shell_dir.mkdir(parents=True)
    chk = doctor.check_browser()
    assert chk.status == doctor.WARN and "re-run the installer" not in chk.fix  # the installer keeps the directory
    assert "playwright install --force --only-shell chromium" in chk.fix
    binary = shell_dir / "chrome-headless-shell"
    binary.write_text("#!/bin/sh\n")
    binary.chmod(0o755)
    chk = doctor.check_browser()
    assert chk.status == doctor.OK and chk.data["exe"] == str(binary)


def _browser_with_tools(monkeypatch, tmp_path, ldd_out=None, apt=True, apt_knows=()):
    """An executable Chromium binary (an old-layout name) and a PATH holding only fake tools: ``ldd`` printing
    ``ldd_out`` (none when None), ``apt-get`` and ``apt-cache`` (knowing only the packages in ``apt_knows``)."""
    import importlib.util

    from k3code import doctor

    monkeypatch.setenv("K3CODE_DATA", str(tmp_path / "data"))
    monkeypatch.delenv("PLAYWRIGHT_BROWSERS_PATH", raising=False)
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: object() if name == "playwright" else None)
    shell_dir = tmp_path / "data" / "browsers" / "chromium_headless_shell-1" / "chrome-linux"
    shell_dir.mkdir(parents=True)
    binary = shell_dir / "headless_shell"
    binary.write_text("#!/bin/sh\n")
    binary.chmod(0o755)
    bindir = tmp_path / "bin"
    bindir.mkdir()
    tools = {}
    if ldd_out is not None:
        tools["ldd"] = "".join(f"echo '{ln}'\n" for ln in ldd_out)
    if apt:
        tools["apt-get"] = "exit 0\n"
        # real `apt-cache show <pkg>` prints a "Package: <name>" header and exits 0 for a package it lists, 100
        # otherwise; the mock must do the same so the output check (not just the exit code) is exercised
        tools["apt-cache"] = (
            'case "$2" in ' + "|".join(apt_knows or ("-",)) + ') echo "Package: $2"; exit 0 ;; *) exit 100 ;; esac\n'
        )
    for name, body in tools.items():
        (bindir / name).write_text("#!/bin/sh\n" + body)
        (bindir / name).chmod(0o755)
    monkeypatch.setenv("PATH", str(bindir))
    return doctor


NSPR_NSS_ALSA_MISSING = (
    "\tlinux-vdso.so.1 (0x00007ffd)",
    "\tlibnspr4.so => not found",
    "\tlibnss3.so => not found",
    "\tlibnssutil3.so => not found",
    "\tlibasound.so.2 => not found",
    "\tlibc.so.6 => /lib/x86_64-linux-gnu/libc.so.6 (0x00007f)",
)


def test_browser_check_names_the_libraries_a_chromium_binary_cannot_load(monkeypatch, tmp_path):
    """#113: the binary is there and executable but the loader cannot start it; the warning names the libraries
    and the apt packages, and does not send the user to the installer, which cannot fix it."""
    doctor = _browser_with_tools(monkeypatch, tmp_path, NSPR_NSS_ALSA_MISSING, apt_knows=("libasound2t64",))
    chk = doctor.check_browser()
    assert chk.status == doctor.WARN
    assert "cannot start" in chk.detail
    for lib in ("libnspr4.so", "libnss3.so", "libnssutil3.so", "libasound.so.2"):
        assert lib in chk.detail
    assert chk.fix == "sudo apt-get install -y libnspr4 libnss3 libasound2t64"
    assert "installer" not in chk.fix + chk.detail


def test_browser_check_picks_the_alsa_package_this_release_has(monkeypatch, tmp_path):
    """Ubuntu 24.04 renamed libasound2 to libasound2t64; older releases still ship libasound2."""
    doctor = _browser_with_tools(monkeypatch, tmp_path, ("\tlibasound.so.2 => not found",))
    assert doctor.check_browser().fix == "sudo apt-get install -y libasound2"


def test_apt_package_needs_a_listed_package_not_just_a_zero_exit(monkeypatch):
    """apt-cache show can exit 0 for "no packages found" (an empty or stale list); the t64 package is used only
    when the output actually carries its Package: header, so a zero exit with no such header keeps the plain name."""
    import subprocess

    from k3code import doctor

    # exit 0 but no Package: header (the "no packages found" case)
    monkeypatch.setattr(
        doctor.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout="No packages found\n", stderr=""),
    )
    assert doctor._apt_package("libasound2") == "libasound2"
    # a real listing carries the header
    listed = "Package: libasound2t64\nArchitecture: amd64\n"
    monkeypatch.setattr(
        doctor.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout=listed, stderr="")
    )
    assert doctor._apt_package("libasound2") == "libasound2t64"
    # a non-zero exit keeps the plain name
    monkeypatch.setattr(
        doctor.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(a, 100, stdout="", stderr=""),
    )
    assert doctor._apt_package("libasound2") == "libasound2"


def test_browser_check_sends_other_missing_libraries_to_playwright_install_deps(monkeypatch, tmp_path):
    doctor = _browser_with_tools(monkeypatch, tmp_path, ("\tlibgbm.so.1 => not found", "\tlibnss3.so => not found"))
    chk = doctor.check_browser()
    assert chk.status == doctor.WARN and "libgbm.so.1" in chk.detail
    assert chk.fix.startswith("sudo ") and "-m playwright install-deps chromium-headless-shell" in chk.fix


def test_browser_check_without_apt_names_the_libraries_only(monkeypatch, tmp_path):
    doctor = _browser_with_tools(monkeypatch, tmp_path, NSPR_NSS_ALSA_MISSING, apt=False)
    chk = doctor.check_browser()
    assert chk.status == doctor.WARN and "libnspr4.so" in chk.detail
    assert "package" in chk.fix and "libnss3.so" in chk.fix and "apt-get" not in chk.fix


def test_browser_check_is_ok_when_ldd_finds_every_library(monkeypatch, tmp_path):
    doctor = _browser_with_tools(monkeypatch, tmp_path, ("\tlibc.so.6 => /lib/x86_64-linux-gnu/libc.so.6 (0x00007f)",))
    assert doctor.check_browser().status == doctor.OK


def test_browser_check_without_ldd_cannot_tell_and_stays_ok(monkeypatch, tmp_path):
    doctor = _browser_with_tools(monkeypatch, tmp_path)
    assert doctor.check_browser().status == doctor.OK


def test_env_file_check_flags_a_loose_mode_and_export_lines(monkeypatch, tmp_path):
    from k3code import doctor

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    assert doctor.check_env_file().status == doctor.OK  # no file: nothing to say
    env = tmp_path / "k3code" / "env"
    env.parent.mkdir()
    env.write_text("K3CODE_API_KEY=fake\n")
    env.chmod(0o644)
    chk = doctor.check_env_file()
    assert chk.status == doctor.WARN and f"chmod 600 {env}" in chk.fix
    env.chmod(0o600)
    assert doctor.check_env_file().status == doctor.OK
    env.write_text("K3CODE_API_KEY=fake\nexport OMNIROUTE_API_KEY=fake\n")
    chk = doctor.check_env_file()
    assert chk.status == doctor.WARN and "rejects 'export'" in chk.detail and "line 2" in chk.detail
    assert "fake" not in chk.detail + chk.fix  # values are never echoed


def test_env_file_check_flags_a_line_without_an_equals(monkeypatch, tmp_path):
    """systemd EnvironmentFile is KEY=value per line: a line that is not a comment, not blank and holds no '=' is
    not a variable the daemon can read, so the check warns (a stray word or a half-pasted line)."""
    from k3code import doctor

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    env = tmp_path / "k3code" / "env"
    env.parent.mkdir()
    env.write_text("K3CODE_API_KEY=fake\nstray word\n\n# a comment\n")
    env.chmod(0o600)
    chk = doctor.check_env_file()
    assert chk.status == doctor.WARN and "hold no '='" in chk.detail and "line 2" in chk.detail
    # comments ("#" and ";"), blanks and "\"-continued values are fine
    env.write_text("# just a comment\n; comment\n\nK3CODE_API_KEY=fake\\\ncontinued\n")
    assert doctor.check_env_file().status == doctor.OK


def test_linger_check_warns_only_for_an_installed_unit_with_lingering_off(monkeypatch, tmp_path):
    import subprocess

    from k3code import doctor, service

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    assert doctor.check_linger().status == doctor.OK  # no unit installed
    service.unit_path().parent.mkdir(parents=True)
    service.unit_path().write_text("[Service]\n")
    monkeypatch.setattr(doctor.shutil, "which", lambda name: "/usr/bin/loginctl")
    answer = {"out": "Linger=no\n"}
    monkeypatch.setattr(
        doctor.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout=answer["out"], stderr="")
    )
    chk = doctor.check_linger()
    assert chk.status == doctor.WARN and "loginctl enable-linger" in chk.fix and "stops at logout" in chk.detail
    answer["out"] = "Linger=yes\n"
    assert doctor.check_linger().status == doctor.OK
    monkeypatch.setattr(doctor.shutil, "which", lambda name: None)  # no loginctl: cannot tell, no warning
    assert doctor.check_linger().status == doctor.OK


def test_daemon_version_check_compares_with_the_current_symlink(monkeypatch, tmp_path):
    from k3code import doctor

    data = tmp_path / "data"
    (data / "versions" / "1.2.3-src.abc").mkdir(parents=True)
    (data / "versions" / "1.2.4").mkdir()
    monkeypatch.setenv("K3CODE_DATA", str(data))
    assert doctor.check_daemon_version("1.2.3").status == doctor.OK  # no `current`: not comparable
    (data / "current").symlink_to(data / "versions" / "1.2.4")
    assert doctor.check_daemon_version(None).status == doctor.OK  # daemon not running
    assert doctor.check_daemon_version("1.2.4").status == doctor.OK
    chk = doctor.check_daemon_version("1.2.3")
    assert chk.status == doctor.WARN and "restart the daemon" in chk.fix
    (data / "current").unlink()
    (data / "current").symlink_to(data / "versions" / "1.2.3-src.abc")
    assert doctor.check_daemon_version("1.2.3").status == doctor.OK  # "<version>-src.<sha>" dirs match


def test_install_links_check_flags_a_dangling_current_and_a_missing_previous(monkeypatch, tmp_path):
    from k3code import doctor

    data = tmp_path / "data"
    (data / "versions" / "1.0.0").mkdir(parents=True)
    monkeypatch.setenv("K3CODE_DATA", str(data))
    assert doctor.check_install_links().status == doctor.OK  # nothing installed
    (data / "current").symlink_to(data / "versions" / "0.9.0")  # target does not exist
    chk = doctor.check_install_links()
    assert chk.status == doctor.WARN and "missing" in chk.detail
    (data / "current").unlink()
    (data / "current").symlink_to(data / "versions" / "1.0.0")
    assert doctor.check_install_links().status == doctor.OK
    (data / "previous").write_text("0.9.0\n")
    chk = doctor.check_install_links()
    assert chk.status == doctor.WARN and "rollback" in chk.detail
    (data / "versions" / "0.9.0").mkdir()
    assert doctor.check_install_links().status == doctor.OK


def test_install_links_check_warns_when_current_points_outside_versions(monkeypatch, tmp_path):
    """A ``current`` symlink that resolves to a directory outside ``versions/`` runs code from an arbitrary place:
    the check says so instead of reporting it installed."""
    from k3code import doctor

    data = tmp_path / "data"
    (data / "versions").mkdir(parents=True)
    outside = tmp_path / "somewhere-else"
    outside.mkdir()
    monkeypatch.setenv("K3CODE_DATA", str(data))
    (data / "current").symlink_to(outside)
    chk = doctor.check_install_links()
    assert chk.status == doctor.WARN
    assert "not in" in chk.detail and "arbitrary place" in chk.detail


async def test_check_daemon_reports_the_running_version(tmp_path):
    import asyncio

    from k3code import __version__, doctor

    sock = tmp_path / "d.sock"

    async def handle(reader, writer):
        await reader.readline()
        writer.write(
            b'{"jsonrpc":"2.0","id":"doctor","result":{"ready":true,"version":"' + __version__.encode() + b'"}}\n'
        )
        await writer.drain()
        writer.close()

    server = await asyncio.start_unix_server(handle, path=str(sock))
    try:
        chk = await doctor.check_daemon(sock)
    finally:
        server.close()
    assert chk.status == doctor.OK and chk.data["version"] == __version__


def test_searxng_check_reads_the_research_setting(monkeypatch, tmp_path):
    from k3code import doctor

    monkeypatch.setenv("K3CODE_HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    assert "not configured" in doctor.check_searxng().detail
    (tmp_path / "home" / "config.yaml").write_text("research:\n  searxng_url: https://search.example.invalid\n")
    assert "search.example.invalid" in doctor.check_searxng().detail


def test_searxng_check_warns_on_a_url_without_a_host(monkeypatch, tmp_path):
    """A ``searxng_url`` with no host (``https://``, ``not a url``, ``://x``) is not a working search endpoint: the
    check says so instead of reporting it configured."""
    from k3code import doctor

    monkeypatch.setenv("K3CODE_HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    for bad in ("https://", "not a url", "://x", "ftp://x", "http://host:port"):
        (tmp_path / "home" / "config.yaml").write_text(f"research:\n  searxng_url: {bad}\n")
        chk = doctor.check_searxng()
        assert chk.status == doctor.WARN, f"{bad!r} should warn, got {chk.status}: {chk.detail}"
        assert "not a valid http(s) URL with a host" in chk.detail


def test_doctor_install_flag_exits_zero_with_no_providers(monkeypatch):
    from click.testing import CliRunner

    from k3code.cli import cli

    result = CliRunner().invoke(cli, ["doctor", "--install"])
    assert result.exit_code == 0, result.output
    assert "browser" in result.output and "searxng" in result.output


def test_a_missing_key_behind_a_working_entry_is_a_warning_not_a_failure(monkeypatch):
    """claude-cli first, a keyless gateway as fallback: the chain still runs, so doctor must not report a failure."""
    from k3code.config import ProviderEntry, Settings
    from k3code.doctor import FAIL, WARN, check_keys

    monkeypatch.delenv("SOME_PROVIDER_KEY", raising=False)
    monkeypatch.delenv("K3CODE_FAKE_PROVIDER", raising=False)
    gateway = ProviderEntry(name="gw", kind="openai", base_url="http://gw", api_key_env="SOME_PROVIDER_KEY")
    chain = Settings(providers=[ProviderEntry(name="claude-cli", kind="claude-cli"), gateway])
    chk = check_keys(chain)
    assert chk.status == WARN and "SOME_PROVIDER_KEY" in chk.detail
    assert check_keys(Settings(providers=[gateway])).status == FAIL


async def test_a_keyless_provider_that_answers_401_is_not_reported_ok(monkeypatch):
    """Without a key doctor only probes reachability; HTTP 401 there showed as a green check."""
    from k3code import doctor
    from k3code.config import ProviderEntry, Settings

    monkeypatch.delenv("SOME_PROVIDER_KEY", raising=False)

    async def reachable(base_url, timeout=5.0):
        return True, 12.0, "HTTP 401"

    monkeypatch.setattr(doctor, "_probe_provider", reachable)
    gateway = ProviderEntry(name="gw", kind="openai", base_url="http://gw", api_key_env="SOME_PROVIDER_KEY")
    checks = await doctor.check_providers(Settings(providers=[gateway]))
    row = next(c for c in checks if c.name == "provider:gw")
    assert row.status == doctor.WARN
    assert "no key in SOME_PROVIDER_KEY" in row.detail and "setup --step providers" in row.fix


def test_the_key_count_leaves_out_claude_cli(monkeypatch):
    from k3code.config import ProviderEntry, Settings
    from k3code.doctor import OK, check_keys

    gateway = ProviderEntry(name="gw", kind="openai", base_url="http://gw", api_key_env="K", api_key="x")
    chk = check_keys(Settings(providers=[gateway, ProviderEntry(name="claude-cli", kind="claude-cli")]))
    assert (chk.status, chk.detail) == (OK, "1 key env var(s) present")
    assert (
        check_keys(Settings(providers=[ProviderEntry(name="c", kind="claude-cli")])).detail == "no provider needs a key"
    )


def test_project_check_reports_the_stacks_a_read_only_scan_finds(tmp_path):
    """A fresh uv + pnpm project read "project: none" (the trust state of a project without a config) until a TUI
    session had scanned it; doctor now scans it itself and stores nothing."""
    from k3code import doctor
    from k3code.learning import projectstate

    (tmp_path / "pyproject.toml").write_text('[project]\nname = "demo"\nversion = "0"\n')
    (tmp_path / "uv.lock").write_text("version = 1\n")
    (tmp_path / "package.json").write_text('{"name": "web"}\n')
    (tmp_path / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")
    chk = doctor.check_project(tmp_path)
    assert chk.status == doctor.OK
    assert chk.detail.startswith("stacks: python (uv), node (pnpm); no project config")
    assert chk.data["stacks"] == ["python (uv)", "node (pnpm)"]
    assert not projectstate.state_path(tmp_path).exists()


def test_doctor_project_check_survives_an_entry_the_filesystem_refuses_to_stat(tmp_path, monkeypatch):
    """`k3code doctor` from a Windows drive root crashed on `/mnt/c/swapfile.sys` (#111)."""
    from pathlib import Path

    from k3code import doctor

    (tmp_path / "swapfile.sys").write_text("")
    (tmp_path / "go.mod").write_text("module demo\n")
    real_is_dir = Path.is_dir

    def is_dir(self, *args, **kwargs):
        if self.name == "swapfile.sys":
            raise PermissionError(13, "Permission denied", str(self))  # what Python 3.12 does on DrvFs
        return real_is_dir(self, *args, **kwargs)

    monkeypatch.setattr(Path, "is_dir", is_dir)
    chk = doctor.check_project(tmp_path)
    assert chk.status == doctor.OK
    assert chk.data["stacks"] == ["go (go)"]


def test_doctor_names_chain_models_whose_context_window_is_a_guess():
    """Issue #30: an id with no models.<id>.context_window and no known family gets a hint; the others stay quiet."""
    from k3code.config import ProviderEntry, Settings
    from k3code.doctor import OK, WARN, check_context_windows

    gateway = ProviderEntry(
        name="gw",
        kind="openai",
        base_url="http://gw",
        api_key_env="K",
        models={"default": ["auto/coding-manual", "claude-sonnet-5-5"], "cheap": "set-explicitly"},
        tiers={"strong": ["gpt-4.1", "auto/coding-manual"]},
    )
    cfg = Settings(providers=[gateway], models={"set-explicitly": {"context_window": 64_000}})
    checks = check_context_windows(cfg)
    assert [(c.name, c.status) for c in checks] == [("context-window:auto/coding-manual", WARN)]
    assert "assuming 128000 tokens" in checks[0].detail
    assert "models: {auto/coding-manual: {context_window: <tokens>}}" in checks[0].fix

    cfg.models["auto/coding-manual"] = {"context_window": 1_000_000}
    assert [(c.name, c.status) for c in check_context_windows(cfg)] == [("context-window", OK)]


def test_doctor_names_alias_ids_that_prompt_cache_auto_leaves_unmarked():
    """Issue #168/4: under prompt_cache auto a relay alias id gets no cache breakpoints; doctor says how to opt in."""
    from k3code.config import ProviderEntry, Settings
    from k3code.doctor import OK, WARN, check_prompt_cache

    def entry(**kw):
        base = {"name": "gw", "kind": "openai", "base_url": "http://gw/v1", "api_key_env": "K"}
        return ProviderEntry(**{**base, "models": {"default": ["auto/coding-manual", "claude-x", "gpt-4.1"]}, **kw})

    checks = check_prompt_cache(Settings(providers=[entry()]))
    assert [(c.name, c.status) for c in checks] == [("prompt-cache:gw", WARN)]
    assert "auto/coding-manual" in checks[0].detail and "claude-x" not in checks[0].detail
    assert "gpt-4.1" not in checks[0].detail  # a known non-Claude family is not an alias
    assert "prompt_cache: on" in checks[0].fix and "cache_models" in checks[0].fix
    assert checks[0].data == {"provider": "gw", "models": ["auto/coding-manual"]}

    quiet = [
        entry(prompt_cache="on"),
        entry(prompt_cache="off"),
        entry(cache_models=["auto/*"]),
        entry(base_url="https://api.openai.com/v1"),
        entry(kind="anthropic"),
    ]
    for e in quiet:
        assert [c.status for c in check_prompt_cache(Settings(providers=[e]))] == [OK], e


def test_context_window_check_says_so_when_no_chain_models_are_configured():
    from k3code.config import ProviderEntry, Settings
    from k3code.doctor import OK, check_context_windows

    for providers in ([], [ProviderEntry(name="cli", kind="claude-cli")]):
        checks = check_context_windows(Settings(providers=providers))
        assert [(c.name, c.status, c.detail) for c in checks] == [("context-window", OK, "no chain models configured")]


def test_doctor_clears_a_providers_auth_cooldown_when_its_key_answers(monkeypatch, tmp_path):
    """A rejected key arms a 5-minute+ auth cooldown; once the key answers a doctor probe, the entry must be usable."""
    import asyncio

    from k3code import doctor
    from k3code.config import ProviderEntry, Settings
    from k3code.router.classifier import FailoverReason
    from k3code.router.cooldown import CooldownStore

    monkeypatch.setenv("K3CODE_HOME", str(tmp_path))
    path = tmp_path / "cooldowns.json"
    seed = CooldownStore(path=path)
    for _ in range(2):  # the second rejection in a row arms the cooldown
        seed.arm(FailoverReason.auth, provider="good", model="m")
        seed.arm(FailoverReason.auth, provider="bad", model="m")

    async def fake_probe_key(p):
        return p.name == "good", 5.0, "HTTP 200" if p.name == "good" else "HTTP 401: rejected"

    monkeypatch.setattr(doctor, "_probe_key", fake_probe_key)
    entries = [
        ProviderEntry(name=n, kind="openai", base_url=f"http://{n}", api_key_env="K", api_key="k")
        for n in ("good", "bad")
    ]
    asyncio.run(doctor.check_providers(Settings(providers=entries)))
    left = CooldownStore(path=path)
    assert left.reason_of(provider="good", model="m") is None
    assert left.reason_of(provider="bad", model="m") is FailoverReason.auth


def test_no_provider_check_points_at_onboard(monkeypatch, tmp_path):
    """First-run guidance names one command: an empty config told people to hand-edit config.yaml while the README,
    the installer and the headless hint all say `k3code onboard`."""
    import asyncio

    from k3code import doctor
    from k3code.config import Settings

    monkeypatch.setenv("K3CODE_HOME", str(tmp_path))
    (chk,) = asyncio.run(doctor.check_providers(Settings()))
    assert chk.status == doctor.FAIL and chk.detail == "no providers configured"
    assert "`k3code onboard`" in chk.fix
    assert "config.yaml" not in chk.fix


async def test_setup_status_reports_safe_mode_to_doctor():
    from k3code.gateway.server import GatewayServer, _setup_status

    server = GatewayServer()
    assert (await _setup_status(server, {}))["background_paused"] is False
    server.background_paused = True
    assert (await _setup_status(server, {}))["background_paused"] is True


def test_tui_hint_for_an_install_without_sources_does_not_send_you_to_a_tui_dir(monkeypatch):
    """An install keeps only tui/dist, so when its build failed or was skipped there is no `tui/` to `cd` into. The
    hint must say what works: the installer keeps a version it already built, so it needs an uninstall first."""
    from k3code import doctor
    from k3code.paths import NodeChoice

    node = NodeChoice("/fake/node", "v22.1.0", "PATH", "the node on PATH, Node >= 20")
    monkeypatch.setattr("k3code.paths.resolve_node", lambda: node)
    monkeypatch.setattr(doctor, "find_repo_root", lambda: None)
    check = doctor.check_tui()
    assert check.status == doctor.WARN
    assert "cd tui" not in check.fix
    assert "uninstall.sh" in check.fix and "install.sh" in check.fix


def test_tui_hint_for_a_source_checkout_still_builds_in_the_checkout(monkeypatch, tmp_path):
    from k3code import doctor
    from k3code.paths import NodeChoice

    (tmp_path / "tui").mkdir()
    (tmp_path / "tui" / "package.json").write_text("{}")
    node = NodeChoice("/fake/node", "v22.1.0", "PATH", "the node on PATH, Node >= 20")
    monkeypatch.setattr("k3code.paths.resolve_node", lambda: node)
    monkeypatch.setattr(doctor, "find_repo_root", lambda: tmp_path)
    check = doctor.check_tui()
    assert check.status == doctor.WARN and "npm run build" in check.fix


async def test_claude_cli_on_path_but_not_logged_in_is_a_warning(fake_claude):
    """`claude` being on PATH made doctor green; the first turn then failed 401 (issue #146)."""
    from k3code import doctor
    from k3code.config import ProviderEntry, Settings

    cfg = Settings(providers=[ProviderEntry(name="claude-cli", kind="claude-cli")])
    fake_claude("out")
    row = next(c for c in await doctor.check_providers(cfg) if c.name == "provider:claude-cli")
    assert row.status == doctor.WARN and "not logged in" in row.detail
    assert "`claude`" in row.fix and "/login" in row.fix
    for state in ("in", "old"):  # logged in, or a Claude Code that cannot say: no complaint
        fake_claude(state)
        row = next(c for c in await doctor.check_providers(cfg) if c.name == "provider:claude-cli")
        assert row.status == doctor.OK and "Claude Code CLI at" in row.detail, state
    fake_claude("out")
    row = next(c for c in await doctor.check_providers(cfg, probe=False) if c.name == "provider:claude-cli")
    assert row.status == doctor.OK  # --no-probe: claude is not run


async def test_offline_is_a_warning_not_a_failure(monkeypatch):
    """#163: no network made `k3code doctor` exit 1 even for a chain that works offline; k3code pauses by itself."""
    from k3code import doctor
    from k3code.reliability.netwatch import InternetProbeResult

    async def offline(_config):
        return InternetProbeResult(ok=False)

    monkeypatch.setattr(doctor, "default_internet_probe", offline)
    row = await doctor.check_netwatch_async()
    assert (row.status, row.detail) == (doctor.WARN, "offline")
    assert doctor.summary([row])[doctor.FAIL] == 0


async def test_skipped_probes_are_counted_as_skipped_not_ok(tmp_path):
    """#163: `--no-probe` reported the providers, the network and the daemon as ok without having looked at them."""
    import json

    from k3code import doctor
    from k3code.config import ProviderEntry, Settings

    entry = ProviderEntry(name="p", kind="openai", base_url="http://p", api_key_env="", models={"default": "m"})
    checks = await doctor.run_checks(Settings(providers=[entry]), probe=False, home=tmp_path)
    by_name = {c.name: c for c in checks}
    for name in ("provider:p", "netwatch", "daemon"):
        assert (by_name[name].status, by_name[name].detail) == (doctor.SKIP, "probe skipped"), name
    counts = doctor.summary(checks)
    assert counts[doctor.SKIP] == 3 and sum(counts.values()) == len(checks)
    report = doctor.format_report(checks)
    assert "- netwatch: probe skipped" in report and report.endswith(", 3 skipped")
    assert json.loads(doctor.to_json(checks))["summary"]["skip"] == 3


def test_readme_names_every_setup_step():
    """#163: the README said the wizard has 12 steps after `project` made it 13."""
    from pathlib import Path

    from k3code.setup.steps import STEP_NAMES

    readme = (Path(__file__).resolve().parents[2] / "README.md").read_text()
    names = ", ".join(f"`{n}`" for n in STEP_NAMES)
    assert f"The full wizard has {len(STEP_NAMES)} steps: {names}." in readme


def test_jobs_check_warns_with_the_fixes_and_never_fails(monkeypatch):
    from k3code import doctor, service

    monkeypatch.setattr(service, "jobs_prereq_warnings", lambda user=None, probe_daemon=True: [])
    assert doctor.check_jobs().status == doctor.OK
    monkeypatch.setattr(
        service,
        "jobs_prereq_warnings",
        lambda user=None, probe_daemon=True: [
            "the k3code daemon is not running (jobs run inside it): k3code service install",
            "WARNING: lingering is off. Run: loginctl enable-linger keno",
        ],
    )
    chk = doctor.check_jobs()
    assert chk.status == doctor.WARN  # a warning, not a failure: the doctor run keeps its exit code
    assert "k3code service install" in chk.detail and "loginctl enable-linger keno" in chk.detail


async def test_run_checks_includes_the_jobs_check_and_does_not_probe_the_daemon_without_probes(monkeypatch, tmp_path):
    from k3code import doctor, service

    seen = []
    monkeypatch.setattr(
        service, "jobs_prereq_warnings", lambda user=None, probe_daemon=True: seen.append(probe_daemon) or ["x"]
    )
    checks = {c.name: c for c in await doctor.run_checks(probe=False, network=False, home=tmp_path)}
    assert checks["jobs"].status == doctor.WARN and seen == [False]


def _k3d_install(tmp_path, monkeypatch, version: str, ref: str | None = None):
    """versions/<version> made current in a data dir of the test's own, without bin/k3d."""
    data = tmp_path / "data"
    root = data / "versions" / version
    root.mkdir(parents=True)
    if ref is not None:
        (root / ".ref").write_text(ref + "\n")
    (data / "current").symlink_to(root)
    monkeypatch.setenv("K3CODE_DATA", str(data))
    return root


def test_k3d_check_reports_the_sidecar_present_or_absent(monkeypatch, tmp_path):
    """Without cargo (k3server, the laptop, the Pi) the installer skips k3d: doctor warns and names rustup."""
    from k3code import doctor, paths
    from k3code import update as upd

    root = _k3d_install(tmp_path, monkeypatch, "1.0.0-src.abc1234", ref="main")
    monkeypatch.setattr(paths, "install_roots", lambda: [root])
    monkeypatch.setattr(upd, "has_cargo", lambda: False)
    chk = doctor.check_k3d()
    assert chk.status == doctor.WARN and chk.name == "k3d"
    assert "absent" in chk.detail and "k3d_unavailable" in chk.detail and "rustup" in chk.fix
    assert "k3code update" in chk.fix
    monkeypatch.setattr(upd, "has_cargo", lambda: True)
    assert "rustup" not in doctor.check_k3d().fix and "k3code update" in doctor.check_k3d().fix
    k3d = root / "bin" / "k3d"
    k3d.parent.mkdir(parents=True)
    k3d.write_text("#!/bin/sh\n")
    k3d.chmod(0o755)
    chk = doctor.check_k3d()
    assert chk.status == doctor.OK and chk.data == {"path": str(k3d)} and "present" in chk.detail


def test_k3d_fix_fits_the_install_origin(monkeypatch, tmp_path):
    """A git or source install builds k3d on `k3code update`; a release update never does, so it says to reinstall
    from source instead."""
    from k3code import doctor, paths
    from k3code import update as upd

    monkeypatch.setattr(upd, "has_cargo", lambda: True)
    origins = {"git": ("1.0.0-src.abc1234", "main", True), "source": ("1.0.0-src.abc1234", None, True)}
    origins["release"] = ("1.0.0", None, False)
    for name, (version, ref, update) in origins.items():
        root = _k3d_install(tmp_path / name, monkeypatch, version, ref)
        monkeypatch.setattr(paths, "install_roots", lambda root=root: [root])
        fix = doctor.check_k3d().fix
        assert ("k3code update" in fix) is update, (name, fix)
        from_source = "install/install.sh --from-source" in fix and "release installs never build k3d" in fix
        assert from_source is not update, (name, fix)


def test_check_vendor_warns_when_the_script_times_out(monkeypatch, tmp_path):
    import subprocess

    from k3code import doctor

    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "vendor_check.py").write_text("")
    monkeypatch.setattr(doctor, "find_repo_root", lambda: tmp_path)

    def run(argv, **k):
        raise subprocess.TimeoutExpired(argv, k["timeout"])

    monkeypatch.setattr(doctor.subprocess, "run", run)
    c = doctor.check_vendor()
    assert c.status == doctor.WARN and "timed out" in c.detail


def test_isolation_check_reports_the_tui_url_and_other_hermes_vars_together(monkeypatch):
    """The check names every Hermes env that leaks in: HERMES_TUI_GATEWAY_URL (overrides the daemon socket) AND the
    other HERMES_ vars, not only one of them — an early return used to drop the others when the TUI URL was set."""
    from k3code import doctor

    monkeypatch.setenv("HERMES_TUI_GATEWAY_URL", "unix:///tmp/x.sock")
    monkeypatch.setenv("HERMES_API_KEY", "x")
    monkeypatch.setenv("HERMES_MODEL", "y")
    chk = doctor.check_isolation()
    assert chk.status == doctor.WARN
    assert "HERMES_TUI_GATEWAY_URL" in chk.detail and "overrides the daemon socket" in chk.detail
    assert "HERMES_API_KEY" in chk.detail and "HERMES_MODEL" in chk.detail  # the others are named too
    # only the TUI URL set: one problem, no leaked list
    monkeypatch.delenv("HERMES_API_KEY")
    monkeypatch.delenv("HERMES_MODEL")
    chk = doctor.check_isolation()
    assert chk.status == doctor.WARN and "HERMES_TUI_GATEWAY_URL" in chk.detail
    # nothing set: OK
    monkeypatch.delenv("HERMES_TUI_GATEWAY_URL")
    assert doctor.check_isolation().status == doctor.OK
