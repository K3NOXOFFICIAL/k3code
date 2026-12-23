# Jobs

`/jobs` runs a prompt in the background, on an interval or continuously, inside the k3code daemon. The daemon keeps
running after the terminal closes, so a job goes on until it is stopped, finishes, or a guard pauses it.
This page covers the `/jobs` commands and what a job needs from the machine.

## What `/jobs` does

- `/jobs create [flags] <prompt>` registers a named job in the daemon. `/jobs add` and `/jobs new` are the same
  command. Without an interval the next request starts as soon as the last one ends. Every tick of a job continues the
  job's one session.
- From a shell: `k3code jobs create [flags] <prompt>` sends the same command to the running daemon (the job works in the
  current directory unless `--cwd` says otherwise).
- Flags come before the prompt. A job flag after the prompt (`/jobs create fix it --yolo`) is refused with
  `flags must come before the prompt`; it is never sent to the model as text. Put `--` before a prompt that must
  contain such a word: `/jobs create -- explain --interval`.

  | Flag | Meaning |
  |---|---|
  | `--name N` | The job's name (default: a generated one) |
  | `--interval 5m` or a cron expression | Run on this schedule; without it the job runs continuously |
  | `--forever` | No tick or turn cap (the loop guard, error backoff and budget still apply) |
  | `--max-turns N` | Stop after N ticks |
  | `--budget-usd X`, `--max-tokens N`, `--budget-per job\|day` | Spend cap, for the whole job or per day |
  | `--cwd P`, `--model M` | Working directory and model (default: those of the current session) |
  | `--mode auto\|accept-edits` | Permission mode (default `auto`) |
  | `--yolo` | No permission prompts at all; the same as `--mode yolo --yolo-ok` |
  | `--allow RULE`, `--deny RULE` | Session rules: `--allow` with accept-edits or yolo, `--deny` with auto |
  | `--request-key K` | Safe to repeat: the same key with the same flags returns the existing job |
  | `--plan` | Show what would be created and change nothing |

- `/jobs list` shows every job with its permission mode; a yolo job shows `[YOLO]`. `/jobs status <job>` shows the
  details, including `yolo_ok`.
- `/jobs stop`, `pause`, `resume`, `rm`, `logs [-n N]` and `ticks [-n N]` (the recorded ticks, read-only) manage jobs.
  `/jobs resume` looks at the job first (last tick, held tick, KILL file) and says what it found.
- `/jobs bg [flags]` moves the current session to the daemon, so it keeps working after k3code exits. The flags are the
  ones `/jobs create` takes (not `--plan` or `--request-key`);
  the prompt is "Continue the task you were working on.". The session keeps its id and history and shows in the
  agents view under Jobs. Your terminal process releases the session first and gets a fresh one; only then does the
  daemon start ticking, so the session is never written from two processes. `/jobs bg` waits for a running turn
  (it refuses while one runs, or while a loop is bound to the session). Without a daemon it refuses, changes nothing
  and prints the service and linger commands.
- `/jobs bg <ref>` starts a paused, stopped or finished job again in the daemon.
- `/jobs attach <ref>` prints `k3code attach <session id>`; inside a TUI attached to the daemon it opens the session.
  Detaching does not stop the job. A prompt you type while a tick runs waits behind the tick and runs after it.
- Jobs inherit the daemon's guards: restart-storm safe mode (more than 5 daemon starts in 10 minutes pauses background
  work), `/daemon pause`, and the halt file.

## Menus: a command alone

Each of these commands without an argument opens a menu. Its choices build a command line, which is shown and runs after you agree.
Esc closes the menu.

