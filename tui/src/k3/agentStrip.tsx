import { Box, stringWidth, Text, useStdout } from "@k3code/ink";
import { useStore } from "@nanostores/react";
import { useEffect, useMemo, useState } from "react";

import { useAgentRoster } from "../app/agentRoster.js";
import { SectionRule } from "../components/sectionRule.js";
import { $uiState } from "../app/uiStore.js";
import type { LiveSessionStatus, SessionActiveItem } from "../gatewayTypes.js";
import {
  buildSubagentTree,
  descendantIds,
  fmtDuration,
  fmtTokens,
} from "../lib/subagentTree.js";
import { compactPreview } from "../lib/text.js";
import type { Theme } from "../theme.js";
import type { SubagentProgress } from "../types.js";

import {
  $stripSessions,
  STRIP_MAX_ROWS,
  type StripRow,
  type StripState,
} from "./agentStripStore.js";

/** How long a finished sub-agent stays in the strip after it ends. */
export const FINISHED_LINGER_MS = 60_000;

export const GLYPH: Record<StripState, string> = {
  done: "✓",
  failed: "✗",
  idle: "○",
  input: "●",
  working: "◐",
};
export const LABEL: Record<StripState, string> = {
  done: "completed",
  failed: "failed",
  idle: "idle",
  input: "needs input",
  working: "working",
};

export const stateColor = (state: StripState, t: Theme): string =>
  state === "done"
    ? t.color.statusGood
    : state === "failed"
      ? t.color.error
      : state === "input"
        ? t.color.warn
        : state === "idle"
          ? t.color.muted
          : t.color.accent;

const sessionState = (s: LiveSessionStatus | string): StripState =>
  s === "waiting" || s === "needs_input"
    ? "input"
    : s === "working" || s === "starting" || s === "running" || s === "queued"
      ? "working"
      : s === "failed"
        ? "failed"
        : "done";

const agentState = (status: string): StripState =>
  status === "completed" || status === "done"
    ? "done"
    : status === "failed" ||
        status === "error" ||
        status === "timeout" ||
        status === "interrupted" ||
        status === "cancelled"
      ? "failed"
      : "working";

/** One live session as a row; shared by the strip and the agent view (which also shows the current session). */
export const sessionRow = (s: SessionActiveItem, nowMs: number): StripRow => ({
  activity:
    s.preview?.trim() ||
    (s.status === "waiting" || s.status === "needs_input"
      ? "waiting for input"
      : s.status),
  // Time the current turn, never the session's age: started_at is its creation date, days old for a reused session.
  elapsedSeconds:
    s.turn_started_at != null
      ? Math.max(0, nowMs / 1000 - s.turn_started_at)
      : null,
  id: s.id,
  key: `session:${s.id}`,
  kind: "session",
  state: sessionState(s.status),
  title: s.title?.trim() || s.preview?.trim() || s.id.slice(0, 8),
});

/**
 * Other sessions, not this one: sub-agents of the current turn already come from the in-turn roster (`subagents`); as
 * session rows they were drawn a second time as "completed", and Enter / x on them hit session.activate /
 * session.interrupt with a sub-agent id ("unknown session", a stop that silently did nothing).
 */
const otherSessions = (
  sessions: readonly SessionActiveItem[],
  currentSid: null | string,
) =>
  sessions.filter(
    (s) => !s.current && s.id !== currentSid && s.origin !== "subagent",
  );

/**
 * Like Claude Code, a finished agent leaves the list shortly after it ends; the gateway keeps finished handles for
 * /agents, so without this every past turn's children piled up here as "done".
 */
const expired = (a: SubagentProgress, state: StripState, nowMs: number) =>
  (state === "done" || state === "failed") &&
  a.startedAt != null &&
  a.durationSeconds != null &&
  nowMs - (a.startedAt + a.durationSeconds * 1000) > FINISHED_LINGER_MS;

