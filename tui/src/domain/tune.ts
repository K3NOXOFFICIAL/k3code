import type { Key } from "@k3code/ink";
import { WAKE_WORDS } from "@k3code/shared/wake-words";

import { windowOffset } from "../components/overlayControls.js";
import { clampOverlayWidth } from "../components/overlayPrimitives.js";
import { pickerNeedsKey, type ProviderPickerEntry } from "./providers.js";
import type {
  TuneGetResponse,
  TuneProviderRow,
  TuneSetParams,
  TuneSetResponse,
} from "../gatewayTypes.js";

/**
 * The /tune popup (model list + effort slider + ultracode, one screen) as pure
 * functions: snapshot -> state, key -> next state + action, state -> lines.
 * `components/tunePicker.tsx` only paints the lines and feeds keys in, so the
 * rules below (what a key does, what is sent, what fits 80x24) are unit-tested
 * without a terminal.
 */

/** The leftmost effort stop: send no effort override. */
export const DEFAULT_STOP = "default";
export const DEFAULT_ROW_LABEL = "Default (recommended)";
export const ULTRA_ON = "ultracode";
export const ULTRA_OFF = "off";

const FALLBACK_EFFORTS = ["low", "medium", "high", "xhigh", "max"];

export const TUNE_SUBTITLE =
  "Switch between models. Enter makes your pick the default for new sessions.";
const TUNE_SUBTITLES = [
  TUNE_SUBTITLE,
  "Enter makes your pick the default for new sessions.",
  "Enter sets the default for new sessions.",
];
export const ULTRA_NOTE =
  "Ultracode: runs the multi-agent pipeline on every task";
const NO_SESSION_NOTE = "Effort and ultracode need an active session.";
const EFFORT_IGNORED_NOTE = "This model ignores effort.";

/** Longest model window, and the shortest one a tiny terminal may shrink it to. */
export const TUNE_MAX_LIST = 12;
export const TUNE_MIN_LIST = 3;
/** Below this many terminal columns the description column is dropped. */
export const TUNE_DESCRIPTION_COLS = 70;
const MIN_WIDTH = 40;
const MAX_WIDTH = 90;
/** Rows around the popup: its double border and top margin (3) plus the status rule and spacer under it (3). */
export const TUNE_OVERLAY_CHROME = 6;
/** The subtitle and the two blank lines: what a short terminal drops before the list goes under three rows. */
const TUNE_ROOMY_LINES = 3;
/** Columns around the popup's content: its border and padding. */
const TUNE_SIDE_CHROME = 4;
const LABEL_MAX = 26;
const ULTRA_BLOCK_WIDTH = "Ultracode  off".length;
const ULTRA_GAP = 3;

// ── Snapshot ─────────────────────────────────────────────────────────

/** A model's context window in tokens; `custom` when the user overrode the catalog value. */
export interface TuneContextWindow {
  custom: boolean;
  value: number;
}

export interface TuneModel {
  /** The user's display name for `id`; "" when none. */
  alias: string;
  /** null when the gateway reports none. */
  contextWindow: null | TuneContextWindow;
  description: string;
  /** Whether the model takes an effort level; null when unknown. */
  effort: boolean | null;
  /** The real model id requested over the API; "" when the gateway names none. */
  id: string;
  key: string;
  /** What the popup shows: the alias, else the real id, else (old gateway) the key. */
  label: string;
  /** The provider blocks that list the key; empty = unknown (shown under every block). */
  providers: string[];
  /** The blocks that name the key themselves (the rest reach it through their default); empty = unknown. */
  definedBy: string[];
  /** The real model ids the key maps to, in chain order. */
  resolved: string[];
}

export interface TuneProvider {
  /** false = needs setup; null = unknown. */
  authenticated: boolean | null;
  keyEnv: string;
  models: number;
  name: string;
  warning: string;
}

/** `tune.get` after validation: every field present, nothing the popup would have to guess. */
export interface TuneSnapshot {
  defaultModel: string;
  /** The session's level; null = default (no override). */
  effort: null | string;
  /** The ladder after the leftmost "default" stop. */
  efforts: string[];
  hasSession: boolean;
  model: string;
  models: TuneModel[];
  /** The active provider block; "" when the gateway lists none. */
  provider: string;
  providers: TuneProvider[];
  ultraOn: boolean;
  wakeWords: string[];
  wakeWordsEnabled: boolean;
}

const asString = (v: unknown) => (typeof v === "string" ? v : "");

const asStrings = (v: unknown): string[] =>
  Array.isArray(v) ? v.filter((s): s is string => typeof s === "string") : [];

const asContextWindow = (v: unknown): null | TuneContextWindow => {
  const w =
    v && typeof v === "object" ? (v as Partial<TuneContextWindow>) : null;

  return w &&
    typeof w.value === "number" &&
    Number.isSafeInteger(w.value) &&
    w.value > 0
    ? { custom: w.custom === true, value: w.value }
    : null;
};