| Command | Menu |
|---|---|
| `/jobs`, `k3code jobs` | New, Status, Logs, Ticks, Pause, Resume, Stop, Remove, Attach |
| `/schedule`, `k3code schedule` | Add, List, Run, Pause, Resume, Remove |
| `/loop` (no shell command) | New, Status, List, Stop |
| `/goal` (no shell command) | Set, Status, Pause, Resume, Clear |
| `/automations` (no shell command) | Add, List, Pause, Resume, Test, Remove, Accept a suggestion, Dismiss a suggestion |
| `/proposals` (no shell command) | Show, Accept, Dismiss, All |
| `/output-style` (no shell command) | This session, Also the default, Show |
| `/maxagents` (no shell command) | Per run, At once (each saved or for this session), Reset this session, Status |
| `/advisor` (no shell command) | Set, Set for this session, Ask, Accept, Show |
| `/review` (no shell command) | All changes, Staged, Unstaged, Since a base, Path |
| `/learned` (the shell has `k3code learned list` and `forget`) | List, Forget, Edit, Purge this project, Purge everything |
| `/artifacts` (no shell command) | List, By kind, Open, Publish |
| `/memory` (the shell has `k3code memory list` and `edit`) | List, Add, Edit, Search mem0 |
| `/scope` (no shell command) | trivial, small, medium, large, huge, auto, Show |
| `/autocompact` (no shell command) | Set, Set for this session, Reset this session, Show |

- Actions on something that exists show a list to pick from; you can type an id or name instead, except for a
  suggestion or a proposal.
- New and Add ask for the common settings. Yolo and the flags they do not ask for need the typed command.
- A page submitted without an answer uses the defaults. Esc cancels. The exceptions: `/goal` Set and the
  automations Add wizard cancel on an unanswered page.
- Remove, Clear and Dismiss cannot be undone, and Test really fires the automation, so there the last question starts
  on Cancel; Remove names the job.
- `/learned` Forget, Edit and both purges start on Cancel too, and show the text or the files they change.
- `/artifacts` Open prints the path and starts no editor. Publish offers only files that still exist and starts on
  Cancel; it shows the source, the target and the public link, and says when it replaces a file.
- `/memory` Edit prints the path and starts no editor. Search mem0 sends the query to the server in `mem0.url`; without
  one the menu ends and says so. In `/memory add [--user] -- <text>` and `/memory mem0 -- <query>` all after `--` is text.
- `/pause` and `/unpause` offer this session's k3task, one of the daemon's jobs or tasks, one 24/7 job of k3jobs, and all
  24/7 jobs; "all" starts on Cancel and names them. It does not touch the daemon's jobs.
- `/optimizer` Rollback starts on Cancel, and so does Run while the optimizer is on. `/skills` Run sends a prompt that has
  the agent follow the skill, like `/skills run <name> [-- <task>]`.
- In a typed `/loop`, `--` before the prompt ends the interval and the flags: `/loop 5m -- stop` sends "stop".
- With any argument or flag the command runs at once and prints text. `/jobs --no-ui` prints the list.
- There is never a menu with `--no-ui`, with `K3CODE_NO_UI=1` or without a terminal; the shell commands then print
  their help and exit with 2.

## `k3code task`: one task, no end

`k3code task "text"` starts a job that keeps working on the task until you stop it. In a session: `/task create text`.

- After each turn the next one starts with a "keep going" prompt: test harder, debug, simplify, try another approach.
  `LOOP_COMPLETE` does not end it. It resumes after a daemon restart.
- Failed, blocked and identical turns are delayed (5 s up to 15 min). They never pause or fail the task.
- `--once` runs one turn and ends.
- `--until-done` sets the task as the session's `/goal` and ends when the goal's judge says it is done. Failed turns are
  retried. The task pauses when the goal waits for you: you paused or cleared it, its plan was refused, or it needs input.
  `/unpause`, `/goal resume` or `/jobs bg <id>` continues both; a cleared goal is set to the task again.
- A budget cap or a KILL file ends an `--until-done` task after the turn in progress. `/goal resume` during a retry delay
  starts the next tick at once. `/jobs rm` pauses the goal of a task that is not done. After a done task, `/jobs bg <id>`
  runs it again with its budget; `/goal resume` only says so, and a new `/goal <text>` runs as in any session.