/** Only a working agent is timed from its start; a finished one whose run time is unknown shows no time (#170). */
const agentElapsed = (a: SubagentProgress, working: boolean, nowMs: number) =>
  a.durationSeconds ??
  (working && a.startedAt != null
    ? Math.max(0, (nowMs - a.startedAt) / 1000)
    : null);

/** Merge other live sessions and live sub-agents into the agent view's rows (needs-input first, then working, then finished). */
export function buildStripRows(
  subagents: readonly SubagentProgress[],
  sessions: readonly SessionActiveItem[],
  nowMs: number,
  currentSid: null | string = null,
): StripRow[] {
  const rows: StripRow[] = otherSessions(sessions, currentSid).map((s) =>
    sessionRow(s, nowMs),
  );

  for (const a of subagents) {
    const state = agentState(a.status);

    if (expired(a, state, nowMs)) {
      continue;
    }

    rows.push({
      activity:
        a.notes.at(-1) ||
        a.tools.at(-1) ||
        (state === "working" ? "starting…" : a.status),
      // A finished child's clock counted on from the start for good and repainted the idle TUI every second (#170).
      elapsedSeconds: agentElapsed(a, state === "working", nowMs),
      id: a.id,
      key: `agent:${a.id}`,
      kind: "agent",
      state,
      title: a.goal || "agent",
    });
  }

  const rank: Record<StripState, number> = {
    input: 0,
    working: 1,
    idle: 2,
    failed: 3,
    done: 4,
  };

  return rows
    .map((r, i) => ({ i, r }))
    .sort((a, b) => rank[a.r.state] - rank[b.r.state] || a.i - b.i)
    .map((x) => x.r);
}

/** The strip's own reading of a sub-agent: `queued` waits for a free slot (the view counts it as working). */
export type SubagentRowState = "done" | "failed" | "queued" | "running";

export const SUB_GLYPH: Record<SubagentRowState, string> = {
  done: "✓",
  failed: "✗",
  queued: "○",
  running: "◐",
};

const subColor = (state: SubagentRowState, t: Theme): string =>
  state === "done"
    ? t.color.statusGood
    : state === "failed"
      ? t.color.error
      : state === "queued"
        ? t.color.muted
        : t.color.accent;

export interface SubagentStripRow {
  activity: string;
  elapsedSeconds: null | number;
  key: string;
  /** Live sub-agents this one spawned (nested children get no row of their own). */
  nested: number;
  state: SubagentRowState;
  title: string;
  /** Input + output + reasoning tokens; null while the gateway has reported none. */
  tokens: null | number;
  toolCount: number;
}

/** A missing or unknown status reads as running: the child exists, so something is under way. */
const subState = (status: string | undefined): SubagentRowState => {
  if (status === "queued") {
    return "queued";
  }

  const state = agentState(status ?? "");

  return state === "done" ? "done" : state === "failed" ? "failed" : "running";
};

const tokensOf = (a: SubagentProgress) =>
  a.inputTokens == null && a.outputTokens == null && a.reasoningTokens == null
    ? null
    : (a.inputTokens ?? 0) + (a.outputTokens ?? 0) + (a.reasoningTokens ?? 0);

/**
 * This session's sub-agents as strip rows: one per top-level child (running, then queued, then finished, each in spawn
 * order); a finished one leaves a minute after its end.
 */
export function buildSubagentRows(
  subagents: readonly SubagentProgress[],
  nowMs: number,
): SubagentStripRow[] {
  const keep = (a: SubagentProgress) =>
    !expired(a, agentState(a.status), nowMs);
  const rank: Record<SubagentRowState, number> = {
    running: 0,
    queued: 1,
    failed: 2,
    done: 3,
  };

  const live = (a: SubagentProgress) =>
    subState(a.status) === "running" || subState(a.status) === "queued";

  return buildSubagentTree(subagents)
    .flatMap((node): SubagentStripRow[] => {
      const a = node.item;
      const state = subState(a.status);
      const kids = new Set(descendantIds(node));
      const below = subagents.filter((s) => kids.has(s.id));

      // A child started in the background outlives its parent and has no row of its own: the parent stays while it runs.
      if (!keep(a) && !below.some(live)) {
        return [];
      }

      return [
        {
          activity:
            a.notes.at(-1) ||
            a.tools.at(-1) ||
            (state === "queued" ? "waiting for a slot" : "starting…"),
          elapsedSeconds: agentElapsed(
            a,
            state === "running" || state === "queued",
            nowMs,
          ),
          key: `agent:${a.id}`,
          nested: below.filter(keep).length,
          state,
          title: a.goal || "agent",
          tokens: tokensOf(a),
          toolCount: a.toolCount,
        },
      ];
    })
    .map((r, i) => ({ i, r }))
    .sort((a, b) => rank[a.r.state] - rank[b.r.state] || a.i - b.i)
    .map((x) => x.r);
}