/** `tune.get` / `tune.set` result -> snapshot, or null when it is not the shape (no model at all). */
export function normalizeTuneSnapshot(raw: unknown): null | TuneSnapshot {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) {
    return null;
  }

  const r = raw as TuneGetResponse;
  const defaultModel = asString(r.default_model) || asString(r.model);
  const model = asString(r.model) || defaultModel;

  if (!model) {
    return null;
  }

  const seen = new Set<string>();
  const models: TuneModel[] = [];

  for (const m of Array.isArray(r.models) ? r.models : []) {
    const key = m && typeof m === "object" ? asString(m.key) : "";
    const resolved = key ? asStrings(m.resolved) : [];
    const id = key ? asString(m.id) || resolved[0] || "" : "";

    // a key may map to a different id per provider block: one row per (key, id)
    if (!key || seen.has(`${key}\u0000${id}`)) {
      continue;
    }

    seen.add(`${key}\u0000${id}`);

    const alias = asString(m.alias).trim();

    models.push({
      alias,
      definedBy: asStrings(m.defined_by),
      contextWindow: asContextWindow(m.context_window),
      description: asString(m.description).trim(),
      effort: typeof m.effort === "boolean" ? m.effort : null,
      id,
      key,
      label: asString(m.label).trim() || alias || id || key,
      providers: asStrings(m.providers),
      resolved,
    });
  }

  const providers: TuneProvider[] = (
    Array.isArray(r.providers) ? r.providers : []
  )
    .filter(
      (p): p is TuneProviderRow =>
        !!p && typeof p === "object" && !!asString(p.name),
    )
    .map((p) => ({
      authenticated:
        typeof p.authenticated === "boolean" ? p.authenticated : null,
      keyEnv: asString(p.key_env),
      models: typeof p.models === "number" ? p.models : 0,
      name: p.name,
      warning: asString(p.warning),
    }));

  const efforts = [...new Set(asStrings(r.efforts))].filter(
    (e) => e && e !== DEFAULT_STOP,
  );

  const effort = asString(r.effort).trim().toLowerCase();

  return {
    defaultModel,
    effort: effort && effort !== DEFAULT_STOP ? effort : null,
    efforts: efforts.length ? efforts : FALLBACK_EFFORTS,
    hasSession: r.has_session === true,
    model,
    models,
    provider:
      asString(r.provider) ||
      (Array.isArray(r.providers)
        ? asString(r.providers.find((p) => p?.current)?.name)
        : ""),
    providers,
    ultraOn: r.ultra_mode === ULTRA_ON,
    wakeWords: Array.isArray(r.wake_words)
      ? asStrings(r.wake_words)
      : Object.keys(WAKE_WORDS),
    wakeWordsEnabled: r.wake_words_enabled !== false,
  };
}

// ── State ────────────────────────────────────────────────────────────

export interface TuneRow {
  /** null when the gateway reports none: `w` then has nothing to edit. */
  contextWindow: null | TuneContextWindow;
  current: boolean;
  description: string;
  effort: boolean | null;
  /** The real model id (what an alias renames); "" when unknown. */
  id: string;
  isDefault: boolean;
  key: string;
  label: string;
  /** The model's display name (alias, else real id); the default row's label hides it, so its tag shows it. */
  name: string;
  /** The fallback chain ("a → b") when the key has more than one model; "" otherwise. */
  resolved: string;
  /** Faint text beside the label: the config key when it differs from the label (the default row: the model's name). */
  tag: string;
}

/** Can the popup switch to this provider block? Needs-setup blocks are not a pick. */
const pickable = (p: TuneProvider | undefined) =>
  !!p && p.authenticated !== false;

/**
 * Row 1 is the configured default key ("Default (recommended)"), the other
 * keys follow in catalog order; the default key is NOT repeated. Rows wear the
 * model's real id (or the user's alias), never the bare config key. A current
 * model the catalog no longer lists still gets a row, so the popup never hides
 * what the session is on. With `provider` set to another block than the
 * session's, only that block's models are listed.
 */
export function buildTuneRows(
  snap: TuneSnapshot,
  provider = snap.provider,
): TuneRow[] {
  const own = provider === snap.provider;
  const reachable = snap.models.filter(
    (m) => !provider || !m.providers.length || m.providers.includes(provider),
  );
  const byKey = new Map(reachable.map((m) => [m.key, m]));
  // The block's own models only: another block's key reaches this one through its default, which would list the
  // same model once per tier (and the whole fallback chain beside it). A key no block names stays listed.
  const models = reachable.filter(
    (m) => !provider || !m.definedBy.length || m.definedBy.includes(provider),
  );

  const row = (key: string, isDefaultRow: boolean): TuneRow => {
    const m = byKey.get(key);
    const name = m?.label ?? key;

    return {
      contextWindow: m?.contextWindow ?? null,
      current: own && key === snap.model,
      description: m?.description ?? "",
      effort: m?.effort ?? null,
      id: m?.id ?? "",
      isDefault: key === snap.defaultModel,
      key,
      label: isDefaultRow ? DEFAULT_ROW_LABEL : name,
      name,
      resolved: "", // the fallback chain is other blocks' models: not shown beside this block's model
      tag: isDefaultRow ? name : key === name ? "" : key,
    };
  };

  const rows =
    own || byKey.has(snap.defaultModel) ? [row(snap.defaultModel, true)] : [];

  for (const m of models) {
    if (m.key !== snap.defaultModel && !rows.some((r) => r.key === m.key)) {
      rows.push(row(m.key, false));
    }
  }

  if (own && !rows.some((r) => r.current)) {
    rows.push(row(snap.model, false));
  }

  return rows;
}

export type TuneFocus = "effort" | "model" | "provider" | "ultra";

/** An inline text prompt over the note line: a model's display name or context window, or a provider's API key. */
export interface TunePrompt {
  kind: "alias" | "context" | "key";
  /** The model id (alias, context) or provider name (key) the text is for. */
  target: string;
  text: string;
}

const TOKEN_UNITS = { k: 1_000, m: 1_000_000 } as const;

