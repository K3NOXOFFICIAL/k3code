/**
 * The /settings panel (Claude Code's /config, k3code style): a Config tab of
 * live, arrow-key-editable settings and a Status tab with the read-only view.
 *
 * Pure state + key handling; the Ink component only paints what this returns.
 * Every change is applied by dispatching the matching slash command (`/theme
 * dark`, `/permissions mode plan`, ...), so the panel reuses each command's
 * live-apply and persistence instead of re-implementing them.
 */
import type { Key } from "@k3code/ink";

export type SettingKind = "bool" | "enum";

export interface SettingItem {
  /** Slash command that applies `value`. */
  command: (value: string) => string;
  help: string;
  id: string;
  kind: SettingKind;
  label: string;
  /** For bool: ["off", "on"]. */
  options: string[];
  section: string;
  value: string;
}

/** Everything the panel shows, gathered from settings.get + the TUI's own state. */
export interface SettingsSnapshot {
  /** "Start k3code in agent view" (display.tui_start_agents_view). */
  agentsView: boolean;
  /** Days untouched before the agent view proposes archiving a session (retention.session_archive_days); 0 = never. */
  archiveDays: number;
  busy: string;
  compact: boolean;
  /** What new sessions start on (config default_model / default_provider). */
  defaultModel: string;
  defaultProvider: string;
  details: string;
  effort: string;
  indicator: string;
  indicators: string[];
  model: string;
  modelKeys: string[];
  mouse: boolean;
  retryForever: boolean;
  outputStyle: string;
  outputStyles: string[];
  permissionMode: string;
  permissionModes: string[];
  /** Provider block names (settings.get providers[].name). */
  providers: string[];
  /** The other-sessions line in the strip below the composer (display.tui_session_strip). */
  sessionStrip: boolean;
  /** Pinned view (/view): goal line, live To-Do, pinning, collapse, To-Do row limit. */
  viewCollapsed: boolean;
  viewGoal: boolean;
  viewTodo: boolean;
  viewTodoPin: boolean;
  /** Rows of the pinned To-Do; 0 = all. */
  viewTodoRows: number;
  /** The sandbox is on (settings.get `sandbox_enabled`); absent = on. */
  sandbox?: boolean;
  /** Size limits of a dynamic workflow and of /ultracode (settings.get `limits`); absent = core's defaults. */
  limits?: SizeLimits;
  showReasoning: boolean;
  statusBar: string;
  /** The Status tab: the plain /settings text, one entry per line. */
  statusLines: string[];
  theme: string;
}

/** settings.get `limits`: agents (workflow 0 = auto) and token budgets (workflow 0 = no cap). */
export interface SizeLimits {
  ultracodeMaxAgents: number;
  ultracodeMaxTokens: number;
  workflowMaxAgents: number;
  workflowMaxTokens: number;
}

export const DEFAULT_LIMITS: SizeLimits = {
  ultracodeMaxAgents: 12,
  ultracodeMaxTokens: 2_000_000,
  workflowMaxAgents: 0,
  workflowMaxTokens: 1_000_000,
};

const WORKFLOW_AGENTS = ["auto", "2", "4", "6", "8", "12", "16"];
const ULTRACODE_AGENTS = ["4", "8", "12", "16", "24", "32"];
const WORKFLOW_TOKENS = ["no cap", "500k", "1M", "2M", "4M"];
const ULTRACODE_TOKENS = ["1M", "2M", "4M", "8M"];

/** 0 -> `zero` ("auto" / "no cap"), else the count. */
const agentsLabel = (n: number, zero: string) => (n > 0 ? String(n) : zero);

/** 2_000_000 -> "2M", 500_000 -> "500k", 0 -> "no cap"; anything else in plain k. */
export const tokensLabel = (n: number): string =>
  n <= 0
    ? "no cap"
    : n % 1_000_000 === 0
      ? `${n / 1_000_000}M`
      : n % 1000 === 0
        ? `${n / 1000}k`
        : String(n);

/** The inverse of the two labels above; "auto" and "no cap" are 0. */
export const limitCount = (label: string): number => {
  const m = /^(\d+(?:\.\d+)?)([kKmM]?)$/.exec(label.trim());

  if (!m) {
    return 0;
  }

  const unit = m[2]!.toLowerCase();

  return Math.round(
    Number(m[1]) * (unit === "m" ? 1_000_000 : unit === "k" ? 1000 : 1),
  );
};

export const EFFORTS = ["default", "low", "medium", "high", "xhigh", "max"];
const ONOFF = ["off", "on"];

const uniq = (xs: string[], cur: string) =>
  xs.includes(cur) ? xs : [...xs, cur].filter(Boolean);