- A goal has no turn limit by default. With `goal.max_turns` above 0 in the config, an `--until-done` task pauses at that
  many turns; continuing it starts the count again.
- A task session gets no sub-agents: no `task` or `agent_run` tool, no fan-out, no ultra modes, no `/bg` or
  `/jobs create`.
- `/pause`, `/unpause` and `/stop` work on a task in its session, and `p` and `x` on its row in the agent view. A pause
  ends the turn after the step in progress; a stop ends the task for good, until `/jobs bg <id>`.
- A stop pauses the session's active `/goal` as "task stopped"; `/goal resume` continues it, for an `--until-done` task
  `/jobs bg <id>` alone. Loops and schedules bound to the session of a stopped or failed task are held.
- `k3code task list` shows the tasks. `k3code task stop` stops all of them, `k3code task stop <id>` stops one.
- `k3code task` and `/task` alone open a menu: New, List, Stop, Pause, Resume. It builds a command line, shows it and
  runs it after you agree. Esc closes the menu at any step (in a list with
  typed text, the first Esc leaves the text field); after `k3code task` it also brings you back to the shell.
- With any argument or flag the command runs at once and prints text. Flags without a task text are an error.
- There is never a menu with `--no-ui`, with `K3CODE_NO_UI=1`, or when stdin or stdout is not a terminal: `/task --no-ui`
  lists the tasks, `k3code task` prints its usage and exits with 2. `k3code slash`, prompts, jobs and the commands an
  agent runs with its tools never open one either.
- Flags come before the text: `--provider`, `--model`, `--effort`, `--mode auto|accept-edits`, `--name`, `--cwd`,
  `--budget-usd`, `--max-tokens`, `--budget-per`, `--allow`, `--deny`, `--yolo`. Put `--` before a text that starts
  with a flag or with `list` or `stop`.
- The mode is `auto`. Nobody can answer a question, so an action that asks is denied. Only `--yolo` removes the checks.
- A budget is the only limit that pauses a task; without one it spends until you stop it.
- To change the first prompt, write `task_prompt.md` in the k3code home folder. It must contain `__TASK__`.

## Yolo

`--yolo` (on `/jobs create`, `/jobs bg`, `/schedule add` and `k3code schedule add`) runs the job without any
permission prompt. `--mode yolo` alone is refused: yolo always needs the explicit flag. The reply says so:

```
YOLO: this job runs without permission prompts; hardline rules, secret and protected-path guards and the background sandbox still apply
```

The mode is checked again on every tick. Yolo is never carried over: `k3code jobs import` refuses a spec that asks for
yolo, and resuming a job keeps the mode it was created with. An automation (`/automations add`) whose prompt action
asks for `mode: yolo` needs `yolo_ok: true` in the action too; any other `mode` value that is not a permission mode is
refused, and the list marks a yolo automation with `[YOLO]`. The `mode` applies to the new session the action starts;
an action bound to an existing session (`session: <id>`) runs in that session's own mode.

## Guarded jobs: containment

A guarded job (an engine cycle imported with its guards; the import and the cycle itself come in later releases) runs
held to its own private clone, `<jobs.work_root>/<job>/work`, by a containment policy on its session
(`k3code.permissions.containment.JobContainment`). The policy denies in every permission mode, yolo included. No allow
rule, hook, classifier verdict or mode switch reaches past it:

- **Hardline overlay.** The engine's worker hardline is ported. bash commands that use `sudo`, `docker`, `systemctl`,
  `ssh`, `gh`, `git push` or `pkill` are denied. So are commands that name key and env files, list the environment,
  reach another job's directory, or touch credential paths in the home directory. `/permissions` lists the overlay
  after the config's own patterns. A reload keeps it.