/** Tokens as the context prompt shows them: `1m`, `128k`, else the raw digits, so `parseTokens` gets the same number back. */
export function formatTokens(n: number): string {
  if (n > 0 && n % TOKEN_UNITS.m === 0) {
    return `${n / TOKEN_UNITS.m}m`;
  }

  return n > 0 && n % TOKEN_UNITS.k === 0 ? `${n / TOKEN_UNITS.k}k` : String(n);
}

/** `128k`, `1.5m`, `200000` -> tokens; "" -> 0 (reset); null when not a whole token count. */
export function parseTokens(text: string): null | number {
  if (!text.trim()) {
    return 0;
  }

  const m = /^(\d+(?:\.\d+)?)\s*([km])?$/i.exec(text.trim());

  if (!m) {
    return null;
  }

  const exact =
    Number(m[1]) * (m[2] ? TOKEN_UNITS[m[2].toLowerCase() as "k" | "m"] : 1);
  const tokens = Math.round(exact);

  return Math.abs(exact - tokens) < 1e-6 && Number.isSafeInteger(tokens)
    ? tokens
    : null;
}

export interface TuneState {
  /**
   * What the session has now: a field is sent only when the popup moved off it.
   * `defaultModel` is the other half of the model: what scope `default` would
   * replace, so Enter can tell "already the default" from "make it the default".
   */
  base: {
    defaultModel: string;
    model: string;
    provider: string;
    stop: number;
    ultra: boolean;
  };
  cursor: number;
  focus: TuneFocus;
  hasSession: boolean;
  /** An error to show in the note line until the next key. */
  notice: string;
  /** Index into `providers`; `providers.length` is the "+ add provider" item. */
  pcursor: number;
  prompt: null | TunePrompt;
  /** The picked provider block: the last pickable one the provider cursor sat on. */
  provider: string;
  providers: TuneProvider[];
  rows: TuneRow[];
  snap: TuneSnapshot;
  /** Index into `stops` of the effort mark. */
  stop: number;
  /** `default` first, then the ladder. */
  stops: string[];
  ultra: boolean;
  wakeWords: string[];
}

export function initTuneState(
  snap: TuneSnapshot,
  opts: { focus?: TuneFocus } = {},
): TuneState {
  const rows = buildTuneRows(snap);
  const stops = [DEFAULT_STOP, ...snap.efforts];
  const stop = Math.max(0, snap.effort ? stops.indexOf(snap.effort) : 0);
  const focus =
    opts.focus === "provider" && !snap.providers.length
      ? "model"
      : (opts.focus ?? "model");

  return {
    base: {
      defaultModel: snap.defaultModel,
      model: snap.model,
      provider: snap.provider,
      stop,
      ultra: snap.ultraOn,
    },
    cursor: Math.max(
      0,
      rows.findIndex((r) => r.current),
    ),
    focus,
    hasSession: snap.hasSession,
    notice: "",
    pcursor: Math.max(
      0,
      snap.providers.findIndex((p) => p.name === snap.provider),
    ),
    prompt: null,
    provider: snap.provider,
    providers: snap.providers,
    rows,
    snap,
    stop,
    stops,
    ultra: snap.ultraOn,
    wakeWords: snap.wakeWordsEnabled ? snap.wakeWords : [],
  };
}

/** A fresh snapshot (after an alias or a saved key) with the popup's place kept. */
export function refreshTuneState(
  prev: TuneState,
  snap: TuneSnapshot,
): TuneState {
  const next = initTuneState(snap, { focus: prev.focus });
  const key = prev.rows[prev.cursor]?.key;
  const cursor = next.rows.findIndex((r) => r.key === key);

  return {
    ...next,
    cursor: cursor >= 0 ? cursor : next.cursor,
    pcursor: Math.min(prev.pcursor, next.providers.length),
  };
}

/** The provider-picker entry the shared helpers (`pickerNeedsKey`) read. */
export const providerEntry = (p: TuneProvider): ProviderPickerEntry => ({
  auth_type: p.keyEnv ? "api_key" : null,
  authenticated: p.authenticated,
  key_env: p.keyEnv || null,
  name: p.name,
  slug: p.name,
  warning: p.warning || null,
});

// ── Keys ─────────────────────────────────────────────────────────────

export type TuneKey = Partial<
  Pick<
    Key,
    | "backspace"
    | "ctrl"
    | "delete"
    | "downArrow"
    | "escape"
    | "leftArrow"
    | "meta"
    | "return"
    | "rightArrow"
    | "shift"
    | "tab"
    | "upArrow"
  >
>;

export type TuneAction =
  | { type: "none" }
  | { type: "cancel" }
  | { params: TuneSetParams; type: "apply" }
  /** Rename a model: the popup stays open and reloads from the reply. */
  | { params: TuneSetParams; type: "alias" }
  /** Override a model's context window: the popup stays open and reloads from the reply. */
  | { params: TuneSetParams; type: "context" }
  /** Save a pasted API key for a needs-setup provider (`model.save_key`). */
  | { apiKey: string; provider: string; type: "saveKey" }
  /** The "+ add provider" item: the caller opens the /provider popup's add form. */
  | { type: "addProvider" }
  /** `e` on a provider block: the caller opens the /provider popup's edit form for it. */
  | { name: string; type: "editProvider" };

export interface TuneStep {
  action: TuneAction;
  state: TuneState;
}

/**
 * The sections Tab switches between: Provider (when listed) and Effort (with a session). Model is where the cursor
 * rests when Tab has nothing to switch to; Ultracode is never a Tab stop, Space toggles it.
 */