const onoff = (b: boolean) => (b ? "on" : "off");

/** What core uses while `retention.session_archive_days` is unset. */
export const ARCHIVE_DAYS_DEFAULT = 14;
const ARCHIVE_AFTER = ["off", "7 days", "14 days", "30 days", "90 days"];

const archiveLabel = (days: number) =>
  days > 0 ? `${days} day${days === 1 ? "" : "s"}` : "off";

/** "30 days" -> 30; "off" -> 0, which core reads as "never propose". */
const archiveDays = (label: string) => Number.parseInt(label, 10) || 0;

export function buildSettingsItems(s: SettingsSnapshot): SettingItem[] {
  const lim = s.limits ?? DEFAULT_LIMITS;
  const item = (
    section: string,
    id: string,
    label: string,
    value: string,
    options: string[],
    command: (v: string) => string,
    help: string,
    kind: SettingKind = "enum",
  ): SettingItem => ({
    command,
    help,
    id,
    kind,
    label,
    options: uniq(options, value),
    section,
    value,
  });

  return [
    item(
      "Model",
      "model",
      "Model",
      s.model,
      s.modelKeys,
      (v) => `/model ${v}`,
      "Model for this session",
    ),
    item(
      "Model",
      "default_model",
      "Default model",
      s.defaultModel,
      s.modelKeys,
      (v) => `/tune ${v} --global`,
      "Model new sessions start on; also switches this session",
    ),
    ...(s.providers.length
      ? [
          item(
            "Model",
            "default_provider",
            "Default provider",
            s.defaultProvider,
            s.providers,
            (v) => `/provider ${v} --save`,
            "Provider new sessions start on; also switches this session",
          ),
        ]
      : []),
    item(
      "Model",
      "effort",
      "Reasoning effort",
      s.effort || "default",
      EFFORTS,
      (v) => `/reasoning ${v}`,
      "How hard the model thinks",
    ),
    item(
      "Model",
      "permissions",
      "Permission mode",
      s.permissionMode,
      s.permissionModes,
      (v) => `/permissions mode ${v}`,
      "What runs without asking",
    ),
    item(
      "Model",
      "sandbox",
      "Sandbox",
      onoff(s.sandbox !== false),
      ONOFF,
      (v) => `/config set sandbox.enabled ${v === "off" ? "false" : "true"}`,
      "Contain auto/yolo bash; off runs on the host (auto mode still asks you). K3CODE_SANDBOX overrides",
      "bool",
    ),
    item(
      "Model",
      "workflow_agents",
      "Workflow max agents",
      agentsLabel(lim.workflowMaxAgents, "auto"),
      WORKFLOW_AGENTS,
      (v) => `/config set autonomy.fanout.max_agents ${limitCount(v)}`,
      "Most agents one dynamic workflow (auto fan-out) may start; auto = 4 per subtask, at most 16",
    ),
    item(
      "Model",
      "workflow_tokens",
      "Workflow token budget",
      tokensLabel(lim.workflowMaxTokens),
      WORKFLOW_TOKENS,
      (v) => `/config set autonomy.fanout.max_tokens ${limitCount(v)}`,
      "Tokens one dynamic workflow's agents may use before it stops starting more; no cap = unlimited",
    ),
    item(
      "Model",
      "ultracode_agents",
      "Ultracode max agents",
      agentsLabel(lim.ultracodeMaxAgents, "12"),
      ULTRACODE_AGENTS,
      (v) => `/config set ultracode.max_agents ${limitCount(v)}`,
      "Most agents one /ultracode run may start",
    ),
    item(
      "Model",
      "ultracode_tokens",
      "Ultracode token budget",
      tokensLabel(lim.ultracodeMaxTokens),
      ULTRACODE_TOKENS,
      (v) => `/config set ultracode.max_tokens ${limitCount(v)}`,
      "Tokens one /ultracode run's agents may use",
    ),
    item(
      "Model",
      "style",
      "Output style",
      s.outputStyle,
      s.outputStyles,
      (v) => `/output-style ${v}`,
      "How answers are written",
    ),
    item(
      "Display",
      "theme",
      "Theme",
      s.theme,
      ["auto", "light", "dark"],
      (v) => `/theme ${v}`,
      "Colour theme",
    ),
    item(
      "Display",
      "reasoning",
      "Show thinking",
      onoff(s.showReasoning),
      ONOFF,
      (v) => `/reasoning ${v === "on" ? "show" : "hide"}`,
      "Show the model's reasoning in the transcript",
      "bool",
    ),
    item(
      "Display",
      "details",
      "Tool details",
      s.details,
      ["hidden", "collapsed", "expanded"],
      (v) => `/details ${v}`,
      "How tool calls appear in the transcript",
    ),
    item(
      "Display",
      "compact",
      "Compact layout",
      onoff(s.compact),
      ONOFF,
      (v) => `/density ${v}`,
      "Tighter transcript spacing",
      "bool",
    ),
    item(
      "Display",
      "agents_view",
      "Start in agent view",
      onoff(s.agentsView),
      ONOFF,
      (v) => `/agents-view ${v === "on" ? "on" : "off"}`,
      "Open the full-screen agent view on startup, before a session exists",
      "bool",
    ),
    item(
      "Display",
      "statusbar",
      "Status bar",
      s.statusBar,
      ["top", "bottom", "off"],
      (v) => `/statusbar ${v}`,
      "Where the status bar sits",
    ),
    item(
      "Display",
      "session_strip",
      "Session strip",
      onoff(s.sessionStrip),
      ONOFF,
      (v) => `/strip ${v}`,
      "Other-sessions line below the sub-agents; one that needs input always shows",
      "bool",
    ),
    item(
      "Pinned view",
      "view_collapsed",
      "Collapse block",
      onoff(s.viewCollapsed),
      ONOFF,
      (v) => `/view ${v === "on" ? "collapse" : "expand"}`,
      "Hide the whole goal + To-Do block; its rows go back to the output",
      "bool",
    ),
    item(
      "Pinned view",
      "view_goal",
      "Goal line",
      onoff(s.viewGoal),
      ONOFF,
      (v) => `/view goal ${v}`,
      "Show the /goal and auto-goal line in the block",
      "bool",
    ),
    item(
      "Pinned view",
      "view_todo",
      "Live To-Do",
      onoff(s.viewTodo),
      ONOFF,
      (v) => `/view todo ${v}`,
      "Show the live To-Do list while a turn runs",
      "bool",
    ),
    item(
      "Pinned view",
      "view_pin",
      "Pin To-Do",
      onoff(s.viewTodoPin),
      ONOFF,
      (v) => `/view pin ${v}`,
      "On: To-Do sits under the goal line; off: under the last prompt",
      "bool",
    ),
    item(
      "Pinned view",
      "view_rows",
      "To-Do rows",
      s.viewTodoRows > 0 ? String(s.viewTodoRows) : "all",
      ["3", "5", "8", "all"],
      (v) => `/view rows ${v}`,
      "Most To-Do rows the pinned list may take",
    ),
    item(
      "Display",
      "indicator",
      "Busy indicator",
      s.indicator,
      s.indicators,
      (v) => `/indicator ${v}`,
      "Spinner style while working",
    ),
    item(
      "Input",
      "busy",
      "Enter while busy",
      s.busy,
      ["queue", "steer", "interrupt"],
      (v) => `/busy ${v}`,
      "What Enter does while a turn runs",
    ),
    item(
      "Input",
      "mouse",
      "Mouse",
      onoff(s.mouse),
      ONOFF,
      (v) => `/mouse ${v}`,
      "Mouse wheel + click tracking",
      "bool",
    ),
    item(
      "Reliability",
      "retry_forever",
      "Retry forever",
      onoff(s.retryForever),
      ONOFF,
      (v) => `/config set reliability.retry_forever ${v}`,
      "Don't stop until goal verified: on error fail over then retry forever",
      "bool",
    ),
    item(
      "Sessions",
      "archive_days",
      "Archive idle sessions after",
      archiveLabel(s.archiveDays),
      ARCHIVE_AFTER,
      (v) => `/config set retention.session_archive_days ${archiveDays(v)}`,
      "The agent view offers to archive sessions left untouched this long",
    ),
  ];
}

