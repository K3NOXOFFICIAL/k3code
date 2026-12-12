import { stripAnsi } from "@k3code/shared/ansi";

import type { AskRecord, McpRow, PermRule } from "../gatewayTypes.js";
import { visibleControls } from "../lib/text.js";
import {
  HUB_SCOPES,
  HUB_SECTIONS,
  type HubRow,
  type HubSection,
  hubRows,
  type HubState,
  nextMode,
} from "./permissionsHub.js";
import {
  TUNE_OVERLAY_CHROME,
  type TuneSeg,
  type TuneTone,
  tuneWidth,
  tuneWindow,
} from "./tune.js";

/**
 * The permissions hub as lines: state + layout -> tone-tagged text, the same
 * shape tuneScreen paints, so what fits 40x12 and 80x24 is unit-tested
 * without a terminal.
 */

/** Longest row window, and the shortest one before the popup goes compact. */
export const HUB_MAX_LIST = 12;
export const HUB_MIN_LIST = 3;
/** Worst-case lines around the rows: title, tabs, search, two blanks, status or mode line, notice, legend. */
const HUB_ROOMY_CHROME = 8;
/** Compact keeps only tabs, search or the mode line, the notice and the legend. */
const HUB_COMPACT_CHROME = 4;

export interface HubLayout {
  /** A short terminal: no title, no blank lines, one footer line, short tabs. */
  compact: boolean;
  /** Rows on screen at once; also the PgUp/PgDn page size. */
  listRows: number;
  width: number;
}

/**
 * Fit the hub to `rows` x `cols`. The chrome is reserved for its worst case
 * (search line and notice both shown), so no state overflows the layout.
 */
export function hubLayout(o: {
  cols: number;
  maxWidth?: number;
  rows: number;
}): HubLayout {
  const room = o.rows - TUNE_OVERLAY_CHROME;
  const compact = room - HUB_ROOMY_CHROME < HUB_MIN_LIST;
  const chrome = compact ? HUB_COMPACT_CHROME : HUB_ROOMY_CHROME;

  return {
    compact,
    listRows: Math.max(1, Math.min(HUB_MAX_LIST, room - chrome)),
    width: tuneWidth(o.cols, o.maxWidth),
  };
}

// ── Lines ────────────────────────────────────────────────────────────

export interface HubLine {
  /** The cursor row: painted as the shared selection chip. */
  active?: boolean;
  kind:
    | "blank"
    | "empty"
    | "footer"
    | "keys"
    | "notice"
    | "row"
    | "search"
    | "tabs"
    | "title";
  segs: TuneSeg[];
}

export const hubLineText = (line: HubLine) =>
  line.segs.map((s) => s.text).join("");

/** `ts` of a recent ask is in seconds (Python `time.time()`), so is `now`. */
export interface HubScreenOpts {
  now?: number;
}

/** HubState plus the transient line the component shows after an RPC. */
export type HubViewState = HubState & { notice?: string };

const SECTION_NAMES: Record<HubSection, string> = {
  mcp: "MCP",
  project: "Project",
  recent: "Recent",
  session: "Session",
  user: "User",
};

const STATUS_MARKS: Record<AskRecord["status"], string> = {
  allowed: "✓ allowed",
  denied: "✗ denied ",
  pending: "? pending",
};

const seg = (text: string, tone: TuneTone, bold?: boolean): TuneSeg => ({
  ...(bold ? { bold } : {}),
  text,
  tone,
});

const line = (kind: HubLine["kind"], ...segs: TuneSeg[]): HubLine => ({
  kind,
  segs,
});

const blank = (): HubLine => line("blank", seg(" ", "muted"));

const cut = (text: string, max: number) =>
  text.length > max ? `${text.slice(0, Math.max(0, max - 1))}…` : text;

/** Keep the end of typed text, where the cursor is. */
const tail = (text: string, max: number) =>
  text.length > max
    ? `…${text.slice(text.length - Math.max(0, max - 1))}`
    : text;

/** The last guard: cut the seg that crosses `width`, drop the rest. */
function clip(l: HubLine, width: number): HubLine {
  const segs: TuneSeg[] = [];
  let left = width;

  for (const s of l.segs) {
    if (left <= 0) {
      break;
    }

    segs.push(s.text.length > left ? { ...s, text: cut(s.text, left) } : s);
    left -= Math.min(s.text.length, left);
  }

  return { ...l, segs };
}

