# Jobs

`/jobs` runs a prompt in the background, on an interval or continuously, inside the k3code daemon. The daemon keeps
running after the terminal closes, so a job goes on until it is stopped, finishes, or a guard pauses it.
This page covers the `/jobs` commands and what a job needs from the machine.

## What `/jobs` does

- `/jobs create [--interval 5m] [--forever] <prompt>` registers a named job in the daemon. Without an interval the next
  request starts as soon as the last one ends.
- `/jobs list`, `stop`, `pause`, `resume`, `logs`, `rm` manage jobs.
- `/jobs bg [--interval 5m] [--forever] [--max-turns N] [--budget-usd X] [--mode ...] [--allow/--deny ...] [--name N]`
  moves the current session to the daemon, so it keeps working after k3code exits. The flags are the ones `/jobs create`
  takes; the prompt is "Continue the task you were working on.". The session keeps its id and history and shows in the
  agents view under Jobs. Your terminal process releases the session first and gets a fresh one; only then does the
  daemon start ticking, so the session is never written from two processes. `/jobs bg` waits for a running turn
  (it refuses while one runs, or while a loop is bound to the session). Without a daemon it refuses, changes nothing
  and prints the service and linger commands.
- `/jobs bg <ref>` starts a paused, stopped or finished job again in the daemon.
- `/jobs attach <ref>` prints `k3code attach <session id>`; inside a TUI attached to the daemon it opens the session.
  Detaching does not stop the job. A prompt you type while a tick runs waits behind the tick and runs after it.
- Jobs inherit the daemon's guards: restart-storm safe mode (more than 5 daemon starts in 10 minutes pauses background
  work), `/daemon pause`, and the halt file.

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