/** Other live sessions, and how many of them wait on the user; the strip shows them as one hint line. */
export interface OtherSessionCounts {
  input: number;
  total: number;
}

export const countOtherSessions = (
  sessions: readonly SessionActiveItem[],
  currentSid: null | string,
): OtherSessionCounts => {
  const others = otherSessions(sessions, currentSid);

  return {
    input: others.filter((s) => sessionState(s.status) === "input").length,
    total: others.length,
  };
};

export interface AgentStripViewProps {
  cols: number;
  /** Lines the strip may take (header, rows and footer); fewer rows show when the terminal is short. Default 6. */
  maxLines?: number;
  others?: OtherSessionCounts;
  rows: readonly SubagentStripRow[];
  /** /strip on: the hint counts every other session; off: only those that need input (they are waiting on the user). */
  showSessions?: boolean;
  t: Theme;
}

const plural = (n: number, one: string, many: string) =>
  `${n} ${n === 1 ? one : many}`;

/** compactPreview in terminal cells: a wide (CJK) character takes two, so a cut by `.length` overflowed the row. */
const fitCells = (s: string, max: number) => {
  const one = compactPreview(s, s.length);

  if (stringWidth(one) <= max) {
    return one;
  }

  let out = "";
  let w = 0;

  for (const ch of one) {
    const cw = stringWidth(ch);

    if (w + cw > max - 1) {
      break;
    }

    out += ch;
    w += cw;
  }

  return out + "…";
};

const rowText = (row: SubagentStripRow, cols: number) => {
  const elapsed =
    row.elapsedSeconds == null ? "" : ` ${fmtDuration(row.elapsedSeconds)}`;
  const stats = [
    row.toolCount > 0 ? plural(row.toolCount, "tool", "tools") : "",
    row.tokens != null && row.tokens > 0 ? `${fmtTokens(row.tokens)} tok` : "",
    row.nested > 0 ? `+${row.nested} nested` : "",
  ]
    .filter(Boolean)
    .map((x) => ` · ${x}`)
    .join("");
  const head = `  ${SUB_GLYPH[row.state]} `;
  const tail = ` · ${row.state}${elapsed}${stats}`;
  const fixed = stringWidth(head) + stringWidth(tail);
  const titleW = Math.max(8, Math.floor((cols - fixed) * 0.5));
  const actW = Math.max(0, cols - fixed - titleW - 3);

  return { actW, head, tail, titleW };
};

/** The most lines the strip may take: a quarter of the terminal, between 2 (header and one line) and 6. */
export const stripLineBudget = (terminalRows: number): number =>
  Math.max(2, Math.min(6, Math.floor(terminalRows / 4)));

/**
 * How many sub-agent rows fit `budget` lines. The strip is the header, the rows and, when rows are left out or the
 * other-sessions hint shows, one footer line. On a small terminal (a phone over SSH, a split pane) six agents used to
 * take six of fourteen lines and push the prompt up; the rows give way first, the header keeps the counts.
 */
export function stripRowsShown(
  total: number,
  hint: boolean,
  budget: number,
): number {
  for (let n = Math.min(STRIP_MAX_ROWS, total); n > 0; n--) {
    if (1 + n + (total > n || hint ? 1 : 0) <= budget) {
      return n;
    }
  }

  return 0;
}

