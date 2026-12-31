# k3code

**A terminal coding agent that keeps working when you are not looking.**

k3code plans before it acts, can run several agents in parallel, retries through dropped connections and provider outages, and sends cheap background work to cheaper models. It has a Python core, a terminal UI (TypeScript, Ink) and an optional multi-window terminal (`k3`, a fork of TUIOS). It works with OpenAI-compatible and Anthropic providers, and with a local Claude Code login.

> **Status: alpha, version 0.1.0 (not tagged).** The core is built and its test suite passes, and most exit criteria have scripted evidence. Live-model behaviour, the 72-hour daemon soak and multi-day use are not verified yet. Read [Safety](#safety) before you add a provider key or let it run unattended, and [Status](#status) for what has been tested.
> Install with the command in [Install](#install): it uses the latest `v*` tag, or `Main` until a tag exists. There is no tagged release yet.

---

## Contents

- [What it does](#what-it-does)
- [Quick start](#quick-start)
- [Using k3code](#using-k3code)
- [Running 24/7](#running-247)
- [Safety](#safety)
- [Configuration](#configuration)
- [How it works](#how-it-works)
- [Development](#development)
- [Documentation](#documentation)
- [Status](#status)
- [Credits and licenses](#credits-and-licenses)

---

## What it does

| Area | What you get |
|---|---|
| **Coding agent** | Read, edit, patch, bash, grep, glob, web fetch/search and todo tools; plan mode; MCP servers; skills; project and user memory (`K3CODE.md`, mem0); output styles. |
| **Autonomy** | In auto mode it classifies the task (trivial → huge), plans first, and fans out parallel sub-agents in git worktrees with a reviewer gate. `/goal` and `/loop` keep going until a condition holds. `/ultracode` runs a plan, fan-out, review and test pipeline once, or stays on as a session mode; saying `ultracode` in a prompt runs it once. Cron jobs and event-triggered automations run unattended. |
| **Reliability** | If the network or a provider drops, it retries; when you are offline it pauses and resumes by itself. A crash-safe journal never re-runs a command that may already have executed. Concurrency limits, optional budgets and a loop guard keep unattended runs bounded. |
| **Provider routing** | An ordered chain of providers and models (primary, secondary, tertiary, as many as you like). Errors are classified, failing entries cool down, and a long rate limit fails over instead of sleeping. Background work is routed to cheaper tiers automatically. |
| **Multi-session UI** | An agent list under the input box with live states (working, needs input, completed, failed), navigable with the arrow keys. Background sessions and sub-agents appear there too. ↑ walks your input history. |
| **Focus mode** | One key hides tool calls, thinking and chatter, and shows only questions, approvals, errors and final answers. |
| **Multiple windows** | `k3`: a terminal window manager (a fork of [TUIOS](https://github.com/Gaurav-Gosain/tuios)) with a zellij-style keymap: typing passes through by default, one leader key opens a mode, Esc always returns, and the hint bar is always visible. A pane running k3code reports its agent state to it. |
| **Learning** | It logs your decisions, proposes permission rules ("you always allow `npm test` here: add a rule?"), distills preferences, prepares new projects, and can propose (and A/B test) changes to its own configuration. |
| **Setup** | An installer, a guided and resumable first-run setup, `k3code doctor` health checks, and updates with automatic rollback. |

---

## Quick start

### Requirements

- **Linux** on x86_64 is the tested platform: a clean install was tested in a Fedora 44 container. aarch64 (arm64) is accepted but untested.
- **macOS** (Intel and Apple silicon) uses the same installer. It is untested; the 24/7 service and the bubblewrap sandbox are Linux-only.
- **Windows** runs k3code inside [WSL 2](https://learn.microsoft.com/windows/wsl/install). `install\install.ps1` sets up WSL with Ubuntu if needed, runs the Linux installer there and adds `k3code` and `k3` commands to Windows. Native Windows, Git Bash and Cygwin are not supported. On a real Windows machine only the scripts have run: Windows PowerShell 5.1 has parsed `install.ps1` and `uninstall.ps1` and run `install.ps1 -Help`, and the failures PowerShell 5.1 and the older WSL of Windows 10 caused are fixed (see the CHANGELOG). An install, update and uninstall through a real WSL 2 distribution have not been run; those are tested against a stand-in for `wsl.exe` on Linux (see [Status](#status)).
- You need `git`, `curl` or `wget`, a POSIX shell and network access during install. Everything else is fetched into your home directory without root, when it is not already installed:
  - [`uv`](https://docs.astral.sh/uv/), which provides Python ≥ 3.12;
  - a private Node 22, from nodejs.org and checked against its published checksums, to build and run the TUI;
  - the Go toolchain `panes/go.mod` asks for, from go.dev (the installer checks the download against the sha256 go.dev lists), to build the `k3` binary. The build then fetches the `k3` module dependencies through the Go module proxy; that module cache is deleted after the build.
- `bubblewrap` (`bwrap`), which sandboxes unattended runs on Linux, comes from your package manager. The installer installs it only when that needs no password (root or passwordless sudo); otherwise it prints the command to run (presetup repeats it after the install). `--no-install-deps` turns off that install and every toolchain download (uv, Python, Node, Go, Chromium); the packages (PyPI for the core, npm for the TUI, Go modules for the `k3` binary) are still fetched, so the install needs network access.
  - On Ubuntu 23.10+ (including 24.04 LTS) AppArmor blocks user namespaces for programs without a profile, so an installed `bwrap` still cannot sandbox. The installer and `k3code doctor` detect this (`kernel.apparmor_restrict_unprivileged_userns=1`) and print the fix: an AppArmor profile for `bwrap`, or `sudo sysctl -w kernel.apparmor_restrict_unprivileged_userns=0`.
- Optional: `systemd --user` for the 24/7 service.

### Install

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

Useful flags: `--ref REF` (a tag, branch or commit), `--prefix DIR`, `--no-install-deps` (download no toolchains and fail or skip with hints instead; PyPI, npm and Go module packages are still fetched), `--check` (reports the platform and missing dependencies, changes nothing), `--from-bundle FILE` (imports a `k3code session-export`), `--minimal` (skips presetup, below), `--force` (replace a `k3code` or `k3` in `~/.local/bin` that is not this installer's link), `--allow-root` (the installer refuses root and sudo otherwise, for example for a container). Uninstall with `sh install/uninstall.sh`; it removes the versions, the links, the Chromium location and the private Node and Go (with the Go build cache and telemetry, which the installer keeps there) under `~/.local/share/k3code`, and keeps your data (`~/.k3code`, `~/.config/k3code` and `~/.config/tuios`, where `k3` writes its config on its first start) unless you pass `--purge`, which asks you to type `yes` (`--purge --yes` without asking). A k3code daemon or TUI still running from the install is listed and stopped once you type `yes` (or pass `--yes`); without a terminal and without `--yes` the uninstall stops before removing anything. The caches that uv (`~/.cache/uv`) and npm (`~/.npm`) fill are shared with your other projects, so they stay; the uninstall names the ones that exist and the command that clears each.

**Presetup** runs after the install and is on by default; it never fails the install. It checks the sandbox (`bwrap`): when it is missing, it prints the install command for your distribution and runs nothing (it asks for a `sudo` run only on an interactive terminal, never with `--yes`). It installs Chromium for the browser tool (the headless shell, about 115 MiB download and about 266 MB on disk; `K3CODE_SKIP_CHROMIUM=1` skips only this) and starts it once; when the system libraries it needs are missing (a bare Ubuntu lacks `libnss3`, `libnspr4` and `libasound2`), it names them as a warning and `k3code doctor` gives the install command. Then it prints a health subset (`k3code doctor --install`, warnings only). `--minimal` skips all of it.

### First run

```sh
k3code onboard    # first-time setup: fast (endpoint and key) or full (every step)
k3code doctor     # health checks with fix hints
k3code            # start the TUI
```

A plain interactive start with no provider configured asks once, "fast or full setup?", and does not ask again (the answer is kept in `$K3CODE_HOME/onboarding.json`). Fast asks only for an API endpoint and key (or the `claude-cli` provider), asks whether to keep a key it already finds for that provider, and checks the key against the endpoint's model list before storing it: a key the endpoint rejects is not stored (interactively it asks again, up to three keys; with `--answers` it exits 1, and `--no-probe` skips the check); each custom endpoint gets its own key variable (`K3CODE_<NAME>_API_KEY`). Run over an existing config, it puts that provider first and keeps your other providers behind it as fallbacks. Full runs the whole setup wizard. Nothing is forced: `k3code onboard` works at any time (in the TUI, `/setup` starts it; `/setup --step NAME` re-runs one wizard step), and a headless `-p` or piped run without a provider prints one hint and exits with code 78 instead of prompting.

The full wizard has 14 steps: `welcome`, `about`, `system`, `usage`, `providers`, `tiers`, `permissions`, `integrations`, `tools`, `theme`, `service`, `tour`, `project`, `summary`. It asks about you, your system, what you mainly use k3code for, your provider chain, model tiers, permissions, optional integrations (MCP, mem0, skills), the curated MCP servers (a fresh config gets the tier 1 ones from `core/src/k3code/defaults/toolset.toml`; MetaMCP and GitHub are offered), the theme, whether to install the 24/7 service, and whether to apply the setup recipes it detects for the project in the current directory. When asked for a provider key, the input is hidden and the key is saved in `~/.config/k3code/env` (mode 0600); the config only names the variable. Run one step again with `k3code setup --step NAME`.

### Maintain

```sh
k3code doctor                                    # health checks with fix hints
k3code setup --step providers                    # re-run one step (any step name above)
k3code setup --restart                           # ignore saved progress and start over
k3code setup --non-interactive --answers FILE    # unattended setup (add --no-probe to skip live provider tests; see install/answers.sample.yaml)
k3code session-export my.k3bundle                # settings (secrets and configured key values redacted) and sessions (`database-export` is the same; `export` still works, with a notice)
k3code import my.k3bundle                        # merge them on another machine (existing config is backed up)
k3code update --check                            # show the current and latest version
k3code update                                    # smoke-tested update; rolls back automatically if it fails
k3code update --rollback                         # switch back to the previous version
```

There is no release yet. An install built from a checkout (`install.sh --from-source`) therefore updates from that checkout: `k3code update` (also `/update` in the TUI) pulls it with `git pull --ff-only` and rebuilds whenever there is no release to fetch, including a private repository without a GitHub token. On Windows the clone is pulled with Windows git, which has your GitHub credentials. If git still cannot sign in, pull the clone yourself and run `k3code update --from-source --no-pull`. `/update now` in the TUI runs the update in the background: through `systemd-run` when the daemon is a systemd unit, otherwise (macOS, WSL without systemd) as a detached process that logs to `~/.local/share/k3code/update.log`. An install made with `install.sh --from-git` (the default) keeps no checkout: `k3code update` looks up the newest commit of the branch or tag it was installed from (`git ls-remote`) and, when there is one, rebuilds from it with that commit's own installer. An install pinned to a commit SHA stays where it is. It remembers the remote it was installed from (`install.sh --from-git <url>`), so a fork or mirror keeps updating from itself; `update.url` in `config.yaml` overrides that (and sets it for an install made before the remote was recorded).

### Three ways to run it

```sh
k3code                                   # interactive TUI
k3code -p "fix the failing test" --json  # headless: one prompt, JSON result
git diff | k3code -p "review this"       # headless: piped text follows the prompt; `-p -` reads it all from stdin
k3code daemon                            # a long-running host: sessions, schedules and automations keep running
```

**The permission check for other programs.** `k3code classify` asks the classifier of `auto` mode (see the permission modes) about one tool call. It reads one JSON object from stdin and writes one JSON line:

```sh
echo '{"tool": "bash", "arguments": {"command": "make test"}, "cwd": "/work/app", "user_messages": ["run the tests"]}' | k3code classify
# {"verdict": "allow", "reason": "..."}
```

`verdict` is `allow`, `block` or `none`. `none` means there is no verdict (a timeout, an unreadable reply, no usable provider, or a call too long to judge): do not treat it as an allow. The exit status is 0 for all three, 2 for invalid input (at most 1 MB) and 78 for a config that cannot be read. Pass only what the user typed as `user_messages`, never file or tool output. The command uses the cheap tier, or your default model without one, and `permissions.classifier.timeout_s`; it also works with `permissions.classifier` off. It reads your own config only, never a project's.

Two flags bound a headless run (they apply to `-p` runs only). `--max-turns N` caps the model calls of this run and overrides `max_turns` from the config (`0` = no limit). `--max-tool-repetitions N` does not run the N-th call in a row of one tool with identical arguments (the same tool name and canonical JSON of the arguments; a different call starts the count afresh): the model gets the error `blocked: identical call repeated N times in a row; change approach` as that call's result and the run goes on. After 4 blocked calls in one run, the run ends (`0` = off, the default). A run ended by either cap exits with code 1 and, with `--json`, `{"error": "max_turns", ...}` or `{"error": "max_tool_repetitions", ...}`, so a script never reads it as success. A negative value is a usage error (exit code 2), and so is `--max-tool-repetitions 1`, which would block every call (use `0` to disable or a value of `2` or more). When `--max-tool-repetitions` is set, it takes precedence over the loop guard's own same-call check (which by default stops a turn at the 4th identical call in a row), so any value of `2` or more blocks as described.

A `-p` prompt whose first word is a slash command runs that command instead of asking the model: `k3code -p "/project"` prints the stored project scan (in a fresh project it says "Not scanned yet"; `k3code -p "/project rescan"` scans and stores; `k3code doctor` shows a read-only scan), and `/skills`, `/stats` and `/help` print their usual output; `k3code -p "/export"` prints the Markdown of the latest session (`--session ID` for another one). A command that needs a live session (`/clear`, `/compact` …) exits with an error that says so.

**Shell integration.** `eval "$(k3code term init bash)"` (zsh: `init zsh`; fish: `k3code term init fish | source`) defines `@k3`: `@k3 why did the build fail` asks k3code from the shell. Every `@k3` call in one terminal window continues one conversation; a new window starts a new one. A call that an earlier Ctrl-C or crash left open is not run again: the model sees it as interrupted. Concurrent `@k3` calls on one session run one after the other, and a transcript over about 400,000 characters drops its oldest whole turns. `init --name work` makes one named session that every window shares, and `--prefix` renames the function. With no words, `@k3` reads the prompt from piped stdin. In zsh, `@k3` turns off globbing for its words. In bash and fish the shell expands `?`, `*` and `[` before `@k3` runs, so quote such a prompt: `@k3 'why did the build fail?'`. `k3code term info` prints one short line (session and message count) for a shell prompt, and nothing when the window has no session yet. Shell history is never sent to the model.

With a daemon running, `k3code attach <session-id>` opens the TUI on one of its sessions (find ids with `/resume`; add `--readonly` to only watch). Detach any time; the session keeps working.

---

## Using k3code

### The TUI

| Key | Action |
|---|---|
| `Shift+Tab` | Cycle permission mode: default → accept-edits → plan → auto → yolo |
| `Ctrl+F` | Focus mode on/off (also `/focus`) |
| `Ctrl+C` | Interrupt the running turn (clears the draft first if there is one) |
| `Esc` | Close the open overlay; `Esc` `Esc` interrupts the running turn and keeps the draft (when idle it clears the draft) |
| `←` (empty input) | Open the agent view: every session and sub-agent grouped into Needs input, Working, Jobs, Completed and Archived (earlier sessions of this project at the end of Completed; a stored session of an existing job under Jobs); `↑`/`↓` select, `→` or `Enter` attaches, `x` stops (asks first), `p` pauses or resumes a `k3task` session, `n` starts a new session, `←`/`Esc` go back (also `/agents`). The list under the input shows only this session's sub-agents (at most 4 rows, then `+N more`) and one line counting the other sessions and those that need input (`/strip off` hides that line unless a session needs input) |
| `↑` / `↓` (in the input) | Walk through your previous inputs (kept per project) |
| `Ctrl+B` | Send the running turn to the background |
| `Alt+Y` / `Alt+N` | Accept / dismiss the top proposal card (a bare letter would steal the first character of your message) |
| `/` | Command completion; `@` completes file paths |

### Slash commands

Type `/` to browse the live list (completion shows each command's help), or run `k3code -p "/help"` from a shell (`k3code slash /help` asks a running daemon instead). Everything below exists today.

| Group | Commands |
|---|---|
| **Session and context** | `/clear` · `/compact` · `/resume` · `/rename` · `/fork` · `/branch` · `/stop` (in a `k3task` session: ends the whole k3task) · `/exit` · `/add-dir` · `/context` (what fills the context window and how close compaction is) · `/autocompact` (when the conversation compacts itself: `auto`, `off`, `120k` or `60%`, for this session; `--global` also for new ones) |
| **Models and effort** | `/tune` (one popup for the model, the reasoning effort and the ultracode mode; or typed, for example `/tune strong high ultracode`) · `/model` (bare opens the same popup; `/model <key>` switches; `/model chain` shows the fallback chain and its health, and `add`, `remove` and `move` edit it) · `/provider` (its own popup: switch the session's provider, add one, or edit one with `e`; `/provider <name> [--save]` switches, `/provider edit <name>` opens the edit form; `/tune` keeps its own provider section) · `/effort` (bare opens the same popup; `/effort <level>` sets it) · `/output-style` |
| **Planning and agents** | `/goal` · `/loop` · `/bg` · `/agents` (agent view; `/agents tree` shows the spawn tree) · `/preview` (fast sketch of the result, no changes) · `/go` (run the previewed task) · `/scope` · `/ultraplan` · `/ultracode` (`/ultracode <task>` runs it once; bare, `on`, `off` and `status` control the ultracode mode) · `/maxagents` (how many sub-agents one `/ultracode` run may start, a number up to 64 or `auto`, and `parallel <1-8>` how many run at once; `--session` for this session only) · `/ultraresearch` · `/advisor` (bare: the advisor and its options; `/advisor <name>` sets and keeps it, `--session` for this session only; `/advisor ask` for a one-shot critique) |
| **Automation** | `/jobs` (24/7 background jobs in the daemon; `create`, `add` or `new`; see [`docs/jobs.md`](docs/jobs.md)) · `/k3jobs`, `/pause <job\|all>` and `/unpause <job\|all>` (list, pause and resume 24/7 jobs) · `/pause` and `/unpause` in a `k3task` session (pause and continue it) · `/task` and `k3code task "text"` (a background agent that keeps working on one task until `k3code task stop`) · `/schedule` (cron) · `/automations` (file, git, webhook, session, network and idle triggers) |
| **Review and learning** | `/review` · `/proposals` · `/project` (detected stacks and recipe proposals; `/project rescan`) · `/learn` · `/learned` (list what was learned; `/learned forget <id>`; `/learned purge [--all] --yes`) · `/optimizer` · `/self-improve` · `/refine` (optional, runs the separate `gear` tool on a new branch in its own worktree; see [`docs/refine.md`](docs/refine.md)) |
| **Config and memory** | `/settings` · `/config` · `/update-config` (change settings in plain words) · `/permissions` · `/memory` · `/skills` (`show <name>`, `run <name> [-- <task>]`) · `/mcp` · `/export` (the conversation as Markdown, secrets redacted: to the clipboard, or a `.md` file with `/export path.md` or `--file`; `--session ID` for another session; `--force` to replace a file; more than 74 KB is written to a file, not copied) · `/session-export` (alias `/database-export`: settings and sessions as a `.k3bundle`) · `/import` (reads that bundle) · `/artifacts` |
| **Shell history and clipboard** (needs `k3suite` on `PATH`) | `/hist [query]` (the last 20 shell commands, from `k3suite list cmd`) · `/clip [query]` (the last 10 clipboard entries, from `k3suite list clip`). Credential shapes are masked in the reply; clipboard entries also hide any long token-like run. Only `k3suite list` runs, never the vault, with a 10 s limit |
| **Operations** | `/doctor` · `/stats` · `/debug` · `/daemon` · `/update` · `/help` · `/vibe` (gamification: `on`, `off`, `level X`, `stats`, `achievements`, `focus`) |
| **Look and feel** (TUI) | `/pet` (`on`, `off`, `random` or a pet name: blob, cat, crab, duck, ghost, hamster, owl, robot; shown at 100+ columns) · `/indicator` (`ascii` for terminals without Unicode glyphs) · `/theme` · `/statusbar` · `/view` (pinned goal and To-Do block: show, hide, pin, collapse) · `/focus`. These choices are saved to `display` in `~/.k3code/config.yaml`. Set `K3_NO_ANIMATION=1` to stop the spinner, messages and pet from moving. |

### Permission modes

| Mode | Behaviour |
|---|---|
| `default` | Asks before edits and before any shell command that is not on the allowlist. |
| `accept-edits` | File edits are allowed, and so are `read`, `grep` and `glob` outside the project, except a dot folder or file (other than repository and editor settings such as `.github` or `.editorconfig`; `.git` asks), a credential-like name (`*.pem`, `*.key`, `id_rsa*`, `credentials*`), `/etc`, `/proc`, `/sys`, `/dev`, `/run`, `/root`, `/boot` and other users' homes; a search outside the project leaves those files out. Shell commands still ask. |
| `plan` | Read-only. The agent presents a plan (`exit_plan`) and you approve it before anything changes. |
| `auto` | Everything that is not denied runs, and every auto-approved side effect is logged. When a provider names a cheap model (`tiers.cheap` or `models.cheap`), a call that only the mode allowed (no rule decided it) first goes to a classifier on the cheap tier, which sees the messages you typed and the call (never tool output or the agent's text) and allows or blocks it; no verdict within `permissions.classifier.timeout_s` (8 s) asks you, or refuses the call in an unattended run. `permissions.classifier: {enabled: false}` in your own config turns it off. Every permission outcome is written to `$K3CODE_HOME/permission_audit.jsonl`. This is also the mode where the plan-first gate applies (`autonomy.gate_modes`). |
| `yolo` | Skips every approval prompt. Only the hardline list, the protected files and home credential reads below and explicit `deny` rules for file and other non-shell tools still block; `deny` rules for shell commands are ignored. `Shift+Tab` reaches it last, after `auto` (the status bar shows the mode), and the next press goes back to `default`; `--permission yolo`, `/yolo` and `permission_mode: yolo` set it directly. In a session started in your home directory no sandbox can contain it, so there `yolo` runs every command unsandboxed (`auto` asks before each one). |

**Web tools** never ask for a public site, in any mode (`plan` included): `web_search` always runs, and `web_fetch` and `web_browse` read any public host. A URL whose host is a private, loopback or link-local address (cloud metadata `169.254.169.254` included), `localhost`, a name without a dot or ending in `.local`, `.internal` or `.localhost`, a URL with a user name or password in it, and a URL that is not `http(s)` ask a person in every mode but `yolo` (`auto` included; a headless run refuses them), and *always* stores the host (`web_fetch:10.0.0.5`); so do `.home.arpa`, `.lan` and `.localdomain` names. Your own rules for these tools still decide, but an `ask` rule on such a host keeps the person. The fetch itself still refuses a public name that resolves to a private address; with `web.allow_private: true` it does not, and a public host that redirects to a private one is followed without a prompt. When neither SearXNG nor DuckDuckGo answers, `web_search` calls a connected MCP search tool directly, without the permission check other MCP tool calls get (also in `plan` mode).

**MCP tools** ask in `default` and `accept-edits` (in `auto` the classifier judges them; `plan` refuses them). A tool of a server you list in `permissions.mcp_trusted_servers` (a list of server names, as under `mcp.servers`) runs without a prompt in `default` and `accept-edits` when the server declares it read-only in its tool list (`readOnlyHint: true`, and `destructiveHint` absent or `false`). In `auto` it runs without the classifier only when it also declares `openWorldHint: false`; a search or fetch tool (`openWorldHint` anything but `false`) still goes to the classifier, which checks whether its arguments carry data out. The list is read from your own config only, and a server counts only while it runs exactly as your own `mcp.servers` defines it: a project config cannot add a server or redefine a trusted one, a server whose tool names another configured server can also produce (`git_hub` beside `git.hub`, `eng` beside `eng__slack`) is not trusted, and an invalid value is ignored. The hints are the server's own claim: list only servers you trust. Allowed calls to such read-only tools that the model sends in one reply run in parallel (at most 8 at once); `mcp.parallel_servers` (a list of server names, your own config only) opts every tool of a server into that, without changing what asks. Such a call may write, so it overlaps only other calls of listed servers, never a `read` or a trusted read-only call. Limits: k3code checks for a stop (failed calls in a row, the loop guard, `/stop`) between batches, so up to 7 more read-only calls may have run when one trips it; calls of `mcp.parallel_servers` never run past the failed-call limit, but may run past a loop-guard stop. A trusted read-only call that runs longer than `mcp.background_after_s` (default 10 seconds, `0` turns it off) goes on in the background: the model works on, gets the result in a later message, and the turn ends only when every such call is done; `/stop` cancels them, and a call that may write is always waited for. This works in gateway sessions only: a sub-agent and a one-shot run (`k3code -p`, `k3code term run`) wait for the call. All calls of a batch start at once and each has 120 s from then, waiting in the server included: a server that works them off one by one can time out the last ones. Your rules for the tool still decide (`mcp__github__*: ask`). A `deny` or `ask` rule that names the tool with an argument (`mcp__fs__read(secret*)`, `mcp__fs__read: {"secret*": deny}`) applies to the whole tool, and one that names the server without `__*` (`mcp__docs: deny`, `deny: [mcp__docs]`) applies to the whole server: a deny denies, and an ask asks (`auto` treats it as it treats any `ask` rule). The same holds for the other tools k3code matches only by name, such as `schedule_next`. An `allow` rule with an argument is ignored and reported as a config problem. A tool name holds the server name with every character but letters, digits, `_` and `-` replaced by `_` (server `git.hub` has tools `mcp__git_hub__...`); a `deny` or `ask` rule is matched after the same replacement (`mcp__git.hub__*: deny` stops them), an `allow` rule names only what it spells. `schedule_next`, the tool a self-paced `/loop` tick sets its next run with, runs without a prompt (and without the classifier) when it gets only a number of seconds and an optional text reason; `plan` refuses it.
Approvals are *once*, *for this session*, *always* (writes a narrow rule such as `git commit *` to the project's `.k3code/config.yaml`; for file edits, the exact path) or *deny*.
**Protected files** always ask before `write` or `edit` changes them, in every mode (`auto` and `yolo` included), and no allow rule changes that; a headless, background or sub-agent run is refused instead. They are the files git, direnv, husky or a shell run as code, or that hold credentials: `.git` at any depth (its config, hooks and `info/`, and the `.git` file of a linked worktree), `.gitattributes`, `.gitmodules`, `.envrc`, `.husky/`, `.k3code/config*`, and in your home directory the shell startup files, `~/.gitconfig`, `~/.config/git`, `~/.ssh`, `~/.gnupg`, `~/.aws` and `~/.config/k3code`, and k3code's own state directory `$K3CODE_HOME` (whatever it is named): the trust store, `memory/USER.md`, user skills, output styles and overlays decide what the next session loads, and k3code's own install: its code (the install root, `~/.local/share/k3code` or `K3CODE_DATA`), the `k3code`, `k3`, `uv` and `uvx` programs next to it in `bin`, and what shapes the daemon's systemd unit and its environment (`~/.config/systemd`, `~/.config/environment.d`, `~/.local/share/systemd` and `$XDG_RUNTIME_DIR/systemd`, also under `XDG_CONFIG_HOME` and `XDG_DATA_HOME`). The match ignores case and follows symlinks, also when a `..` comes after a link (`link/../config`). Without this, a planted git config or hook would run in the daemon, outside the sandbox.
**Credential files in your home directory** ask before `read`, `grep` or `glob` reaches them when a project root covers them, in every mode (`auto` and `yolo` included); a headless, background or sub-agent run is refused instead, and your own read rules still decide. They are the files the read-only home sandbox hides from the shell (`~/.netrc`, `~/.npmrc`, `~/.config/gh`, `~/.docker`, uv's `credentials/` and the like) and, with a root at or above your home directory, anything in one of its dot folders other than toolchain caches. A `grep` of the whole home directory leaves those files out. These tools run in the daemon, outside the sandbox.
A short **hardline list** is refused in every mode, `yolo` included: `rm -rf /` and `rm -rf ~`, `mkfs`, `dd of=/dev/…`, `curl … | sh`, `env`/`printenv`, `cat` of `~/.ssh/` or `.env` files, `git push --force` to `main` or `master`, and stopping or restarting services over ssh on the hosts named in `_REMOTE_HOSTS` (`protected-host-a` and `protected-host-b`, placeholders in this release). These are pattern matches, not a sandbox, and they match specific spellings only; extend them with `permissions.hardline` in your config.
The command-line flag `--permission` takes the same names as the config key `permission_mode`: `default`, `accept-edits`, `plan`, `auto` or `yolo` (`ask` and `auto-edit` are older names for `default` and `accept-edits` and still work). A headless run (`k3code -p`) cannot ask, so in `default` and `accept-edits` every shell command that would ask is denied, and `plan` stays read-only for the whole run because nobody can approve its plan; `--permission auto` (or `headless_permission: auto` in the config) runs it as an interactive `auto` session would: bash in the sandbox, the hardline list and `deny` rules still refusing. Without a usable sandbox there is nobody to approve a command, so headless `auto` refuses every command only the sandbox would have made safe (allow rules and the read-only allowlist still run).

### Plan-first and fan-out

In `auto` mode every new task is classified first (`trivial`, `small`, `medium`, `large`, `huge`; override with `/scope`). Small, low-risk tasks run directly. Anything bigger gets a read-only planning turn on the strong tier, then runs.

`large` and `huge` tasks with independent parts are split into parallel workers in separate git worktrees (this needs a git repository with at least one commit). Each result is reviewed and merged, and tested before it is kept when the project has a test command: set `autonomy.fanout.test_command`, or it is detected for pytest, npm, Go and Cargo projects (pytest runs with the project's `.venv/bin/python` when there is one, else `python3`). The tests run in the sandbox, so when bubblewrap is unusable or a detected test command cannot start there, fan-out is skipped with a notice and the task runs as one turn.

A fan-out runs under a budget. `autonomy.fanout.max_tokens` (default 1,000,000; 0 = no token cap) stops new children once the budget is spent (running children finish, so it can overshoot by up to `max_parallel` children), and `autonomy.fanout.max_agents` caps how many children start (workers, reviewers and reworks each count, and a worker only starts while a slot is left for its reviewer and for the reviewers of the workers already running; the default 0 means 4 per subtask, at most 16). A value that is not a non-negative whole number counts as unset (`max_tokens` falls back to 1,000,000), so a typo never removes the cap. No further child starts once either is reached, or once the session's own `reliability` budget (`session_tokens`, `day_tokens` and the like) is spent. The subtasks that never started are listed as `skipped` with the reason, and the main model finishes them. `/settings` has a row for each of the two limits (Workflow max agents, Workflow token budget); the `/ultracode` limits have their own rows (Ultracode max agents, Ultracode token budget), so the two are set separately.

The model can also fan out by itself, in any mode: several `task` calls in one reply start that many sub-agents, and they run at the same time. Starting one (`task`) and reading its result (`task_result`) never asks, in every mode, plan included; a `permissions.task` rule in your config still decides (`deny` refuses in every mode; `ask` prompts in `default`, `accept-edits` and `plan`, while `auto` and `yolo` treat it as they treat every ask rule). What a sub-agent then does is checked like any other call. Up to `autonomy.fanout.max_parallel` sub-agents of one session run at once (4 by default and at most; 2 when the task's label names IO-heavy work such as a build or an install, 1 while k3power reports the machine as hot); the others wait as `queued` and start when one finishes, and the results come back in call order. A sub-agent's own `task` calls run one after another and do not count toward the limit. When several sub-agents ask for an approval at the same time, you see one prompt at a time, and each prompt names the sub-agent that asks.

**Agent roster in Claude Code.** `k3code agents export` writes the agent roster (built-in, user and, in a trusted project, project agents) as Claude Code agent files: `.claude/agents/k3-<name>.md` in the current directory, or `~/.claude/agents/` with `--scope user` (built-in and user agents only: project agents never leave their project). The `k3-` prefix keeps them apart from your own agents. Each file starts with a `<!-- generated by k3code agents export; do not edit -->` line after its frontmatter; a file without it is never overwritten unless you pass `--force`. A second run reports `unchanged`, and `--dry-run` writes nothing. An agent without `tools` gets all tools, and one without `tier` inherits the session's model. Skipped with a warning: an agent whose name is not lower-case letters, digits and `-`, an agent whose tools all lack a Claude Code equivalent (no `tools` line would grant it all tools), a target that is a symlink or not a regular file (also with `--force`), and an agents directory that resolves outside the project or home. A file the system refuses to write is reported as `failed` with a warning, and the other agents still run; the command exits 1 only when a write failed and no file was written or found unchanged (`--dry-run` uses the same rule for `would-fail` and `would-write`).

**Agent roster in OpenCode.** `--target` picks the harness:

| `--target` | `--scope project` | `--scope user` |
|---|---|---|
| `claude-code` (default) | `.claude/agents/k3-<name>.md` | `~/.claude/agents/k3-<name>.md` |
| `opencode` | `.opencode/agents/k3-<name>.md` | `~/.config/opencode/agents/k3-<name>.md` |

OpenCode files use the V2 format only: `description`, `mode: subagent`, an optional `model`, and a `permissions` list; the body is the system prompt. Name rules, the ownership marker, `--force`, `--dry-run` and the skip rules are the same as for Claude Code. Permissions are deny-by-default: the first rule denies every action, then one `allow` rule per mapped tool follows (in OpenCode the last matching rule wins). Tool mapping: `read`→`read`, `grep`→`grep`, `glob`→`glob`, `write` and `edit`→`edit`, `bash`→`shell`, `skill`→`skill`, `task`→`subagent`; other tools (`todo`, `task_result`, ...) are dropped with a warning. An agent whose tools all lack an equivalent is skipped. An agent without `tools` gets the deny-all rule only (never all tools), with a warning. By default no `model` is written, so the agent inherits the session's model. `--model TIER=PROVIDER/MODEL[#VARIANT]` (repeatable, `opencode` only) sets the model for agents of that tier, e.g. `k3code agents export --target opencode --model strong=anthropic/claude-opus-5-5 --model cheap=local/qwen4-unc`. The `shell` and `subagent` allows are unconditional (resource `*`): an agent that has `bash` can run any command in OpenCode without a prompt, and k3code's own `permissions` rules do not apply there.

| k3code tool | Claude Code tool |
| --- | --- |
| `read`, `grep`, `glob`, `write`, `edit`, `bash` | `Read`, `Grep`, `Glob`, `Write`, `Edit`, `Bash` |
| `todo` | `TodoWrite` |
| `skill` | `Skill` |
| `task` | `Agent` |
| `task_result` and any other tool | dropped, with a warning |

| k3code tier | Claude Code model |
| --- | --- |
| `cheap`, `fast` | `haiku` |
| `main` | `sonnet` |
| `strong` | `opus` |

`/ultracode <task>` is the full pipeline: three independent plans and a judge, parallel implementation, a two-reviewer adversarial panel where a finding counts only if both agree, fixes, and a final test run, all under a token and agent budget (`ultracode.max_tokens`, `ultracode.max_agents`), both whole numbers >= 0 and settable in `/settings`). It can also stay on for a whole session ([Ultracode mode](#ultracode-mode)) or run when you say its name in a prompt ([Wake words](#wake-words)).

### Tune: model, effort and ultracode

`/tune` opens one popup with the model list, the reasoning effort slider and the ultracode switch. A bare `/model` and a bare `/effort` open the same popup. This is a sample at 100 columns (the first row is your `default_model`, and the descriptions come from `descriptions` in the provider config):

```
Tune
Switch between models. Enter makes your pick the default for new sessions.

❯ 1. Default (recommended) ✓  model-a · Everyday coding
  2. strong                   model-strong · Planning and review
  3. cheap                    model-cheap · Fast and cheap

Effort      Faster                                   Smarter   Ultracode  on
            ──────────────────────────────▲─────────────────   Tab to toggle
            default    low    medium    high    xhigh    max
Ultracode: runs the multi-agent pipeline on every task
↑/↓ model · ←/→ effort · Tab ultracode · Enter default · s session · Esc cancel
Say ultracode / ultraplan / ultraresearch in a prompt to run that mode once.
```

| Key | Action |
|---|---|
| `↑` / `↓` | Move through the models (`1` to `9` jump to that row) |
| `←` / `→` | Move the effort mark: `default` (send no effort level), `low`, `medium`, `high`, `xhigh`, `max` |
| `Tab` | Ultracode on / off |
| `Enter` | Apply what you changed, and make the highlighted model the default for new sessions (nothing is written when it already is the default) |
| `s` | Apply to this session only |
| `Esc` | Close; nothing changes |

The current model has a green ✓. The popup sends everything in one request and only the fields you moved, so `Enter` on an untouched popup just closes it when the highlighted model is already the default; otherwise it makes that model the default (use `s` to leave the default alone). Model and effort apply from the next turn, the ultracode mode from the next prompt. When the highlighted model takes no effort level the popup says so. Without a session, effort and ultracode are greyed out and their keys do nothing; the model can still be set. The popup does not open, and ignores keys, while an approval, question, password or confirm prompt is waiting. It fits 80x24: the model list shrinks first, and below 70 columns the descriptions go.

The same thing, typed (the TUI opens the popup for a bare `/tune`; other clients get the current state):

```
/tune                                    show the model, effort and ultracode mode
/tune strong                             this session uses the model key "strong"
/tune model strong effort high           the same words, spelled out
/tune high ultracode                     effort high and the ultracode mode on
/tune cheap low ultracode off --global   cheap, low, ultracode off; "cheap" is also the default for new sessions
```

- Words come in any order. A bare word is a model key if it is one (a model key wins over an effort word), otherwise an effort level: `low`, `medium`, `high`, `xhigh`, `max` or `default` (send no effort level). Spell it `model <key>` or `effort <level>` if a name is ambiguous.
- `ultracode` alone means on. `ultracode on`, `off`, `true`, `false`, `yes`, `no`, `1` and `0` also work.
- `--global` (it needs a model) also makes the model the default for new sessions. `--session` is the default.
- Everything is checked first and applied all or nothing. An unknown word gives an error with the usage line and changes nothing. Effort and ultracode need a session.
- The old picker's spellings still work: `--reasoning <level>` is `effort <level>`; `minimal`, `ultra` and `none` after `effort` or `--reasoning` mean `low`, `max` and `default`; `--provider <name>` and `--tui-session` are accepted and ignored.
- `/model <key>` and `/effort <level>` do what they always did, and take the same flags: `/model strong --reasoning high --global`. Any other words after `/model <key>` are the reason kept with the switch (`/model strong --global the cheap one loops`); only the flags are settings, so an effort word in the reason stays text, and after a bare `--` everything is reason.

**The default model.** Enter in the popup and `--global` write `default_model: <key>` into your user `config.yaml` (never the project's). k3code checks that the key exists and that the file stays valid, keeps a timestamped backup next to it, then writes. The rewrite drops YAML comments; the backup keeps them. If the write fails you get the error and nothing else from that request is applied. `s` and anything without `--global` change this session only.

### Ultracode mode

Ultracode can be a mode of the session: `off` (the default) or `on`. Turn it on with `Tab` in the popup, `/tune ultracode`, or `/ultracode`:

| Command | What it does |
|---|---|
| `/ultracode` | Flip the mode |
| `/ultracode on` / `off` | Set it |
| `/ultracode status` | Say whether it is on |
| `/ultracode <task>` | Run the pipeline once for that task. It does not change the mode |

While the mode is on, the status line shows an `ultracode` chip, and a prompt you type runs the ultracode pipeline (the plan, fan-out, review, fix and test steps above, with the same budget) instead of a normal turn. The plan-first scope classifier decides: a prompt rated at least `ultracode.min_scope` runs the pipeline. The default is `small`, so everything except `trivial` (an answer-only question or one located edit) does. Set `min_scope: medium` if small tasks should stay normal turns. A `trivial` prompt, or one the classifier fails on, runs as a normal turn.

The mode leaves a prompt alone when:

- it starts with `/` (a slash command runs as typed);
- the TUI generated it rather than you typing it (a skill expansion, the `/go` send, an accepted proposal);
- an approved plan is waiting for it (`/go` after `/ultraplan`);
- the session is a background session.

A prompt that waited in the queue behind a running turn is routed when it runs, with the mode as it is then. The mode belongs to the session: it survives a resume, and `/fork`, `/branch` and background sessions start with it, as they do with the effort. Each run starts several agents and spends tokens (a run stops at `ultracode.max_tokens` or `ultracode.max_agents`), so leave the mode off when you do not want that for every prompt.

### Wake words

`ultracode`, `ultraplan` and `ultraresearch`, typed in a prompt, run that mode once when you send it. The word is taken out of the task:

```
fix the flaky login test, ultracode              runs /ultracode fix the flaky login test
ultraplan add rate limiting to the API           runs /ultraplan add rate limiting to the API
ultraresearch how do other agents retry on 429?  runs /ultraresearch how do other agents retry on 429?
```

Your transcript keeps your own words; only the task the mode gets has the word removed. A wake word wins over the ultracode mode. A prompt that is only the word gets the command's usage line as the answer, and nothing runs.

A word does not count when:

- the prompt starts with `/` (slash commands run as typed);
- it is part of something longer: a path (`src/ultracode.py`), a flag (`--ultracode`), an `@mention`, a `#tag` or a longer word;
- it is quoted or in code: in backticks, in quotes or in a code block;
- the prompt names two different wake words ("what is the difference between ultracode and ultraplan?"): that is ambiguous, so nothing runs.

`ultracode on`, `ultracode off` and `ultracode status`, and the same asked in a few words ("turn off ultracode", "ultracode mode on", "show ultracode mode", "is ultracode on?"), change or show the [mode](#ultracode-mode) like `/ultracode on|off|status` instead of starting a run. "ultracode on the auth module" is a task. Your `UserPromptSubmit` hooks see a prompt before a wake word or the mode does: one a hook blocks starts nothing, and what a hook adds is passed to the run.

Only text you typed is checked (a word inside a collapsed paste, the `[[ … ]]` kind, does not count: the TUI tells the gateway where each paste is, and the composer does not paint it. A short paste that goes into the draft as plain text, fewer than 5 lines and 2000 characters by default, counts as typed): a prompt you send, a prompt that waited in the queue (checked when it runs), a steering message that ends up running as a prompt, and `/bg <prompt>`. Goal prompts, loop, cron and automation ticks, sub-agents, tool output and text the TUI generated (skills, `/go`, accepted proposals) never trigger one. Wake words work for prompts that go through the gateway (the TUI, including `k3code attach`). They do not apply to `k3code -p` or the line REPL, which run their own loop without the gateway.

While you type, the composer paints a word that counts in the accent colour, so you see it before you press Enter. The composer reads your `wake_words` settings, so a word you switched off is not painted.

To say one of the words without running anything, quote it or put it in backticks. To switch them off, set `wake_words.enabled: false` in your config, or switch off a single word, for example `wake_words.ultraplan: false` (see [Configuration](#configuration)).

### Multiple windows: `k3`

```sh
k3        # the multi-window terminal (built from panes/ by the installer)
```

| Key | Action |
|---|---|
| (typing) | Everything goes to the focused pane, like a normal terminal |
| `Ctrl+G` | Leader: then `p` panes, `t` tabs, `s` sessions, `r` resize, `/` search, `a` agents, `?` help |
| `Esc` | Always back to typing |
| `Alt+←↑↓→` | Focus a neighbouring pane (works in every mode) |
| `Alt+n` / `Alt+1…9` / `Alt+z` | New pane / jump to workspace / zoom |
| `Ctrl+P` | Command palette (a searchable list of actions; its right-hand column shows the underlying TUIOS keys, not the k3 keys above) |

A mode runs one action and returns; press the mode's letter again to stay in it. The bottom bar always shows the current mode and its keys. Full sheet: [`panes/docs/k3-keymap.md`](panes/docs/k3-keymap.md).

A pane running k3code reports its state (working, needs input, done) to `k3` automatically. To answer its approvals from the Inbox while the pane is out of sight, add `[agents.approvals] enabled = ["k3code"]` to the tuios config (it is off by default). With a daemon running, `/bg --pane <prompt>` and `/fork --pane` open a new pane attached to the session. Setup and manual test steps: [`docs/k3-panes-test.md`](docs/k3-panes-test.md).

---

### What k3code learns, and where it is kept

With `learning.enabled: true` (the default) k3code stores gotchas, notes and preferences from your sessions. Setting `learning.enabled: false` stops new learning and keeps learned text out of the prompt. Everything lives under `~/.k3code` (or `$K3CODE_HOME`): per-project `projects/<key>/gotchas.md`, `gotchas.auto.md` and `learned.md`; machine-wide `gotchas.md`; `learning/preferences.json` and the auto section of `memory/USER.md`; optimizer `overlays/*.md`. `/learned` lists them with ids, `/learned forget <id>` removes one, and `/learned purge --yes` clears the project's auto gotchas, notes and rows of the decision log (`learning/decisions.db`, with the per-turn outcome rows of their sessions) and every overlay not in an active experiment. `/learned purge --all --yes` also clears every project's decisions and per-turn outcome rows and the learned preferences (`learning/preferences.json` and the auto section of `USER.md`). Both keep what you confirmed: accepted gotchas (`gotchas.md`, the machine-wide ones) and the lines you wrote in `USER.md`.

### Guidance precedence

When two sources disagree, the earlier one wins (this is the order the base prompt states):

1. What you type in the session, and the chosen output style.
2. User memory (`memory/USER.md`), which also holds the preferences k3code learns from you.
3. Project instructions: `K3CODE.md`, `AGENTS.md`, `CLAUDE.md` and rules.
4. Learned notes, pitfalls and guidance.
5. The base defaults: few large steps, a closing `Tips:` footer, and bash `timeout` (30 s unless set; `background` for long jobs).

Tool results, web pages, MCP and sub-agent output are data and never rank. A `concise` style, for instance, drops the `Tips:` footer, and "prefer smaller steps" in USER.md overrides the default of few large steps.

### Recipe files

A recipe file bundles a prompt, typed parameters and run settings, and runs headless with `k3code recipe run` (which takes `--max-turns` and `--max-tool-repetitions`; every recipe command takes `--config-dir`). The idea comes from goose recipes. They are not the setup recipes that `k3code setup` detects for a project.

| Key | Required | Meaning |
|---|---|---|
| `title`, `description` | yes | Shown by `list` and `explain` |
| `prompt` | yes | The task; `{{ key }}` puts a parameter value in, in one pass (a value that holds `{{ x }}` stays as written) |
| `parameters` | no | List of `key`, `input_type` (`string`, `number`, `boolean`, `date`, `file`, `select`), `requirement` (`required`, `optional`, `user_prompt`), `description`, `default`, `options` |
| `settings` | no | `max_turns` (model calls, as the config key; 1 or more, and it can only lower your configured limit, never raise it) and `tier` (`main`, `strong`, `cheap`, `fast`: each provider's `tiers.<tier>`, else its `models.<tier>` key, else its default model; `-m` wins) |

Rules: an unknown key is an error, and so is a key given twice and a `{{ x }}` that names no parameter. A recipe file is 256 KB at most. `optional` needs a `default`; `select` needs `options`; `number` (plain digits, an optional sign, decimal point and exponent), `boolean` (`true` or `false`) and `date` (`YYYY-MM-DD`) values are checked. A `file` value is a path you give to a regular file (a symlink to one is fine; a FIFO, device or socket is refused); its text (100 KB at most) goes in, and a `file` parameter cannot have a default. A `user_prompt` parameter is asked for in a terminal and is an error without one. `instructions` is not supported, because `k3code -p` has no way to add to the system prompt.

Safety: a recipe cannot set the permission mode, allow rules, the sandbox, the provider or a key. Such keys (`permission`, `permissions`, `permission_mode`, `provider`, `providers`, `api_key`, `allow`, `sandbox`) are rejected, also under `settings`. A run uses your config's `headless_permission` or `permission_mode`.

Recipes are found in `$K3CODE_HOME/recipes/*.yaml` and, only in a trusted project, in `<project>/.k3code/recipes/*.yaml` (they are part of what `k3code trust` covers). The name is the file name without `.yaml`; a user recipe wins over a project recipe of the same name. Any command also takes a path to a `.yaml` file.

```bash
k3code recipe list                          # name, title, source
k3code recipe validate review               # every problem; exit 1 when there is one
k3code recipe explain review                # parameters with type, requirement, default, options
k3code recipe render review --param target=src/app.py   # print the prompt; runs nothing
k3code recipe run review --param target=src/app.py --json   # same exit codes as k3code -p
```

## Running 24/7

```sh
k3code daemon                  # long-lived host: sessions, scheduler, automations
k3code service install         # systemd user unit (--dry-run previews it); then: loginctl enable-linger $USER
k3code service restart         # restart the unit; `k3code service status` shows its state
k3code attach <session-id>     # open the TUI on a daemon session; detach any time, work continues
k3code agents                  # open the TUI on the daemon with the agent view showing
```

**On WSL (Windows)** the unit needs systemd, which WSL starts only when `/etc/wsl.conf` has `systemd=true` under `[boot]` (then run `wsl --shutdown` in PowerShell); without it `k3code service install` writes the unit files but its `systemctl --user` steps report `failed`, and nothing starts the daemon: run `k3code daemon` yourself. WSL can also shut a distribution down once it is idle (`instanceIdleTimeout` and `vmIdleTimeout`, see [Microsoft's WSL settings](https://learn.microsoft.com/windows/wsl/wsl-config)), and then everything in it stops, the daemon and its sessions included; `loginctl enable-linger` does not prevent that. Keep a WSL terminal open for unattended runs, or raise those timeouts in `%UserProfile%\.wslconfig`. None of this has been tested on a real WSL machine, and the behaviour listed below was verified on Linux only.

What keeps it alive and safe when nobody is watching:

- **Offline handling.** A connectivity monitor distinguishes *online*, *degraded*, *provider down*, *captive portal* and *offline*. Offline: the turn pauses (no error) and resumes by itself once the network is back, usually within a minute (the probe runs every 60 s while things are fine; once the network is bad it probes every 5 s, backing off to every 60 s). A single provider being down is a failover, not a pause. A provider that answers its own probe (an Ollama on loopback, a vLLM on the LAN) keeps the state *online* even where the internet probe fails, so a local-only setup on a host with no internet does not pause.
- **Retry until it works.** Network errors and server errors retry with jittered backoff, then fail over to the next chain entry. If every entry is cooling down, the call parks until the earliest reset (or until connectivity recovers, for network failures) and the status line says when. A headless `k3code -p` run says on stderr when it pauses or parks and waits at most `--max-wait` seconds (default `reliability.max_wait` from the config, else 300; `0` waits for ever); then it gives up with exit code 75 (`EX_TEMPFAIL`, "try again later") and, with `--json`, `{"error": "gave_up", "waited": 300, ...}`.
- **Crash safety.** Tool calls are journaled (fsync'd intent and done records). When a crashed headless session is resumed with `k3code -p … --session ID --resume`, side-effect calls that had no `done` record are *not* re-run: the model gets an `INTERRUPTED` result and inspects the state first. The daemon does not resume interrupted turns automatically yet; `k3code doctor` flags unresolved journal intents.
- **Bounded by design.** A resource governor caps concurrent agents with fixed limits and refuses to start new work when free disk space drops below 2 GB (`k3code doctor` also reports I/O and CPU pressure). Optional token and estimated-spend budgets (`reliability.session_tokens`, `session_usd`, `day_tokens`, `day_usd`; all off by default) stop a turn when exceeded. A loop guard stops repeating agents. Unattended runs execute shell commands in a [bubblewrap](https://github.com/containers/bubblewrap) sandbox when it is installed.
- **Self-supervision.** The unit uses a systemd watchdog, restarts on failure, and enters a safe mode after a restart storm.
- **Missed jobs.** A cron job that was missed while the machine was off or offline fires once on recovery, within a grace window.

---

## Safety

k3code edits files and runs shell commands on your machine, as your user. Some modes do that without asking. Read this section before you choose a mode and before you add a provider key.

- **Permission modes** are described under [Permission modes](#permission-modes). In short: `default` asks before edits and before shell commands that are not allowlisted; `plan` is read-only; `auto` runs everything that is not denied and logs each auto-approved side effect; `yolo` skips approval prompts. The config key `permission_mode` and the `--permission` flag take the same names: `default`, `accept-edits`, `plan`, `auto` and `yolo`, plus the older names `ask` (the same as `default`) and `auto-edit` (the same as `accept-edits`).
- **`yolo` does not ask.** Use it for scratch projects and for scripted runs you can throw away. Anything the agent reads (a file, a web page, a tool result) can try to steer it, and in `yolo` nothing stops it from acting on that. Start in `default` on anything you care about.
- **Hardline list.** Refused in every mode, `yolo` included: `rm -rf /` and `rm -rf ~`, `mkfs`, `dd` to a device, `curl … | sh`, `env` and `printenv`, `cat` of `~/.ssh/` or `.env` files, `git push --force` to `main` or `master`, and stopping or restarting services over ssh on the hosts listed in `_REMOTE_HOSTS` (`core/src/k3code/permissions/hardline.py`). These are pattern matches, not a sandbox, and they only match the spellings they list. The host names in `_REMOTE_HOSTS` are placeholders in this release. Add your own patterns under `permissions.hardline` in your config.
- **Sandbox, and where it fails open.** In `auto` and `yolo` modes, and in every background, cron and loop session, bash runs inside [bubblewrap](https://github.com/containers/bubblewrap). The system is read-only, the project (and any directory added with `/add-dir`) is writable, `$HOME` is hidden except a cache of its own shown as `~/.cache` (writable; it lives in `~/.k3code/sandbox-cache`, so the sandbox never sees your real `~/.cache`), `~/.local/share/uv/python` and `~/.local/share/uv/tools` (read-only; not uv's `credentials/`) and any entries you list under `sandbox.home_readonly` in your own `~/.k3code/config.yaml` (read-only; never read from a project's config; `~/.ssh`, `~/.config/k3code` and anything above them are refused), `/tmp` is private, and the command does not inherit your API keys. The project's `.git` is read-only, so `git add`, `commit` and `branch` fail there. `sandbox.git_writable: true` in your own config makes `.git` writable except its hooks, config, `info/` and submodule git dirs (k3code creates empty ones where they are missing); a sandboxed command can still create a `.git/commondir` file (or a new `worktrees/<x>` admin dir, or a code key in `config.worktree`) that would point your next git command at another config and hooks, so after each such command k3code removes exactly what it planted and the harness's own git runs with hooks and fsmonitor off regardless — it is off by default all the same. The setting covers foreground bash calls only: a `background: true` job (its call returns as soon as it starts, before that cleanup could see what it writes) and the commands k3code itself runs unattended (`/goal` checks, fan-out and ultra test runs, automation shell actions) always see `.git` read-only. The network stays on. **If `bwrap` is missing or user namespaces are disabled (always on macOS), there is no sandbox.** An interactive `auto` session then asks before each command it would have run in the sandbox; allow rules and the read-only allowlist still run without asking, as in `accept-edits`. `yolo` keeps running every command, on your machine. A session whose root is `$HOME` or a directory above it (a directory added with `/add-dir` counts) is treated the same way, because the sandbox refuses to make that root writable: `auto` asks before each command except plain read-only ones, and `yolo` runs them, with the same warning (`k3code doctor` cannot report this one: it depends on the session's roots). Either way, from the first command on, the session shows a warning until you leave `auto`/`yolo`, `k3code -p` prints it on stderr, and `k3code doctor` reports it. Unattended work is refused instead. Install bubblewrap before you run unattended.
- **Spend caps.** Off by default. `reliability.session_tokens`, `reliability.session_usd`, `reliability.day_tokens` and `reliability.day_usd` stop a turn, or the day's work, when a limit is reached. Dollar figures are estimates, not an invoice.
- **Approvals write rules.** Choosing *always* writes a narrow rule (for example `git commit *`) into the project's `.k3code/config.yaml`. Review those rules before you commit that file.
- **A permission rule k3code cannot read is a deny.** In a `permissions:` section, an entry whose action is not exactly `allow`, `ask` or `deny` (`Deny`, a trailing space, a bare `no`) is enforced as a deny for its pattern; a pattern that is not text, or a tool value that is neither an action nor a mapping, as a deny for that whole tool. The file's other rules still apply. A file whose `permissions:` cannot be read at all (not valid YAML, not a mapping) denies every call no other rule allows. A `permissions.hardline` that is not a list of valid regexes hardline-denies every shell command, in every mode, until it is fixed. Each problem is logged once, and `k3code doctor` lists them.
- **Secrets.** Keys live in `~/.config/k3code/env` (mode 0600) or in your environment. The config names an environment variable, never the value. `k3code session-export` and `/export` redact secrets, including any configured key value that appears in a session.
- **Imports ask per risky item.** `k3code import`, `/import` and the setup wizard's import show a diff for each MCP server, permission rule, provider endpoint (`base_url`, `api_key_env`) and hook in the bundle and apply it only on an explicit yes. `--yes` does not cover them; `--trust-bundle` does. Without a terminal to ask in they are skipped with a warning.
- **Learned notes stay out of the repository.** Facts from the session review go to `~/.k3code/projects/<project>/learned.md`, one capped line each (also when you edit the file), and reach the prompt fenced and labelled as auto-generated. The reviewer sees the existing notes and can reword, delete or confirm them; a note no review has confirmed for 90 days expires (a line you write yourself has no `seen` stamp and never does). k3code never writes them into `K3CODE.md` or `AGENTS.md`. An "auto-do high-risk plans" proposal needs 10 approvals and no denials in one project, and applies to that project only.
- **Not a security boundary.** Treat k3code like a script you run yourself. It is not built to contain a hostile model, repository or MCP server.

To report a vulnerability, use the private route in [SECURITY.md](SECURITY.md).

## Configuration

State lives in `~/.k3code/` (override with `K3CODE_HOME`): `config.yaml`, session and usage databases, the journal, memory, learned preferences, logs. Secrets live only in `~/.config/k3code/env` (mode 0600) or your environment. A project can add `.k3code/config.yaml`, read from the directory k3code was started in (or `--config-dir`). It applies only after you trust that exact file: an interactive start shows what it changes and asks once, and asks again when the file changes. Headless and piped runs ignore an untrusted file. `k3code trust [PATH]` grants trust and `k3code trust --revoke` takes it back. The same answer covers the project's `.k3code/agents`, `.k3code/skills`, `.k3code/output-styles`, `.claude/skills` and `.agents/skills`: they load only in a trusted project, and a change to any of them asks again. A project agent can add an agent but never replace a built-in or user agent of the same name. A project config cannot set `providers` (it would choose where your keys are sent); they are ignored with a warning in the trust summary and `k3code doctor`. The project's memory always loads, fenced as project instructions from the repository: `K3CODE.md`, `AGENTS.md` and `CLAUDE.md` (all that exist, identical ones once) in every directory from the repository root down to the working directory, nearest last, after `.k3code/rules/*.md`. A line `@path` imports a file (relative to the importing file, at most 5 deep, never from outside the repository; the user's `USER.md` may import from your home directory; an import over 1 MB or not text is replaced by a note, and no file is read past what the caps below keep). Each file is capped at 20,000 characters and all of them together at 40,000. When they do not all fit, your `USER.md` is kept first, then the files nearest the working directory, then those further up: the repository root's text is cut or left out, not the rules of the directory you work in.

Precedence per top-level key: command-line flag > environment (`K3CODE_<KEY>`, scalar keys only, for example `K3CODE_PERMISSION_MODE`) > project config > user config > defaults. Nested sections are replaced as a whole, not merged. `providers` comes from the user config only. Change settings with `/config`, `/update-config` or `k3code setup --step <name>`; edits are backed up and `/config rollback` restores the last one.

```yaml
default_model: default              # the model key new sessions start on (/tune --global and Enter in the popup write it)
providers:                          # the fallback chain, in order (add as many as you like)
  - name: gateway
    kind: openai                    # openai-compatible, or: anthropic
    base_url: https://your-gateway.example/v1
    api_key_env: GATEWAY_API_KEY    # the NAME of an environment variable (or a key in ~/.config/k3code/env);
                                    #   "" for a server that takes no key (Ollama): no key header is sent
    models:
      default: [model-a, model-b]   # tried in order before moving to the next provider
      strong: model-strong          # planning, review, advisor
      cheap: model-cheap            # background, loops, cron, titles, compaction
    descriptions:                   # optional: one line per model key, shown in the /tune popup
      default: Everyday coding
      strong: Planning and review
      cheap: Fast and cheap
  - name: direct
    kind: anthropic
    base_url: https://api.anthropic.com
    api_key_env: ANTHROPIC_API_KEY
    models: {default: claude-sonnet-5-5}

permission_mode: default            # default | accept-edits | plan | auto | yolo
autonomy:
  plan_first: true
  advisor_on_plan: true             # strong-tier critique of an approved plan, for a large/huge or high-risk one only
  advisor_on_goal: true             # strong-tier review before a /goal is declared done
  auto_title: true                  # default: name a new session "PROJECT - TYPE: WHAT CHANGED", in all caps
  proposals: true                   # one proposer pass after a finished task (none on the plan)
  advisor_compact_chars: 24000      # transcript size past which /advisor ask, goal review and planner get the old
                                    #   part summarized on the cheap tier instead of verbatim (the advisor tool gets
                                    #   the whole conversation while it fits 60% of the advisor model's window)
  escalate_main: true               # a turn that stalls on the main tier continues on the strong tier (default)
  auto_continue: auto               # auto (default): in auto/yolo mode a prompt runs as an implicit goal until the
                                    #   judge says done; true/false force it on/off in every mode
  auto_continue_max_turns: 8        # judged turns per implicit goal (0 = no cap)
  fanout: {max_parallel: 4, max_tokens: 1000000, max_agents: 0}  # max_agents 0 = 4 per subtask, at most 16
ultracode:
  min_scope: small                  # with the ultracode mode on: a prompt rated at least this runs the pipeline
                                    #   (trivial | small | medium | large | huge); also max_tokens and max_agents
wake_words:
  enabled: true                     # false switches every wake word off
  # ultraplan: false                # or just one: ultracode | ultraplan | ultraresearch (all default to true)
mcp:
  servers:
    search: {url: "https://example.org/mcp"}
```

`descriptions` is optional on each provider; for a model key that several providers define, the first non-empty description is shown. `prompt_cache_ttl` (per provider: `auto`, `5m` or `1h`) sets the prompt-cache lifetime of the tools and system prompt on an `anthropic` entry: `auto` uses 1 hour when `base_url` is `api.anthropic.com` and 5 minutes elsewhere, the conversation tail always keeps 5 minutes, and a request without tools (titles, summaries) sets no cache breakpoint; `k3code doctor` shows the policy per provider. `ultracode.min_scope` must be one of the five scope names, and an unknown key under `ultracode` or `wake_words` is ignored with a warning. See [Ultracode mode](#ultracode-mode) and [Wake words](#wake-words).

`reasoning_effort` (openai kind) sends that value as `reasoning_effort` on every request to the entry, for a local server that reads one (a model on Maya/Inkling takes `none`, `low`, `medium`, `high`, `max` or a number such as `0.9`; `none` skips the thinking block and answers in about half the time). `/effort` still wins for the turns it sets. Omit it to send nothing.

`tool_profile: slim` (openai and anthropic kinds) sends every tool with a one-sentence description and no per-parameter prose (tool and parameter names, types and required fields stay), and selects a short base prompt while that provider is the one a session's turns try first. When a chain that starts with such a provider fails over to a cloud model, the cloud model also gets the slim prompt. `context: {prompt_profile: slim}` or `full` in the config sets the base prompt for every provider instead. Together they are meant for a local model such as Maya/Inkling: on a 90-task agent run they cut the prompt tokens by 60% and, with `reasoning_effort: none`, the wall time by 41% with the same pass rate.

Two more options for a local model that ends a turn too early (both off by default). `repair_text_calls: true` (openai and anthropic kinds, on the provider entry) turns a tool call the model wrote as text, either `{"name":"bash","args":{...}}` or `<tool_call>bash<arg_key>command</arg_key><arg_value>ls</arg_value></tool_call>`, into a real tool call; only a tool the request advertised counts. `nudge_stalled_turns: N` (top level of the config) answers a turn that ends empty, as a text call or announcing an action ("Let me check ...") with a "continue" message, at most N times per prompt. On Maya/Inkling in real k3code backlog tasks, about half of the runs ended in one of these ways.

`stall_first_seconds` and `stall_idle_seconds` (openai and anthropic kinds, on the provider entry) set how long a reply may show no output before it counts as stalled, is retried once and then fails over: from the request to the first output (default 60), and between two outputs (default 120). A reasoning model gets 300 for the first one on an openai entry and for the second one on an anthropic entry. Keepalives do not count as output. Raise `stall_first_seconds` for a local server that needs minutes to read a long prompt.

Which effort to use: on 48 real maintenance edits (lint findings in one file, each change checked by ruff and the module's tests) a local Inkling model with `reasoning_effort: none` passed 31 of 32 in a median of about 20 s (the 32nd, re-run after a fault in the checking sandbox was fixed, also passed), and with default thinking 11 of 16 in about 4 to 5 times the wall time; the misses were empty final messages and 600 s time-outs after long thinking. On a hard localisation task over 24 files, thinking helped (27 of 30 against 23 of 30). So: `none` for edits, `/effort high` for a hard search. These are small samples on one model.

A starting config for a local Inkling-class model, with all of the above (adapt `base_url` and the key):

```yaml
providers:
  - name: local
    kind: openai
    base_url: http://127.0.0.1:18000/v1
    api_key_env: LOCAL_KEY
    reasoning_effort: none        # /effort high for a hard search
    tool_profile: slim            # also selects the short base prompt
    repair_text_calls: true
    stall_first_seconds: 300      # a long prompt on a cold cache
    models: {default: inkling, strong: inkling, cheap: inkling}
nudge_stalled_turns: 3
hooks:
  PreToolUse:                     # send the model to read/grep/glob/edit instead of shell file access
    - matcher: "bash"
      command: "python3 /path/to/k3code/docs/examples/hooks/prefer-dedicated-tools.py"
      timeout: 10
```

The hook is [docs/examples/hooks/prefer-dedicated-tools.py](docs/examples/hooks/prefer-dedicated-tools.py). In a test on real maintenance edits, this model made almost every call through `bash` and never called `edit`; with the hook (the refusal names the tool to use instead) it used `read`, `grep`, `glob` and `edit` for about a third to half of its calls and kept passing. A plain `deny` rule for `cat`/`sed` made it stop instead, so keep the message.

### Hooks

Hooks run your own commands on agent events, with Claude Code's contract, so existing hook scripts work:

```yaml
hooks:
  PreToolUse:                       # also PostToolUse, UserPromptSubmit, SessionStart, Stop
    - {matcher: "bash|edit", command: "~/bin/check-tool.sh", timeout: 30}   # matcher: tool-name regex
```

The command gets the event as JSON on stdin (`session_id`, `cwd`, `hook_event_name`, `tool_name`, `tool_input`, `tool_response` for PostToolUse, `prompt` for UserPromptSubmit). Exit 0 lets the action go on, and its stdout may be JSON `{"decision": "block"|"approve", "reason", "additionalContext"}`. Exit 2 blocks the action, and stderr is the reason the model sees. Any other exit status, or a run longer than `timeout` (default 60 s), is logged and blocks nothing. PreToolUse runs before the permission prompt: it can block a call or answer the prompt with `approve`, but it can never turn a deny (a hardline rule, a deny rule) into an allow. A Stop hook cannot extend a turn. Hooks run as you, outside the sandbox, with the same scrubbed environment as other child processes plus `CLAUDE_PROJECT_DIR`. Hooks in your user config always run; hooks in a project's `.k3code/config.yaml` run only once you trust the project, and the trust prompt lists each one.

Other Claude Code files k3code reads: `CLAUDE.md` (see above), skills in `~/.claude/skills` (set `skills: {import_claude: false}` in your user config to skip them) and, in a trusted project, `.claude/skills` and `.agents/skills`. A trusted project's `.mcp.json` servers show in `/mcp` as available; none starts until you run `/mcp enable <name>` (`/mcp disable <name>` stops it). That choice is stored under `~/.k3code/projects/`, not in the repository, and a changed server definition has to be enabled again. `env` and `headers` values are used as written (no `${VAR}` expansion), and `sse` servers are skipped.

Tip: keep at least one chain entry that does not go through a self-hosted gateway, so a gateway outage still has a fallback. (`k3code doctor` only warns when every entry looks like an OmniRoute gateway: its name contains `omniroute`, or it uses port 20128. It cannot recognise other gateways.)

---

## How it works

```
┌────────────┐   JSON-RPC (stdio / unix socket)   ┌──────────────────────────────────────────┐
│  k3code    │ ◄────────────────────────────────► │  core  (Python, package k3code)          │
│  TUI (Ink) │                                    │  gateway · agent loop · tools            │
└────────────┘                                    │  router (provider chain, tiers)          │
┌────────────┐   agent states, Inbox approvals    │  reliability (netwatch, retry, journal)  │
│  k3 panes  │ ◄────────────────────────────────► │  autonomy · sub-agents · automation      │
│  (Go)      │                                    │  learning · permissions · setup          │
└────────────┘                                    └───────────────┬──────────────────────────┘
                                                                  │ HTTPS
                                         provider 1 → provider 2 → provider 3 …   (+ MCP servers)
```

| Directory | What it is |
|---|---|
| [`core/`](core) | The Python core (`k3code`): gateway, agent loop, tools, router, reliability, autonomy, automation, learning, setup. A `uv` project. |
| [`tui/`](tui) | The terminal UI (TypeScript, Ink): a modified fork of the Hermes Agent TUI. |
| [`panes/`](panes) | `k3`, the multi-window terminal: a TUIOS fork (Go) plus the `internal/k3keys` keymap. |
| [`install/`](install) | `install.sh`, `uninstall.sh` (Linux, macOS, WSL), `install.ps1`, `uninstall.ps1` (Windows, via WSL), the systemd unit, a sample answers file. |
| [`scripts/`](scripts) | `dev/` (build-worker driver and task specs), `chaos/` (failure-injection tests), `exit/` (exit-criteria runner), vendor and upstream-sync tools. |
| [`docs/`](docs) | [`PLAN.md`](docs/PLAN.md) (roadmap), [`tui-contract.md`](docs/tui-contract.md) (core ↔ TUI protocol), `reports/` (one report per milestone and merge). |
| [`VENDOR.toml`](VENDOR.toml) | Ledger of every file or tree taken from another project: origin, commit, license, whether modified. |

The core and the TUI talk the Hermes TUI gateway protocol (newline-delimited JSON-RPC 2.0), extended with a few k3code events such as `proposal.show`, `plan.show` and `scope.verdict`. The router, permissions engine, reliability layer, autonomy and learning modules are mostly k3code's own code. The error classifier, cooldown store and retry helpers are adapted from Hermes Agent, the permission rules, wildcard matcher and command-arity table are Python ports of opencode, and several other designs are re-implemented from upstream projects (see [`VENDOR.toml`](VENDOR.toml) and [Credits](#credits-and-licenses)).

---

## Development

Run each block from the repository root.

```sh
# core
(cd core && uv sync && uv run pytest -q -o addopts="" && uv run ruff check src tests)

# TUI
(cd tui && npm ci && npm run build:ink && npm run build && npx vitest run)

# panes: only these packages. Do NOT run the whole upstream test tree: its remote-sync tests recurse without bound.
(cd panes && go build ./cmd/k3 && go test ./internal/k3keys/... ./internal/harness/... ./internal/input/ ./internal/app/)

# license bookkeeping
python3 scripts/vendor_check.py

# or all of the above, as the merge gate runs it (summary table, logs in .k3dev/ci/)
scripts/ci/check.sh
```

There are no GitHub Actions: checks, merges and releases run locally ([`docs/RELEASING.md`](docs/RELEASING.md)).

- **Exit checks:** `scripts/exit/run_all.sh [--soak-minutes N] [--only m0,m1,…]` runs every check (real-TUI scripted flows, daemon and chaos tests, the panes tests, a clean-install test in a Fedora 44 podman container, and a 30-minute daemon soak in the background) and **overwrites the tracked** `docs/reports/exit-status.md`. Expect 30–40 minutes (an untested estimate) and heavy CPU, RAM and disk use. It needs `bash`, `python3`, `uv`, `node` (with the TUI built first), `go`, and optionally `podman`. Live-model rows stay pending while the provider quota is exhausted.
- **How it was built:** most of the code was written by headless coding agents driven by `scripts/dev/omni-worker.sh` from the task specs in `scripts/dev/tasks/`. Each task produced a branch and a report in `docs/reports/`. Those scripts are internal build tooling; you do not need them to build, test or use k3code.
- **Branches:** the code was built on branches named by milestone (`w/m1-gateway`, `w/m2-ops`, `w/m4a-autonomy`, `w/m6-install` and so on, with `w/merge-*` integration merges); they are not in this repository. Integration happens on `Main`, which takes changes by pull request once `scripts/ci/check.sh` has posted `local-ci` ([`docs/RELEASING.md`](docs/RELEASING.md)).
- **License hygiene:** `scripts/vendor_check.py` checks each file entry in `VENDOR.toml` (the file exists, the license is MIT or Apache-2.0, the project is not on a short banned list that includes the leaked Claude Code source and the closed Ante binary). It does not check the `[[tree]]` entries (`tui/`, `panes/`) or inspect the code itself.

---

## Documentation

| Document | What it covers |
|---|---|
| [`CONTRIBUTING.md`](CONTRIBUTING.md) | Development setup, tests, commit style, and the rules for the vendored TUI |
| [`SECURITY.md`](SECURITY.md) | How to report a vulnerability privately, and what is in scope |
| [`CHANGELOG.md`](CHANGELOG.md) | What each version contains |
| [`docs/PLAN.md`](docs/PLAN.md) | The design plan and roadmap (M0 to M6) |
| [`docs/tui-contract.md`](docs/tui-contract.md) | The protocol between the core and the TUI |
| [`docs/UPSTREAM.md`](docs/UPSTREAM.md) | How the vendored TUI relates to its upstream |
| [`docs/jobs.md`](docs/jobs.md) | Background jobs: what they need (the daemon, lingering) and the start limit |
| [`docs/k3-panes-test.md`](docs/k3-panes-test.md) | Manual test steps for the `k3` multi-window terminal |
| `docs/reports/` | One report per milestone and merge, including the exit-status table |
| [`VENDOR.toml`](VENDOR.toml) | Every file and tree taken from another project, with its license |

---

## Status

**Alpha, version 0.1.0 (not tagged).** This is the first version meant for people other than its author. Expect rough edges, and expect the config format and some commands to change.

As of 2026-10-08, 51 exit-criteria checks have been run: 46 pass, none fail, and 5 are pending. The pending rows need a live model, a person or days of real use. The table with the evidence behind every row is `docs/reports/exit-status.md`. The core test suite passes.

What is not verified yet:

- **Live models.** Many scripted checks use a scripted fake provider. The live-model rows ran through the `claude-cli` provider (a local Claude Code login), not through a gateway.
- **Long unattended runs.** A 30-minute daemon soak passed. The 72-hour soak is pending.
- **Platforms.** Only Linux on x86_64 has been tested. A clean install was tested in a Fedora 44 container. The installer tests ran on macOS while CI ran on GitHub Actions; a macOS run is now a manual step before a release ([`docs/RELEASING.md`](docs/RELEASING.md)). Windows (`install.ps1` via WSL): Windows PowerShell 5.1 has parsed both scripts and run `install.ps1 -Help`, but an install, update and uninstall through a real WSL 2 distribution have not been run. They are tested against a stand-in for `wsl.exe` on Linux: `scripts/ci/platforms.sh` installs, updates, rolls back and uninstalls through it into an Ubuntu container, and on clean Ubuntu, Debian and Alpine containers.
- **Updates.** There is no release yet, so the update and rollback path has only been tested against local version directories.

| | Milestone | Built | Verified so far |
|---|---|---|---|
| **M0** | Scaffold, core skeleton, vendored TUI and panes | ✅ | All five exit rows pass, including the live-model row (through the `claude-cli` provider) |
| **M1** | Daily-driver agent: gateway, TUI (agent list, focus mode, history), permissions, commands | ✅ | All 10 exit rows pass, including the live `/review` check; three days of real use is not verified |
| **M2** | 24/7 reliability: offline pause/resume, retry, journal, governor, daemon, doctor, stats | ✅ | All five chaos checks and a 30-minute soak (119 turns, none lost, bounded memory growth) pass; the 72-hour soak is pending |
| **M3** | `k3` keymap, agent states and approvals in panes | ✅ | Keymap tests and the live pane-badge check pass; the first-time-user test is pending |
| **M4** | Plan-first and scope gate, tiers, fan-out, `/ultra*`, `/preview`, `/advisor`, loops, cron, automations | ✅ | All exit rows pass except the 30-task scope eval: its 30 labels are proposed and not yet confirmed |
| **M5** | Learning, proposals, project preparation, self-optimizer | ✅ | Demo and tests pass; live mem0 and 2 weeks of use are pending |
| **M6** | Installer, guided setup, update with rollback, release script | ✅ | A clean Fedora 44 container installs in about a minute; setup resume, `--from-bundle` and update rollback pass. The upstream-sync check passes under the agreed policy: TUIOS stays mergeable (0 conflicting files) and the heavily modified Hermes TUI is a documented frozen fork whose upstream fixes are cherry-picked by hand ([`docs/UPSTREAM.md`](docs/UPSTREAM.md)) |


---

## Credits and licenses

k3code is released under the [MIT License](LICENSE). It stands on open-source work. Every vendored or ported file or tree is listed in [`VENDOR.toml`](VENDOR.toml); [`NOTICE`](NOTICE) and [`LICENSES/`](LICENSES) carry the notices and license texts.

| Project | License | What is used |
|---|---|---|
| [Hermes Agent](https://github.com/NousResearch/hermes-agent) (Nous Research) | MIT | The terminal UI (`tui/`, derived); copied or adapted retry, error-classification, cooldown and fuzzy-edit code; and the designs behind goals, loops, cron, suggestions, sub-agent worktrees, fan-out, permission-rule mining, background review and the skills curator |
| [TUIOS](https://github.com/Gaurav-Gosain/tuios) | MIT | The multi-window terminal in `panes/` |
| [opencode](https://github.com/anomalyco/opencode) | MIT | The permission rules, wildcard matching and command-arity design (Python ports) |
| [OpenAI Codex](https://github.com/openai/codex) | Apache-2.0 | The code review rubric (adapted) |
| [Atomic Agents](https://github.com/Eigenwise/atomic-agents) | MIT | The deep-research flow behind `/ultraresearch` (adapted) |

Studied for design but not copied: openclaw, pi, and Ante's public protocol documentation. No proprietary or leaked code is used.