export type SettingsTab = "config" | "status";

export interface SettingsState {
  cursor: number;
  items: SettingItem[];
  query: string;
  searching: boolean;
  statusLines: string[];
  statusScroll: number;
  tab: SettingsTab;
}

export function initSettingsState(
  snap: SettingsSnapshot,
  query = "",
): SettingsState {
  return {
    cursor: 0,
    items: buildSettingsItems(snap),
    query,
    searching: false,
    statusLines: snap.statusLines,
    statusScroll: 0,
    tab: "config",
  };
}

/** The items the search box leaves visible (label, section, id or value). */
export function visibleItems(state: SettingsState): SettingItem[] {
  const q = state.query.trim().toLowerCase();

  if (!q) {
    return state.items;
  }

  return state.items.filter((it) =>
    [it.label, it.section, it.id, it.value].some((f) =>
      f.toLowerCase().includes(q),
    ),
  );
}

export type SettingsKey = Partial<
  Pick<
    Key,
    | "backspace"
    | "ctrl"
    | "delete"
    | "downArrow"
    | "end"
    | "escape"
    | "home"
    | "leftArrow"
    | "meta"
    | "pageDown"
    | "pageUp"
    | "return"
    | "rightArrow"
    | "shift"
    | "tab"
    | "upArrow"
  >