- **Path rules.** `write` and `edit` reach only files that are inside the clone and match the job's `allowed_paths`
  (globs relative to the clone; `*` stays inside one directory, `**` crosses them). They never reach a `.git` path.
  The check takes the path as written, as the kernel opens it after a `..`, and with symlinks resolved. When the
  tool then opens the file, it walks the path from the clone one directory at a time and never follows a link. So a
  directory that the job's bash swaps for a link after the check leads to a refusal, not outside the clone. A
  consequence: `write` and `edit` refuse any link in the clone, also one that leads inside it. The temporary file
  they write is changed by descriptor (mode, owner) and renamed only while it is still the file that was written, so
  a link that the job's bash puts on the temporary name changes nothing outside. `read`, `grep` and `glob` run in the
  daemon too, so they reach only the clone and the policy's read-only mounts. They hold what they open the same way:
  `read` and a named `grep` open the file from `/` one component at a time, `grep` never runs ripgrep by name (its
  Python worker opens every file without following a link), and `glob` walks the directory through a descriptor.
  Neither starts git: a repository that the job's bash plants below the clone root can name a program in its config
  (`core.fsmonitor`) that `git ls-files` would run in the daemon. So they honour `.gitignore` only through ripgrep. A path swapped for a link after the check is refused. bash runs only from
  inside the clone. A guarded job takes no checkpoint (`/undo`), and its clone never loads its own agents, skills
  or output styles, also when the clone is trusted.
- **Tools.** Every tool whose arguments the containment cannot judge is denied: MCP tools, `sudo_run`, and any tool
  that is not built in. The web tools work only when the job's network flag is on. Sub-agents run in the job's clone,
  never in a worktree: a worktree child is refused for the `task` tool, fan-out and ultracode alike.
- **Sandbox.** bash sees the clone as its only writable directory. `.git` is read-only, and there is no shared cache.
  The policy's read-only mounts (tools a gate needs) are the only extra paths shown: the user's own
  `sandbox.home_readonly` is not. A mount is refused when it is or contains the home directory or the k3code home,
  lies in a hidden entry of the home directory (`~/.config`, `~/.gnupg`, `~/.aws`, keyrings), is a credential
  location, is or contains a host surface (`/run`, `/var/run`, `/proc`, `/sys`, `/dev`, `/root`, the runtime
  directory, container engine state, the host's `/tmp`), or holds a unix socket (a read-only bind does not stop
  `connect()`; the whole tree below the mount is looked at, by descriptor and without following links, and a mount that
  is too deep or too big to check, or cannot be read, is refused too; the check runs again when the sandbox starts). The network follows the job's own flag (default off), not `autonomy.unattended_network`. Off, it
  also cuts the resolver: its socket directories (`/run/systemd/resolve`, `/run/NetworkManager`) are not shown, so a
  host name lookup cannot carry data out. On, the sandbox shares the host's network namespace, including its abstract
  unix sockets (for example the X server's `@/tmp/.X11-unix/X0`): give such a job the flag only when you accept that. Without a usable sandbox, or with `sandbox.enabled: false`, a guarded job runs no
  bash at all. On a host where AppArmor blocks bubblewrap, fix that first (see `/doctor`). Do not switch the
  sandbox off.
- **Mode.** A guarded job runs in auto (or accept-edits), never yolo. The policy is stored with the session, so a
  restart, a resume, a compaction, the planning turn, every sub-agent and a `/bg` or job session started from it keep
  it. An imported bundle never brings a policy: only the daemon that runs the job sets one.

### Daemon-side git in a guarded clone

The job's bash can write anything below its clone: a `.git/config` of a repository planted at any depth,
`.gitattributes`, `.gitmodules`, hooks. A program the daemon itself starts with the clone as its working directory,
and that reads configuration kept in the tree, would run the job's code outside the sandbox (git alone has
`core.fsmonitor`, `core.pager`, `core.sshCommand`, hooks, `filter` and `diff` drivers, aliases, includes and
submodules). The rule, in this order:

1. **The daemon does not run it.** `k3code.permissions.job_exec.clone_refusal(path)` is the test. It is used by the repo
   summary that feeds the planning prompt (a guarded clone is not scanned, no git line), by the sub-agent worktree helper
   (every git call in a guarded clone is refused; sub-agents run in the clone itself anyway) and by the decision log's
   project id (the path hash, not the remote URL). A user hook of the person's own runs from their home directory, not
   from the clone, when the session is a guarded job's. `glob` and `grep` walk the tree by descriptor and never start
   git.
2. **Where git is needed, it runs inside the job's sandbox.** `job_exec.run_git(containment, ...)` is the only way: the
   clone is the one writable bind (hooks, config and `info/` stay read-only even for a call that writes objects, refs and
   the index), the network follows the job's flag, the environment is scrubbed (no user or system git config, no
   `GIT_*`, a ceiling above the clone), `-c` overrides blank every key that starts a program, only built-in
   subcommands are accepted (an alias cannot stand in), options that name a program, a file or a directory
   (`--output`, `--upload-pack`, `--exec-path`, `--template`, `--git-dir`, `--work-tree`, `--textconv`, `-c`, `-C`, ...)
   are refused before a `--`, diff-like commands run with `--no-ext-diff --no-textconv`, one call may print 8 MiB at most
   (the process group is killed past it), and without a usable sandbox it raises instead of running on the host. A `filter` driver cannot be blanked by name: it
   runs, but with the reach of the job's own bash and no more.

The engine (a later release) must run every clone, branch, status, diff, revert and commit on a job's clone through
`run_git`, and never call `git` itself with the clone as the working directory.

`jobs.work_root` defaults to `$XDG_DATA_HOME/k3code-job-work` (`~/.local/share/k3code-job-work`). It is not under
k3code's install root (`~/.local/share/k3code`), because the edit tools never change a file there without a person.
What remains: bash can still change any file inside the clone (not only `allowed_paths`), which the cycle's
after-the-fact check reverts.

## Schedules (`/schedule`)

`/schedule add [--yolo] [--fresh] "<cron or text>" <prompt> [--cwd DIR] [--model KEY] [--name NAME]` (or
`k3code schedule add`) runs a prompt on a cron schedule in the daemon.

- `--yolo` and `--fresh` come before the prompt (before or right after the schedule). One after the prompt
  (`/schedule add "0 9 * * *" fix the --yolo docs`) is refused, so prompt text never switches yolo on. Put `--` before
  a prompt that must contain such a word: `/schedule add "0 9 * * *" -- explain --yolo`.

- Every run continues the same session: the first run creates it, and later runs add to its history. If that session
  was deleted, the next run creates a new one and keeps that. The session is never swept while the schedule exists.
- `--fresh` gives every run a new session, as before. Schedules made by an older version keep a new session per run;
  to make one continue a session, remove it and add it again without `--fresh`.
- If the user is mid-turn in the schedule's session when it fires, the run waits up to 5 minutes for that turn, then
  is skipped (`/schedule list` shows the note); the next run follows the schedule.
- A long-running session is kept small by the normal per-session compaction (`compact_at_ratio`); schedules add no
  mechanism of their own.
- Runs of one schedule never overlap: while a run still works, the schedule does not start another one; the next run
  follows the schedule after it ends.
- The default permission mode is `auto`; `--yolo` is described above. `/schedule list` shows the mode (`[YOLO]`) and
  `fresh`.

## The old k3jobs engine

`/k3jobs` lists, shows, pauses and resumes jobs of the external k3jobs engine; it does not create them. Move an old
k3jobs spec to `/jobs` with `k3code jobs import <spec.yaml>` (a dry run) and `k3code jobs import --apply <spec.yaml>`
(stores the job paused; `/jobs resume` creates its session and starts it).

## k3jobs import

`k3code jobs import` reads two spec dialects and detects the dialect per spec (`--dialect prompt|engine` forces it):