export const tuneSections = (state: TuneState): TuneFocus[] => {
  const home: TuneFocus = state.hasSession ? "effort" : "model";

  return state.providers.length
    ? ["provider", home]
    : ["model", ...(state.hasSession ? (["effort"] as const) : [])];
};

/**
 * The one `tune.set` the popup sends: scope plus ONLY the fields that moved off
 * what the session had. null when nothing would change, so Enter on an
 * untouched popup just closes it. Effort and ultracode need a session.
 *
 * The model is a change in two ways: it is off the session's model (either
 * scope), or, with scope `default`, it is not the default model yet. The second
 * is what "Enter makes your pick the default" promises: Enter on the session's
 * own model, when that model is not the default, must still make it the
 * default instead of closing without a word. Scope `session` never touches the
 * default. The provider is sent only when the pick moved off the session's.
 */
export function tuneParams(
  state: TuneState,
  scope: TuneSetParams["scope"],
  sessionId: null | string | undefined,
): null | TuneSetParams {
  const { base } = state;
  const pick = state.rows[state.cursor]?.key ?? base.model;
  const params: TuneSetParams = { scope };

  if (state.provider !== base.provider) {
    params.provider = state.provider;
  }

  if (
    pick !== base.model ||
    (scope === "default" && pick !== base.defaultModel)
  ) {
    params.model = pick;
  }

  if (state.hasSession && state.stop !== base.stop) {
    params.effort = state.stops[state.stop];
  }

  if (state.hasSession && state.ultra !== base.ultra) {
    params.ultra_mode = state.ultra ? ULTRA_ON : ULTRA_OFF;
  }

  if (
    !params.provider &&
    !params.model &&
    !params.effort &&
    !params.ultra_mode
  ) {
    return null;
  }

  if (sessionId) {
    params.session_id = sessionId;
  }

  return params;
}

/** Move the provider cursor; landing on a pickable block picks it and lists that block's models. */
function moveProvider(state: TuneState, pcursor: number): TuneState {
  const next = Math.max(0, Math.min(state.providers.length, pcursor));
  const p = state.providers[next];

  if (!pickable(p) || p!.name === state.provider) {
    return next === state.pcursor ? state : { ...state, pcursor: next };
  }

  const rows = buildTuneRows(state.snap, p!.name);
  const key = state.rows[state.cursor]?.key;
  const keep = rows.findIndex((r) => r.key === key);
  const current = rows.findIndex((r) => r.current);

  return {
    ...state,
    cursor: Math.max(0, keep >= 0 ? keep : current),
    pcursor: next,
    provider: p!.name,
    rows,
  };
}

/** Keys while the inline prompt is open: it owns every key until Enter or Esc. */
function promptKey(
  state: TuneState,
  prompt: TunePrompt,
  ch: string,
  key: TuneKey,
  sessionId: null | string | undefined,
): TuneStep {
  const none = (next: TuneState): TuneStep => ({
    action: { type: "none" },
    state: next,
  });
  const close = { ...state, prompt: null };

  if (key.escape) {
    return none(close);
  }

  if (key.return) {
    const text = prompt.text.trim();

    if (prompt.kind === "key") {
      return text
        ? {
            action: { apiKey: text, provider: prompt.target, type: "saveKey" },
            state: close,
          }
        : none(state);
    }

    const row = state.rows[state.cursor];

    if (prompt.kind === "context") {
      const tokens = parseTokens(text);

      // a notice under an open prompt never shows: bad input closes it
      if (tokens === null) {
        return none({
          ...close,
          notice: `Not a token count: ${text} (try 128k, 1m or 200000)`,
        });
      }

      if (tokens === (row?.contextWindow?.value ?? 0)) {
        return none(close);
      }

      return {
        action: {
          params: {
            context_window: { model_id: prompt.target, tokens },
            scope: "session",
            ...(sessionId ? { session_id: sessionId } : {}),
          },
          type: "context",
        },
        state: close,
      };
    }

    // Enter on the unchanged name renames nothing
    if (text === (row?.name ?? "")) {
      return none(close);
    }

    return {
      action: {
        params: {
          alias: { model_id: prompt.target, name: text },
          scope: "session",
          ...(sessionId ? { session_id: sessionId } : {}),
        },
        type: "alias",
      },
      state: close,
    };
  }

  const edit = (text: string) =>
    none({ ...state, prompt: { ...prompt, text } });

  if (key.backspace || key.delete) {
    return edit(prompt.text.slice(0, -1));
  }

  if (key.ctrl && ch === "u") {
    return edit("");
  }

  if (ch && !key.ctrl && !key.meta && !key.tab) {
    return edit(prompt.text + ch);
  }

  return none(state);
}

/** Enter with the provider section focused on a block that is not a pick: set it up instead of applying. */
function providerEnter(state: TuneState): null | TuneStep {
  if (state.pcursor === state.providers.length) {
    return { action: { type: "addProvider" }, state };
  }

  const p = state.providers[state.pcursor];

  if (!p || pickable(p)) {
    return null;
  }

  return pickerNeedsKey(providerEntry(p))
    ? {
        action: { type: "none" },
        state: { ...state, prompt: { kind: "key", target: p.name, text: "" } },
      }
    : { action: { type: "none" }, state };
}