>;

export type SettingsAction =
  | { type: "none" }
  | { type: "close" }
  | { command: string; id: string; type: "apply"; value: string };

export interface SettingsStep {
  action: SettingsAction;
  state: SettingsState;
}

const PAGE = 8;

function cycle(it: SettingItem, dir: 1 | -1): string {
  const n = it.options.length;
  const i = Math.max(0, it.options.indexOf(it.value));

  return it.options[(i + dir + n) % n] ?? it.value;
}

function setValue(
  state: SettingsState,
  it: SettingItem,
  value: string,
): SettingsStep {
  if (value === it.value) {
    return { action: { type: "none" }, state };
  }

  const items = state.items.map((x) => (x.id === it.id ? { ...x, value } : x));

  return {
    action: { command: it.command(value), id: it.id, type: "apply", value },
    state: { ...state, items },
  };
}

/**
 * One keypress. Config tab: ↑/↓ (j/k) move, PgUp/PgDn/Home/End jump, Enter or
 * Space flips a toggle / steps an option forward, ←/→ (h/l) step an option
 * back/forward, `/` searches, digits 1-9 jump. Tab switches to Status (↑/↓
 * scroll there). Esc clears the search first, then closes; q closes too.
 * Locked (an approval / question prompt is open) every key is ignored.
 */
export function settingsKey(
  state: SettingsState,
  ch: string,
  key: SettingsKey,
  opts: { locked?: boolean } = {},
): SettingsStep {
  const same: SettingsStep = { action: { type: "none" }, state };
  const next = (patch: Partial<SettingsState>): SettingsStep => ({
    action: { type: "none" },
    state: { ...state, ...patch },
  });

  // Ink flags every Esc as meta (a bare ESC byte parses as meta+escape): let it through, or the panel cannot be closed.
  if (opts.locked || key.ctrl || (key.meta && !key.escape)) {
    return same;
  }

  if (state.searching) {
    if (key.escape) {
      return next({ cursor: 0, query: "", searching: false });
    }

    if (key.return) {
      return next({ searching: false });
    }

    if (key.downArrow || key.upArrow || key.tab) {
      return settingsKey({ ...state, searching: false }, ch, key, opts);
    }

    if (key.backspace || key.delete) {
      return next({ cursor: 0, query: state.query.slice(0, -1) });
    }

    if (ch && ch >= " ") {
      return next({ cursor: 0, query: state.query + ch });
    }

    return same;
  }

  if (key.escape) {
    return state.query
      ? next({ cursor: 0, query: "" })
      : { action: { type: "close" }, state };
  }

  if (ch === "q") {
    return { action: { type: "close" }, state };
  }

  if (key.tab) {
    return next({ tab: state.tab === "config" ? "status" : "config" });
  }

  if (state.tab === "status") {
    const max = Math.max(0, state.statusLines.length - 1);
    const at = (n: number) =>
      next({ statusScroll: Math.min(max, Math.max(0, n)) });

    if (key.upArrow || ch === "k") return at(state.statusScroll - 1);
    if (key.downArrow || ch === "j") return at(state.statusScroll + 1);
    if (key.pageUp) return at(state.statusScroll - PAGE);
    if (key.pageDown) return at(state.statusScroll + PAGE);
    if (key.home || ch === "g") return at(0);
    if (key.end || ch === "G") return at(max);

    return same;
  }

  const items = visibleItems(state);
  const last = items.length - 1;

  if (last < 0) {
    return ch === "/" ? next({ searching: true }) : same;
  }

  const cur = Math.min(state.cursor, last);
  const it = items[cur]!;
  const move = (n: number) => next({ cursor: n });

  if (key.upArrow || ch === "k") return move(cur <= 0 ? last : cur - 1);
  if (key.downArrow || ch === "j") return move(cur >= last ? 0 : cur + 1);
  if (key.pageUp) return move(Math.max(0, cur - PAGE));
  if (key.pageDown) return move(Math.min(last, cur + PAGE));
  if (key.home || ch === "g") return move(0);
  if (key.end || ch === "G") return move(last);

  if (ch === "/") {
    return next({ searching: true });
  }

  if (/^[1-9]$/.test(ch)) {
    const n = Number(ch) - 1;

    return n <= last ? move(n) : same;
  }

  if (key.return || ch === " ") {
    return setValue(state, it, cycle(it, 1));
  }

  if (key.rightArrow || ch === "l") {
    return setValue(state, it, it.kind === "bool" ? "on" : cycle(it, 1));
  }

  if (key.leftArrow || ch === "h") {
    return setValue(state, it, it.kind === "bool" ? "off" : cycle(it, -1));
  }

  return same;
}

