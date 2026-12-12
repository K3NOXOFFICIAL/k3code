import type { Key } from "@k3code/ink";

import type {
  AskRecord,
  McpReloadParams,
  McpRow,
  McpSetParams,
  PermAction,
  PermissionsRemoveParams,
  PermissionsRetryParams,
  PermissionsRetryPreview,
  PermissionsRetryResponse,
  PermissionsSetParams,
  PermissionsSnapshotResponse,
  PermRule,
  PermScope,
} from "../gatewayTypes.js";

/**
 * The permissions + MCP hub as pure functions: snapshot -> state, key -> next
 * state + RPC to send. The component only paints and feeds keys in, so what a
 * key does and what is sent is unit-tested without a terminal (like tune.ts).
 */

export type HubSection = "mcp" | "project" | "recent" | "session" | "user";
export type HubMode =
  "confirm" | "edit" | "list" | "retry-confirm" | "scope" | "search";

/** Section order for Tab / Shift-Tab / Left / Right. */
export const HUB_SECTIONS: readonly HubSection[] = [
  "recent",
  "session",
  "project",
  "user",
  "mcp",
];
/** Scope order for `S` (cycle) and `1`/`2`/`3` (choose). */
export const HUB_SCOPES: readonly PermScope[] = ["session", "project", "user"];
/** Rows PgUp/PgDn move when the caller passes no page size. */
export const HUB_PAGE_SIZE = 10;

export interface PermissionsSnapshot {
  mcp: McpRow[];
  mode: string;
  modes: string[];
  recent: AskRecord[];
  rules: PermRule[];
}

const ACTIONS: readonly PermAction[] = ["allow", "ask", "deny"];

const isObject = (v: unknown): v is Record<string, unknown> =>
  !!v && typeof v === "object" && !Array.isArray(v);

const asString = (v: unknown): string => (typeof v === "string" ? v : "");

const listOf = <T>(
  v: unknown,
  keep: (o: Record<string, unknown>) => boolean,
): T[] =>
  Array.isArray(v) ? (v.filter((o) => isObject(o) && keep(o)) as T[]) : [];

/** `permissions.snapshot` result -> snapshot; junk becomes empty lists. */
export function normalizeSnapshot(raw: unknown): PermissionsSnapshot {
  const r: PermissionsSnapshotResponse = isObject(raw) ? raw : {};

  return {
    mcp: listOf<McpRow>(r.mcp, (o) => !!asString(o.name)),
    mode: asString(r.mode),
    modes: Array.isArray(r.modes)
      ? r.modes.filter((m): m is string => typeof m === "string")
      : [],
    recent: listOf<AskRecord>(
      r.recent,
      (o) => !!asString(o.rid) && !!asString(o.tool),
    ),
    rules: listOf<PermRule>(
      r.rules,
      (o) =>
        !!asString(o.id) &&
        !!asString(o.tool) &&
        ACTIONS.includes(o.action as PermAction),
    ),
  };
}

// ── State ────────────────────────────────────────────────────────────

/** What a/s/d, e or n are about to send, held while scope/edit mode is open. */
export interface HubDraft {
  action: PermAction;
  /** The recent ask the draft came from (scope mode on Recent). */
  rid?: string;
  /** The rule the draft replaces (edit of an existing rule). */
  ruleId?: string;
  tool: string;
}

export interface HubState {
  cursor: number;
  draft: HubDraft | null;
  mode: HubMode;
  query: string;
  /** The retry waiting for y/n in retry-confirm mode: what was sent, what it would run. */
  retry: null | {
    params: PermissionsRetryParams;
    preview: PermissionsRetryPreview;
  };
  /**
   * The last retry sent: the view it left (mode, section, cursor row rid) and
   * a counter. A needs_confirm reply opens the confirm only while all still match.
   */
  retrySent: null | {
    mode: HubMode;
    rid: string;
    section: HubSection;
    seq: number;
  };
  /** Scope a/s/d/n write to; follows the section, `S`/1/2/3 change it. */
  scope: PermScope;
  section: HubSection;
  snapshot: PermissionsSnapshot;
  /** Edit-mode text: a pattern, or `tool pattern` for a new rule. */
  text: string;
}

