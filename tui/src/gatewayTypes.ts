import type { UsageModelData } from "@k3code/shared/billing";
import type {
  ConnectionRequestPayload,
  GamifyEventPayload,
  GatewayEvent,
  GatewayEventName,
  InflightTurn,
  TranscriptMessage,
  Usage,
} from "@k3code/shared/gateway-events";
import type { HermesSkin } from "@k3code/shared/skin";

import type { SessionInfo, SlashCategory } from "./types.js";

/** The cross-surface skin contract (canonical shape in `@k3code/shared`).
 *  Includes the paired light_colors/dark_colors overlays from #20379. */
export type GatewaySkin = HermesSkin;

/** Distributive form of the shared `GatewayEvent<K>` so `switch (ev.type)`
 *  narrows `ev.payload` per case (the generic-defaulted interface does not). */
export type AnyGatewayEvent = {
  [K in GatewayEventName]: GatewayEvent<K>;
}[GatewayEventName];

export interface GatewayCompletionItem {
  display: string;
  /** Completion class, set by the gateway. `skill` covers skill commands and
   *  skill bundles — the only kind offered for an inline `/skill` reference. */
  kind?: string;
  meta?: string;
  text: string;
}

// ── Commands / completion ────────────────────────────────────────────

export interface CommandsCatalogResponse {
  canon?: Record<string, string>;
  categories?: SlashCategory[];
  pairs?: [string, string][];
  skill_count?: number;
  sub?: Record<string, string[]>;
  warning?: string;
}

export interface CompletionResponse {
  items?: GatewayCompletionItem[];
  replace_from?: number;
}

export interface SlashExecResponse {
  /** Text the command wants on the clipboard (`/export`); `output` carries the same for a client that ignores this. */
  clipboard?: string;
  output?: string;
  /** "menu": the command opened its menu instead of running. */
  type?: string;
  warning?: string;
}

// ── Remote Spending (Phase 2b) ───────────────────────────────────────

// Wire shapes now live in @k3code/shared for reuse by TypeScript clients.
export type {
  BillingAutoReload,
  BillingBlock,
  BillingCardInfo,
  BillingChargeResponse,
  BillingChargeStatusResponse,
  BillingErrorPayload,
  BillingMonthlyCap,
  BillingMutationResponse,
  BillingStateResponse,
  SubscriptionPreviewResponse,
  SubscriptionStateResponse,
  SubscriptionTierOption,
  SubscriptionUpgradeResponse,
  UsageBarData,
  UsageModelData,
} from "@k3code/shared/billing";

// ── Config ───────────────────────────────────────────────────────────

export interface ConfigDisplayConfig {
  battery?: boolean;
  bell_on_complete?: boolean;
  bell_on_prompt?: boolean;
  busy_input_mode?: string;
  details_mode?: string;
  /** k3code stores /focus as `focus_mode`; `focus_view` is the Hermes name. */
  focus_mode?: boolean;
  /** Focus view (/focus) — display-only reduced-output mode. */
  focus_view?: boolean;
  inline_diffs?: boolean;
  /** Terminal pet: `off`, `on`, or a pet name (saved by /pet). */
  pet?: string;
  mouse_tracking?: boolean | null | number | string;
  /** Slow-link mode: `auto` (SSH session), `on` or `off`; K3CODE_TUI_REMOTE beats it. */
  remote_mode?: boolean | null | string;
  sections?: Record<string, string>;
  show_cost?: boolean;
  show_reasoning?: boolean;
  /** CLI/TUI status-bar field visibility filter (shared with the classic
   *  CLI bar — see display.status_bar.fields in configuration docs).
   *  Raw YAML: callers must runtime-validate entries. */
  status_bar?: { fields?: unknown };
  streaming?: boolean;
  thinking_mode?: string;
  /** Show [HH:MM] timestamps on transcript rows — same key the classic CLI
   *  honors on its user/assistant labels (#41531). */
  timestamps?: boolean;
  /**
   * Nudge the user toward the /agents spawn-tree dashboard the first time a
   * turn starts delegating, via a one-time transient activity hint.  Opens
   * nothing — just advertises the command.  Default true.
   */
  tui_agents_nudge?: boolean;
  /** Open the full-screen agent view on launch (/settings "Start in agent view"). */
  tui_start_agents_view?: boolean;
  tui_auto_resume_recent?: boolean;
  tui_compact?: boolean;
  /** Other sessions in the strip below the composer (/strip); false keeps only sessions that need input. */
  tui_session_strip?: boolean;
  /** Pinned view (/view): goal line, live To-Do, pinning, collapse, To-Do row limit. */
  tui_goal_bar?: boolean;
  tui_todo_view?: boolean;
  tui_todo_pin?: boolean;
  tui_view_collapsed?: boolean;
  tui_todo_rows?: number | string;
  /** Legacy alias for display.mouse_tracking. */
  tui_mouse?: boolean | null | number | string;
  // Forward-compat: backend may send styles this client doesn't know yet —
  // `normalizeIndicatorStyle` falls back to 'kaomoji' for those — but the
  // wire type is documented as `string` so consumers don't get a false
  // narrowing-and-autocomplete contract on a value that requires runtime
  // validation anyway.
  tui_status_indicator?: string;
  tui_statusbar?: "bottom" | "off" | "on" | "top" | boolean;
  /** Theme mode pin: 'light' / 'dark' beat background auto-detection; 'auto'
   *  (default) trusts the OSC-11 probe + env signals. */
  tui_theme?: string;
}

