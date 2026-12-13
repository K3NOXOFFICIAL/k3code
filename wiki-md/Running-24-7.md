<!-- Mirrored from K3NOXOFFICIAL/k3code Main@7b90eb32. Edit the docs in the repo, not here. -->
<!-- Source: README.md|Running 24/7 -->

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