/**
 * One keypress. Tab / Shift+Tab switch the focus between Provider and Effort
 * (Ultracode is never a Tab stop); the arrows act in the focused one:
 * Provider ←/→/↑/↓ pick a block, Model ↑/↓ (digits 1-9 jump to a row),
 * Effort ←/→ the mark, Ultracode ←/→ toggle. Outside Provider, ↑/↓ always move
 * the model cursor, and outside Effort and Ultracode ←/→ always move the effort
 * mark, so the old one-screen keys keep working. Space toggles ultracode, `r`
 * renames the highlighted model (inline prompt), `w` edits its context window
 * (inline prompt; only when the gateway reports one), `e` on a provider block
 * opens its edit form (the /provider popup), Enter applies with scope
 * `default`, `s` with scope `session`, Esc closes. Locked (an approval /
 * question / password / confirm prompt is open) every key is ignored, and
 * without a session effort, ultracode and `s` are too.
 */
export function tuneKey(
  state: TuneState,
  ch: string,
  key: TuneKey,
  opts: { locked?: boolean; sessionId?: null | string } = {},
): TuneStep {
  if (opts.locked) {
    return { action: { type: "none" }, state };
  }

  if (state.prompt) {
    return promptKey(state, state.prompt, ch, key, opts.sessionId);
  }

  // a notice lasts until the next key
  const from = state.notice ? { ...state, notice: "" } : state;
  const same: TuneStep = { action: { type: "none" }, state: from };

  const to = (patch: Partial<TuneState>): TuneStep =>
    Object.keys(patch).every(
      (k) => patch[k as keyof TuneState] === from[k as keyof TuneState],
    )
      ? same
      : { action: { type: "none" }, state: { ...from, ...patch } };

  const apply = (scope: TuneSetParams["scope"]): TuneStep => {
    const params = tuneParams(from, scope, opts.sessionId);

    return {
      action: params ? { params, type: "apply" } : { type: "cancel" },
      state: from,
    };
  };

  const toggleUltra = () =>
    from.hasSession ? to({ ultra: !from.ultra }) : same;
  const effortBy = (d: number) =>
    from.hasSession
      ? to({
          stop: Math.max(0, Math.min(from.stops.length - 1, from.stop + d)),
        })
      : same;

  if (key.escape) {
    return { action: { type: "cancel" }, state: from };
  }

  if (key.return) {
    return (
      (from.focus === "provider" && providerEnter(from)) || apply("default")
    );
  }

  if (key.tab) {
    const sections = tuneSections(from);
    const at = sections.indexOf(from.focus);
    const n = sections.length;

    // off the list (Model or Ultracode with providers listed): Tab goes to the first stop, Shift+Tab to the last
    const next =
      at < 0 ? (key.shift ? n - 1 : 0) : (at + (key.shift ? n - 1 : 1)) % n;

    return to({ focus: sections[next]! });
  }

  if (key.upArrow || key.downArrow) {
    const d = key.upArrow ? -1 : 1;

    if (from.focus === "provider") {
      const next = moveProvider(from, from.pcursor + d);

      return next === from ? same : { action: { type: "none" }, state: next };
    }

    return to({
      cursor: Math.max(0, Math.min(from.rows.length - 1, from.cursor + d)),
    });
  }

  if (key.leftArrow || key.rightArrow) {
    const d = key.leftArrow ? -1 : 1;

    if (from.focus === "provider") {
      const next = moveProvider(from, from.pcursor + d);

      return next === from ? same : { action: { type: "none" }, state: next };
    }

    return from.focus === "ultra" ? toggleUltra() : effortBy(d);
  }

  if (key.ctrl || key.meta) {
    return same;
  }

  if (ch === " ") {
    return toggleUltra();
  }

  if (ch === "s" || ch === "S") {
    return from.hasSession ? apply("session") : same;
  }

  if ((ch === "e" || ch === "E") && from.focus === "provider") {
    const p = from.providers[from.pcursor];

    return p
      ? { action: { name: p.name, type: "editProvider" }, state: from }
      : same;
  }

  if (ch === "r" || ch === "R") {
    const row = from.rows[from.cursor];

    return row?.id && from.focus !== "provider"
      ? to({ prompt: { kind: "alias", target: row.id, text: row.name } })
      : same;
  }

  if (ch === "w" || ch === "W") {
    const row = from.rows[from.cursor];

    return row?.id && row.contextWindow && from.focus !== "provider"
      ? to({
          prompt: {
            kind: "context",
            target: row.id,
            text: formatTokens(row.contextWindow.value),
          },
        })
      : same;
  }

  if (/^[1-9]$/.test(ch) && Number(ch) <= from.rows.length) {
    return to({ cursor: Number(ch) - 1 });
  }

  return same;
}

// ── Layout ───────────────────────────────────────────────────────────

/** Where the ultracode block sits and how the effort ladder is spaced at this width. */
export interface EffortGeometry {
  /** Columns between two stop labels. */
  gap: number;
  /** Columns left of the ladder ("Effort" lives there). */
  gutter: number;
  sliderWidth: number;
  /** Too narrow to put the ultracode block beside the ladder: it goes on its own line. */
  stacked: boolean;
}

export function effortGeometry(stops: string[], width: number): EffortGeometry {
  const labels = stops.reduce((n, s) => n + s.length, 0);
  const slider = (gap: number) => labels + gap * Math.max(0, stops.length - 1);
  // "Effort" lives in the gutter; at the narrowest popup (40) the ladder at gap 1 still fits beside it.
  const gutter = Math.max(7, Math.min(width >= 70 ? 12 : 8, width - slider(1)));

  for (const gap of [4, 3, 2, 1]) {
    if (gutter + slider(gap) + ULTRA_GAP + ULTRA_BLOCK_WIDTH <= width) {
      return { gap, gutter, sliderWidth: slider(gap), stacked: false };
    }
  }

  const gap = [3, 2, 1].find((g) => gutter + slider(g) <= width) ?? 1;

  return { gap, gutter, sliderWidth: slider(gap), stacked: true };
}