export type HubRow =
  | { ask: AskRecord; key: string; kind: "recent" }
  | { key: string; kind: "mcp"; server: McpRow }
  | { key: string; kind: "rule"; rule: PermRule };

const sectionScope = (section: HubSection): PermScope =>
  (HUB_SCOPES as readonly string[]).includes(section)
    ? (section as PermScope)
    : "project";

export function initHubState(
  snap: PermissionsSnapshot,
  opts: { section?: HubSection } = {},
): HubState {
  const section = opts.section ?? "recent";

  return {
    cursor: 0,
    draft: null,
    mode: "list",
    query: "",
    retry: null,
    retrySent: null,
    scope: sectionScope(section),
    section,
    snapshot: snap,
    text: "",
  };
}

const matches = (query: string, ...fields: (string | undefined)[]): boolean =>
  !query || fields.join(" ").toLowerCase().includes(query.toLowerCase());

/** The section's rows after the query filter; builtin rules are in none. */
export function hubRows(state: HubState): HubRow[] {
  const { query, section, snapshot } = state;

  if (section === "recent") {
    return snapshot.recent
      .filter((a) => matches(query, a.tool, a.pattern, a.command))
      .map((ask) => ({ ask, key: ask.rid, kind: "recent" }));
  }

  if (section === "mcp") {
    return snapshot.mcp
      .filter((s) => matches(query, s.name))
      .map((server) => ({ key: server.name, kind: "mcp", server }));
  }

  return snapshot.rules
    .filter((r) => r.source !== "builtin" && (r.scope ?? r.source) === section)
    .filter((r) => matches(query, r.tool, r.pattern))
    .map((rule) => ({ key: rule.id, kind: "rule", rule }));
}

// ── Keys ─────────────────────────────────────────────────────────────

export type HubKey = Partial<
  Pick<
    Key,
    | "backspace"
    | "ctrl"
    | "delete"
    | "downArrow"
    | "escape"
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

export type HubRpc =
  | { method: "mcp.reload"; params: McpReloadParams }
  | { method: "mcp.set"; params: McpSetParams }
  | { method: "permissions.remove"; params: PermissionsRemoveParams }
  | { method: "permissions.retry"; params: PermissionsRetryParams }
  | { method: "permissions.set"; params: PermissionsSetParams };

/** `slash`: a slash command to dispatch, as the old /permissions picker did for the mode. */
export type HubAction =
  | { command: string; type: "slash" }
  | { type: "close" }
  | { type: "none" }
  | (HubRpc & { type: "rpc" });

export interface HubStep {
  action: HubAction;
  state: HubState;
}

export interface HubKeyOpts {
  locked?: boolean;
  pageSize?: number;
  sessionId?: null | string;
}

interface Ctx {
  ch: string;
  key: HubKey;
  opts: HubKeyOpts;
  state: HubState;
}

const NONE: HubAction = { type: "none" };

const stay = (state: HubState): HubStep => ({ action: NONE, state });

const toList = (state: HubState, patch: Partial<HubState> = {}): HubState => ({
  ...state,
  draft: null,
  mode: "list",
  retry: null,
  text: "",
  ...patch,
});

/** An RPC step: `session_id` only when there is a session (like tuneParams). */
/** Send a retry from `state` (the view after the key), recording it for applyRetryResult. */
function sendRetry(
  state: HubState,
  params: PermissionsRetryParams,
  sessionId?: null | string,
): HubStep {
  const retrySent = {
    mode: state.mode,
    rid: params.rid,
    section: state.section,
    seq: (state.retrySent?.seq ?? 0) + 1,
  };

  return rpc(
    { ...state, retrySent },
    { method: "permissions.retry", params },
    sessionId,
  );
}

function rpc(
  state: HubState,
  call: HubRpc,
  sessionId?: null | string,
): HubStep {
  const params = sessionId
    ? { ...call.params, session_id: sessionId }
    : call.params;

  return { action: { ...call, params, type: "rpc" } as HubAction, state };
}