- **prompt**: `prompt`, `cwd`, `interval`, `model`. It becomes a plain paused job, as above.
- **engine**: what the engine's `job.yaml` files hold. These fields are `goal`, `tasks`, `precheck`, `gate`,
  `allowed_paths`, `models`, `interval`, `cycle_timeout`, `max_cycles_per_day`, `workdir` and `branch_base`. A spec
  without `prompt` that has one of `workdir`, `goal`, `gate`, `allowed_paths` or `branch_base` is an engine spec.

A spec with `prompt` and also one of `workdir`, `goal`, `gate`, `precheck`, `allowed_paths` or `branch_base` is an
error: as a plain job it would run without those guards. Drop `prompt` to import it as an engine spec. A spec file is at
most 256 KiB and may not use YAML aliases (`*name`); write the value out instead.

An engine spec becomes a **guarded** job. The goal, the allowed paths and the tasks are rendered into the prompt text.
The other guards are stored with the job (`guards`, `description` and `session_policy` columns).

The dry run (the default) prints one block per spec:

- the row: interval, model, permission `auto`, `yolo_ok` 0, session `fresh`;
- one line per guard: the fidelity, the action and a detail;
  - fidelity: `EXACT`, `APPROXIMATE` or `NOT REPRESENTABLE`;
  - action: `convert`, `convert with warning` or `refuse`;
- the config snippets to add by hand (`jobs.work_root`, the provider models key). The importer never writes your config.
- the verdict.

Refusals:

- **Refused, can be accepted.** A precheck or gate that reaches outside the clone (an absolute path, `~`, `$HOME` or
  `..`) needs host execution. Accept it per run with `--accept host-exec`, or for one job with `--accept NAME:host-exec`.
  The job detail lists the accepted downgrade. Such a job is stored and never runs: k3code runs no job command on the
  host.
- **Refused, cannot be accepted.**
  - Network use: a URL, a network tool, a package install, or a remote file service such as Nextcloud or WebDAV in the
    goal, tasks, description, precheck or gate. Per-job network is off until scoped wrapper tools exist. The agent's own
    web search is not network use here: it runs in the daemon, not in the job's sandbox.
  - A precheck or gate that handles a credential.
  - A Claude model id.
  - `provider: claude-cli` or `pool/free`.
  - A missing, relative or system `workdir`, a `workdir` in `jobs.deny_workdirs`, or a `workdir` that exists here but
    is not a git repository. The path is normalised first (`/srv/x/../../etc` is `/etc`).
  - A `precheck`, `gate`, `provider`, `workdir` or `branch_base` that is not a string.

An engine job's name (or the file name, when the spec has no `name`) must be 1-64 of `a-z`, `0-9`, `-` and `_`: it
names the clone directory and the work branch. Any other name is an error.

A refused spec is listed with its reasons and never stored, and the run exits 1. A name that a stored job already has
is reported by the dry run as `SKIPPED on --apply`; `--apply` never overwrites a job.

`--apply` stores every accepted spec. Each one is stored paused and without a session, in permission mode `auto` with
`yolo_ok` off; any yolo or permission field in the spec is ignored. The detail (`/jobs status <job>`) shows the stored
guards and the fidelity summary.

**Imported engine jobs do not run in this build.** `/jobs resume`, `/jobs bg <job>` and the daemon refuse to start a job
that carries a guard k3code does not enforce, with the reply "guard enforcement is not available in this build yet" and
the names of these guards. An engine job always carries some (its gate, `workdir` and `allowed_paths`).
An unknown guard is refused too. The job loop enforces these guards, for a job that carries no others:

- `max_cycles_per_day`: after that many cycles in one local day the job stays active and waits until midnight. Cycles
  count when they start and are stored, so a daemon restart does not reset the count. A held tick does not count.