export interface TuneLayout {
  /** Show the description column. */
  descriptions: boolean;
  effort: EffortGeometry;
  /** Model rows on screen at once. */
  listRows: number;
  /** A short terminal: no subtitle and no blank lines, so the list keeps its rows. */
  compact?: boolean;
  /** The wake-word hint line; "" when no word is enabled or none fits the width. */
  wake: string;
  /** More models than rows: edge markers and a "+N more" line. */
  windowed: boolean;
  width: number;
}

/**
 * Popup width: what ModelPicker uses, so the two overlays line up; a grid cell
 * may cap it, and a terminal narrower than the minimum popup gets a popup that
 * still fits inside it.
 */
export const tuneWidth = (cols: number, maxWidth?: number) =>
  clampOverlayWidth(
    Math.min(
      Math.max(MIN_WIDTH, Math.min(MAX_WIDTH, cols - 6)),
      Math.max(1, cols - TUNE_SIDE_CHROME),
    ),
    maxWidth,
  );

/**
 * Fit the popup to `rows` x `cols`: the list window shrinks first, down to
 * three rows; below that the wake-word line goes, then the subtitle and the
 * blank lines (`compact`), and only then does the list go under three rows.
 * The description column goes below 70 columns, the ultracode block drops
 * under the ladder when it no longer fits beside it.
 */
export function tuneLayout(o: {
  cols: number;
  maxWidth?: number;
  /** The snapshot lists provider blocks: one more line for the provider selector. */
  providers?: boolean;
  rows: number;
  stops: string[];
  total: number;
  wakeWords: string[];
}): TuneLayout {
  const width = tuneWidth(o.cols, o.maxWidth);
  const effort = effortGeometry(o.stops, width);
  const room = o.rows - TUNE_OVERLAY_CHROME;
  // title | provider line | effort block | note | keys: always shown
  const core = 1 + (o.providers ? 1 : 0) + (effort.stacked ? 4 : 3) + 1 + 1;
  // the shortest roomy list: three rows, and the "+N more" line under them
  const minList =
    Math.min(o.total, TUNE_MIN_LIST) + (o.total > TUNE_MIN_LIST ? 1 : 0);
  const roomy = core + TUNE_ROOMY_LINES + minList;
  const fullWake = wakeLine(o.wakeWords, width);
  const wake = fullWake && roomy + 1 <= room ? fullWake : "";
  const compact = roomy > room;
  const budget =
    room - core - (compact ? 0 : TUNE_ROOMY_LINES) - (wake ? 1 : 0);
  const floor = compact ? 1 : TUNE_MIN_LIST;
  const fits = Math.min(TUNE_MAX_LIST, Math.max(floor, budget));
  const windowed = o.total > fits;

  return {
    compact,
    descriptions: o.cols >= TUNE_DESCRIPTION_COLS,
    effort,
    // one row of the budget goes to the "+N more" line
    listRows: windowed
      ? Math.min(
          TUNE_MAX_LIST,
          Math.max(floor, Math.min(budget - 1, o.total - 1)),
        )
      : Math.max(1, o.total),
    wake,
    width,
    windowed,
  };
}

export interface TuneWindow {
  /** Rows scrolled out above. */
  above: number;
  /** Rows scrolled out below. */
  below: number;
  end: number;
  start: number;
}

/** The slice of `count` rows shown with the cursor kept near the middle (the same window ModelPicker uses). */
export function tuneWindow(
  count: number,
  cursor: number,
  size: number,
): TuneWindow {
  const start = windowOffset(count, cursor, Math.min(size, count));
  const end = Math.min(count, start + size);

  return { above: start, below: count - end, end, start };
}

// ── Screen ───────────────────────────────────────────────────────────

export type TuneTone = "accent" | "label" | "muted" | "ok" | "plain";

export interface TuneSeg {
  bold?: boolean;
  text: string;
  tone: TuneTone;
}

export interface TuneLine {
  /** The cursor row: painted as the shared selection chip. */
  active?: boolean;
  kind:
    | "blank"
    | "effort"
    | "keys"
    | "model"
    | "more"
    | "note"
    | "provider"
    | "subtitle"
    | "title"
    | "wake";
  segs: TuneSeg[];
}

export const lineText = (line: TuneLine) =>
  line.segs.map((s) => s.text).join("");

const seg = (text: string, tone: TuneTone, bold?: boolean): TuneSeg => ({
  ...(bold ? { bold } : {}),
  text,
  tone,
});

const line = (kind: TuneLine["kind"], ...segs: TuneSeg[]): TuneLine => ({
  kind,
  segs,
});

const blank = (): TuneLine => line("blank", seg(" ", "muted"));

const fit = (candidates: string[], width: number) =>
  candidates.find((c) => c.length <= width) ?? candidates.at(-1)!;

const cut = (text: string, max: number) =>
  text.length > max ? `${text.slice(0, Math.max(0, max - 1))}…` : text;