/** `5s`, `3m`, `2h`, `4d`; "" without a timestamp or a clock. */
export function ageLabel(ts?: number, now?: number): string {
  if (ts === undefined || now === undefined) {
    return "";
  }

  const s = Math.max(0, Math.floor(now - ts));

  return s < 60
    ? `${s}s`
    : s < 3600
      ? `${Math.floor(s / 60)}m`
      : s < 86400
        ? `${Math.floor(s / 3600)}h`
        : `${Math.floor(s / 86400)}d`;
}

const ruleLabel = (rule: Pick<PermRule, "pattern" | "tool">) =>
  rule.pattern ? `${rule.tool}(${rule.pattern})` : rule.tool;

const toolCount = (tools: McpRow["tools"]): number =>
  Array.isArray(tools) ? tools.length : (tools ?? 0);

// ── Parts ────────────────────────────────────────────────────────────

function tabsLine(state: HubViewState, layout: HubLayout): HubLine {
  const index = HUB_SECTIONS.indexOf(state.section);
  const short = `‹ ${SECTION_NAMES[state.section]} ${index + 1}/${HUB_SECTIONS.length} ›`;
  const counts = HUB_SECTIONS.map(
    (s) => hubRows({ ...state, section: s }).length,
  );
  const tab = (s: HubSection, i: number) =>
    s === state.section
      ? `[${SECTION_NAMES[s]} ${counts[i]}]`
      : `${SECTION_NAMES[s]} ${counts[i]}`;
  const full = HUB_SECTIONS.map(tab).join(" | ");

  if (layout.compact || full.length > layout.width) {
    return line("tabs", seg(short, "accent", true));
  }

  return line(
    "tabs",
    ...HUB_SECTIONS.flatMap((s, i) => [
      ...(i > 0 ? [seg(" | ", "muted")] : []),
      s === state.section
        ? seg(tab(s, i), "accent", true)
        : seg(tab(s, i), "label"),
    ]),
  );
}

function searchLine(state: HubViewState, layout: HubLayout): HubLine[] {
  const searching = state.mode === "search";

  if (!searching && !state.query) {
    return [];
  }

  const caret = searching ? "▌" : "";
  const room = layout.width - 2 - caret.length;

  return [
    line(
      "search",
      seg("/ ", "accent"),
      seg(tail(state.query, room), "plain"),
      ...(caret ? [seg(caret, "accent")] : []),
    ),
  ];
}

/** Row text without the marker: what goes left, what stays right. */
function rowParts(row: HubRow, now?: number): { left: string; right: string } {
  if (row.kind === "rule") {
    const { rule } = row;

    return {
      left: `${rule.action.padEnd(5)} ${ruleLabel(rule)}`,
      right: `[${rule.scope ?? rule.source}]`,
    };
  }

  if (row.kind === "recent") {
    const { ask } = row;
    const what = ask.command || ask.pattern || "";

    return {
      left: `${STATUS_MARKS[ask.status]}  ${ask.tool}${what ? `  ${what}` : ""}`,
      right: ageLabel(ask.ts, now),
    };
  }

  const { server } = row;
  const state = [
    server.enabled ? "enabled" : "disabled",
    server.error ? "error" : (server.status ?? ""),
  ]
    .filter(Boolean)
    .join(" · ");
  const n = toolCount(server.tools);

  return {
    left: `${server.enabled ? "●" : "○"} ${server.name}`,
    right: `${state} · ${n} tool${n === 1 ? "" : "s"}`,
  };
}

function emptyHint(state: HubViewState): string {
  if (state.query) {
    return `No match for "${state.query}".`;
  }

  return state.section === "recent"
    ? "No recent asks or denies."
    : state.section === "mcp"
      ? "No MCP servers configured."
      : `No ${SECTION_NAMES[state.section].toLowerCase()} rules. n adds one.`;
}

/** Any gateway value as text; JSON for non-strings, never a throw. */
function toText(value: unknown): string {
  if (typeof value === "string") {
    return value;
  }

  if (value == null) {
    return "";
  }

  try {
    return JSON.stringify(value) ?? String(value);
  } catch {
    return String(value);
  }
}

/**
 * Gateway text made safe to paint in the retry preview: escape sequences
 * stripped, a newline shown as ⏎, a tab as a space, and every other C0/C1
 * control or bidi override as a visible symbol (visibleControls).
 */
const safeText = (value: unknown) =>
  visibleControls(
    stripAnsi(toText(value)).replace(/\n/g, "⏎").replace(/\t/g, " "),
  );

