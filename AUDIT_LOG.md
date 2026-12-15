# k3code audit log

Running log of issues filed by the 24/7 audit loop. Each entry: issue number, title, slice, one-line summary. Dedup against this before filing.

## 2026-12-14 (this session)

- #501 [update] `git pull` in pull_checkout and three other subprocess calls have no timeout
- #502 [setup] state.py and update.py read text files with the locale default encoding
- #503 [research][low] BrowserManager._site_locks grows by one Lock per distinct site and is never pruned
- #504 [perf][tui] The 1.5 s strip poll sends 3 RPCs with no in-flight guard; the push it falls back from is not sent for interactive turns
- #505 [providers] A non-JSON error body (HTML or plain text from a relay) is dropped; the error becomes a bare HTTP status
- #507 [gateway][low] A socket client whose writer fails keeps receiving events: pump() has no error handling and its task is never watched
- #509 [learning][low] distiller.polish() swallows every failure with no log line, so a broken cheap-tier call is invisible
- #511 [learning] ExperimentStore._save writes experiments.json in place; a crash mid-write makes every experiment, and its rollback data, read back as empty
- #514 [gateway] close() cancels turn tasks but never waits for them, and never cancels _side_tasks: a cancelled turn can save over the closed store
- #515 [rust] k3d answers every frame with encode_response, so a server-to-client request (k3-N string id) can never be sent or answered
- #516 [dev] omni-worker.sh leaves the w/<name> worktree and branch behind on every finish, including a failed run
- #517 [tui][low] persistedAbandonedClarify only grows: clarify request ids are never removed, and the handler is per-process
- #518 [panes][low] PTY resizeMarks grows by one entry per resize and is only pruned when the output ring shifts past it
- #519 [panes][low] Daemon.shutdown() never clears pendingRequests; a request whose TUI result never arrives pins its requester connState until the TTL sweep runs
- #520 [router][low] CooldownStore.in_cooldown prunes expired entries, but reason_of and remaining_seconds do not: a long-lived store grows by one entry per distinct provider/model/base_url/account that ever failed
- #521 [routing][low] ModelCaller._escalation_emits grows by one entry per distinct escalation shape and is never pruned
- #522 [panes][low] PaneBridge._threads grows by one thread per hold and is never pruned; join() walks the whole list on every shutdown

## 2026-12-15 (this session)

- #490 [gateway] A client error frame with a non-dict `error` stalls the approval for 30 min
- #491 [tools] `read` past the end of a >10 MB file returns an empty result with no hint
- #492 [tools] `read` reports every OSError/ValueError as "File not found"
- #493 [service] `systemctl --user` calls have no timeout; a hung user manager blocks install/status
- #494 [daemon] Instance lock fd leaks if startup fails before the try block
- #495 [agent] A broken on_event sink is logged at debug level, so it disappears silently
- #496 [perf][skills] Slash-command listing re-walks every skill root on each keystroke; the parse cache is skipped
- #497 [tui] Slash commands update the UI first and swallow a failed config.set, so the setting looks saved but is not
- #523 [learning][low] DecisionLog._pid_cache grows by one entry per distinct cwd and is never pruned; prune() only deletes DB rows
- #524 [learning][low] Experiments: expire_stale marks experiments expired but never deletes them; experiments.json grows by one entry per experiment for the lifetime of the home
- #525 [learning][low] ReplayStore trim halves the file but keeps the newest half, not the oldest; a torn trim or a crash between append and trim leaves the file over MAX_FILE_BYTES
- #526 [gateway][low] sweep_empty runs once at daemon start, not periodically: a gateway that runs for weeks accumulates empty sessions and tombstones
- #527 [tui][enhancement] /view command: pin the To-Do view with the goal line, and a collapsible goal / auto-goal / To-Do block with per-element styling and toggles
- #528 [code-scanning] 43 open CodeQL alerts on Main: allocation-size overflow, integer conversion, clear-text sensitive data, ReDoS
- #529 [repo] 29 unmerged remote branches with no open PRs — triage and delete stale ones
- #530 [usage][low] usage.db is pruned at daemon start but never compacted, so the file keeps its peak size forever
- #531 [tui][security][low] Link-title fetch checks the private-host guard on the first URL only, then follows redirects and re-resolves DNS: internal hosts are reachable
- #532 [learning][low] stacks._subdirs returns no subdirectories at all when one entry cannot be stat'ed (the /mnt/c pagefile.sys case it already guards elsewhere)
- #533 [learning][low] delete_all() (/learned purge --all) deletes decisions but not turn_outcomes: per-turn rows survive a full purge
- #534 [confio][low] read_yaml lets yaml.YAMLError escape instead of raising ConfigError: /config set and setup paths traceback on a hand-edited broken config
- #536 [confio][low] The config lock only serialises the write: read-modify-write callers (config set, update-config, optimizer apply/rollback, chain config) still lose concurrent edits
- #538 [perf] k3code feels far slower than Claude Code or OpenCode on the same model: measure the gap, then split off each proven cause (tracker)
- #539 [perf][gateway] Full-transcript SessionStore.save runs synchronously on the shared event loop at many call sites while save_async exists
- #544 [perf][usage] UsageDB.aggregate groups every event in Python on the event loop: /stats over the whole usage.db takes ~0.5 s per 200k events (measured) and grows without bound
- #564 [learning][low] /optimizer status crashes with KeyError on a pre-design experiment: _describe() reads n_treatment/n_control from a legacy result that only has decision
- #565 [learning][low] experiments.json is read-modify-written with no lock: concurrent k3code processes lose session counts and can resurrect a rolled-back experiment
- #566 [learning][low] session_done expires an experiment before counting this session: one session short of the target, the A/B data is discarded and the patch is latched as rolled back
- #567 [learning][low] scope_accuracy of exactly 0 is read as missing ((x or 1) < 0.7): the worst-measured gate never gets its fix suggested
- #568 [learning][low] The gate-widening suggestion patches a constant gate_modes list instead of merging into the current one: other configured modes are lost while the experiment runs, and kept after it
- #575 [permissions][security] An unmatched user deny/ask rule on an MCP tool becomes allow in auto mode: _unmatched_stop_rule's ask carries no needs_human, so _finish converts it
- #576 [permissions][security] _words only takes a glued value from a short cluster's first letter: grep -vf.env notes never checks .env as a credential read (unlike grep -f.env)
- #577 [permissions][security] A glob-expanded word can become an option of a builtin-allowed command: sort * runs --compress-program, because _voids_allow only checks that matches are inside the roots
- #578 [permissions][security] _home_dot_path skips every $-prefixed word: cat $HOME/.config/git/credentials misses the home-dot guard that the relative and ~/ spellings hit
- #579 [permissions][security] _SENSITIVE_TARGET misses redirect targets protected_path guards (.envrc, .husky, .gitconfig): echo x > .envrc is allowed while editing the same file always asks

