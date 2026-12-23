# k3code TUI Gateway Contract Map

This document maps every JSON-RPC method and server→client event in the vendored Hermes TUI (`tui/`) to the gateway contract in `tui_gateway/contracts/*.py`. The contract is the single source of truth; this map is for k3code implementers.

**Source:** Hermes Agent commit `4127d78da84b1eee105f298979cc57cc7457f98d`  
**Generated from:** `tui_gateway/contracts/` (Python Pydantic models) → `tui/shared/gateway-contract.generated.ts`  
**TUI calls ~40 methods** of the ~121 registered; the rest are desktop/dashboard-only.

---

## Classification Legend

| Class | Meaning |
|-------|---------|
| **M1-core** | Needed for chat, streaming, tools, approvals, sessions, model, config, slash commands, sub-agent/agents panel |
| **later** | Goals, loops, cron, and other features k3code will add later |
| **cut** | Nous-specific features to remove or stub: billing, free_tier, subscription, connectors, vault, voice, wake, bot_relay, hosted rooms, pets |

---

## Client → Server Methods (RPC)

### M1-core (33 methods)

| Method | Params | Result | Used by TUI | Notes |
|--------|--------|--------|-------------|-------|
| `session.create` | `{profile?, cwd?, model?, goal?, tools?, compact?}` | `{session_id, info: SessionLiveInfo}` | ✅ | New chat session |
| `session.list` | `{limit?, offset?, include_hidden?, cwd?, archived?}` | `{sessions: SessionListItem[]}` | ✅ | Session picker/history; `cwd` keeps that project's non-empty, non-automation sessions (limit applied after). Archived sessions are left out; `archived: true` lists only them. k3code adds `updated_at` (epoch s of the last save) and `archived_at` (epoch s, `null` when not archived) to each row, and `job_name`, `job_state` and `last_tick_at` to a session a job still owns (the agent view lists it under Jobs) |
| `session.archive` | `{session_ids: string[], archived?}` | `{archived: number, skipped: {id, reason}[]}` | ✅ | Archive stored sessions (`archived` defaults to true; false restores them, which also counts as "keep": they are not proposed again until saved again). A live session is skipped with reason `live` (it is in use; attaching took it out of the archive), an id with no stored row with `unknown`; `archived` counts the rows that changed. Never changes `updated_at`. Needs the daemon token on a socket |
| `session.archive_decline` | `{session_ids: string[]}` | `{declined: number}` | ✅ | "Keep, stop asking": `session.archive_suggestions` leaves these sessions out until each is saved again. Needs the daemon token on a socket |
| `session.archive_suggestions` | `{cwd}` | `{days, total, items: {id, title, preview, idle_days, message_count}[]}` | ✅ | Archive proposals: that project's non-empty, non-automation, unarchived sessions not saved for `days` (`retention.session_archive_days`, default 14; `0` = off and an empty reply), oldest first, at most 20 in `items` (`total` counts all). Live, current, attached and loop/automation-bound sessions are never proposed (none at all without the automation engine) |
| `session.active_list` | `{current_session_id?}` | `{sessions: ActiveSession[]}` | ✅ | Agent strip / switcher; a live session's row carries `offline_protection` (false when its NetWatch failed to start: no offline pause/resume), `started_at` (when the stored session was created: age and sorting only) and `turn_started_at` (epoch s the turn in flight started, also while paused or waiting on an approval; `null` between turns): the "working N" time counts from `turn_started_at`, and a row without one shows no time; `stopped` is true when the user ended the last turn; `k3task` marks a session `session.pause` works on, `task_paused` one the user paused (with a turn in flight: it is still finishing its step) |
| `session.resume` | `{session_id, compact?}` | `{session_id, info: SessionLiveInfo}` | ✅ | Resume stored session; if it was archived it leaves the archive, and counts as "keep" for the archive proposals until it is saved again |
| `session.activate` | `{session_id}` | `{session_id, info: SessionLiveInfo}` | ✅ | Switch active session; it leaves the archive, as with `session.resume` |
| `session.delete` | `{session_id}` | `{deleted: boolean}` | ✅ | Delete session |
| `session.title` | `{session_id, title}` | `{ok: boolean}` | | Auto-titling (server sends `session.title` event) |
| `session.interrupt` | `{session_id, hold?}` | `{interrupted: boolean}` | ✅ | Stop current turn. `hold: true` (the agent view's `x`) keeps the session stopped: its background commands end, the job that owns it is stopped, and a `prompt.submit` with both `automated` and `background` is refused from then on, also after a daemon restart. Typed prompts still run |
| `session.pause` | `{session_id, paused?}` | `{paused, finishing_step}` | ✅ | Pause a k3task session (`paused: false` resumes it); an error on any other session and on a stopped k3task. The turn ends after its current step, with `message.complete` status `paused`; `finishing_step` is true while that step runs. Until it is resumed, also after a daemon restart, a `prompt.submit` with both `automated` and `background` is refused and its goal waits. Typed prompts still run. Resuming starts the next turn |
| `session.steer` | `{session_id, text, automated?, paste_spans?}` | `{steered: boolean}` | ✅ | Inject user text mid-turn. A steering message that no running loop takes runs as the next prompt, so, unless `automated` is true, it is routed like a typed prompt (wake words, ultracode mode) |
| `session.control.read` | `{session_id}` | `{control: SessionControlSnapshot}` | ✅ | Read goal/loop/heartbeat |
| `session.control` | `{session_id, goal?, loop?, heartbeat?}` | `{ok: boolean}` | | Write goal/loop/heartbeat |
| `session.workspace.move` | `{session_id, path}` | `{ok: boolean}` | | Move session cwd |
| `session.branch_stored` | `{session_id, branch_name?}` | `{session_id}` | | Fork stored session |
| `session.most_recent` | `{}` | `{session_id?, info?}` | | Last session with at least one message (automation runs and archived sessions excluded) |
| `session.events.since` | `{session_id, seq}` | `{events: GatewayEvent[]}` | | Event replay |
| `session.events.stats` | `{session_id}` | `{total, by_type}` | | Event stats |
| `prompt.submit` | `{session_id, text, attachments?, images?, files?, model?, tools?, compact?, automated?, paste_spans?}` | `{turn_id}` | ✅ | Send user message. `automated` (boolean, default false): the text was generated by the TUI, not typed (a `/skill` expansion, the `/go` send, an accepted proposal); it skips wake words and the ultracode mode. See "k3code `/tune` additions" below |
| `clipboard.paste` | `{session_id}` | `{attached: false, message}` | ✅ | Image paste: not supported yet (text-only providers); the TUI shows `message` |
| `paste.collapse` | `{text, session_id?}` | `{path, chars, lines}` | ✅ | A large paste shown as a token: stored 0600 at `$K3CODE_HOME/pastes/<session>/<sha256[:16]>.txt` (the caller's live session; removed with the session) |
| `process.list` | `{session_id}` | `{processes: ProcessEntry[]}` | ✅ | Processes dock (polled): running foreground `bash` commands and background jobs. Each entry: `session_id` (the process's own row id: the job id, or `fg<pid>`), `kind`, `pid`, `command`, `cwd`, `started`, `status` (`running`/`exited`), `uptime_seconds`, `exit_code`, `exited_at`, `completion_reason`, `output_preview` (last 2 KiB) |
| `image.attach` | `{session_id, data_uri, name?}` | `{id}` | ✅ | Attach image |
| `image.attach_bytes` | `{session_id, base64, mime, name?}` | `{id}` | | Attach image from bytes |
| `image.detach` | `{session_id, path}` | `{ok: boolean}` | ✅ | Detach image |
| `file.attach` | `{session_id, path, name?}` | `{id}` | | Attach file |
| `pdf.attach` | `{session_id, data_uri, name?}` | `{id}` | | Attach PDF |
| `input.detect_drop` | `{session_id, text}` | `{matched, text?, name?, is_image?}` | ✅ | Is `text` one existing file (quoted, escaped, `~`, `file://` or relative to the session directory)? Then `text` is `@path` (`@"path"` with whitespace). Needs the daemon token on a socket (it reads the filesystem) |
| `command.dispatch` | `{name, arg?, session_id}` | `CommandResult` | ✅ | Slash commands |
| `slash.exec` | `{command, session_id}` | `SlashExecResponse` | ✅ | Internal slash exec |
| `model.options` | `{provider?, profile?, session_id?}` | `ModelOptionsResult` | ✅ | Model picker (the session switcher). `model` is the key the session is on, not only `default_model`; `provider` is the block its turns try first (its `/provider` pick, else `default_provider`, else the first block) and that row has `is_current: true`. Each row's `models` lists the model keys; k3code adds `model_ids` (key → the model id it sends to on that block, the first of a list), `descriptions` (key → the config `descriptions` text, empty ones left out), `capabilities` (key → `{reasoning, fast}`: `reasoning` is whether the block sends that model an effort level, a key whose answer is unknown is left out and the picker keeps its effort step; `fast` is always false), and the key state: `auth_type` (`api_key`, or `none` for claude-cli and keyless endpoints), `authenticated`, `key_env` (the variable's name, never its value) and a `warning` when the key is missing. The `/tune` popup uses `tune.get` instead |
| `model.save_key` | `{slug, api_key, session_id?}` | `{provider}` | ✅ | Store the key of provider block `slug` where the setup wizard does (0600 `~/.config/k3code/env`, under the block's `api_key_env`) and use it from the next turn; `provider` is the fresh `model.options` row. Refused (invalid params, nothing written): a block that takes no key, a key with whitespace, quotes or control characters, a variable the daemon's environment sets to another value (it would win), a variable another endpoint shares. The key is never echoed. Needs the daemon token on a socket |
| `model.disconnect` | `{slug, session_id?}` | `{slug, name, disconnected, provider}` | ✅ | Remove the saved key of block `slug` (its line in `~/.config/k3code/env`) and stop using it; the block stays in config.yaml. A key from the daemon's environment is refused, so `disconnected` is never true while the key is still used. Needs the daemon token on a socket |
| `config.get` | `{key: "full" \| "mtime" \| ...}` | `ConfigFullResponse \| ConfigMtimeResponse` | ✅ | Config polling |
| `config.set` | `{key, value, profile?}` | `{ok: boolean}` | | Write config. `key: "model"` takes `<model-key> [--provider <name>] [--reasoning <level>] [--global]` (the old picker's string): the key is set on the session, `--provider` pins the session to that provider block like `/provider` (an unknown name is an invalid-params error and nothing changes), `--reasoning` also sets its effort, `--global` also saves it as the default model (see `tune.set`) |
| `setup.status` | `{}` | `{provider_configured, free_tier, ...}` | | Setup status |
| `system.battery` | `{}` | `{percent?, charging?, ...}` | ✅ | Battery status |

### Later (12 methods)

| Method | Params | Result | Notes |
|--------|--------|--------|-------|
| `session.compress` | `{session_id, target_tokens?}` | `{compressed: boolean}` | Context compaction |
| `session.close` | `{session_id, disposable_only?}` | `{closed: boolean, reason?}` | Close without delete. `disposable_only` (default false; send it after attaching elsewhere) closes only an empty, idle session with no active loop or automation bound to it (its stored row stays); a session with messages, work or a bound automation is left alone with `{closed: false, reason}`, not an error |
| `delegation.status` | `{}` | `{active[], paused, max_depth, max_concurrent}` | Sub-agent panel |
| `delegation.pause` | `{paused}` | `{paused: boolean}` | Pause delegation |
| `subagent.list` | `{session_id}` | `{subagents: ActiveSubagent[]}` | Sub-agent panel; a finished child's row carries `duration_seconds` (`null` while it runs), which the agent strip uses to drop it a minute after its end |
| `subagent.steer` | `{session_id, subagent_id, text}` | `{steered: boolean}` | Steer sub-agent |
| `subagent.tail` | `{session_id, subagent_id}` | `{text}` | View sub-agent output |
| `subagent.interrupt` | `{session_id, subagent_id}` | `{interrupted: boolean}` | Interrupt sub-agent |
| `prompt.background` | `{session_id, task, model?}` | `{task_id}` | /background side agent |
| `prompt.btw` | `{session_id, question}` | `{task_id}` | /btw side question |
| `preview.restart` | `{session_id}` | `{task_id}` | Preview restart agent |
| `spawn_tree.save/load/list` | various | various | Sub-agent tree persistence |

### Cut (76 methods)

#### Billing / Subscription / Free Tier (14)
| Method | Notes |
|--------|-------|
| `billing.state` | Full billing state |
| `billing.step_up` | Device flow for billing scope |
| `subscription.preview` | Preview plan change |
| `subscription.upgrade` | Upgrade subscription |
| `billing.charge` | One-time charge |
| `billing.charge_status` | Poll charge status |
| `billing.auto_reload` | Configure auto-reload |
| `free_tier.status` | Free tier status |
| `free_tier.provision` | Provision free tier |
| `free_tier.ack_notice` | Acknowledge notice |
| `diagnostics.share_nous` | Share diagnostics with Nous |
| `verification.status` | Identity verification |
| `profiles.create` | Create profile |
| `onboarding.ensure_setup_profile` / `onboarding.reset_setup_profile` | Setup flow |

#### Connectors / Vault / Vault (20)
| Method | Notes |
|--------|-------|
| `connectors.list` / `connectors.connect` / `connectors.catalog` | External integrations |
| `connectors.accounts` / `connectors.accounts.remove` | Connected accounts |
| `connectors.policy.get` / `connectors.policy.set` | Connector policies |
| `connectors.tools` | Connector tools |
| `connectors.operation.status` / `connectors.operation.wake` | Long-running ops |
| `connection.respond` | Connection approval |
| `vault.list` / `vault.sources` / `vault.source.set` | Password manager |
| `vault.unlock` / `vault.lock` / `vault.add` / `vault.remove` | Vault ops |
| `vault.unlock_prompt` / `vault.save_login` / `vault.code` | Vault prompts (server→client) |

#### Voice / Wake / Pets (11)
| Method | Notes |
|--------|-------|
| `voice.toggle` / `voice.record` / `voice.tts` | Voice I/O |
| `wake.start` / `wake.stop` / `wake.pause` / `wake.resume` / `wake.status` / `wake.feed` | Wake word |
| `pet.cancel` / `pet.gallery` / `pet.info.meta` / `pet.cells` / `pet.select` | Pet sprites |

#### Bot Relay / Groups / Hosted Rooms (9)
| Method | Notes |
|--------|-------|
| `bot_relay.roster.sync` / `bot_relay.outbox.drain` / `bot_relay.deliver` / `bot_relay.reply` | Bot relay |
| `groups.capabilities` / `groups.list` / `groups.state` / `groups.peer.*` / `groups.stop` / `groups.approve` / `groups.retry` / `groups.promote` | Hosted rooms |

#### Display / Desktop GUI (12)
| Method | Notes |
|--------|-------|
| `display.status` / `display.thumbnail` / `display.start` / `display.stop` / `display.observe` / `display.install` | Desktop display |
| `display.lease.acquire` / `display.lease.release` | Display lease |
| `browser.manage` | CDP browser. k3code: `_browser_manage` in `core/src/k3code/gateway/server.py`; attaches only to `browser.cdp_url` (off by default) |
| `preview.open` / `preview.close` / `preview.act` / `preview.read` | Desktop preview |
| `layout.apply` / `pane.reveal` / `tour` / `window.read` / `terminal.read` | Desktop layout |

#### Other (10)
| Method | Notes |
|--------|-------|
| `cli.exec` | CLI command exec |
| `shell.exec` | Shell exec |
| `image.generate` | Image generation |
| `llm.oneshot` | One-shot LLM |
| `handoff.state` / `handoff.fail` | Session handoff |
| `project.facts` | Project facts |
| `gateway.capabilities` / `client.capabilities` / `ping` | Capability negotiation |
| `setup.runtime_check` | Runtime diagnostics |
| `clarify.lock` | Clarify early lock |

---

## Server → Client Events (Notifications)

### M1-core (24 events)

| Event | Payload | TUI Handler | Notes |
|-------|---------|-------------|-------|
| `gateway.ready` | `{skin, change_events, replay_epoch, heartbeat?}` | ✅ | Connection established |
| `skin.changed` | `SkinPayload` | ✅ | Live skin reload |
| `session.info` | `SessionLiveInfo` | ✅ | Session settings. k3code adds `ultra_mode` (`"off"` or `"ultracode"`) next to `reasoning_effort`; re-emitted when `/tune`, `/ultracode on\|off` or `tune.set` changes the model, the effort or the mode |
| `session.title` | `{session_id, title}` | | Auto-title |
| `session.resume_progress` | `{phase, status, message_count?, message?}` | | Resume hydration |
| `session.reclaimed` | `{session_id, stored_session_id, reason}` | | Session stolen |
| `session.control.update` | `{control: SessionControlSnapshot}` | ✅ | Goal/loop/heartbeat |
| `session.usage` | `{usage: Usage}` | | Mid-turn usage. `Usage` is `{prompt_tokens, completion_tokens, total_tokens, cache_read_tokens, cache_write_tokens}`; the cache counts are part of `prompt_tokens` (0 = none or not reported) |
| `message.start` | `{}` | ✅ | Turn begins |
| `message.delta` | `{text, rendered?, verbose?}` | ✅ | Streaming text |
| `reasoning.delta` | `{text, rendered?, verbose?}` | ✅ | Streaming reasoning |
| `reasoning.available` | `{text, rendered?, verbose?}` | ✅ | Non-stream reasoning |
| `thinking.delta` | `{text, rendered?, verbose?}` | | Legacy thinking |
| `message.interim` | `{text, already_streamed}` | ✅ | Interim assistant text |
| `message.complete` | `{text, usage, status, reasoning, warning, billing, error, provider, model, hops, ...}` | ✅ | Turn complete (`status` `paused`: the user paused the k3task, see `session.pause`; `usage` as in `session.usage`). `provider`/`model`: the fallback-chain entry that gave the turn's last answer ("" when none did); `hops`: the entries the turn's calls passed over, in order, as `{provider, model, reason}` (`reason`: rate_limit, server, context_overflow, content_filter, ...) |
| `status.update` | `{kind, text}` | ✅ | Status line |
| `tool.start` | `{tool_id, name, context?, args?, args_text?, preview?, labels?}` | ✅ | Tool call start |
| `tool.complete` | `{tool_id, name, args?, duration_s, result, summary, result_text, inline_diff?, todos?, revision?, labels?}` | ✅ | Tool call done |
| `tool.generating` | `{name}` | ✅ | Model emitting tool args |
| `tool.output_risk` | `{tool_id, name, risk, findings[], redacted}` | | Risk classification |
| `todo.updated` | `{todos[], revision}` | ✅ | Todo list |
| `notification.show` | `{text, level, kind, ttl_ms?, key?, id?}` | ✅ | Toast/status |
| `notification.clear` | `{key}` | ✅ | Dismiss toast |
| `error` | `{message}` | ✅ | Session-level error |

### Later (13 events)

| Event | Payload | Notes |
|-------|---------|-------|
| `subagent.spawn_requested` | `SubagentEventPayload` | Delegation accepted |
| `subagent.start` | `SubagentEventPayload` | Child started |
| `subagent.progress` | `SubagentEventPayload` | Batched tool progress |
| `subagent.thinking` | `SubagentEventPayload` | Child reasoning |
| `subagent.tool` | `SubagentEventPayload` | Child tool call |
| `subagent.complete` | `SubagentEventPayload` | Child finished |
| `background.complete` | `{task_id, text, question?}` | /background done |
| `btw.complete` | `{task_id, text, question?}` | /btw done |
| `preview.restart.complete` | `{task_id, text, question?}` | Preview restart done |
| `preview.restart.progress` | `{task_id, text, level?}` | Preview restart progress |
| `moa.reference` | `{label, text, index?, count?}` | Mixture of Agents |
| `moa.aggregating` | `{aggregator}` | MoA aggregator |
| `moa.progress` / `moa.phase` | progress/phase | MoA phases |

### Cut (34 events)

#### Billing / Voice / Wake / Pets (12)
| Event | Notes |
|-------|-------|
| `billing.step_up.verification` | `{verification_url, user_code}` |
| `voice.status` / `voice.transcript` / `voice.interrupted` | Voice recorder |
| `wake.detected` | `{phrase, profile?, start_new_session}` |
| `pet.changed` / `pet.generate.progress` / `pet.hatch.progress` | Pet sprites |

#### Desktop GUI / Browser (10)
| Event | Notes |
|-------|-------|
| `preview.open` / `preview.close` | Desktop preview |
| `layout.apply` / `pane.reveal` | Desktop layout |
| `message.reaction` | Emoji reaction |
| `agent.terminal.output` / `terminal.close` | Background process |
| `browser.progress` | CDP progress |
| `browser.controller.command` / `browser.controller.cancel` | Browser control |

#### Change Watcher Signals (7)
| Event | Notes |
|-------|-------|
| `cron.changed` | Refetch cron list |
| `sessions.changed` | Refetch session list |
| `projects.changed` | Refetch Projects sidebar |
| `platforms.changed` | Refetch platform status |
| `pairing.changed` | Refetch pairing |
| `bot_relay.outbox.pending` | Drain bot relay outbox |
| `tip.show` | Desktop tooltip |

#### Review / Reaction (3)
| Event | Notes |
|-------|-------|
| `review.summary` | Background review |
| `reaction` | `{kind}` - affection reaction |
| `setup.ready` | Free-tier bootstrap done |

---

## Server → Client Requests (Callbacks)

| Request | Params | Result | TUI Handles | Classification |
|---------|--------|--------|-------------|----------------|
| `clarify` | `{question, choices?, multi_select?, questions?: [{qid, question, header?, choices?, descriptions?, multi_select?}], answers?}` | `{answer?, answers?, chat?}` (batch: one `{answers}` frame on Submit, multi-select values a JSON array string; `chat: true` = "Chat about this"; `{answer: ""}` = cancel) | ✅ | M1-core |
| `approval` | `{request_id, command, description, preview?, choices[], allow_permanent?, allow_session?, smart_denied?, tool_name?, session_id_hint?, ...}` | `{choice, all?}` | ✅ | M1-core |
| `sudo` | `{command}` | `{value}` | | M1-core |
| `secret` | `{env_var, prompt, metadata?}` | `{value}` | | M1-core |
| `vault.unlock_prompt` | `{backend, display_name}` | `{value}` | | **cut** |
| `vault.save_login` | `{origin, site}` | `{value}` | | **cut** |
| `vault.code` | `{site?, hint?}` | `{value}` | | **cut** |
| `terminal.read` | `{start?, count?}` | `{value}` | | **cut** (desktop) |
| `preview.read` | `{start?, count?}` | `{value}` | | **cut** (desktop) |
| `window.read` | `{}` | `{value}` | | **cut** (desktop) |
| `preview.act` | `{action, ref?, selector?, text?, key?, submit?, full?, to?, amount?, max?, allow_shortcut?}` | `{value}` | | **cut** (desktop) |
| `tour` | `{action, surface?, selector?, title?, text?, side?, steps?, step_index?}` | `{value}` | | **cut** (desktop) |
| `request.cancel` | `{id, method, reason}` | — | ✅ | M1-core |

`approval.preview` is sent only for `write` and `edit`: the change the call would make, as a unified diff (a new file is listed as `+` lines), capped at 200 lines of 400 characters. A file too large or not UTF-8, or an edit that will fail, gets a one-line note in parentheses instead; if making the preview fails, the field is left out and the request is sent anyway. The TUI draws it under the command, 16 rows at a time; `[` and `]` page through the rest.

---

## Transport

### Stdio (Primary for k3code)
- **Launch:** TUI spawns `k3code gateway --stdio` as child process
- **Framing:** newline-delimited JSON-RPC 2.0 on stdin/stdout
- **Stderr:** captured as `gateway.stderr` events (log tail)
- **Handshake:** First frame from gateway is `gateway.ready` event
- **Heartbeat:** None (stdio is reliable); liveness via `gateway.ready` replay_epoch on reconnect

### WebSocket (Attach mode)
- **Env:** `K3CODE_TUI_GATEWAY_URL` (ws:// or wss://)
- **Framing:** JSON-RPC 2.0 over WebSocket frames
- **Heartbeat:** `gateway.ready.heartbeat=true` enables ping/pong (30s interval, 90s deadline)
- **Sidecar:** `K3CODE_TUI_SIDECAR_URL` mirrors events to dashboard
- **Reconnect:** Exponential backoff (1s base, 30s cap, no jitter)

### Environment Variables

| Variable | Purpose |
|----------|---------|
| `K3CODE_TUI_GATEWAY_URL` | Attach to existing gateway (WS URL) |
| `K3CODE_TUI_SIDECAR_URL` | Mirror events to sidecar (WS URL) |
| `K3CODE_PYTHON` | Python interpreter for spawned gateway |
| `K3CODE_CWD` | Working directory for gateway |
| `K3CODE_PYTHON_SRC_ROOT` | Source root of the Python gateway (import guard) |
| `K3CODE_TUI_STARTUP_TIMEOUT_MS` | Startup timeout (default 15s) |
| `K3CODE_TUI_RPC_TIMEOUT_MS` | RPC timeout (default 120s) |
| `K3CODE_TUI_FORCE_OSC52` | `1` forces the OSC 52 clipboard escape sequence, `0` suppresses it (also `K3CODE_TUI_CLIPBOARD_OSC52`, `K3CODE_TUI_COPY_OSC52`) |
| `K3CODE_TUI_DIM` | `1` uses ANSI dim, `0` uses a dimmed colour instead |
| `K3CODE_TUI_TRUECOLOR` | `1` keeps truecolor on Apple Terminal |
| `K3CODE_TUI_DISABLE_MOUSE_CLICKS` | `1` ignores mouse clicks |
| `K3CODE_TUI_REMOTE` | Slow-link mode for a TUI on a slow terminal link (ssh, a phone client): `1` forces it on, `0` forces it off. It beats `display.remote_mode` (`auto`, `on` or `off`, read from `config.yaml`), which beats the default auto-detection (an SSH session: `SSH_CONNECTION`, `SSH_CLIENT` or `SSH_TTY` set). Remote mode draws at most 10 frames a second (local: about 60), batches streamed text every 250 ms, probes the mouse mode every 30 s (local: 2 s), and ticks the spinner, the elapsed clock and the token count once a second (local: 250 ms). If the terminal answers a cursor position request (`ESC [ ? 6 n`) at startup, remote mode also paces its writes: it sends one such request after each frame, writes the next frame only when the answer is back (at most 2 s), and uses non-blocking writes meanwhile. A terminal that never answers, or stops answering, keeps or gets the plain blocking writes. One lost answer costs one 2 s wait: the TUI then sends a device attributes request (`ESC [ c`) to realign, and goes on pacing. Before a hand-off to an external program or an exit on a signal it waits up to 1.5 s for the frame in flight. Under tmux or Zellij the answer comes from the multiplexer, so this pacing stays off |
| `K3CODE_TUI_SYNC_OUTPUT` | Forces DEC 2026 synchronized output (BSU/ESU, and the scroll-region path that needs it): `1` on, `0` off. It beats everything, a multiplexer included. Without it, the TUI asks the terminal (DECRQM 2026, which works over SSH): an answer of set, reset or permanently set turns it on, except under tmux or Zellij. A terminal that does not answer is detected from the environment (`TERM_PROGRAM`, `TERM`, ...) as before |
| `K3CODE_PTY_HOST` | `dashboard` when a dashboard terminal hosts the TUI |
| `K3CODE_INK_DEBUG_ERRORS` | Any value prints internal Ink errors to stderr |

The terminal knobs (`K3CODE_TUI_FORCE_OSC52` and its two aliases, `_DIM`, `_TRUECOLOR`, `_DISABLE_MOUSE_CLICKS`, `K3CODE_PTY_HOST`, `K3CODE_INK_DEBUG_ERRORS`) also read their old `HERMES_*` name as a fallback; `K3CODE_` wins when both are set. `K3CODE_CWD` falls back to `HERMES_CWD` when the TUI spawns the gateway directly. The other rows read `K3CODE_*` only. `tui/src/__tests__/envPrefix.test.ts` fails on a `HERMES_` read in the TUI sources with no `K3CODE_` counterpart in the same file.

### Gateway Launch (k3code Integration)

```
k3code (CLI)
    └─ spawns k3code-tui (built TUI binary)
            └─ spawns k3code gateway --stdio (Python gateway)
                    stdin/stdout  ↔ JSON-RPC
                    stderr        → gateway.stderr events
```

**Configuration location in TUI:** `tui/src/gatewayClient.ts` → `resolvePython()`, `startSpawnedGateway()`, `startAttachedGateway()`

The TUI decides the transport:
1. If `K3CODE_TUI_GATEWAY_URL` is set → WebSocket attach mode
2. Otherwise → spawn `python -m tui_gateway.entry` as child process

For k3code: `k3code` leaves `K3CODE_TUI_GATEWAY_URL` unset, lets TUI spawn the stdio gateway.

---

## Summary Counts

| Category | Methods | Events | Requests |
|----------|---------|--------|----------|
| **M1-core** | 33 | 24 | 4 (clarify, approval, sudo, secret) |
| **later** | 12 | 13 | 0 |
| **cut** | 76 | 34 | 9 (vault.*, terminal.*, preview.*, tour) |
| **Total** | **121** | **71** | **13** |

---

## TUI Components Referencing Cut Features

| Component | Cut Features Referenced |
|-----------|------------------------|
| `components/billingOverlay.tsx` | `billing.*`, `subscription.*`, `free_tier.*` |
| `components/subscriptionOverlay.tsx` | `subscription.preview`, `subscription.upgrade` |
| `components/petPicker.tsx` / `petSprite.tsx` / `petPolling.ts` | `pet.*` methods/events |
| `components/voiceSubmitModeRenderer.tsx` | `voice.*`, `wake.*` methods/events |
| `components/connectionSetupOverlay.tsx` | `connectors.*`, `connection.respond` |
| `components/pluginsHub.tsx` | `plugins.manage` (MCP plugins - keep) |
| `components/skillsHub.tsx` | `skills.manage` (keep) |
| `components/branding.tsx` | `billing.state` for org info |
| `app/slash/commands/subscription.ts` | Subscription slash commands |
| `app/slash/commands/wake.ts` | Wake slash commands |
| `app/slash/commands/topup.ts` | Billing topup |
| `lib/petPolling.ts` | `pet.info.meta`, `pet.cells` |
| `app/usePet.ts` | Pet state |
| `app/wakeState.ts` | Wake state |

These components should be hidden/stubbed in k3code M1. The pet/voice/wake/billing overlays can be conditionally rendered based on a `k3codeMode` flag.

---

## Next Steps for k3code M1

1. Implement the 33 M1-core methods in `core/` Python gateway
2. Emit the 24 M1-core events from the gateway
3. Handle the 4 M1-core server requests (clarify, approval, sudo, secret)
4. Hide/stub the 76 cut methods and 34 cut events
5. Wire stdio transport in `core/gateway_entry.py` matching `tui_gateway/entry.py`
6. Add `k3codeMode` flag to TUI to hide cut components

## k3code M4b additions (Python gateway; not part of the Hermes contract)

RPC: `prompt.background {session_id, text?, no_subagents?}` (with `text`: new background session; `no_subagents: true`
bars that session from starting agents or background sessions and is echoed in the reply; without `text`: hand the running turn
to a background session and attach the client to a fresh one → `{session_id, new_session_id, status, info}`),
`subagent.list`, `subagent.interrupt`, `subagent.tail` (served for the children of the `task` tool, fan-out and the
ultra commands). Slash commands: `/bg`, `/ultraplan`, `/ultracode`, `/ultraresearch`, `/artifacts`.

Events (all carry `session_id`): `subagent.spawn_requested|start|tool|progress|complete` (payload: `subagent_id`,
`parent_id`, `depth` (0-based), `goal`, `model`, `task_index`, `task_count`, `tool_count`, `status`, `agent_type`,
`tier`, `tool_name`/`tool_preview`, `summary`, `duration_seconds`). A child of the `task` tool waits for one of its
session's slots (up to `autonomy.fanout.max_parallel`, at most 4, run at once; 2 for IO-heavy work, 1 while the machine
is hot; `delegation.status` reports that limit as `max_concurrent_children`): `spawn_requested` carries
`status: "queued"` as before, a child that has to wait also sends one `subagent.progress` with `status: "queued"` and
`text` `queued: N sub-agents running (limit L)` (or `queued: sub-agents are paused (/agents resume)` while `/agents pause`
or `/daemon pause` holds it; a new reason sends one more), and `subagent.start` comes when it gets a slot. A child
interrupted while queued sends no `subagent.start`, only `subagent.complete` (`status: "interrupted"`). A sub-agent's approval
request starts its `description` with `sub-agent '<goal>' asks`, and one session has one tool approval request open at a
time. Further events: `fanout.plan {fanout_id, subtasks[], max_parallel, io_heavy, require_tests, test_command}`,
`fanout.progress {fanout_id, subtask_id, title, state, detail, done, total, subagent_ids}` (states: running, reviewing,
retrying, merging, testing, merged, escalated, failed, skipped), `fanout.done {fanout_id, ok, merged, escalated, total,
tests, summary}`, `ultra.progress {command, phase, detail, agents, tokens, max_agents, max_tokens}`,
`research.progress {phase, detail}`, `session.background_done {session_id, state, origin_session}`; background
sessions also notify through `notification.show {kind: "background"}`.

## k3code `/tune` additions (Python gateway; not part of the Hermes contract)

One popup in the TUI sets the model, the reasoning effort and the ultracode mode. The TUI's `/tune`, bare `/model` and
bare `/effort` open it; `/tune <args>`, `/model <key>`, `/effort <level>` and `/ultracode` go to the gateway as slash
commands, which own the grammar (`core/src/k3code/commands/tune.py`).

**`tune.get {session_id?}`** returns what the popup shows:

```
{"model": "<the session's model key>", "default_model": "<config default key>", "has_session": true,
 "models": [{"key", "providers": [name], "resolved": [model id], "description", "current", "default", "effort": bool|null}],
 "efforts": ["low", "medium", "high", "xhigh", "max"], "effort": "high" | null,
 "ultra_modes": ["off", "ultracode"], "ultra_mode": "off",
 "wake_words": ["ultracode", "ultraplan", "ultraresearch"], "wake_words_enabled": true}
```

- One row per model key, in order: the default key first, then the keys of the providers' `models`, then the session's
  own key if it is not among them. Keys repeat across providers in the fallback chain; `providers` lists them and
  `resolved` the real model ids the key maps to, in chain order. A provider that does not define the key contributes
  its default model (what a turn on that key sends to it), so `providers` lists every provider of the chain.
- `description` is the first non-empty text from a provider's `descriptions`, `""` when there is none.
- `effort` on a row says whether that model takes an effort level (`false`: the level is ignored, `null`: unknown).
- `effort` at the top is the session's level, `null` for "default" (no effort sent). Without a session
  (`has_session` false) `effort` is `null`, `ultra_mode` is `"off"` and the model is the configured default.
- `wake_words` lists the words that are switched on in the config; `wake_words_enabled` is `wake_words.enabled`.

**`tune.set {session_id?, model?, effort?, ultra_mode?, provider?, scope?}`** changes any of the three, and `provider` pins the session to a provider block like `/provider` (without a session: the daemon's default provider, not saved, also with `scope: "default"`). `effort` is a level or
`"default"`, `ultra_mode` is `"off"` or `"ultracode"`, `scope` is `"session"` (default) or `"default"`. Missing or
`null` fields are left alone. All values are checked first and applied all or nothing; an invalid one (unknown model
key, effort, mode or scope, or `effort` / `ultra_mode` without a session) is an invalid-params error (-32602) and
nothing changes. With `scope: "default"` a `model` is also written as `default_model` to the user `config.yaml` (validated,
backed up first) and set in memory; if the file cannot be written, the call fails and nothing else is applied. The result
is the `tune.get` shape plus `{"ok": true, "changed": [...]}`, where `changed` lists what really differs now (`model`,
`default_model`, `effort`, `ultra_mode`, `provider`, `default_provider`). A `session.info` event follows when a session exists and something changed.
Model and effort apply from the next turn, `ultra_mode` from the next prompt. `tune.set` changes the session and the user config, so a read-only attach (`k3code attach --readonly`, panes) is refused; `tune.get` is forwarded.

**`prompt.submit {automated?}`.** The TUI sets `automated: true` for text it generated and the user did not type: a
`/skill` expansion, the `/go` send, an accepted proposal. It sends the key only when true. Typed prompts, and queue
replays of typed prompts, carry none. `automated` skips both wake words and the ultracode mode; `session.steer` takes the
same flag.

**`prompt.submit {paste_spans?}`.** `[[start, end], ...]`: where in `text` the user's pastes went (the expanded
`[[ … ]]` snippets), as code-point offsets (not UTF-16 units), `0 <= start <= end <= len(text)`. A wake word inside a
paste does not count, and a backtick in a paste opens no code fence over the typed text after it. Optional (absent or
null: nothing pasted); a malformed value is refused (invalid params). The TUI keeps the spans with a queued prompt and
sends them on queue replay; `session.steer` takes the same key.

**Session mode.** `session.info.ultra_mode` is `"off"` (default) or `"ultracode"`. It is stored in the session, restored
on resume and inherited by `/fork`, `/branch` and background sessions. `session.create` also accepts `ultra_mode`.
`/ultracode` (bare: flip), `/ultracode on|off` and `tune.set` change it; `/ultracode status` reports it;
`/ultracode <task>` is a one-shot run and leaves it alone.

**Routing of a typed prompt** (not `automated`, not a slash command), in this order:

1. A wake word (`ultracode`, `ultraplan`, `ultraresearch`; rules in `core/src/k3code/wakewords.py`, switched by
   `wake_words.*`): that command runs once, inline in the turn, with the word removed from the task. The stored user
   message is the original text. A word with no task left gets the command's usage line as the assistant message and no job.
2. The ultracode mode, when `ultra_mode` is `"ultracode"`: the scope classifier rates the prompt, and one at least
   `ultracode.min_scope` (default `small`) runs the ultracode pipeline with the whole text. `trivial` prompts and a
   classifier failure run as a normal turn. Skipped for a background session and when the session has an approved plan
   (`/go` after `/ultraplan`).
3. Otherwise a normal turn.

A prompt that waited in the queue is routed when it drains. Wake words are also checked for `/bg <prompt>`. Goal kicks,
loop, cron and automation ticks and sub-agents never reach this step. `k3code -p` and the line REPL do not use the
gateway, so none of this applies there.

**`ultra.progress`** `{command, phase, detail, agents?, tokens?, max_agents?, max_tokens?}` (`command` is `ultracode`,
`ultraplan` or `ultraresearch`). Two phases are new and come first, before any work, without the budget fields:
`"wake word"` with detail `"<word>" in your message`, and `"ultracode is on"` with detail `scope <level>`. The
pipeline's own phases are unchanged: `planning`, `judging`, `implementing`, `adversarial review`,
`cross-checking findings`, `fixing`, `final tests` and `stopped`. A wake word on `ultraresearch` is followed by
`research.progress` events as usual.

## k3code k3d sidecar additions (Python gateway; not part of the Hermes contract)

The gateway forwards two methods to k3d, the Rust sidecar daemon (`rust/crates/k3d`). Each request opens one
connection to `$K3CODE_HOME/run/k3d.sock`, sends `gateway.auth` with the token from `k3d.token` next to it (the frame
k3d expects), then the method, and returns k3d's result unchanged (`core/src/k3code/gateway/k3d.py`). Like every
method not in `OPEN_METHODS`, both need the daemon token on a socket. The token is never logged.

| Method | Params | Result | Notes |
|--------|--------|--------|-------|
| `k3d.ping` | `{}` | `{ok: true}` | k3d is up and accepts the gateway |
| `k3d.version` | `{}` | `{name: "k3d", version}` | k3d's crate version |

When k3d cannot answer (no socket, a stale one that refuses, no or a refused token, no reply within 5 s, a bad reply),
the gateway answers a JSON-RPC error with code `-32003` (`K3D_UNAVAILABLE`), `data: {"code": "k3d_unavailable"}` and a
message that starts with `k3d_unavailable:` and says why. The gateway keeps serving.