/**
 * Read-only list under the prompt: this session's sub-agents (≤4 rows, then `+N more`) and one dim line counting the
 * other sessions; hidden when there is neither. At most 6 lines (header, 4 rows, the `+N more` / hint line): the hint
 * shares the `+N more` line. It never takes focus (↑/↓ stay with the prompt history); `←` on an empty prompt opens the
 * agent view, where sessions and agents are selected.
 */
export function AgentStripView({
  cols,
  maxLines = 6,
  others = { input: 0, total: 0 },
  rows,
  showSessions = true,
  t,
}: AgentStripViewProps) {
  const hint = others.total > 0 && (showSessions || others.input > 0);

  if (!rows.length && !hint) {
    return null;
  }

  const shown = rows.slice(0, stripRowsShown(rows.length, hint, maxLines));
  const more = rows.length - shown.length;
  // no room for any row: the header carries what the rows would have said
  const running = rows.filter(
    (r) => r.state === "running" || r.state === "queued",
  ).length;
  const label = shown.length
    ? `sub-agents (${rows.length})`
    : `sub-agents (${rows.length}${running ? `, ${running} running` : ""})`;
  const footer = [
    more > 0 && shown.length ? `+${more} more` : "",
    hint && showSessions
      ? plural(others.total, "other session", "other sessions")
      : "",
  ]
    .filter(Boolean)
    .join(" · ");
  const needsInput = hint && others.input > 0;

  return (
    <Box flexDirection="column" flexShrink={0} width={cols}>
      {rows.length ? <SectionRule cols={cols} label={label} t={t} /> : null}
      {shown.map((row) => {
        const { actW, head, tail, titleW } = rowText(row, cols);

        return (
          <Text key={row.key} wrap="truncate-end">
            <Text color={subColor(row.state, t)}>{head}</Text>
            <Text color={t.color.text}>{fitCells(row.title, titleW)}</Text>
            <Text color={t.color.muted}>{tail}</Text>
            {row.state === "running" && actW >= 8 ? (
              <Text
                color={t.color.muted}
              >{` · ${fitCells(row.activity, actW)}`}</Text>
            ) : null}
          </Text>
        );
      })}
      {footer || hint ? (
        // the needs-input count goes first: a narrow terminal cuts the end of this line
        <Text color={t.color.muted} wrap="truncate-end">
          {"  "}
          {needsInput ? (
            <Text color={t.color.warn}>
              {others.input === 1
                ? "1 needs input"
                : `${others.input} need input`}
            </Text>
          ) : null}
          {needsInput && footer ? " · " : ""}
          {footer}
          {hint ? " · ← agent view" : ""}
        </Text>
      ) : null}
    </Box>
  );
}

/** Connected strip, mounted directly below the composer. */
export function AgentStrip({ cols }: { cols: number }) {
  const { sessionStrip, sid, theme } = useStore($uiState);
  const { stdout } = useStdout();
  const sessions = useStore($stripSessions);
  const subagents = useAgentRoster();
  const [now, setNow] = useState(Date.now);
  const rows = useMemo(
    () => buildSubagentRows(subagents, now),
    [subagents, now],
  );
  const others = useMemo(
    () => countOtherSessions(sessions, sid),
    [sessions, sid],
  );
  // tick while something runs, and while a finished row still has to expire (FINISHED_LINGER_MS); a finished row
  // without a run time (elapsedSeconds null) never expires, so it must not keep the clock going (#170). The hint line
  // has no clock: it changes only with the session snapshot.
  const live = rows.some(
    (r) =>
      r.state === "running" || r.state === "queued" || r.elapsedSeconds != null,
  );

  useEffect(() => {
    if (!live) {
      return;
    }

    const timer = setInterval(() => setNow(Date.now()), 1000);

    return () => clearInterval(timer);
  }, [live]);

  return (
    <AgentStripView
      cols={cols}
      maxLines={stripLineBudget(stdout?.rows ?? 24)}
      others={others}
      rows={rows}
      showSessions={sessionStrip}
      t={theme}
    />
  );
}