export interface ConfigApprovalsConfig {
  // Raw config value: only the explicit boolean false disables the safety gate.
  destructive_slash_confirm?: unknown;
}

export interface ConfigFullResponse {
  config?: {
    approvals?: ConfigApprovalsConfig;
    display?: ConfigDisplayConfig;
    paste_collapse_threshold?: number;
    paste_collapse_char_threshold?: number;
    wake_words?: Record<string, unknown>;
  };
}

export interface ConfigMtimeResponse {
  /** Revision hash of MCP-relevant config sections; reload MCP only when it
   *  changes (cosmetic writes like /skin must not trigger reconnects). */
  mcp_rev?: string;
  mtime?: number;
}

export interface ConfigGetValueResponse {
  display?: string;
  home?: string;
  value?: string;
}

export interface ConfigSetResponse {
  confirm_message?: string;
  confirm_required?: boolean;
  credential_warning?: string;
  // A model pick made mid-turn is queued and applied at the next turn start,
  // not live yet — the handler says "next turn" instead of "model → X".
  deferred?: boolean;
  history_reset?: boolean;
  info?: SessionInfo;
  value?: string;
  warning?: string;
}

export interface SetupStatusResponse {
  provider_configured?: boolean;
}

export interface SystemBatteryResponse {
  available?: boolean;
  category?: string;
  percent?: null | number;
  plugged?: null | boolean;
  temp_c?: null | number;
  power_profile?: null | string;
}

// ── /tune: model + effort + ultracode ────────────────────────────────

/** One model KEY of `tune.get` (keys repeat across providers in the fallback chain). */
export interface TuneModelRow {
  /** The model's context window in tokens; `custom` when the user overrode it. */
  context_window?: { custom: boolean; value: number };
  current?: boolean;
  default?: boolean;
  /** The provider blocks that name this key themselves (the others reach it through their default). */
  defined_by?: string[];
  description?: string;
  /** Whether the model takes an effort level; null/absent when unknown. */
  effort?: boolean | null;
  /** The real model id the key requests over the API. */
  id?: string;
  /** The user's display name for `id`; "" when none is set. */
  alias?: string;
  /** What to show: `alias` when set, else `id`. */
  label?: string;
  /** What `tune.set` takes as `model`. */
  key: string;
  providers?: string[];
  /** The real model ids the key maps to, in chain order. */
  resolved?: string[];
}

/** One provider block of `tune.get`. */
export interface TuneProviderRow {
  authenticated?: boolean;
  current?: boolean;
  /** The env var a pasted API key is saved under; absent when the block takes no key. */
  key_env?: string;
  /** How many models the block lists. */
  models?: number;
  name: string;
  warning?: string;
}

/** `tune.get` — everything the tune popup shows. */
export interface TuneGetResponse {
  default_model?: string;
  /** The ladder the popup draws after its leftmost "default" stop. */
  efforts?: string[];
  /** The session's level; null = default (no override). */
  effort?: null | string;
  has_session?: boolean;
  /** The session's model key (the configured default without a session). */
  model?: string;
  models?: TuneModelRow[];
  /** The active provider block's name. */
  provider?: string;
  providers?: TuneProviderRow[];
  ultra_mode?: string;
  ultra_modes?: string[];
  wake_words?: string[];
  wake_words_enabled?: boolean;
}

/**
 * `tune.set` params: only the fields that changed. `scope: "default"` also
 * makes the model the persisted default for new sessions.
 */