const printable = (ch: string, key: HubKey): boolean =>
  !!ch &&
  !key.ctrl &&
  !key.meta &&
  [...ch].every((c) => c >= " " && c !== "\u007f");

const erasing = (key: HubKey): boolean => !!(key.backspace || key.delete);

const scopeKey = (ch: string, current: PermScope): null | PermScope => {
  if (ch === "S") {
    return HUB_SCOPES[(HUB_SCOPES.indexOf(current) + 1) % HUB_SCOPES.length];
  }

  const n = Number(ch);

  return ch.length === 1 && n >= 1 && n <= HUB_SCOPES.length
    ? HUB_SCOPES[n - 1]
    : null;
};

const ruleSet = (
  state: HubState,
  rule: PermRule,
  action: PermAction,
  pattern: string,
  sessionId?: null | string,
): HubStep =>
  rpc(
    toList(state),
    {
      method: "permissions.set",
      params: {
        action,
        pattern,
        replace_id: rule.id,
        scope: state.scope,
        tool: rule.tool,
      },
    },
    sessionId,
  );

function searchKey({ ch, key, state }: Ctx): HubStep {
  if (key.escape) {
    return stay(toList(state, { cursor: 0, query: "" }));
  }

  if (key.return) {
    return stay(toList(state));
  }

  if (erasing(key)) {
    return stay({ ...state, cursor: 0, query: state.query.slice(0, -1) });
  }

  return printable(ch, key)
    ? stay({ ...state, cursor: 0, query: state.query + ch })
    : stay(state);
}

/** Enter on a new rule: `tool pattern` split on the first space; pattern `*` when none. */
function saveEdit(state: HubState, sessionId?: null | string): HubStep {
  const { draft } = state;

  if (!draft) {
    return stay(toList(state));
  }

  if (draft.ruleId) {
    const rule = state.snapshot.rules.find((r) => r.id === draft.ruleId);

    return rule
      ? ruleSet(state, rule, draft.action, state.text, sessionId)
      : stay(toList(state));
  }

  const text = state.text.trim();

  if (!text) {
    return stay(state);
  }

  const space = text.search(/\s/);
  const tool = space < 0 ? text : text.slice(0, space);
  const pattern = space < 0 ? "*" : text.slice(space).trim();

  return rpc(
    toList(state),
    {
      method: "permissions.set",
      params: { action: draft.action, pattern, scope: state.scope, tool },
    },
    sessionId,
  );
}

function editKey({ ch, key, opts, state }: Ctx): HubStep {
  if (key.escape) {
    return stay(toList(state));
  }

  if (key.return) {
    return saveEdit(state, opts.sessionId);
  }

  if (erasing(key)) {
    return stay({ ...state, text: state.text.slice(0, -1) });
  }

  return printable(ch, key)
    ? stay({ ...state, text: state.text + ch })
    : stay(state);
}

function confirmKey({ ch, key, opts, state }: Ctx): HubStep {
  const row = hubRows(state)[state.cursor];

  if (ch === "y" && row?.kind === "rule") {
    return rpc(
      toList(state),
      { method: "permissions.remove", params: { id: row.rule.id } },
      opts.sessionId,
    );
  }

  return ch === "n" || ch === "y" || key.escape
    ? stay(toList(state))
    : stay(state);
}

/** Scope picker for a recent ask: 1/2/3/S pick, Enter grants, R grants + retries. */
function scopeModeKey({ ch, key, opts, state }: Ctx): HubStep {
  const { draft } = state;
  const row = hubRows(state)[state.cursor];

  if (key.escape || !draft?.rid || row?.kind !== "recent") {
    return stay(toList(state));
  }

  const picked = scopeKey(ch, state.scope);

  if (picked) {
    return stay({ ...state, scope: picked });
  }

  if (key.return) {
    return rpc(
      toList(state),
      {
        method: "permissions.set",
        params: {
          action: draft.action,
          pattern: row.ask.pattern ?? "",
          scope: state.scope,
          tool: row.ask.tool,
        },
      },
      opts.sessionId,
    );
  }

  if (ch === "R") {
    return sendRetry(
      toList(state),
      { action: draft.action, rid: draft.rid, scope: state.scope },
      opts.sessionId,
    );
  }

  return stay(state);
}

