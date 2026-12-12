import type { AskRecord, McpRow, PermRule } from "../gatewayTypes.js";
import {
  HUB_SCOPES,
  HUB_SECTIONS,
  type HubRow,
  type HubSection,
  hubRows,
  type HubState,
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
/** Worst-case lines around the rows: title, tabs, search, two blanks, two footer lines, notice. */
const HUB_ROOMY_CHROME = 8;
/** Compact keeps only tabs, search, one footer line and the notice. */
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

const fit = (candidates: string[], width: number) =>
  candidates.find((c) => c.length <= width) ?? candidates.at(-1)!;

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

function rowLines(
  state: HubViewState,
  layout: HubLayout,
  opts: HubScreenOpts,
): HubLine[] {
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

const LIST_KEYS: Record<"mcp" | "recent" | "rules", string[]> = {
  mcp: [
    "Space toggle · x reload · / search · Tab section · Esc close",
    "Space toggle · x reload · / search · Esc",
    "Spc x / Tab Esc",
  ],
  recent: [
    "a/s/d allow/ask/deny · R retry · / search · Tab section · Esc close",
    "a/s/d set · R retry · / search · Esc",
    "a/s/d R / Tab Esc",
  ],
  rules: [
    "a/s/d set · e edit · r remove · n new · / search · Tab section · Esc",
    "a/s/d · e edit · r remove · n new · / · Esc",
    "a/s/d e r n / Esc",
  ],
};

/** The mode's main footer line and the second one roomy layouts add. */
function footer(state: HubViewState, width: number): [HubLine, string] {
  const { draft, mode, scope } = state;

  if (mode === "search") {
    return [
      line(
        "keys",
        seg(
          fit(
            [
              "Type to filter · Enter keep · Esc clear",
              "Enter keep · Esc clear",
            ],
            width,
          ),
          "muted",
        ),
      ),
      "",
    ];
  }

  if (mode === "edit") {
    const head = draft?.ruleId
      ? `Edit ${draft.tool}: `
      : "New rule (tool pattern): ";
    const label = cut(head, Math.floor(width / 2));

    return [
      line(
        "footer",
        seg(label, "label"),
        seg(tail(state.text, width - label.length - 1), "plain"),
        seg("▌", "accent"),
      ),
      `Enter save to ${scope} · Esc cancel`,
    ];
  }

  if (mode === "scope") {
    return [
      line(
        "footer",
        seg(draft ? `${draft.action} → ` : "Scope: ", "label"),
        ...HUB_SCOPES.flatMap((s, i) => [
          ...(i > 0 ? [seg(" ", "muted")] : []),
          s === scope
            ? seg(`[${i + 1} ${s}]`, "accent", true)
            : seg(`${i + 1} ${s}`, "muted"),
        ]),
      ),
      "Enter grant · R grant + retry · S cycle · Esc cancel",
    ];
  }

  if (mode === "confirm") {
    const row = hubRows(state)[state.cursor];
    const what =
      row?.kind === "rule"
        ? `${row.rule.action} ${ruleLabel(row.rule)}`
        : "this row";

    return [
      line(
        "footer",
        seg("Remove ", "label"),
        seg(cut(what, width - "Remove ? y/n".length), "plain"),
        seg("? y/n", "accent", true),
      ),
      "y remove · n or Esc keep",
    ];
  }

  const keys =
    state.section === "mcp"
      ? LIST_KEYS.mcp
      : state.section === "recent"
        ? LIST_KEYS.recent
        : LIST_KEYS.rules;
  const modeNote = state.snapshot.mode ? ` · mode ${state.snapshot.mode}` : "";

  return [
    line("keys", seg(fit(keys, width), "muted")),
    `Writes to ${scope} (S or 1/2/3)${modeNote}`,
  ];
}

/** The whole hub, top to bottom; every line fits `layout.width`. */
export function hubScreen(
  state: HubViewState,
  layout: HubLayout,
  opts: HubScreenOpts = {},
): HubLine[] {
  const roomy = !layout.compact;
  const [main, second] = footer(state, layout.width);

  const lines: HubLine[] = [
    ...(roomy ? [line("title", seg("Permissions", "accent", true))] : []),
    tabsLine(state, layout),
    ...searchLine(state, layout),
    ...(roomy ? [blank()] : []),
    ...rowLines(state, layout, opts),
    ...(roomy ? [blank()] : []),
    main,
    ...(roomy && second ? [line("footer", seg(second, "muted"))] : []),
    ...(state.notice ? [line("notice", seg(state.notice, "ok"))] : []),
  ];

  return lines.map((l) => clip(l, layout.width));
}
