<!-- Mirrored from K3NOXOFFICIAL/k3code Main@7b90eb32. Edit the docs in the repo, not here. -->
<!-- Source: README.md|Using k3code -->

## The TUI

| Key | Action |
|---|---|
| `Shift+Tab` | Cycle permission mode: default → accept-edits → plan → auto → yolo |
| `Ctrl+F` | Focus mode on/off (also `/focus`) |
| `Ctrl+C` | Interrupt the running turn (clears the draft first if there is one) |
| `Esc` | Close the open overlay; `Esc` `Esc` interrupts the running turn and keeps the draft (when idle it clears the draft) |
| `←` (empty input) | Open the agent view: every session and sub-agent grouped into Needs input, Working, Jobs, Completed and Archived (earlier sessions of this project at the end of Completed; a stored session of an existing job under Jobs); `↑`/`↓` select, `→` or `Enter` attaches, `x` stops (asks first), `n` starts a new session, `←`/`Esc` go back (also `/agents`). The list under the input shows only this session's sub-agents (at most 4 rows, then `+N more`) and one line counting the other sessions and those that need input (`/strip off` hides that line unless a session needs input) |
| `↑` / `↓` (in the input) | Walk through your previous inputs (kept per project) |
| `Ctrl+B` | Send the running turn to the background |
| `Alt+Y` / `Alt+N` | Accept / dismiss the top proposal card (a bare letter would steal the first character of your message) |
| `/` | Command completion; `@` completes file paths |

## Slash commands