- `idle_backoff`: `true`, or a mapping with `max_factor` (2 to 64, default 8) and `dwell` (1 to 20, default 2). An idle
  cycle is a completed tick that called no tool except `read`, `grep` and `glob`. The wait doubles after every `dwell`
  idle cycles in a row, up to `max_factor` intervals. A completed cycle that used another tool ends the streak; failed,
  held and interrupted ticks neither count nor end it. `/jobs bg <job>` ends the wait. A continuous job has no interval,
  so it never waits. `false` is off. Any other setting refuses the job, with the reason.
- `cycle_timeout_s`: a whole number of seconds from 30 to 86400 (24 hours); any other value refuses the job. A cycle whose
  turn runs longer ends there, also while it waits for an approval. Its run is recorded as failed with "cycle timed out
  after N s", and the job waits as after any other error, so a job that only times out fails after the usual number of
  errors in a row. It is not a stop: the session, its goal and its queued prompts go on, and `/stop` during the cycle
  works as always. Waiting for another turn in the session does not count. Without the guard there is no timeout.
- `precheck`: a shell command that runs before each cycle's turn. Exit status 0: there is work, the turn starts. 10:
  nothing to do; the run is recorded as `standby`, no model is called, and neither the daily cap nor the turn cap counts
  it. The next look follows the interval (with its idle backoff), or comes after 60 seconds in a continuous job. Any
  other status, or more than 300 seconds (`cycle_timeout_s` if that is shorter), is a failed run with the reason in the
  job's log and `/jobs status`, and the job waits as after any other error.
  - It runs only when a turn could run: not while the daemon is halted or the session is stopped, paused or its plan
    refused. The KILL file and a halt are looked at directly before it, and all these checks again after it. `/stop`,
    `/daemon pause` and deleting the session end a running precheck, and no turn starts in that cycle.
  - It runs as a guarded job's bash does (see above): hardline rules, bwrap, a scrubbed environment, no network, the
    clone `<jobs.work_root>/<job>/work` as the only writable directory. A session with its own containment uses that.
    Nothing is asked. The run fails with the reason when there is no usable sandbox, when the clone is missing or a
    link, when its `.git` is not a real directory, or when the session's containment is another job's. k3code does not create the clone yet. The turn itself still runs in the job's own directory.
- `host_exec`: only `false`. `true` refuses the job.

Settings and prerequisites:

- `jobs.work_root`: where the private clones will go (`<work_root>/<name>/work`). Empty means `$XDG_DATA_HOME/k3code-job-work`
  (`~/.local/share/k3code-job-work`), which is not under k3code's install root.
- `jobs.deny_workdirs`: source directories (and everything under them) that an imported job may never use as its
  `workdir`, for example the live checkout of a deployed app or your main working tree. Default: none. List yours.
- bubblewrap (`bwrap`) on the daemon host. It is a prerequisite for confining a job's bash writes to `allowed_paths`.
  If the host's AppArmor blocks it, fix the profile. Never disable the sandbox for jobs.

## What a job needs

1. **The daemon.** Jobs run in it, not in the terminal that created them. `k3code service install` writes the systemd
   user unit (`k3code service install --dry-run` previews it); `k3code daemon` runs it by hand.
2. **Lingering.** A systemd user unit stops when the last login session ends, unless lingering is on. k3code never runs
   this for you (it needs sudo). Run it yourself:

   ```
   loginctl enable-linger $USER
   ```

   `k3code service install`, `k3code service status` and `k3code doctor` print this command and a warning when
   lingering is off. A missing daemon or missing lingering is a doctor warning, never a failure.

## The start limit

The unit sets `StartLimitIntervalSec=600` and `StartLimitBurst=6` with `Restart=always`. The daemon's own storm guard
turns safe mode on at the sixth start in 10 minutes; systemd stops restarting one start later, so background work is
already paused when it gives up. `k3code-recover.service` then waits 30 minutes and starts the daemon again.

## k3server and other shared hosts

Prepare and document only. Installing the unit and running `loginctl enable-linger` on k3server are done by the host's
owner; k3code and the agents working on it never restart or edit services there. Start on a personal workstation first.
