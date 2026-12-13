<!-- Mirrored from K3NOXOFFICIAL/k3code Main@7b90eb32. Edit the docs in the repo, not here. -->
<!-- Source: README.md|Quick start -->

## Requirements

- **Linux** on x86_64 is the tested platform: a clean install was tested in a Fedora 44 container. aarch64 (arm64) is accepted but untested.
- **macOS** (Intel and Apple silicon) uses the same installer. It is untested; the 24/7 service and the bubblewrap sandbox are Linux-only.
- **Windows** runs k3code inside [WSL 2](https://learn.microsoft.com/windows/wsl/install). `install\install.ps1` sets up WSL with Ubuntu if needed, runs the Linux installer there and adds `k3code` and `k3` commands to Windows. Native Windows, Git Bash and Cygwin are not supported. On a real Windows machine only the scripts have run: Windows PowerShell 5.1 has parsed `install.ps1` and `uninstall.ps1` and run `install.ps1 -Help`, and the failures PowerShell 5.1 and the older WSL of Windows 10 caused are fixed (see the CHANGELOG). An install, update and uninstall through a real WSL 2 distribution have not been run; those are tested against a stand-in for `wsl.exe` on Linux (see [Status](Status)).
- You need `git`, `curl` or `wget`, a POSIX shell and network access during install. Everything else is fetched into your home directory without root, when it is not already installed:
  - [`uv`](https://docs.astral.sh/uv/), which provides Python ≥ 3.12;
  - a private Node 22, from nodejs.org and checked against its published checksums, to build and run the TUI;
  - the Go toolchain `panes/go.mod` asks for, from go.dev (the installer checks the download against the sha256 go.dev lists), to build the `k3` binary. The build then fetches the `k3` module dependencies through the Go module proxy; that module cache is deleted after the build.
- `bubblewrap` (`bwrap`), which sandboxes unattended runs on Linux, comes from your package manager. The installer installs it only when that needs no password (root or passwordless sudo); otherwise it prints the command to run (presetup repeats it after the install). `--no-install-deps` turns off that install and every toolchain download (uv, Python, Node, Go, Chromium); the packages (PyPI for the core, npm for the TUI, Go modules for the `k3` binary) are still fetched, so the install needs network access.
  - On Ubuntu 23.10+ (including 24.04 LTS) AppArmor blocks user namespaces for programs without a profile, so an installed `bwrap` still cannot sandbox. The installer and `k3code doctor` detect this (`kernel.apparmor_restrict_unprivileged_userns=1`) and print the fix: an AppArmor profile for `bwrap`, or `sudo sysctl -w kernel.apparmor_restrict_unprivileged_userns=0`.
- Optional: `systemd --user` for the 24/7 service.

## Install

If you install from a private fork or mirror, authenticate once first with `gh auth login` and `gh auth setup-git` (on Windows, do this inside WSL, where the install runs). A Windows clone made with Windows git also installs without that: when WSL cannot reach the repository and nothing is installed yet, the installer builds the checkout it runs from (as `--from-source` does).

**Linux and macOS**

```sh
git clone https://github.com/K3NOXOFFICIAL/k3code.git && cd k3code
sh install/install.sh          # the latest v* tag, or Main until a tag exists
```

On macOS, `xcode-select --install` provides `git`; the installer fetches the rest.

**Windows** (PowerShell, from a clone on Windows)

```powershell
git clone https://github.com/K3NOXOFFICIAL/k3code.git; cd k3code
powershell -ExecutionPolicy Bypass -File install\install.ps1
```

If WSL has no Linux distribution yet, `install.ps1` first runs `wsl --install -d Ubuntu`. Windows asks for administrator approval, and Ubuntu opens once in the same window so you can choose a Linux user name. If Windows asks for a restart, restart and run the installer again. After that, `install.ps1` runs `install/install.sh` in your default WSL distribution (`-Distro NAME` picks another), so the install lives in WSL under `~/.local/share/k3code/`. It then builds `k3code.exe` and `k3.exe` into `%LOCALAPPDATA%\k3code\bin` and adds that folder to your user `PATH` (`-NoModifyPath` skips that). The two are a small launcher (`install/k3launch.cs`) that hands your arguments to `wsl.exe` exactly as typed; the installer compiles it with the .NET Framework compiler that every Windows 10 and 11 has. Without that compiler it writes `k3code.cmd` and `k3.cmd` instead, and warns you, because cmd.exe re-reads their arguments: `&`, `|`, `<`, `>` or `^` inside quotes would cut a prompt short and run the rest as a cmd command. Open a new terminal and `k3code` starts in WSL, in the folder you ran it from. Every other argument goes to `install.sh` unchanged, so `--from-source`, `--ref`, `--yes`, `--minimal` and `--check` work as below. Presetup runs inside WSL too, since that is where the Linux install happens. Building from a checkout on the Windows drive is slow; cloning inside WSL and running `sh install/install.sh` there works too, but then you get no Windows commands. Uninstall with `install\uninstall.ps1` (`-Purge` also deletes your k3code data in WSL).

**All platforms**

To install from the checkout you already have, use `sh install/install.sh --from-source` (on Windows: `install\install.ps1 --from-source`).

The installer creates a versioned install under `~/.local/share/k3code/` and links `k3code` into `~/.local/bin/` (put that on your `PATH`), and links `k3` too. It never runs onboarding; it ends by telling you to run `k3code onboard`. Re-running it upgrades in place and keeps the previous version for rollback.

Useful flags: `--ref REF` (a tag, branch or commit), `--prefix DIR`, `--no-install-deps` (download no toolchains and fail or skip with hints instead; PyPI, npm and Go module packages are still fetched), `--check` (reports the platform and missing dependencies, changes nothing), `--from-bundle FILE` (imports a `k3code export`), `--minimal` (skips presetup, below), `--force` (replace a `k3code` or `k3` in `~/.local/bin` that is not this installer's link), `--allow-root` (the installer refuses root and sudo otherwise, for example for a container). Uninstall with `sh install/uninstall.sh`; it removes the versions, the links, the Chromium location and the private Node and Go (with the Go build cache and telemetry, which the installer keeps there) under `~/.local/share/k3code`, and keeps your data (`~/.k3code`, `~/.config/k3code` and `~/.config/tuios`, where `k3` writes its config on its first start) unless you pass `--purge`, which asks you to type `yes` (`--purge --yes` without asking). A k3code daemon or TUI still running from the install is listed and stopped once you type `yes` (or pass `--yes`); without a terminal and without `--yes` the uninstall stops before removing anything. The caches that uv (`~/.cache/uv`) and npm (`~/.npm`) fill are shared with your other projects, so they stay; the uninstall names the ones that exist and the command that clears each.

**Presetup** runs after the install and is on by default; it never fails the install. It checks the sandbox (`bwrap`): when it is missing, it prints the install command for your distribution and runs nothing (it asks for a `sudo` run only on an interactive terminal, never with `--yes`). It installs Chromium for the browser tool (the headless shell, about 115 MiB download and about 266 MB on disk; `K3CODE_SKIP_CHROMIUM=1` skips only this) and starts it once; when the system libraries it needs are missing (a bare Ubuntu lacks `libnss3`, `libnspr4` and `libasound2`), it names them as a warning and `k3code doctor` gives the install command. Then it prints a health subset (`k3code doctor --install`, warnings only). `--minimal` skips all of it.

## First run

```sh
k3code onboard    # first-time setup: fast (endpoint and key) or full (every step)
k3code doctor     # health checks with fix hints
k3code            # start the TUI
```

A plain interactive start with no provider configured asks once, "fast or full setup?", and does not ask again (the answer is kept in `$K3CODE_HOME/onboarding.json`). Fast asks only for an API endpoint and key (or the `claude-cli` provider), asks whether to keep a key it already finds for that provider, and checks the key against the endpoint's model list before storing it: a key the endpoint rejects is not stored (interactively it asks again, up to three keys; with `--answers` it exits 1, and `--no-probe` skips the check); each custom endpoint gets its own key variable (`K3CODE_<NAME>_API_KEY`). Run over an existing config, it puts that provider first and keeps your other providers behind it as fallbacks. Full runs the whole setup wizard. Nothing is forced: `k3code onboard` works at any time (in the TUI, `/setup` starts it; `/setup --step NAME` re-runs one wizard step), and a headless `-p` or piped run without a provider prints one hint and exits with code 78 instead of prompting.

The full wizard has 14 steps: `welcome`, `about`, `system`, `usage`, `providers`, `tiers`, `permissions`, `integrations`, `tools`, `theme`, `service`, `tour`, `project`, `summary`. It asks about you, your system, what you mainly use k3code for, your provider chain, model tiers, permissions, optional integrations (MCP, mem0, skills), the curated MCP servers (a fresh config gets the tier 1 ones from `core/src/k3code/defaults/toolset.toml`; MetaMCP and GitHub are offered), the theme, whether to install the 24/7 service, and whether to apply the setup recipes it detects for the project in the current directory. When asked for a provider key, the input is hidden and the key is saved in `~/.config/k3code/env` (mode 0600); the config only names the variable. Run one step again with `k3code setup --step NAME`.

## Maintain

```sh
k3code doctor                                    # health checks with fix hints
k3code setup --step providers                    # re-run one step (any step name above)
k3code setup --restart                           # ignore saved progress and start over
k3code setup --non-interactive --answers FILE    # unattended setup (add --no-probe to skip live provider tests; see install/answers.sample.yaml)
k3code export my.k3bundle                        # settings (secrets and configured key values redacted) and sessions
k3code import my.k3bundle                        # merge them on another machine (existing config is backed up)
k3code update --check                            # show the current and latest version
k3code update                                    # smoke-tested update; rolls back automatically if it fails
k3code update --rollback                         # switch back to the previous version
```

There is no release yet. An install built from a checkout (`install.sh --from-source`) therefore updates from that checkout: `k3code update` (also `/update` in the TUI) pulls it with `git pull --ff-only` and rebuilds whenever there is no release to fetch, including a private repository without a GitHub token. On Windows the clone is pulled with Windows git, which has your GitHub credentials. If git still cannot sign in, pull the clone yourself and run `k3code update --from-source --no-pull`. `/update now` in the TUI runs the update in the background: through `systemd-run` when the daemon is a systemd unit, otherwise (macOS, WSL without systemd) as a detached process that logs to `~/.local/share/k3code/update.log`. An install made with `install.sh --from-git` (the default) keeps no checkout: `k3code update` looks up the newest commit of the branch or tag it was installed from (`git ls-remote`) and, when there is one, rebuilds from it with that commit's own installer. An install pinned to a commit SHA stays where it is. It remembers the remote it was installed from (`install.sh --from-git <url>`), so a fork or mirror keeps updating from itself; `update.url` in `config.yaml` overrides that (and sets it for an install made before the remote was recorded).

## Three ways to run it

```sh
k3code                                   # interactive TUI
k3code -p "fix the failing test" --json  # headless: one prompt, JSON result
git diff | k3code -p "review this"       # headless: piped text follows the prompt; `-p -` reads it all from stdin
k3code daemon                            # a long-running host: sessions, schedules and automations keep running
```

A `-p` prompt whose first word is a slash command runs that command instead of asking the model: `k3code -p "/project"` prints the stored project scan (in a fresh project it says "Not scanned yet"; `k3code -p "/project rescan"` scans and stores; `k3code doctor` shows a read-only scan), and `/skills`, `/stats` and `/help` print their usual output. A command that needs a live session (`/clear`, `/compact` …) exits with an error that says so.

With a daemon running, `k3code attach <session-id>` opens the TUI on one of its sessions (find ids with `/resume`; add `--readonly` to only watch). Detach any time; the session keeps working.