/** First row index to paint so the cursor stays inside `height` rows. */
export function settingsWindow(
  cursor: number,
  total: number,
  height: number,
): number {
  if (total <= height) {
    return 0;
  }

  return Math.min(Math.max(0, cursor - Math.floor(height / 2)), total - height);
}

/** Normalise the `settings.get` payload + local UI values into a snapshot. */
/** settings.get `limits`, each count falling back to core's default when absent or not a whole number >= 0. */
function readLimits(x: unknown): SizeLimits {
  const l = (x ?? {}) as Record<string, unknown>;
  const n = (k: string, d: number) =>
    typeof l[k] === "number" && Number.isInteger(l[k]) && l[k] >= 0
      ? (l[k] as number)
      : d;

  return {
    ultracodeMaxAgents: n(
      "ultracode_max_agents",
      DEFAULT_LIMITS.ultracodeMaxAgents,
    ),
    ultracodeMaxTokens: n(
      "ultracode_max_tokens",
      DEFAULT_LIMITS.ultracodeMaxTokens,
    ),
    workflowMaxAgents: n(
      "workflow_max_agents",
      DEFAULT_LIMITS.workflowMaxAgents,
    ),
    workflowMaxTokens: n(
      "workflow_max_tokens",
      DEFAULT_LIMITS.workflowMaxTokens,
    ),
  };
}

export function settingsSnapshot(
  raw: unknown,
  local: Pick<
    SettingsSnapshot,
    | "agentsView"
    | "busy"
    | "compact"
    | "details"
    | "indicator"
    | "indicators"
    | "mouse"
    | "retryForever"
    | "showReasoning"
    | "statusBar"
  > & {
    /** Pinned view values (display.tui_*); absent = the defaults. */
    viewCollapsed?: boolean;
    viewGoal?: boolean;
    viewTodo?: boolean;
    viewTodoPin?: boolean;
    viewTodoRows?: number;
    /** The saved `retention.session_archive_days` (config.get); absent or unreadable = core's default. */
    archiveDays?: number;
    effort?: string;
    /** display.tui_session_strip; absent = on. */
    sessionStrip?: boolean;
    /** The saved `display.tui_theme` pin (config.get "theme"); empty = auto. */
    theme?: string;
  },
): SettingsSnapshot {
  const r = (raw ?? {}) as Record<string, unknown>;
  const v = (r.settings ?? {}) as Record<string, unknown>;
  const str = (x: unknown, d = "") => (typeof x === "string" ? x : d);
  const strs = (x: unknown) =>
    Array.isArray(x) ? x.filter((s): s is string => typeof s === "string") : [];

  return {
    ...local,
    archiveDays:
      typeof local.archiveDays === "number" && local.archiveDays >= 0
        ? Math.floor(local.archiveDays)
        : ARCHIVE_DAYS_DEFAULT,
    retryForever: !!local.retryForever,
    sessionStrip: local.sessionStrip !== false,
    viewCollapsed: local.viewCollapsed === true,
    viewGoal: local.viewGoal !== false,
    viewTodo: local.viewTodo !== false,
    viewTodoPin: local.viewTodoPin !== false,
    viewTodoRows: local.viewTodoRows ?? 5,
    sandbox: v.sandbox_enabled !== false,
    limits: readLimits(v.limits),
    effort: str(v.effort, local.effort ?? "default"),
    defaultModel: str(v.default_model),
    defaultProvider: str(v.default_provider),
    model: str(v.model_key),
    modelKeys: strs(v.model_keys),
    outputStyle: str(v.output_style, "default"),
    outputStyles: strs(v.output_styles),
    permissionMode: str(v.permission_mode, "default"),
    permissionModes: strs(v.permission_modes),
    providers: strs(
      Array.isArray(v.providers)
        ? v.providers.map((p: unknown) => (p as { name?: unknown })?.name)
        : [],
    ),
    statusLines: str(r.output).split("\n"),
    // settings.get's `theme` is the gateway skin name; the row edits the
    // `display.tui_theme` mode pin that /theme writes, so read that instead.
    theme:
      local.theme === "light" || local.theme === "dark" ? local.theme : "auto",
  };
}