const truncatedMark = (n: number) => ` … (truncated, ${n} more chars)`;

/** `text` hard-wrapped to at most `max` rows of `width`; a cut ends the last row with the truncated marker. */
function wrapMarked(text: string, width: number, max: number): string[] {
  const w = Math.max(1, width);
  const rows: string[] = [];
  let at = 0;

  while (rows.length < max - 1 && text.length - at > w) {
    rows.push(text.slice(at, at + w));
    at += w;
  }

  const rest = text.length - at;

  if (rest <= w) {
    return [...rows, text.slice(at)];
  }

  const keep = Math.max(0, w - truncatedMark(rest).length);

  return [
    ...rows,
    cut(`${text.slice(at, at + keep)}${truncatedMark(rest - keep)}`, w),
  ];
}

/** Longest the command wraps before it is cut with the marker. */
const RETRY_COMMAND_ROWS = 3;

/**
 * Retry-confirm rows: what runs (wrapped, never cut silently), the rule it
 * writes, then the arguments, one marked row each; arguments past listRows
 * become one "more not shown" row.
 */
function retryLines(
  retry: NonNullable<HubViewState["retry"]>,
  layout: HubLayout,
): HubLine[] {
  const { params, preview } = retry;
  const width = layout.width - 2;
  const tool = safeText(preview.tool);
  const what = safeText(preview.command) || safeText(preview.pattern);
  const args = Object.entries(
    preview.arguments && typeof preview.arguments === "object"
      ? preview.arguments
      : {},
  ).map(([k, v]) => `${safeText(k)}: ${safeText(v)}`);
  const headRows = Math.min(
    RETRY_COMMAND_ROWS,
    Math.max(1, layout.listRows - 1 - (args.length ? 1 : 0)),
  );
  const head = wrapMarked(what ? `${tool}  ${what}` : tool, width, headRows);
  const rule = params.scope
    ? `writes ${safeText(params.action ?? "allow")} to ${safeText(params.scope)}`
    : "no rule";
  const room = Math.max(0, layout.listRows - head.length - 1);
  const shown =
    args.length > room
      ? [
          ...args.slice(0, Math.max(0, room - 1)),
          `… ${args.length - Math.max(0, room - 1)} more not shown`,
        ]
      : args;
  const body = [rule, ...shown].map((t) => wrapMarked(t, width, 1)[0]!);

  return [...head, ...body]
    .slice(0, layout.listRows)
    .map((text, i) =>
      line(
        "row",
        seg("  ", "muted"),
        seg(cut(text, width), i < head.length ? "plain" : "label", i === 0),
      ),
    );
}

function rowLines(
  state: HubViewState,
  layout: HubLayout,
  opts: HubScreenOpts,
): HubLine[] {
  if (state.mode === "retry-confirm" && state.retry) {
    return retryLines(state.retry, layout);
  }

  const rows = hubRows(state);

  if (rows.length === 0) {
    return [line("empty", seg(cut(emptyHint(state), layout.width), "muted"))];
  }

  const cursor = Math.min(state.cursor, rows.length - 1);
  const win = tuneWindow(rows.length, cursor, layout.listRows);
  const out: HubLine[] = [];

  for (let i = win.start; i < win.end; i++) {
    const active = i === cursor;
    const marker = active
      ? "❯ "
      : i === win.start && win.above > 0
        ? "↑ "
        : i === win.end - 1 && win.below > 0
          ? "↓ "
          : "  ";
    const { left, right } = rowParts(rows[i]!, opts.now);
    // the right label gets up to half the row; the left text gives way first
    const tag = cut(right, Math.max(0, Math.floor(layout.width / 2) - 2));
    const room = layout.width - marker.length - (tag ? tag.length + 2 : 0);

    out.push({
      active,
      kind: "row",
      segs: [
        seg(marker, active ? "accent" : "muted"),
        seg(cut(left, room).padEnd(room), active ? "plain" : "label", active),
        ...(tag ? [seg(`  ${tag}`, "muted")] : []),
      ],
    });
  }

  return out;
}

/** List-mode keys per section, most useful first; `m mode` only when there is another mode. */
function listLegend(state: HubViewState): string[] {
  const mode = nextMode(state.snapshot) ? ["m mode"] : [];
  const keys =
    state.section === "mcp"
      ? ["Space toggle", "x reload", "/ search", ...mode]
      : state.section === "recent"
        ? ["a/s/d set", "R retry", "/ search", "S scope", ...mode]
        : [
            "a/s/d set",
            "e edit",
            "r remove",
            "n new",
            "/ search",
            "S scope",
            ...mode,
          ];

  return [...keys, "Tab section", "Esc"];
}