export interface TuneSetParams {
  /** Rename a model for display (`name` "" removes the alias); requests keep the real id. */
  alias?: { model_id: string; name: string };
  /** Override a model's context window (`tokens` 0 resets it to the catalog value). */
  context_window?: { model_id: string; tokens: number };
  effort?: string;
  model?: string;
  provider?: string;
  scope: "default" | "session";
  session_id?: string;
  ultra_mode?: string;
}

/** `tune.set` result: the `tune.get` shape plus what changed. */
export interface TuneSetResponse extends TuneGetResponse {
  changed?: string[];
  ok?: boolean;
}

// ── Gamification ─────────────────────────────────────────────────────

/** The `gamify.event` toast payload (canonical shape in `@k3code/shared`). */
export type { GamifyEventPayload };

/** `gamify.snapshot` result: level, XP, streak, quick wins and the focus timer (core `gamify.engine.summary`). */
export interface GamifySnapshotResponse {
  achievements?: {
    desc: string;
    id: string;
    title: string;
    unlocked_at: null | number;
  }[];
  focus?: null | {
    elapsed_min: number;
    minutes: number;
    next_checkin_in_s: number;
  };
  level: "full" | "gentle" | "off";
  level_num: number;
  micro?: { id: string; title: string }[];
  reduce_motion: boolean;
  streak?: {
    best: number;
    days: number;
    last_day: null | string;
    paused: boolean;
  };
  xp: number;
  xp_for_next?: number;
  xp_into_level?: number;
}

// ── Permissions + MCP hub ────────────────────────────────────────────

export type PermAction = "allow" | "ask" | "deny";
export type PermScope = "project" | "session" | "user";

/** One rule in `permissions.snapshot`; `source` builtin rules are read-only. */
export interface PermRule {
  action: PermAction;
  editable?: boolean;
  id: string;
  pattern: string;
  scope?: string;
  source: string;
  tool: string;
}

/** One recent ask or deny the session recorded (newest last). */
export interface AskRecord {
  choice?: null | string;
  command?: string;
  pattern?: string;
  reason?: string;
  rid: string;
  status: "allowed" | "denied" | "pending";
  tool: string;
  ts?: number;
}

/** One MCP server as `permissions.snapshot` / `mcp.list` report it. */
export interface McpRow {
  enabled: boolean;
  error?: string;
  name: string;
  source?: string;
  status?: string;
  tool_rules?: PermRule[];
  tools?: number | string[];
}

/** `permissions.snapshot` — everything the permissions hub shows. */
export interface PermissionsSnapshotResponse {
  mcp?: McpRow[];
  mode?: string;
  modes?: string[];
  recent?: AskRecord[];
  rules?: PermRule[];
}

export interface PermissionsSetParams {
  action: PermAction;
  pattern: string;
  replace_id?: string;
  scope: PermScope;
  session_id?: string;
  tool: string;
}

export interface PermissionsRemoveParams {
  id: string;
  session_id?: string;
}

export interface PermissionsRetryParams {
  action?: PermAction;
  /** Without it a side-effecting retry only answers with a preview. */
  confirm?: boolean;
  rid: string;
  scope?: PermScope;
  session_id?: string;
}

/** What a confirmed retry would run. */
export interface PermissionsRetryPreview {
  arguments?: null | Record<string, unknown>;
  command?: null | string;
  pattern?: null | string;
  tool: string;
}

export interface PermissionsRetryResponse {
  needs_confirm?: boolean;
  preview?: PermissionsRetryPreview;
  queued?: boolean;
  reason?: string;
  rule?: unknown;
  scope?: PermScope;
}

export interface McpSetParams {
  enabled: boolean;
  name: string;
  session_id?: string;
}

export interface McpReloadParams {
  session_id?: string;
}

// ── Session lifecycle ────────────────────────────────────────────────

export interface SessionCreateResponse {
  info?: SessionInfo & { config_warning?: string; credential_warning?: string };
  session_id: string;
  // Durable id (state.db row) — what session.resume takes; `session_id` is the
  // process-local runtime handle.
  stored_session_id?: string;
}

export type LiveSessionStatus =
  | "completed"
  | "failed"
  | "idle"
  | "needs_input"
  | "starting"
  | "waiting"
  | "working";

