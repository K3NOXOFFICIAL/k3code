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
  Such a job runs that command on the host under `env -i`; the job detail lists the accepted downgrade.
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

**Guarded jobs do not run in this build.** `/jobs resume`, `/jobs bg <job>` and the daemon refuse to start a job that
carries guards, with the reply "guard enforcement is not available in this build yet". Nothing enforces the guards yet.

Settings and prerequisites:

- `jobs.work_root`: where the private clones will go (`<work_root>/<name>/work`). Empty means `<data dir>/job-work`, for
  example `~/.local/share/k3code/job-work`.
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