/** A side-effecting retry's preview: only y sends it again confirmed; n, Esc or Enter drop it. */
function retryConfirmKey({ ch, key, opts, state }: Ctx): HubStep {
  const { retry } = state;

  if (retry && ch === "y") {
    return sendRetry(
      toList(state),
      { ...retry.params, confirm: true },
      opts.sessionId,
    );
  }

  return !retry || ch === "n" || key.escape || key.return
    ? stay(toList(state))
    : stay(state);
}

function moveKey({ key, opts, state }: Ctx): HubStep | null {
  const last = Math.max(0, hubRows(state).length - 1);
  const page = opts.pageSize ?? HUB_PAGE_SIZE;
  const delta = key.upArrow
    ? -1
    : key.downArrow
      ? 1
      : key.pageUp
        ? -page
        : key.pageDown
          ? page
          : 0;

  if (delta) {
    return stay({
      ...state,
      cursor: Math.min(last, Math.max(0, state.cursor + delta)),
    });
  }

  const dir =
    (key.tab && key.shift) || key.leftArrow
      ? -1
      : key.tab || key.rightArrow
        ? 1
        : 0;

  if (!dir) {
    return null;
  }

  const n = HUB_SECTIONS.length;
  const section =
    HUB_SECTIONS[(HUB_SECTIONS.indexOf(state.section) + dir + n) % n];

  return stay(
    toList(state, { cursor: 0, scope: sectionScope(section), section }),
  );
}

const ACTION_KEYS: Record<string, PermAction> = {
  a: "allow",
  d: "deny",
  s: "ask",
};

function rowKey({ ch, key, opts, state }: Ctx, row: HubRow): HubStep {
  const action =
    ACTION_KEYS[ch] ??
    (key.return && row.kind === "recent" ? "allow" : undefined);

  if (row.kind === "recent") {
    if (action) {
      return stay({
        ...state,
        draft: { action, rid: row.ask.rid, tool: row.ask.tool },
        mode: "scope",
      });
    }

    return ch === "R"
      ? sendRetry(state, { rid: row.ask.rid }, opts.sessionId)
      : stay(state);
  }

  if (row.kind === "mcp") {
    return ch === " "
      ? rpc(
          state,
          {
            method: "mcp.set",
            params: { enabled: !row.server.enabled, name: row.server.name },
          },
          opts.sessionId,
        )
      : stay(state);
  }

  const { rule } = row;

  if (rule.editable === false) {
    return stay(state);
  }

  if (action) {
    return ruleSet(state, rule, action, rule.pattern, opts.sessionId);
  }

  if (ch === "e") {
    return stay({
      ...state,
      draft: { action: rule.action, ruleId: rule.id, tool: rule.tool },
      mode: "edit",
      text: rule.pattern,
    });
  }

  return ch === "r" || key.delete
    ? stay({ ...state, mode: "confirm" })
    : stay(state);
}

/** The mode after the current one in `modes`, wrapping; null when there is no other. */
export function nextMode(snap: PermissionsSnapshot): null | string {
  const { mode, modes } = snap;
  const next = modes[(modes.indexOf(mode) + 1) % modes.length];

  return next && next !== mode ? next : null;
}

function listKey(ctx: Ctx): HubStep {
  const { ch, key, opts, state } = ctx;

  if (key.escape) {
    return { action: { type: "close" }, state };
  }

  const moved = moveKey(ctx);

  if (moved) {
    return moved;
  }

  if (ch === "/") {
    return stay({ ...state, mode: "search" });
  }

  const picked = scopeKey(ch, state.scope);

  if (picked) {
    return stay({ ...state, scope: picked });
  }

  if (ch === "n" && state.section !== "mcp") {
    return stay({
      ...state,
      draft: { action: "allow", tool: "" },
      mode: "edit",
      text: "",
    });
  }

  if (ch === "x" && state.section === "mcp") {
    return rpc(state, { method: "mcp.reload", params: {} }, opts.sessionId);
  }

  if (ch === "m") {
    const next = nextMode(state.snapshot);

    return next
      ? {
          action: { command: `/permissions mode ${next}`, type: "slash" },
          state,
        }
      : stay(state);
  }

  const row = hubRows(state)[state.cursor];

  return row ? rowKey(ctx, row) : stay(state);
}