export interface SessionActiveItem {
  current?: boolean;
  id: string;
  /** Job name, when `origin` is "job". */
  job_name?: string;
  /** Job lifecycle (active, paused, failed), when `origin` is "job". */
  job_state?: string;
  last_active?: number;
  /** Epoch s of the job's last tick, when `origin` is "job". */
  last_tick_at?: number;
  message_count?: number;
  model?: string;
  /** A k3task session (its keeper runs outside the daemon): `session.pause` works on it. */
  k3task?: boolean;
  /** "subagent" for fan-out / task() children (they also arrive through the in-turn roster), else who started it ("job" = a session moved to the background as a job). */
  origin?: string;
  preview?: string;
  session_key?: string;
  /** When the stored session was created (epoch s): its age, not how long it has been working. */
  started_at?: number;
  status: LiveSessionStatus;
  /** The user stopped its last turn (x here, /stop, Esc) and no turn has started since. */
  stopped?: boolean;
  /** The user paused this k3task; with a turn in flight it is still finishing its step. */
  task_paused?: boolean;
  title?: string;
  /** Start of the turn in flight (epoch s); null between turns, when no elapsed time is shown. */
  turn_started_at?: null | number;
}

export interface SessionActiveListResponse {
  // Active /loop + cron + automation counts (daemon); drives the ⟳ status badge.
  automation?: { active?: number };
  sessions?: SessionActiveItem[];
}

export interface SessionActivateResponse {
  inflight?: null | InflightTurn;
  info?: SessionInfo;
  message_count?: number;
  messages: TranscriptMessage[];
  pending_connection?: ConnectionRequestPayload | null;
  running?: boolean;
  session_id: string;
  session_key?: string;
  started_at?: number;
  status?: LiveSessionStatus;
}

export interface SessionDeleteResponse {
  deleted: string;
}

/** `session.list` filters the k3code gateway adds to the Hermes params: the project, and the archived state. */
export interface SessionListFilter {
  /** Absent or false: archived sessions are left out; true: only archived ones. */
  archived?: boolean;
  cwd?: string;
  limit?: number;
}

/** `session.archive`: archives stored sessions, or restores them with `archived: false`. */
export interface SessionArchiveParams {
  archived?: boolean;
  session_ids: string[];
}

export interface SessionArchiveResponse {
  archived: number;
  /** Sessions left as they were, each with why (one that does not exist, say). */
  skipped: { id: string; reason: string }[];
}

/** `session.archive_suggestions {cwd}`: the project's sessions idle for `days` or more, proposed for archiving. */
export interface SessionArchiveSuggestion {
  id: string;
  idle_days: number;
  message_count: number;
  preview?: null | string;
  title?: null | string;
}

export interface SessionArchiveSuggestionsResponse {
  /** `retention.session_archive_days`; 0 = proposals off (and no items). */
  days: number;
  /** Oldest idle first, at most 20. */
  items: SessionArchiveSuggestion[];
  /** Every idle session, `items` being the first of them. */
  total: number;
}

/** `session.archive_decline`: keep these sessions and stop proposing them until they are used and idle again. */
export interface SessionArchiveDeclineParams {
  session_ids: string[];
}

export interface SessionMostRecentResponse {
  session_id?: null | string;
  source?: string;
  started_at?: number;
  title?: string;
}

export interface SessionTitleResponse {
  pending?: boolean;
  session_key?: string;
  title?: string;
}

export interface SessionSaveResponse {
  file?: string;
}

export interface SessionUndoResponse {
  // the files the undone turns changed and were rewound, and anything left alone (core k3code.checkpoints)
  note?: string;
  removed?: number;
}

export interface SessionUsageResponse {
  active_subagents?: number;
  avg_latency_s?: number;
  autocompact_at?: number | null;
  avg_tps?: number;
  cache_hit_pct?: number;
  cache_read?: number;
  cache_write?: number;
  calls?: number;
  compressions?: number;
  context_max?: number;
  context_percent?: number;
  context_estimated?: boolean;
  context_source?: string;
  context_used?: number;
  cost_status?: "estimated" | "exact";
  cost_usd?: number;
  credits_lines?: string[];
  input?: number;
  model?: string;
  output?: number;
  total?: number;
  // Shared dollar usage model (two-bar view) so /usage renders the same bars
  // as /subscription. Dollars only — never "credits".
  usage?: UsageModelData;
}

export interface SessionStatusResponse {
  output?: string;
}

export interface SessionCompressResponse {
  after_messages?: number;
  after_tokens?: number;
  before_messages?: number;
  before_tokens?: number;
  info?: SessionInfo;
  messages?: TranscriptMessage[];
  removed?: number;
  summary?: {
    headline?: string;
    noop?: boolean;
    note?: null | string;
    token_line?: string;
  };
  usage?: Usage;
}