/** The legend's items in priority order; the last one, the way out, always stays. */
function legendItems(state: HubViewState): string[] {
  switch (state.mode) {
    case "confirm":
      return ["y remove", "n or Esc keep"];
    case "edit":
      return [`Enter save to ${state.scope}`, "Esc cancel"];
    case "retry-confirm":
      return ["y retry", "n, Enter or Esc back"];
    case "scope":
      return ["Enter grant", "R grant + retry", "1/2/3 S scope", "Esc cancel"];
    case "search":
      return ["Type to filter", "Enter keep", "Esc clear"];
    default:
      return listLegend(state);
  }
}

/** Join with ` · `, dropping the items before the last one until it fits. */
function legendText(items: string[], width: number): string {
  let keep = items;

  while (keep.length > 1 && keep.join(" · ").length > width) {
    keep = [...keep.slice(0, -2), keep.at(-1)!];
  }

  return keep.join(" · ");
}

/** The edit, scope, confirm or retry-confirm line; null in list and search mode. */
function modeLine(state: HubViewState, width: number): HubLine | null {
  const { draft, mode, scope } = state;

  if (mode === "edit") {
    const head = draft?.ruleId
      ? `Edit ${draft.tool}: `
      : "New rule (tool pattern): ";
    const label = cut(head, Math.floor(width / 2));

    return line(
      "footer",
      seg(label, "label"),
      seg(tail(state.text, width - label.length - 1), "plain"),
      seg("▌", "accent"),
    );
  }

  if (mode === "scope") {
    return line(
      "footer",
      seg(draft ? `${draft.action} → ` : "Scope: ", "label"),
      ...HUB_SCOPES.flatMap((s, i) => [
        ...(i > 0 ? [seg(" ", "muted")] : []),
        s === scope
          ? seg(`[${i + 1} ${s}]`, "accent", true)
          : seg(`${i + 1} ${s}`, "muted"),
      ]),
    );
  }

  if (mode === "confirm") {
    const row = hubRows(state)[state.cursor];
    const what =
      row?.kind === "rule"
        ? `${row.rule.action} ${ruleLabel(row.rule)}`
        : "this row";

    return line(
      "footer",
      seg("Remove ", "label"),
      seg(cut(what, width - "Remove ? y/n".length), "plain"),
      seg("? y/n", "accent", true),
    );
  }

  if (mode === "retry-confirm" && state.retry) {
    return line(
      "footer",
      seg("Retry ", "label"),
      seg(
        cut(safeText(state.retry.preview.tool), width - "Retry ? y/n".length),
        "plain",
      ),
      seg("? y/n", "accent", true),
    );
  }

  return null;
}

/** Roomy list mode: where a/s/d/n write to and the current mode. */
function statusLine(state: HubViewState): HubLine {
  const modeNote = state.snapshot.mode ? ` · mode ${state.snapshot.mode}` : "";

  return line(
    "footer",
    seg(`Writes to ${state.scope} (S or 1/2/3)${modeNote}`, "muted"),
  );
}

/**
 * The whole hub, top to bottom; every line fits `layout.width`. The key
 * legend is always the last line, the notice right above it. Compact shows
 * the search line or the edit/scope/confirm line, never both.
 */
export function hubScreen(
  state: HubViewState,
  layout: HubLayout,
  opts: HubScreenOpts = {},
): HubLine[] {
  const roomy = !layout.compact;
  const mode = modeLine(state, layout.width);
  const status = roomy && state.mode === "list" ? [statusLine(state)] : [];

  const lines: HubLine[] = [
    ...(roomy ? [line("title", seg("Permissions", "accent", true))] : []),
    tabsLine(state, layout),
    ...(roomy || !mode ? searchLine(state, layout) : []),
    ...(roomy ? [blank()] : []),
    ...rowLines(state, layout, opts),
    ...(roomy ? [blank()] : []),
    ...(mode ? [mode] : status),
    ...(state.notice ? [line("notice", seg(state.notice, "ok"))] : []),
    line("keys", seg(legendText(legendItems(state), layout.width), "muted")),
  ];

  return lines.map((l) => clip(l, layout.width));
}