function modelLines(state: TuneState, layout: TuneLayout): TuneLine[] {
  const { rows, cursor } = state;
  const win = tuneWindow(rows.length, cursor, layout.listRows);
  const numW = String(rows.length).length;

  // "❯ " + number + ". " before the label, and room for " ✓" after it
  const labelMax = Math.max(
    4,
    Math.min(LABEL_MAX, layout.width - (2 + numW + 2) - 2),
  );

  const labels = rows.map(
    (r) => cut(r.label, labelMax) + (r.current ? " ✓" : ""),
  );

  const labelW = Math.max(...labels.map((l) => l.length));
  const out: TuneLine[] = [];

  for (let i = win.start; i < win.end; i++) {
    const row = rows[i]!;
    const active = i === cursor;

    const marker = active
      ? "❯ "
      : i === win.start && win.above > 0
        ? "↑ "
        : i === win.end - 1 && win.below > 0
          ? "↓ "
          : "  ";

    const ctx = row.contextWindow;
    const detail = [
      ctx
        ? `${formatTokens(ctx.value)} window${ctx.custom ? " (custom)" : ""}`
        : "",
      row.tag,
      row.resolved,
      layout.descriptions ? row.description : "",
    ]
      .filter(Boolean)
      .join(" · ");

    const head = `${marker}${String(i + 1).padStart(numW)}. ${labels[i]!.padEnd(labelW)}`;
    const room = layout.width - head.length - 2;

    out.push({
      active,
      kind: "model",
      segs: [
        seg(head, row.current ? "ok" : "plain"),
        ...(detail && room > 1 ? [seg(`  ${cut(detail, room)}`, "muted")] : []),
      ],
    });
  }

  if (layout.windowed) {
    const hidden =
      win.above && win.below
        ? `+${win.above} above · +${win.below} below`
        : win.below
          ? `+${win.below} more`
          : win.above
            ? `+${win.above} above`
            : "";

    out.push(
      hidden
        ? line("more", seg(`${" ".repeat(numW + 2)}… ${hidden}`, "muted"))
        : { ...blank(), kind: "more" },
    );
  }

  return out;
}

/** Effort ladder (marker on the ruler, labels beneath) with the ultracode block beside it. */
function effortLines(state: TuneState, layout: TuneLayout): TuneLine[] {
  const { gap, gutter, sliderWidth, stacked } = layout.effort;
  const on = state.hasSession;
  const dim: TuneTone = "muted";
  const lit: TuneTone = on ? "accent" : dim;
  const pad = " ".repeat(gutter);
  const gapText = " ".repeat(gap);

  const starts: number[] = [];
  let at = 0;

  for (const label of state.stops) {
    starts.push(at);
    at += label.length + gap;
  }

  const picked = state.stops[state.stop] ?? DEFAULT_STOP;
  const mark = (starts[state.stop] ?? 0) + Math.floor(picked.length / 2);

  const captions = line(
    "effort",
    seg(
      "Effort".padEnd(gutter),
      state.focus === "effort" ? "accent" : "label",
      true,
    ),
    seg(
      `Faster${" ".repeat(Math.max(1, sliderWidth - "Faster".length - "Smarter".length))}Smarter`,
      dim,
    ),
  );

  const ruler = line(
    "effort",
    seg(pad + "─".repeat(mark), dim),
    seg("▲", lit, true),
    seg("─".repeat(Math.max(0, sliderWidth - mark - 1)), dim),
  );

  const ladder = line(
    "effort",
    seg(pad, dim),
    ...state.stops.flatMap((label, i) => [
      ...(i ? [seg(gapText, dim)] : []),
      i === state.stop ? seg(label, lit, true) : seg(label, dim),
    ]),
  );

  const ultra: TuneSeg[] = [
    seg(
      "Ultracode  ",
      state.focus === "ultra" ? "accent" : on ? "plain" : dim,
      state.focus === "ultra",
    ),
    state.ultra ? seg("on", lit, true) : seg("off", dim),
  ];

  const toggle = seg("Space toggles", dim);
  const beside = " ".repeat(ULTRA_GAP);

  if (stacked) {
    return [
      captions,
      ruler,
      ladder,
      line("effort", seg(pad, dim), ...ultra, seg(" · ", dim), toggle),
    ];
  }

  return [
    { ...captions, segs: [...captions.segs, seg(beside, dim), ...ultra] },
    { ...ruler, segs: [...ruler.segs, seg(beside, dim), toggle] },
    ladder,
  ];
}

const KEYS_SESSION = [
  "Tab section · ↑/↓ model · ←/→ effort · Space ultracode · r rename · w window · e edit provider · Enter set as default · s this session only · Esc cancel",
  "Tab · Space ultracode · r rename · w window · Enter default · s session · Esc cancel",
  "Tab section · Space ultracode · r rename · Enter default · s session · Esc cancel",
  "Tab · ↑↓ ←→ · Space ultracode · r rename · Enter default · s session · Esc",
  "Tab ↑↓ ←→ Space · r rename · Enter default · s session · Esc",
  "Tab ↑↓ ←→ Space r · Enter · s · Esc",
];

const KEYS_NO_SESSION = [
  "Tab section · ↑/↓ model · r rename · w window · e edit provider · Enter set as default · Esc cancel",
  "Tab section · ↑/↓ model · r rename · Enter set as default · Esc cancel",
  "Tab · ↑↓ model · r rename · Enter default · Esc",
  "↑↓ · r · Enter default · Esc",
];

const KEYS_PROMPT = {
  alias: [
    "Enter save · empty resets to the model id · Esc cancel",
    "Enter save · empty resets · Esc",
  ],
  context: [
    "Enter save · 128k, 1m or digits · empty or 0 resets · Esc cancel",
    "Enter save · empty resets · Esc",
  ],
  key: ["Enter save the key · Esc back", "Enter save · Esc"],
};

const KEYS_LOCKED = [
  "Paused: answer the open prompt first.",
  "Paused: answer the prompt",
];

/**
 * The one note under the ladder: no session, else a model that ignores effort,
 * else what ultracode does. A model that ignores effort while ultracode is on
 * gets both, in the longest wording that fits `width`, so the ultracode line
 * does not vanish under the cursor.
 */