export interface SessionBranchResponse {
  session_id?: string;
  title?: string;
}

export interface SessionCloseResponse {
  closed?: boolean;
  ok?: boolean;
}

export interface SessionInterruptResponse {
  ok?: boolean;
}

export interface SessionSteerResponse {
  status?: "queued" | "rejected";
  text?: string;
}

// ── Prompt / submission ──────────────────────────────────────────────

export interface PromptSubmitResponse {
  ok?: boolean;
}

export interface BackgroundStartResponse {
  task_id?: string;
}

// ── Shell / clipboard / input ────────────────────────────────────────

export interface ShellExecResponse {
  code: number;
  stderr?: string;
  stdout?: string;
}

export interface ClipboardPasteResponse {
  attached?: boolean;
  count?: number;
  height?: number;
  message?: string;
  token_estimate?: number;
  width?: number;
}

export interface InputDetectDropResponse {
  height?: number;
  is_image?: boolean;
  matched?: boolean;
  name?: string;
  text?: string;
  token_estimate?: number;
  width?: number;
}

export interface TerminalResizeResponse {
  ok?: boolean;
}

// ── Image attach ─────────────────────────────────────────────────────

export interface ImageAttachResponse {
  height?: number;
  name?: string;
  remainder?: string;
  token_estimate?: number;
  width?: number;
}

// ── Tools (TS keeps configure since it resets local history) ─────────

export interface ToolsConfigureResponse {
  changed?: string[];
  enabled_toolsets?: string[];
  info?: SessionInfo;
  missing_servers?: string[];
  reset?: boolean;
  unknown?: string[];
}

// ── MCP ──────────────────────────────────────────────────────────────

export interface ReloadMcpResponse {
  status?: string;
  message?: string;
  /** The mcp_rev the server actually loaded (re-hashed after discovery).
   *  The client records THIS as its accepted revision, not the one it
   *  requested — a reload that raced a config edit reports the newer rev. */
  loaded_rev?: string;
}

export interface ReloadEnvResponse {
  updated?: number;
}

export interface ProcessStopResponse {
  killed?: number;
}

export interface BrowserManageResponse {
  connected?: boolean;
  messages?: string[];
  url?: string;
}

export interface RollbackCheckpoint {
  hash: string;
  message?: string;
  timestamp?: string;
}

export interface RollbackListResponse {
  checkpoints?: RollbackCheckpoint[];
  enabled?: boolean;
}

export interface RollbackDiffResponse {
  diff?: string;
  rendered?: string;
  stat?: string;
}

export interface RollbackRestoreResponse {
  error?: string;
  history_removed?: number;
  message?: string;
  reason?: string;
  restored_to?: string;
  success?: boolean;
}

// ── Delegation control RPCs ──────────────────────────────────────────

export interface DelegationStatusResponse {
  active?: {
    depth?: number;
    goal?: string;
    model?: null | string;
    parent_id?: null | string;
    started_at?: number;
    status?: string;
    subagent_id?: string;
    tool_count?: number;
  }[];
  max_concurrent_children?: number;
  max_spawn_depth?: number;
  paused?: boolean;
}

export interface DelegationPauseResponse {
  paused?: boolean;
}

export interface AsyncDelegationRecord {
  delegation_id: string;
  goal?: string | null;
  role?: string | null;
  model?: string | null;
  status?: string | null;
  dispatched_at?: number | null;
  completed_at?: number | null;
  subagent_ids?: string[];
}

export interface SubagentListResponse {
  subagents: {
    subagent_id: string;
    parent_id?: string | null;
    delegation_id?: string | null;
    depth?: number | null;
    goal?: string | null;
    model?: string | null;
    started_at?: number | null;
    /** How long a finished child ran (s); null while it runs. */
    duration_seconds?: number | null;
    status?: string | null;
    tool_count?: number | null;
    last_tool?: string | null;
  }[];
  delegations: AsyncDelegationRecord[];
}

export interface SubagentInterruptResponse {
  found?: boolean;
  subagent_id?: string;
}

// ── Spawn-tree snapshots ─────────────────────────────────────────────

export interface SpawnTreeListEntry {
  count: number;
  finished_at?: number;
  label?: string;
  path: string;
  session_id?: string;
  started_at?: number | null;
}

export interface SpawnTreeListResponse {
  entries?: SpawnTreeListEntry[];
}

export interface SpawnTreeLoadResponse {
  finished_at?: number;
  label?: string;
  session_id?: string;
  started_at?: null | number;
  subagents?: unknown[];
}