/**
 * One keypress. List mode: Tab/Shift-Tab/←/→ switch section, ↑/↓/PgUp/PgDn
 * move, `/` searches, a/s/d set allow/ask/deny (a Recent row opens the scope
 * picker first; Enter there grants, R grants and retries), e edits the
 * pattern, r/Delete remove after y/n, n adds `tool pattern`, S or 1/2/3 pick
 * the scope, R retries a Recent row, Space toggles an MCP server, x reloads
 * MCP, m switches to the next permission mode (`/permissions mode <next>`,
 * as the old picker did). Retry-confirm (see applyRetryResult): only y
 * resends with confirm; n/Esc/Enter go back. Esc leaves search/edit/scope/confirm first, then closes. Locked (a
 * prompt is open) every key is ignored.
 */
export function hubKey(
  state: HubState,
  ch: string,
  key: HubKey,
  opts: HubKeyOpts = {},
): HubStep {
  if (opts.locked) {
    return stay(state);
  }

  const ctx: Ctx = { ch, key, opts, state };

  switch (state.mode) {
    case "confirm":
      return confirmKey(ctx);
    case "edit":
      return editKey(ctx);
    case "retry-confirm":
      return retryConfirmKey(ctx);
    case "scope":
      return scopeModeKey(ctx);
    case "search":
      return searchKey(ctx);
    default:
      return listKey(ctx);
  }
}

/** The hub still shows what retry `seq` was sent from: same mode, section and cursor row. */
function retryStillCurrent(state: HubState, seq: number): boolean {
  const sent = state.retrySent;
  const row = hubRows(state)[state.cursor];

  return (
    sent?.seq === seq &&
    sent.mode === state.mode &&
    sent.section === state.section &&
    row?.kind === "recent" &&
    row.ask.rid === sent.rid
  );
}

/**
 * A `permissions.retry` reply to the send numbered `seq` (retrySent.seq at
 * send time). needs_confirm (a side-effecting tool, nothing ran) opens
 * retry-confirm with `sent` kept for the confirmed resend, but only while the
 * hub still shows the view the retry left; otherwise the preview is dropped
 * with a notice. Queued or not is the notice; any other reply changes nothing.
 */
export function applyRetryResult(
  state: HubState,
  res: unknown,
  sent: PermissionsRetryParams,
  seq: number,
): { notice?: string; state: HubState } {
  const r: PermissionsRetryResponse = isObject(res) ? res : {};

  if (r.needs_confirm === true && isObject(r.preview)) {
    const preview = r.preview as PermissionsRetryPreview;

    if (asString(preview.tool)) {
      if (!retryStillCurrent(state, seq)) {
        return { notice: "retry preview discarded (view changed)", state };
      }

      return {
        state: {
          ...toList(state),
          mode: "retry-confirm",
          retry: { params: sent, preview },
        },
      };
    }
  }

  if (r.queued === true) {
    return { notice: "retry queued", state };
  }

  if (r.queued === false) {
    return { notice: asString(r.reason) || "retry not queued", state };
  }

  return { state };
}

/** JSON-RPC "method not found"; the same code as app/userMessages' RPC_UNKNOWN_METHOD. */
const METHOD_NOT_FOUND = -32601;

/**
 * The hub's notice for a failed RPC. An unknown method means this gateway
 * predates the hub's calls, not a stale TUI, so it is not the /update text.
 */
export function hubRpcErrorNotice(err: unknown): string {
  if (err instanceof Error) {
    return (err as { code?: number }).code === METHOD_NOT_FOUND
      ? "not supported by this gateway yet"
      : err.message || "request failed";
  }

  return typeof err === "string" && err.trim() ? err : "request failed";
}