export function tuneNote(state: TuneState, width = Infinity): string {
  if (state.prompt) {
    const { kind, target, text } = state.prompt;

    if (kind === "key") {
      const env = state.providers.find((p) => p.name === target)?.keyEnv;

      return `API key for ${target}${env ? ` (${env})` : ""}: ${"•".repeat(Math.min(text.length, 40))}▎`;
    }

    return kind === "context"
      ? `Context window for ${target}: ${text}▎`
      : `Name for ${target}: ${text}▎`;
  }

  if (state.notice) {
    return state.notice;
  }

  if (state.focus === "provider") {
    const p = state.providers[state.pcursor];

    if (!p) {
      return "Enter: how to add a provider block";
    }

    if (p.warning) {
      return p.warning;
    }

    if (p.authenticated === false) {
      return pickerNeedsKey(providerEntry(p))
        ? `${p.name} needs setup: Enter to paste ${p.keyEnv}`
        : `${p.name} needs setup`;
    }
  }

  if (!state.hasSession) {
    return NO_SESSION_NOTE;
  }

  if (state.rows[state.cursor]?.effort === false) {
    return state.ultra
      ? fit(
          [
            `${EFFORT_IGNORED_NOTE} ${ULTRA_NOTE}.`,
            `Ignores effort · ${ULTRA_NOTE}`,
            "Ignores effort · ultracode on",
          ],
          width,
        )
      : EFFORT_IGNORED_NOTE;
  }

  return state.ultra ? ULTRA_NOTE : "";
}

/** The wake-word hint under the keys; "" when no word is enabled or not even the shortest wording fits. */
function wakeLine(words: string[], width: number): string {
  const list = words.join(" / ");

  return (
    [
      `Say ${list} in a prompt to run that mode once.`,
      `Say ${list} in a prompt to run it once.`,
      `Wake words: ${words.join(" · ")}`,
    ].find((text) => words.length > 0 && text.length <= width) ?? ""
  );
}

/**
 * The provider selector, one line: every block by name (`○` = needs setup),
 * then "+ add". The picked block is lit; with the section focused the item
 * under the provider cursor is bracketed. Too wide: items drop off the left
 * until the cursor item fits.
 */
function providerLine(state: TuneState, layout: TuneLayout): TuneLine {
  const focused = state.focus === "provider";
  const gutter = layout.effort.gutter;
  const items = [
    ...state.providers.map(
      (p) => `${p.authenticated === false ? "○ " : ""}${p.name}`,
    ),
    "+ add",
  ];
  const shown = items.map((text, i) =>
    focused && i === state.pcursor ? `[${text}]` : ` ${text} `,
  );
  let start = 0;
  const room = layout.width - gutter;

  while (
    start < state.pcursor &&
    shown.slice(start).join(" ").length + (start ? 2 : 0) > room
  ) {
    start++;
  }

  return line(
    "provider",
    seg("Provider".padEnd(gutter), focused ? "accent" : "label", true),
    ...(start ? [seg("… ", "muted")] : []),
    ...shown.slice(start).flatMap((text, j) => {
      const i = start + j;
      const picked = state.providers[i]?.name === state.provider;
      const tone: TuneTone = picked ? (focused ? "accent" : "ok") : "muted";

      return [...(j ? [seg(" ", "muted")] : []), seg(text, tone, picked)];
    }),
  );
}

/** The whole popup, top to bottom, as lines of tone-tagged text. */
export function tuneScreen(
  state: TuneState,
  layout: TuneLayout,
  opts: { locked?: boolean } = {},
): TuneLine[] {
  const keys = opts.locked
    ? KEYS_LOCKED
    : state.prompt
      ? KEYS_PROMPT[state.prompt.kind]
      : state.hasSession
        ? KEYS_SESSION
        : KEYS_NO_SESSION;

  const roomy = !layout.compact;

  const lines: TuneLine[] = [
    line("title", seg("Tune", "accent", true)),
    ...(roomy
      ? [
          line("subtitle", seg(fit(TUNE_SUBTITLES, layout.width), "muted")),
          blank(),
        ]
      : []),
    ...(state.providers.length ? [providerLine(state, layout)] : []),
    ...modelLines(state, layout),
    ...(roomy ? [blank()] : []),
    ...effortLines(state, layout),
    line("note", seg(tuneNote(state, layout.width) || " ", "muted")),
    line("keys", seg(fit(keys, layout.width), "muted")),
  ];

  if (layout.wake) {
    lines.push(line("wake", seg(layout.wake, "muted")));
  }

  return lines;
}

// ── Result ───────────────────────────────────────────────────────────

/** The transcript line after a `tune.set`. */
export function tuneSummary(
  params: TuneSetParams,
  res: null | TuneSetResponse,
): string {
  if (res?.changed && res.changed.length === 0) {
    return "tune: nothing changed";
  }

  const parts: string[] = [];

  if (params.provider) {
    parts.push(`provider ${params.provider}`);
  }

  if (params.model) {
    const row = res?.models?.find((m) => m.key === params.model);
    const name = row?.label || row?.alias || row?.id || params.model;

    parts.push(
      `model ${name}${params.scope === "default" ? " (default for new sessions)" : ""}`,
    );
  }

  if (params.effort) {
    parts.push(`effort ${params.effort}`);
  }

  if (params.ultra_mode) {
    parts.push(`ultracode ${params.ultra_mode === ULTRA_ON ? "on" : "off"}`);
  }

  return `tune → ${parts.join(" · ")}`;
}