## Standing directions from Keno

- **Speed vs other harnesses**: k3code feels far slower than Claude Code/OpenCode on the same model. Tracker #538: measure, then split off each proven cause. Never close this line as "no repro" without numbers.

## Unaudited areas (next iterations)

- panes/internal/session/session.go (5184 lines) — partial (resizeMarks, pendingRequests, subscribers)
- panes/internal/session/daemon.go (2148 lines) — partial (shutdown, pendingRequests)
- panes/internal/session/tuiclient.go (2396 lines) — not started
- panes/internal/app/* (3002 render_sidebar.go, 2775 update.go, 2324 session.go) — not started
- tui/src/domain/* (16 files) — not started
- tui/src/k3/* (agentStripStore, agentViewStore, proposalsStore) — not started
- tui/src/lib/* (mathUnicode.ts) — partial (externalLink, memory, subagentTree, widgetGrid, terminalSetup, text done)
- core/src/k3code/learning/hub.py (722 lines) — partial (_last_failure, _tasks)
- core/src/k3code/gateway/server.py — partial (pump, close, _side_tasks, _send_raw)
- core/src/k3code/permissions/hardline.py (4469 lines) — not started
- scripts/chaos/* — not started
- scripts/ci/* — not started
- scripts/release/* — not started
- core/scripts/* (demo_ultracode.py, eval_classifier.py, eval_score.py, live_panes_demo.py, measure_token_efficiency.py) — not started

## Patterns seen (for dedup and future slices)

1. **Unbounded state, no independent prune.** #503, #517, #518, #520, #521, #522. Every one is a dict/list/set that grows by one entry per distinct key (site, clarify id, resize, provider/model/base_url/account, escalation shape, hold) and is only pruned when another path happens to run (output ring shift, TTL sweep, fingerprint change). Fix pattern: prune on read, or prune on append when count exceeds a bound.
2. **Shutdown cleanup gaps.** #514 (close never waits for turn tasks, never cancels _side_tasks), #519 (Daemon.shutdown never clears pendingRequests), #494 (daemon instance lock fd leak). Fix pattern: in shutdown, cancel or await side tasks with a bounded wait; clear maps that pin connState; close channels so blocked waiters return.
3. **Silent swallow.** #509 (distiller.polish), #495 (broken on_event sink at debug), #505 (non-JSON error body dropped). Fix pattern: log at warning, not debug, or return the error to the caller.
4. **Missing timeout.** #501 (git pull), #493 (systemctl --user), #507 (pump no error handling). Fix pattern: every subprocess and network call gets a timeout; every pump has an error handler.
5. **Locale/encoding.** #502 (state.py, update.py read text with locale default). Fix pattern: open with encoding="utf-8" explicitly.
6. **Worktree/branch leftover.** #516 (omni-worker.sh). Fix pattern: on status=ok, remove worktree and branch; on status=fail, keep with a flag.

## Dedup rules

- Before filing, search `gh issue list -R K3NOXOFFICIAL/k3code --state all --search "<key phrase>"`.
- If an open issue covers the same slice and the same class, add a comment instead of filing.
- If a closed issue covers it, check whether the fix landed; if not, reopen or file a follow-up.
- One issue per slice per class. Don't file the same unbounded-state bug twice for the same dict.