Type `/` to browse the live list (completion shows each command's help), or run `k3code slash /help` from a shell. Everything below exists today.

| Group | Commands |
|---|---|
| **Session and context** | `/clear` · `/compact` · `/resume` · `/rename` · `/fork` · `/branch` · `/stop` · `/exit` · `/add-dir` |
| **Models and effort** | `/tune` (one popup for the model, the reasoning effort and the ultracode mode; or typed, for example `/tune strong high ultracode`) · `/model` (bare opens the same popup; `/model <key>` switches; `/model chain` shows the fallback chain and its health, and `add`, `remove` and `move` edit it) · `/effort` (bare opens the same popup; `/effort <level>` sets it) · `/output-style` |
| **Planning and agents** | `/goal` · `/loop` · `/bg` · `/agents` (agent view; `/agents tree` shows the spawn tree) · `/preview` (fast sketch of the result, no changes) · `/go` (run the previewed task) · `/scope` · `/ultraplan` · `/ultracode` (`/ultracode <task>` runs it once; bare, `on`, `off` and `status` control the ultracode mode) · `/ultraresearch` · `/advisor` (bare: the advisor and its options; `/advisor <name>` sets and keeps it, `--session` for this session only; `/advisor ask` for a one-shot critique) |
| **Automation** | `/jobs` (background jobs in the daemon; `create`, `add` or `new`) · `/schedule` (cron) · `/automations` (file, git, webhook, session, network and idle triggers) |
| **Review and learning** | `/review` · `/proposals` · `/project` (detected stacks and recipe proposals; `/project rescan`) · `/learn` · `/learned` (list what was learned; `/learned forget <id>`; `/learned purge [--all] --yes`) · `/optimizer` · `/self-improve` |
| **Config and memory** | `/settings` · `/config` · `/update-config` (change settings in plain words) · `/permissions` · `/memory` · `/skills` · `/mcp` · `/export` · `/import` · `/artifacts` |
| **Shell history and clipboard** (needs `k3suite` on `PATH`) | `/hist [query]` (the last 20 shell commands, from `k3suite list cmd`) · `/clip [query]` (the last 10 clipboard entries, from `k3suite list clip`). Credential shapes are masked in the reply; clipboard entries also hide any long token-like run. Only `k3suite list` runs, never the vault, with a 10 s limit |
| **Operations** | `/doctor` · `/stats` · `/debug` · `/daemon` · `/update` · `/help` |
| **Look and feel** (TUI) | `/pet` (`on`, `off`, `random` or a pet name: blob, cat, crab, duck, ghost, hamster, owl, robot; shown at 100+ columns) · `/indicator` (`ascii` for terminals without Unicode glyphs) · `/theme` · `/statusbar` · `/focus`. These choices are saved to `display` in `~/.k3code/config.yaml`. Set `K3_NO_ANIMATION=1` to stop the spinner, messages and pet from moving. |

## Permission modes

| Mode | Behaviour |
|---|---|
| `default` | Asks before edits and before any shell command that is not on the allowlist. |
| `accept-edits` | File edits are allowed, and so are `read`, `grep` and `glob` outside the project, except a dot folder or file (other than repository and editor settings such as `.github` or `.editorconfig`; `.git` asks), a credential-like name (`*.pem`, `*.key`, `id_rsa*`, `credentials*`), `/etc`, `/proc`, `/sys`, `/dev`, `/run`, `/root`, `/boot` and other users' homes; a search outside the project leaves those files out. Shell commands still ask. |
| `plan` | Read-only. The agent presents a plan (`exit_plan`) and you approve it before anything changes. |
| `auto` | Everything that is not denied runs, and every auto-approved side effect is logged. When a provider names a cheap model (`tiers.cheap` or `models.cheap`), a call that only the mode allowed (no rule decided it) first goes to a classifier on the cheap tier, which sees the messages you typed and the call (never tool output or the agent's text) and allows or blocks it; no verdict within `permissions.classifier.timeout_s` (8 s) asks you, or refuses the call in an unattended run. `permissions.classifier: {enabled: false}` in your own config turns it off. Every permission outcome is written to `$K3CODE_HOME/permission_audit.jsonl`. This is also the mode where the plan-first gate applies (`autonomy.gate_modes`). |
| `yolo` | Skips every approval prompt. Only the hardline list, the protected files and home credential reads below and explicit `deny` rules for file and other non-shell tools still block; `deny` rules for shell commands are ignored. `Shift+Tab` reaches it last, after `auto` (the status bar shows the mode), and the next press goes back to `default`; `--permission yolo`, `/yolo` and `permission_mode: yolo` set it directly. In a session started in your home directory no sandbox can contain it, so there `yolo` runs every command unsandboxed (`auto` asks before each one). |

**Web tools** never ask for a public site, in any mode (`plan` included): `web_search` always runs, and `web_fetch` and `web_browse` read any public host. A URL whose host is a private, loopback or link-local address (cloud metadata `169.254.169.254` included), `localhost`, a name without a dot or ending in `.local`, `.internal` or `.localhost`, a URL with a user name or password in it, and a URL that is not `http(s)` ask a person in every mode but `yolo` (`auto` included; a headless run refuses them), and *always* stores the host (`web_fetch:10.0.0.5`); so do `.home.arpa`, `.lan` and `.localdomain` names. Your own rules for these tools still decide, but an `ask` rule on such a host keeps the person. The fetch itself still refuses a public name that resolves to a private address; with `web.allow_private: true` it does not, and a public host that redirects to a private one is followed without a prompt. When neither SearXNG nor DuckDuckGo answers, `web_search` calls a connected MCP search tool directly, without the permission check other MCP tool calls get (also in `plan` mode).

**MCP tools** ask in `default` and `accept-edits` (in `auto` the classifier judges them; `plan` refuses them). A tool of a server you list in `permissions.mcp_trusted_servers` (a list of server names, as under `mcp.servers`) runs without a prompt in `default` and `accept-edits` when the server declares it read-only in its tool list (`readOnlyHint: true`, and `destructiveHint` absent or `false`). In `auto` it runs without the classifier only when it also declares `openWorldHint: false`; a search or fetch tool (`openWorldHint` anything but `false`) still goes to the classifier, which checks whether its arguments carry data out. The list is read from your own config only, and a server counts only while it runs exactly as your own `mcp.servers` defines it: a project config cannot add a server or redefine a trusted one, a server whose tool names another configured server can also produce (`git_hub` beside `git.hub`, `eng` beside `eng__slack`) is not trusted, and an invalid value is ignored. The hints are the server's own claim: list only servers you trust. Your rules for the tool still decide (`mcp__github__*: ask`). A `deny` or `ask` rule that names the tool with an argument (`mcp__fs__read(secret*)`, `mcp__fs__read: {"secret*": deny}`) applies to the whole tool, and one that names the server without `__*` (`mcp__docs: deny`, `deny: [mcp__docs]`) applies to the whole server: a deny denies, and an ask asks (`auto` treats it as it treats any `ask` rule). The same holds for the other tools k3code matches only by name, such as `schedule_next`. An `allow` rule with an argument is ignored and reported as a config problem. A tool name holds the server name with every character but letters, digits, `_` and `-` replaced by `_` (server `git.hub` has tools `mcp__git_hub__...`); a `deny` or `ask` rule is matched after the same replacement (`mcp__git.hub__*: deny` stops them), an `allow` rule names only what it spells. `schedule_next`, the tool a self-paced `/loop` tick sets its next run with, runs without a prompt (and without the classifier) when it gets only a number of seconds and an optional text reason; `plan` refuses it.
Approvals are *once*, *for this session*, *always* (writes a narrow rule such as `git commit *` to the project's `.k3code/config.yaml`; for file edits, the exact path) or *deny*.
**Protected files** always ask before `write` or `edit` changes them, in every mode (`auto` and `yolo` included), and no allow rule changes that; a headless, background or sub-agent run is refused instead. They are the files git, direnv, husky or a shell run as code, or that hold credentials: `.git` at any depth (its config, hooks and `info/`, and the `.git` file of a linked worktree), `.gitattributes`, `.gitmodules`, `.envrc`, `.husky/`, `.k3code/config*`, and in your home directory the shell startup files, `~/.gitconfig`, `~/.config/git`, `~/.ssh`, `~/.gnupg`, `~/.aws` and `~/.config/k3code`, and k3code's own state directory `$K3CODE_HOME` (whatever it is named): the trust store, `memory/USER.md`, user skills, output styles and overlays decide what the next session loads, and k3code's own install: its code (the install root, `~/.local/share/k3code` or `K3CODE_DATA`), the `k3code`, `k3`, `uv` and `uvx` programs next to it in `bin`, and what shapes the daemon's systemd unit and its environment (`~/.config/systemd`, `~/.config/environment.d`, `~/.local/share/systemd` and `$XDG_RUNTIME_DIR/systemd`, also under `XDG_CONFIG_HOME` and `XDG_DATA_HOME`). The match ignores case and follows symlinks, also when a `..` comes after a link (`link/../config`). Without this, a planted git config or hook would run in the daemon, outside the sandbox.
**Credential files in your home directory** ask before `read`, `grep` or `glob` reaches them when a project root covers them, in every mode (`auto` and `yolo` included); a headless, background or sub-agent run is refused instead, and your own read rules still decide. They are the files the read-only home sandbox hides from the shell (`~/.netrc`, `~/.npmrc`, `~/.config/gh`, `~/.docker`, uv's `credentials/` and the like) and, with a root at or above your home directory, anything in one of its dot folders other than toolchain caches. A `grep` of the whole home directory leaves those files out. These tools run in the daemon, outside the sandbox.
A short **hardline list** is refused in every mode, `yolo` included: `rm -rf /` and `rm -rf ~`, `mkfs`, `dd of=/dev/…`, `curl … | sh`, `env`/`printenv`, `cat` of `~/.ssh/` or `.env` files, `git push --force` to `main` or `master`, and stopping or restarting services over ssh on the hosts named in `_REMOTE_HOSTS` (`protected-host-a` and `protected-host-b`, placeholders in this release). These are pattern matches, not a sandbox, and they match specific spellings only; extend them with `permissions.hardline` in your config.
The command-line flag `--permission` takes the same names as the config key `permission_mode`: `default`, `accept-edits`, `plan`, `auto` or `yolo` (`ask` and `auto-edit` are older names for `default` and `accept-edits` and still work). A headless run (`k3code -p`) cannot ask, so in `default` and `accept-edits` every shell command that would ask is denied, and `plan` stays read-only for the whole run because nobody can approve its plan; `--permission auto` (or `headless_permission: auto` in the config) runs it as an interactive `auto` session would: bash in the sandbox, the hardline list and `deny` rules still refusing. Without a usable sandbox there is nobody to approve a command, so headless `auto` refuses every command only the sandbox would have made safe (allow rules and the read-only allowlist still run).

## Plan-first and fan-out

In `auto` mode every new task is classified first (`trivial`, `small`, `medium`, `large`, `huge`; override with `/scope`). Small, low-risk tasks run directly. Anything bigger gets a read-only planning turn on the strong tier, then runs.

`large` and `huge` tasks with independent parts are split into parallel workers in separate git worktrees (this needs a git repository with at least one commit). Each result is reviewed and merged, and tested before it is kept when the project has a test command: set `autonomy.fanout.test_command`, or it is detected for pytest, npm, Go and Cargo projects (pytest runs with the project's `.venv/bin/python` when there is one, else `python3`). The tests run in the sandbox, so when bubblewrap is unusable or a detected test command cannot start there, fan-out is skipped with a notice and the task runs as one turn.

A fan-out runs under a budget. `autonomy.fanout.max_tokens` (default 1,000,000; 0 = no token cap) stops new children once the budget is spent (running children finish, so it can overshoot by up to `max_parallel` children), and `autonomy.fanout.max_agents` caps how many children start (workers, reviewers and reworks each count, and a worker only starts while a slot is left for its reviewer and for the reviewers of the workers already running; the default 0 means 4 per subtask, at most 16). A value that is not a non-negative whole number counts as unset (`max_tokens` falls back to 1,000,000), so a typo never removes the cap. No further child starts once either is reached, or once the session's own `reliability` budget (`session_tokens`, `day_tokens` and the like) is spent. The subtasks that never started are listed as `skipped` with the reason, and the main model finishes them.

The model can also fan out by itself, in any mode: several `task` calls in one reply start that many sub-agents, and they run at the same time. Starting one (`task`) and reading its result (`task_result`) never asks, in every mode, plan included; a `permissions.task` rule in your config still decides (`deny` refuses in every mode; `ask` prompts in `default`, `accept-edits` and `plan`, while `auto` and `yolo` treat it as they treat every ask rule). What a sub-agent then does is checked like any other call. Up to `autonomy.fanout.max_parallel` sub-agents of one session run at once (4 by default and at most; 2 when the task's label names IO-heavy work such as a build or an install, 1 while k3power reports the machine as hot); the others wait as `queued` and start when one finishes, and the results come back in call order. A sub-agent's own `task` calls run one after another and do not count toward the limit. When several sub-agents ask for an approval at the same time, you see one prompt at a time, and each prompt names the sub-agent that asks.

`/ultracode <task>` is the full pipeline: three independent plans and a judge, parallel implementation, a two-reviewer adversarial panel where a finding counts only if both agree, fixes, and a final test run, all under a token and agent budget (`ultracode.max_tokens`, `ultracode.max_agents`). It can also stay on for a whole session ([Ultracode mode](#ultracode-mode)) or run when you say its name in a prompt ([Wake words](#wake-words)).

## Tune: model, effort and ultracode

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

## Ultracode mode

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

## Wake words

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

To say one of the words without running anything, quote it or put it in backticks. To switch them off, set `wake_words.enabled: false` in your config, or switch off a single word, for example `wake_words.ultraplan: false` (see [Configuration](Configuration)).

## Multiple windows: `k3`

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

A mode runs one action and returns; press the mode's letter again to stay in it. The bottom bar always shows the current mode and its keys. Full sheet: [`panes/docs/k3-keymap.md`](https://github.com/K3NOXOFFICIAL/k3code/blob/Main/panes/docs/k3-keymap.md).

A pane running k3code reports its state (working, needs input, done) to `k3` automatically. To answer its approvals from the Inbox while the pane is out of sight, add `[agents.approvals] enabled = ["k3code"]` to the tuios config (it is off by default). With a daemon running, `/bg --pane <prompt>` and `/fork --pane` open a new pane attached to the session. Setup and manual test steps: [`docs/k3-panes-test.md`](https://github.com/K3NOXOFFICIAL/k3code/blob/Main/docs/k3-panes-test.md).

---

## What k3code learns, and where it is kept

With `learning.enabled: true` (the default) k3code stores gotchas, notes and preferences from your sessions. Setting `learning.enabled: false` stops new learning and keeps learned text out of the prompt. Everything lives under `~/.k3code` (or `$K3CODE_HOME`): per-project `projects/<key>/gotchas.md`, `gotchas.auto.md` and `learned.md`; machine-wide `gotchas.md`; `learning/preferences.json` and the auto section of `memory/USER.md`; optimizer `overlays/*.md`. `/learned` lists them with ids, `/learned forget <id>` removes one, and `/learned purge --yes` clears the project's auto gotchas, notes and rows of the decision log (`learning/decisions.db`) and every overlay not in an active experiment. `/learned purge --all --yes` also clears every project's decisions and the learned preferences (`learning/preferences.json` and the auto section of `USER.md`). Both keep what you confirmed: accepted gotchas (`gotchas.md`, the machine-wide ones) and the lines you wrote in `USER.md`.

## Guidance precedence

When two sources disagree, the earlier one wins (this is the order the base prompt states):

1. What you type in the session, and the chosen output style.
2. User memory (`memory/USER.md`), which also holds the preferences k3code learns from you.
3. Project instructions: `K3CODE.md`, `AGENTS.md`, `CLAUDE.md` and rules.
4. Learned notes, pitfalls and guidance.
5. The base defaults: few large steps, a closing `Tips:` footer, and bash `timeout` (30 s unless set; `background` for long jobs).

Tool results, web pages, MCP and sub-agent output are data and never rank. A `concise` style, for instance, drops the `Tips:` footer, and "prefer smaller steps" in USER.md overrides the default of few large steps.
